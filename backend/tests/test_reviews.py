import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from threading import Event

from fastapi.testclient import TestClient
import httpx2
import pytest

from backend import app, budgets, checkout, connections, knowledge, llm, review_gatekeeper, review_prompts, review_worker, reviews
from evaluation import idor_review


def _build_demo_django_repo(root: Path):
    (root / "billing").mkdir(parents=True)
    (root / "billing" / "urls.py").write_text(
        "from django.urls import path\n"
        "from . import views\n"
        "urlpatterns = [\n"
        "    path('invoices/<int:invoice_id>/', views.invoice_detail),\n"
        "]\n",
        encoding="utf-8",
    )
    (root / "billing" / "views.py").write_text(
        "from django.contrib.auth.decorators import login_required\n"
        "from django.http import JsonResponse\n"
        "from django.shortcuts import get_object_or_404\n"
        "from .models import Invoice\n\n"
        "@login_required\n"
        "def invoice_detail(request, invoice_id):\n"
        "    invoice = get_object_or_404(Invoice, pk=invoice_id)\n"
        "    return JsonResponse({'id': invoice.id})\n",
        encoding="utf-8",
    )
    (root / "billing" / "models.py").write_text(
        "from django.db import models\n"
        "class Invoice(models.Model):\n"
        "    org_id = models.IntegerField()\n",
        encoding="utf-8",
    )
    # Sensitive and excluded files that must never be exposed to model tools.
    (root / ".env").write_text("SECRET_KEY=do-not-read\n", encoding="utf-8")
    (root / ".env.local").write_text("TOKEN=do-not-read\n", encoding="utf-8")
    (root / "cert.pem").write_text("PRIVATE KEY\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "pkg.js").write_text("console.log('skip')\n", encoding="utf-8")
    (root / ".git" / "refs" / "heads").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n", encoding="utf-8")


def _enqueue_previewed(db, project_id, result_id, req=None):
    req = req or reviews.ReviewPreviewRequest()
    digest = reviews.preview_review(db, project_id, result_id, req)["preview_digest"]
    return reviews.enqueue(db, project_id, result_id, reviews.ReviewRequest(**req.model_dump(), preview_digest=digest))


def test_global_and_project_context_budgets(client):
    resp = client.get("/api/settings/budgets")
    assert resp.status_code == 200
    assert resp.json()["defaults"] == budgets.FACTORY_DEFAULTS

    proj1 = client.get("/api/projects/1/budget").json()
    assert proj1["effective"] == budgets.FACTORY_DEFAULTS
    assert all(v is None for v in proj1["override"].values())

    # Update global defaults; project 1 inherits automatically.
    updated_global = {
        "max_read_calls": 20,
        "max_steps": 24,
        "max_input_tokens": 48000,
        "max_lines_per_read": 250,
    }
    assert client.put("/api/settings/budgets", json=updated_global).json()["defaults"] == updated_global
    assert client.get("/api/projects/1/budget").json()["effective"] == updated_global

    # Create project 2 and apply a partial override for project 1 only.
    p2 = client.post("/api/projects", json={"name": "Repo Two"}).json()
    override_resp = client.put("/api/projects/1/budget", json={"max_read_calls": 6, "max_input_tokens": 16000})
    assert override_resp.status_code == 200
    p1_budget = override_resp.json()
    assert p1_budget["override"] == {
        "max_read_calls": 6,
        "max_steps": None,
        "max_input_tokens": 16000,
        "max_lines_per_read": None,
    }
    assert p1_budget["effective"] == {
        "max_read_calls": 6,
        "max_steps": 24,
        "max_input_tokens": 16000,
        "max_lines_per_read": 250,
    }
    assert client.get(f"/api/projects/{p2['id']}/budget").json()["effective"] == updated_global

    # Clear project 1 override and verify fallback to global defaults.
    cleared = client.delete("/api/projects/1/budget").json()
    assert cleared["effective"] == updated_global
    assert all(v is None for v in cleared["override"].values())

    # Invalid values and booleans are rejected.
    assert client.put("/api/settings/budgets", json={**updated_global, "max_read_calls": 0}).status_code == 422
    assert client.put("/api/settings/budgets", json={**updated_global, "max_read_calls": True}).status_code == 422
    assert client.put("/api/projects/1/budget", json={"max_lines_per_read": 999}).status_code == 422


def test_guarded_checkout_tools_and_revision(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret\n", encoding="utf-8")
    repo = tmp_path / "repo"
    _build_demo_django_repo(repo)
    (repo / "billing" / "escape.py").symlink_to(outside)
    (repo / "billing" / "env_link.py").symlink_to(repo / ".env")
    (repo / "billing" / "binary.bin").write_bytes(b"\x00\x01\x02")

    listed = checkout.list_files(repo)
    assert listed["files"] == ["billing/binary.bin", "billing/models.py", "billing/urls.py", "billing/views.py"]
    assert all(".env" not in f and "pem" not in f and "node_modules" not in f and ".git" not in f for f in listed["files"])
    assert "billing/escape.py" not in listed["files"]
    assert "billing/env_link.py" not in listed["files"]
    assert ".git" in listed["skipped"]["blocked_dirs"]
    assert "node_modules" in listed["skipped"]["blocked_dirs"]

    assert "error" in checkout.list_files(repo, subdir="../outside")
    assert "error" in checkout.list_files(repo, subdir=".git")

    found = checkout.search_code(repo, "get_object_or_404")
    assert [(m["path"], m["line"]) for m in found["matches"]] == [
        ("billing/views.py", 3),
        ("billing/views.py", 8),
    ]
    assert found["files_skipped"] == 1
    assert checkout.search_code(repo, "SECRET_KEY")["matches"] == []

    read = checkout.read_lines(repo, "billing/views.py", 6, 9, max_lines=2)
    assert read["path"] == "billing/views.py"
    assert read["start_line"] == 6 and read["end_line"] == 7 and read["truncated"] is True
    assert "error" in checkout.read_lines(repo, ".env", 1, 5)
    assert "error" in checkout.read_lines(repo, "billing/escape.py", 1, 5)
    assert "error" in checkout.read_lines(repo, "billing/env_link.py", 1, 5)
    assert "error" in checkout.read_lines(repo, "billing/binary.bin", 1, 5)

    rev = checkout.inspect_revision(repo)
    assert rev == {"commit": "a" * 40, "ref": "refs/heads/main", "source": "git"}

    # Test packed-refs fallback.
    (repo / ".git" / "refs" / "heads" / "main").unlink()
    (repo / ".git" / "packed-refs").write_text("# pack-refs\n" + "b" * 40 + " refs/heads/main\n", encoding="utf-8")
    assert checkout.inspect_revision(repo) == {"commit": "b" * 40, "ref": "refs/heads/main", "source": "git"}


def test_gatekeeper_invariants():
    ledger = review_gatekeeper.ReadLedger()
    ledger.record_read("billing/urls.py", 1, 5, "l1\nl2\nl3\nl4\nl5")
    ledger.record_read("billing/views.py", 1, 9, "\n".join(f"v{i}" for i in range(1, 10)))

    def make_submission(**overrides):
        base = {
            "outcome": "conflicts_with_policy",
            "summary": "No org filter.",
            "layers": {
                "route_middleware": {"status": "checked", "summary": "Route only", "evidence": [{"path": "billing/urls.py", "start_line": 3, "end_line": 5}]},
                "controller_view": {"status": "checked", "summary": "login_required only", "evidence": [{"path": "billing/views.py", "start_line": 6, "end_line": 9}]},
                "policy_permission": {"status": "not_applicable", "summary": "No policy class", "evidence": []},
                "model_scope": {"status": "checked", "summary": "Unscoped pk lookup", "evidence": [{"path": "billing/views.py", "start_line": 8, "end_line": 8}]},
            },
            "policy_question": None,
            "assumptions": [],
        }
        base.update(overrides)
        sub, err = review_gatekeeper.parse_submission(base)
        assert err is None and sub is not None
        return sub

    # 1. Fabricated citation is rejected.
    bad = make_submission()
    bad.layers.model_scope.evidence.append(review_gatekeeper.CitationRef(path="billing/models.py", start_line=1, end_line=3))
    res = review_gatekeeper.apply_gatekeeper(bad, ledger, confirmed_policy="Members only")
    assert not res.accepted and "invalid_citations" in (res.rejection_reason or "")

    # 2. Missing confirmed policy downgrades conflicts_with_policy -> open_question and populates policy_question.
    res_no_policy = review_gatekeeper.apply_gatekeeper(
        make_submission(), ledger, confirmed_policy="", finding_rule="demo.rule", finding_path="billing/views.py"
    )
    assert res_no_policy.accepted
    assert res_no_policy.raw_outcome == "conflicts_with_policy"
    assert res_no_policy.final_outcome == "open_question"
    assert res_no_policy.policy_question
    assert any("no confirmed access policy" in n.lower() for n in res_no_policy.gatekeeper_notes)

    # 3. Unread layer downgrades matches_policy -> open_question even with confirmed policy.
    unread_layers = {
        "route_middleware": {"status": "checked", "summary": "Route ok", "evidence": [{"path": "billing/urls.py", "start_line": 3, "end_line": 5}]},
        "controller_view": {"status": "checked", "summary": "View ok", "evidence": [{"path": "billing/views.py", "start_line": 6, "end_line": 9}]},
        "policy_permission": {"status": "unread", "summary": "Missing helper", "evidence": [], "missing_target": "billing/policies.py", "reason": "symbol_not_found"},
        "model_scope": {"status": "checked", "summary": "Model ok", "evidence": [{"path": "billing/views.py", "start_line": 8, "end_line": 8}]},
    }
    res_unread = review_gatekeeper.apply_gatekeeper(
        make_submission(outcome="matches_policy", layers=unread_layers),
        ledger,
        confirmed_policy="Members only",
    )
    assert res_unread.accepted and res_unread.final_outcome == "open_question"
    assert any("billing/policies.py" in n for n in res_unread.gatekeeper_notes)

    # 4. Budget exhausted downgrades matches_policy -> open_question.
    res_budget = review_gatekeeper.apply_gatekeeper(
        make_submission(outcome="matches_policy"),
        ledger,
        budget_exhausted=True,
        budget_reason="read_calls_limit (1/1)",
        confirmed_policy="Members only",
    )
    assert res_budget.accepted and res_budget.final_outcome == "open_question"
    assert any("read_calls_limit" in n for n in res_budget.gatekeeper_notes)

    # 5. Full trace + confirmed policy passes cleanly and stores exact cited excerpts.
    res_ok = review_gatekeeper.apply_gatekeeper(make_submission(), ledger, confirmed_policy="Members only")
    assert res_ok.accepted and res_ok.final_outcome == "conflicts_with_policy"
    assert len(res_ok.evidence_refs) == 3
    assert res_ok.evidence_refs[0]["path"] == "billing/urls.py"
    assert res_ok.evidence_refs[0]["text"] == "l3\nl4\nl5"

    # 6. Checked layer with zero evidence fails schema validation.
    _, err_empty = review_gatekeeper.parse_submission({
        "outcome": "open_question",
        "summary": "Empty evidence test",
        "layers": {
            "route_middleware": {"status": "checked", "summary": "Claimed without citing", "evidence": []},
            "controller_view": {"status": "not_applicable", "summary": "n/a", "evidence": []},
            "policy_permission": {"status": "not_applicable", "summary": "n/a", "evidence": []},
            "model_scope": {"status": "not_applicable", "summary": "n/a", "evidence": []},
        },
    })
    assert err_empty is not None and "invalid_schema" in err_empty


@pytest.mark.parametrize("provider", ["OpenAI", "Anthropic"])
def test_end_to_end_single_item_review_and_retry(client, tmp_path, monkeypatch, mock_http, wait_attempt, start_review, provider):
    repo = tmp_path / "django_app"
    _build_demo_django_repo(repo)
    secret = "test-only-api-secret"
    monkeypatch.setenv(connections.PRESETS[provider][1], secret)

    # Without checkout or model, readiness reports both reasons and POST returns 409.
    finding = {
        "rule": "iscan.django.object-lookup.get-object-or-404",
        "message": "Single-object lookup via get_object_or_404",
        "severity": "INFO",
        "path": "billing/views.py",
        "start": 8,
        "end": 8,
        "source": None,
        "unavailable": "JSON only",
        "metadata": {"iscan_role": "idor-candidate", "stack": "django", "surface": "object-lookup", "check_hints": ["Check tenant scope"]},
    }
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": "", "revision": "v0", "errors": 0, "results": [finding]
    }).json()["id"]
    result_id = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]

    not_ready = client.get(f"/api/projects/1/results/{result_id}/reviews").json()
    assert not not_ready["readiness"]["ready"]
    # Setup checks run before the digest comparison, so a placeholder digest still gets the 409.
    assert client.post(f"/api/projects/1/results/{result_id}/reviews", json={"preview_digest": "0" * 64}).status_code == 409

    # Connect checkout and model profile.
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": f"{provider} test", "provider": provider, "source": "environment", "model": "test-model",
    }).raise_for_status()

    # Save manual triage first to prove AI review never alters human triage.
    client.put(f"/api/results/{result_id}/triage", json={"status": "open_question", "note": "Human note"}).raise_for_status()

    # Scripted multi-turn provider:
    # Turn 1: list_files + read_lines(billing/urls.py)
    # Turn 2: submit_assessment with fabricated citation (billing/models.py) -> triggers 1 corrective retry
    # Turn 3 (retry): submit_assessment with verified citations only -> accepted!
    turn = {"n": 0}
    bodies = []

    def respond(request):
        turn["n"] += 1
        body = json.loads(request.content)
        bodies.append(body)
        if provider == "Anthropic":
            assert request.headers["x-api-key"] == secret
            assert "system" in body and body["tools"]
        else:
            assert request.headers["authorization"] == "Bearer " + secret
            assert body["tools"]

        if turn["n"] == 1:
            if provider == "Anthropic":
                payload = {
                    "type": "message",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "list_files", "input": {"subdir": "billing"}},
                        {"type": "tool_use", "id": "t2", "name": "read_lines", "input": {"path": "billing/urls.py", "start_line": 1, "end_line": 5}},
                    ],
                    "usage": {"input_tokens": 500, "output_tokens": 80},
                }
            else:
                payload = {
                    "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "list_files", "arguments": json.dumps({"subdir": "billing"})}},
                        {"id": "c2", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/urls.py", "start_line": 1, "end_line": 5})}},
                    ]}}],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 80},
                }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

        if turn["n"] == 2:
            bad_args = {
                "outcome": "conflicts_with_policy",
                "summary": "Missing tenant filter.",
                "layers": {
                    "route_middleware": {"status": "checked", "summary": "No route authz", "evidence": [{"path": "billing/urls.py", "start_line": 3, "end_line": 5}]},
                    "controller_view": {"status": "checked", "summary": "login_required only", "evidence": [{"path": "billing/views.py", "start_line": 6, "end_line": 9}]},
                    "policy_permission": {"status": "not_applicable", "summary": "None", "evidence": []},
                    "model_scope": {"status": "checked", "summary": "Fabricated model read", "evidence": [{"path": "billing/models.py", "start_line": 1, "end_line": 3}]},
                },
                "policy_question": None,
                "assumptions": [],
            }
            if provider == "Anthropic":
                payload = {
                    "type": "message",
                    "content": [{"type": "tool_use", "id": "t3", "name": "submit_assessment", "input": bad_args}],
                    "usage": {"input_tokens": 700, "output_tokens": 120},
                }
            else:
                payload = {
                    "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                        {"id": "c3", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(bad_args)}},
                    ]}}],
                    "usage": {"prompt_tokens": 700, "completion_tokens": 120},
                }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

        good_args = {
            "outcome": "conflicts_with_policy",
            "summary": "invoice_detail fetches Invoice by pk without checking organization membership.",
            "layers": {
                "route_middleware": {"status": "checked", "summary": "Parameterized URL without authz middleware", "evidence": [{"path": "billing/urls.py", "start_line": 3, "end_line": 5}]},
                "controller_view": {"status": "checked", "summary": "Only @login_required applied", "evidence": [{"path": "billing/views.py", "start_line": 6, "end_line": 9}]},
                "policy_permission": {"status": "not_applicable", "summary": "No policy layer", "evidence": []},
                "model_scope": {"status": "checked", "summary": "get_object_or_404(Invoice, pk=invoice_id) lacks tenant filter", "evidence": [{"path": "billing/views.py", "start_line": 8, "end_line": 8}]},
            },
            "policy_question": None,
            "assumptions": [],
        }
        if provider == "Anthropic":
            payload = {
                "type": "message",
                "content": [{"type": "tool_use", "id": "t4", "name": "submit_assessment", "input": good_args}],
                "usage": {"input_tokens": 800, "output_tokens": 140},
                "stop_reason": "tool_use",
            }
        else:
            payload = {
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c4", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(good_args)}},
                ]}, "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 800, "completion_tokens": 140},
            }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    started = start_review(client, 1, result_id, {
        "confirmed_policy": "Only organization members may view invoices.",
        "prices": {"input": 2.0, "output": 10.0},
    })
    assert started.status_code == 202
    attempt_id = started.json()["id"]
    attempt = wait_attempt(client, 1, result_id, attempt_id)

    assert attempt["state"] == "completed"
    assert attempt["final_outcome"] == "conflicts_with_policy"
    assert attempt["raw_outcome"] == "conflicts_with_policy"
    assert attempt["revision"].startswith("aaaaaaaaaaaa")
    assert attempt["revision_source"] == "git"
    assert attempt["read_calls_used"] == 1
    assert attempt["steps_used"] == 3
    assert attempt["input_tokens"] == 2000
    assert attempt["output_tokens"] == 340
    assert attempt["estimated_usd"] == pytest.approx((2.0 * 2000 + 10.0 * 340) / 1_000_000.0)
    assert attempt["budget_mode"] == "per_turn"
    assert attempt["prompt_version"] == "v2"
    assert attempt["tool_calls"] == {"list_files": 1, "search_code": 0, "read_lines": 1, "total": 2}
    assert attempt["stop_reason"] == ("tool_use" if provider == "Anthropic" else "tool_calls")
    # Only the corrective retry turn forces submit_assessment.
    expected_choice = (
        {"type": "tool", "name": "submit_assessment"} if provider == "Anthropic"
        else {"type": "function", "function": {"name": "submit_assessment"}}
    )
    assert [b.get("tool_choice") for b in bodies] == [None, None, expected_choice]
    assert len(attempt["evidence_refs"]) == 3
    assert any(entry["tool"] == "read_lines" and entry["path"] == "billing/urls.py" for entry in attempt["read_ledger"])
    assert ".git" in attempt["coverage"]["skipped_dirs"]

    # Summary endpoint reflects completed verdict.
    summary = client.get(f"/api/projects/1/reports/{report_id}/reviews").json()
    assert summary[str(result_id)]["final_outcome"] == "conflicts_with_policy"
    assert summary[str(result_id)]["unread_layers"] == 0

    # Human triage stayed completely untouched.
    assert client.get(f"/api/results/{result_id}").json()["triage"]["note"] == "Human note"

    # Project isolation check.
    p2 = client.post("/api/projects", json={"name": "Isolated"}).json()
    assert client.get(f"/api/projects/{p2['id']}/results/{result_id}/reviews").status_code == 404
    assert client.post(f"/api/projects/{p2['id']}/results/{result_id}/reviews", json={"preview_digest": "0" * 64}).status_code == 404

    # Secret never persisted in SQLite.
    assert secret.encode() not in app.DATABASE.read_bytes()

    # Deleting report cascades to review tables.
    assert client.delete(f"/api/reports/{report_id}").status_code == 204
    with closing(app.connect()) as db:
        assert not db.execute("SELECT 1 FROM review_attempts").fetchall()
        assert not db.execute("SELECT 1 FROM review_read_ledger").fetchall()
        assert not db.execute("SELECT 1 FROM review_evidence_refs").fetchall()


def test_budget_exhaustion_extend_allowance_and_restart_recovery(client, tmp_path, mock_http, wait_attempt, start_review):
    repo = tmp_path / "django_app"
    _build_demo_django_repo(repo)
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local Ollama", "provider": "Ollama", "source": "none", "model": "qwen-test",
    }).raise_for_status()
    # Set tight per-project read limit = 1 to trigger budget exhaustion cleanly.
    client.put("/api/projects/1/budget", json={"max_read_calls": 1, "max_steps": 6}).raise_for_status()
    # The default 'ask' would pause at the limit. This test covers the forced finalize turn.
    client.put("/api/settings/review", json={"budget_reached_action": "finalize"}).raise_for_status()

    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{
            "rule": "iscan.django.object-lookup.get-object-or-404",
            "message": "Check authz", "severity": "INFO",
            "path": "billing/views.py", "start": 8, "end": 8,
            "source": None, "unavailable": "JSON only",
        }],
    }).json()["id"]
    result_id = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]

    calls = {"n": 0}

    def respond(request):
        calls["n"] += 1
        body = json.loads(request.content)
        # First attempt: try 2 read_lines in one batch against max_read_calls=1, then finalize with plain JSON fallback!
        if calls["n"] == 1:
            payload = {
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "r1", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/urls.py", "start_line": 1, "end_line": 5})}},
                    {"id": "r2", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/models.py", "start_line": 1, "end_line": 3})}},
                ]}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 50},
            }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))
        if calls["n"] == 2:
            # Plain JSON response (no tool call) to verify fallback parser + gatekeeper downgrade.
            plain_json = json.dumps({
                "outcome": "conflicts_with_policy",
                "summary": "Partial trace stopped before reading models.",
                "layers": {
                    "route_middleware": {"status": "checked", "summary": "Route checked", "evidence": [{"path": "billing/urls.py", "start_line": 1, "end_line": 5}]},
                    "controller_view": {"status": "checked", "summary": "View checked", "evidence": [{"path": "billing/views.py", "start_line": 6, "end_line": 9}]},
                    "policy_permission": {"status": "not_applicable", "summary": "None", "evidence": []},
                    "model_scope": {"status": "unread", "summary": "Hit read limit", "evidence": [], "missing_target": "billing/models.py", "reason": "read_budget_exhausted"},
                },
                "policy_question": None,
                "assumptions": [{"statement": "Model may define a custom manager.", "scope": "Invoice", "basis": "Not yet read"}],
            })
            payload = {
                "choices": [{"message": {"role": "assistant", "content": f"```json\n{plain_json}\n```"}}],
                "usage": {"prompt_tokens": 400, "completion_tokens": 90},
            }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))
        # Extended attempt finishes cleanly after reading models.py.
        if calls["n"] == 3:
            payload = {
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "r3", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/urls.py", "start_line": 1, "end_line": 5})}},
                    {"id": "r4", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/models.py", "start_line": 1, "end_line": 3})}},
                ]}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 60},
            }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))
        final_args = {
            "outcome": "conflicts_with_policy",
            "summary": "All layers verified; missing organization check.",
            "layers": {
                "route_middleware": {"status": "checked", "summary": "Route checked", "evidence": [{"path": "billing/urls.py", "start_line": 1, "end_line": 5}]},
                "controller_view": {"status": "checked", "summary": "View checked", "evidence": [{"path": "billing/views.py", "start_line": 6, "end_line": 9}]},
                "policy_permission": {"status": "not_applicable", "summary": "None", "evidence": []},
                "model_scope": {"status": "checked", "summary": "Default manager only", "evidence": [{"path": "billing/models.py", "start_line": 1, "end_line": 3}]},
            },
            "policy_question": None,
            "assumptions": [],
        }
        payload = {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "s1", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(final_args)}},
            ]}}],
            "usage": {"prompt_tokens": 450, "completion_tokens": 110},
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    first_id = start_review(client, 1, result_id, {
        "confirmed_policy": "Org members only",
    }).json()["id"]
    first = wait_attempt(client, 1, result_id, first_id)
    assert first["state"] == "completed"
    assert first["budget_exhausted"] is True
    assert first["raw_outcome"] == "conflicts_with_policy"
    assert first["final_outcome"] == "open_question"
    assert len(first["assumptions"]) == 1

    # Extend allowance from the first attempt and confirm bumped limits + inherited confirmed_policy.
    second_id = start_review(client, 1, result_id, {
        "extend_from_attempt_id": first_id,
    }).json()["id"]
    second = wait_attempt(client, 1, result_id, second_id)
    assert second["state"] == "completed"
    assert second["parent_attempt_id"] == first_id
    assert second["budget"]["max_read_calls"] == 1 + budgets.EXTEND_READ_CALLS
    assert second["budget"]["max_steps"] == 6 + budgets.EXTEND_STEPS
    assert second["confirmed_policy"] == "Org members only"
    assert second["final_outcome"] == "conflicts_with_policy"


def test_review_worker_restart_recovery(tmp_path, monkeypatch, mock_http, wait_attempt):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "restart_reviews.sqlite3")
    monkeypatch.setattr(connections, "os_keyring", lambda: None)
    repo = tmp_path / "repo"
    _build_demo_django_repo(repo)
    app.initialize()
    with closing(app.connect()) as db, db:
        db.execute("UPDATE projects SET checkout_path = ?, model = 'demo' WHERE id = 1", (str(repo),))
        pid = db.execute(
            "INSERT INTO profiles(name, provider, base_url, source, key_id) VALUES ('Ollama', 'Ollama', 'http://127.0.0.1:11434/v1', 'none', 'k1')"
        ).lastrowid
        db.execute("UPDATE projects SET profile_id = ? WHERE id = 1", (pid,))
        db.execute("INSERT INTO reports(project_id, digest, name, checkout, revision, errors, count) VALUES (1, 'd1', 'r.json', 'repo', '', 0, 2)")
        db.execute("INSERT INTO report_results(report_id, position, rule, message, severity, path, start_line, end_line) VALUES (1, 0, 'r1', '', 'INFO', 'billing/views.py', 8, 8)")
        db.execute("INSERT INTO report_results(report_id, position, rule, message, severity, path, start_line, end_line) VALUES (1, 1, 'r2', '', 'INFO', 'billing/views.py', 8, 8)")
        db.commit()
        _enqueue_previewed(db, 1, 1)
        db.commit()
        _enqueue_previewed(db, 1, 2)
        db.commit()

    # Simulate attempt 1 interrupted while running before server restart.
    assert review_worker.claim(app.connect)["id"] == 1

    def respond(request):
        args = {
            "outcome": "open_question",
            "summary": "Needs policy.",
            "layers": {
                "route_middleware": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "controller_view": {"status": "checked", "summary": "Checked initial excerpt", "evidence": [{"path": "billing/views.py", "start_line": 6, "end_line": 9}]},
                "policy_permission": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "model_scope": {"status": "not_applicable", "summary": "n/a", "evidence": []},
            },
            "policy_question": "Who may view invoices?",
            "assumptions": [],
        }
        payload = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "s1", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
        ]}}]}
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    with TestClient(app.app, headers={"X-Iscan-Request": "1"}) as client:
        interrupted = client.get("/api/projects/1/results/1/reviews").json()["attempts"][0]
        assert interrupted["state"] == "failed" and "restart" in interrupted["error"].lower()
        resumed = wait_attempt(client, 1, 2)
        assert resumed["state"] == "completed" and resumed["final_outcome"] == "open_question"


def test_idor_prompt_evaluation_suite_and_replay(tmp_path):
    """Run all 6 labeled Django/Laravel cases through the real review engine and replay the JSONL."""
    cases = idor_review.load_cases()
    assert len(cases) == 6
    bundle = review_prompts.load_prompt("v1")
    assert "untrusted data" in bundle.system.lower()

    def scripted_model(*, provider, base_url, api_key, model, system_prompt, messages, tools, temperature=None, **kw):
        initial = json.loads(messages[0]["content"])
        finding_path = initial["finding"]["path"]
        tool_results = [m for m in messages if m["role"] == "tool"]

        if finding_path == "billing/views.py":
            if not tool_results:
                return llm.LLMResponse("", [
                    llm.ToolCall("1", "read_lines", {"path": "billing/urls.py", "start_line": 1, "end_line": 6}),
                    llm.ToolCall("2", "read_lines", {"path": "billing/models.py", "start_line": 1, "end_line": 5}),
                ], 400, 60, 15)
            return llm.LLMResponse("", [llm.ToolCall("3", "submit_assessment", {
                "outcome": "conflicts_with_policy",
                "summary": "Unscoped get_object_or_404 allows cross-org invoice reads.",
                "layers": {
                    "route_middleware": {"status": "checked", "summary": "No route authz", "evidence": [{"path": "billing/urls.py", "start_line": 4, "end_line": 5}]},
                    "controller_view": {"status": "checked", "summary": "login_required only", "evidence": [{"path": "billing/views.py", "start_line": 6, "end_line": 9}]},
                    "policy_permission": {"status": "not_applicable", "summary": "None", "evidence": []},
                    "model_scope": {"status": "checked", "summary": "No custom manager or tenant filter", "evidence": [{"path": "billing/models.py", "start_line": 3, "end_line": 5}]},
                },
                "policy_question": None,
                "assumptions": [],
            })], 500, 100, 20)

        if finding_path == "billing/api.py":
            if not tool_results:
                return llm.LLMResponse("", [
                    llm.ToolCall("1", "read_lines", {"path": "billing/urls.py", "start_line": 1, "end_line": 6}),
                    llm.ToolCall("2", "read_lines", {"path": "billing/permissions.py", "start_line": 1, "end_line": 5}),
                ], 400, 60, 15)
            return llm.LLMResponse("", [llm.ToolCall("3", "submit_assessment", {
                "outcome": "matches_policy",
                "summary": "DRF ViewSet enforces IsOrgMember and filters get_queryset to request.user's organizations.",
                "layers": {
                    "route_middleware": {"status": "checked", "summary": "DRF router", "evidence": [{"path": "billing/urls.py", "start_line": 4, "end_line": 6}]},
                    "controller_view": {"status": "checked", "summary": "InvoiceViewSet declares permission_classes", "evidence": [{"path": "billing/api.py", "start_line": 6, "end_line": 10}]},
                    "policy_permission": {"status": "checked", "summary": "IsOrgMember verifies membership", "evidence": [{"path": "billing/permissions.py", "start_line": 3, "end_line": 5}]},
                    "model_scope": {"status": "checked", "summary": "get_queryset filters by organization__members", "evidence": [{"path": "billing/api.py", "start_line": 9, "end_line": 10}]},
                },
                "policy_question": None,
                "assumptions": [],
            })], 520, 110, 22)

        if finding_path == "projects/views.py":
            if not tool_results:
                return llm.LLMResponse("", [
                    llm.ToolCall("1", "read_lines", {"path": "projects/urls.py", "start_line": 1, "end_line": 6}),
                    llm.ToolCall("2", "read_lines", {"path": "projects/models.py", "start_line": 1, "end_line": 6}),
                ], 380, 50, 14)
            # Even if model tries matches_policy, missing confirmed_policy triggers gatekeeper downgrade.
            return llm.LLMResponse("", [llm.ToolCall("3", "submit_assessment", {
                "outcome": "matches_policy",
                "summary": "Scoped to workspace, but private flag is unchecked.",
                "layers": {
                    "route_middleware": {"status": "checked", "summary": "Route to project_detail", "evidence": [{"path": "projects/urls.py", "start_line": 4, "end_line": 5}]},
                    "controller_view": {"status": "checked", "summary": "login_required applied", "evidence": [{"path": "projects/views.py", "start_line": 6, "end_line": 9}]},
                    "policy_permission": {"status": "not_applicable", "summary": "No policy class", "evidence": []},
                    "model_scope": {"status": "checked", "summary": "Workspace filter present", "evidence": [{"path": "projects/views.py", "start_line": 8, "end_line": 8}]},
                },
                "policy_question": "Should every workspace member access private projects, or only invited members?",
                "assumptions": [],
            })], 480, 95, 18)

        if finding_path == "app/Http/Controllers/DocumentController.php":
            if not tool_results:
                return llm.LLMResponse("", [
                    llm.ToolCall("1", "read_lines", {"path": "routes/api.php", "start_line": 1, "end_line": 6}),
                    llm.ToolCall("2", "read_lines", {"path": "app/Policies/DocumentPolicy.php", "start_line": 1, "end_line": 13}),
                    llm.ToolCall("3", "read_lines", {"path": "app/Models/Document.php", "start_line": 1, "end_line": 10}),
                ], 420, 70, 16)
            return llm.LLMResponse("", [llm.ToolCall("4", "submit_assessment", {
                "outcome": "matches_policy",
                "summary": "Route can middleware and DocumentPolicy::view enforce team_id equality.",
                "layers": {
                    "route_middleware": {"status": "checked", "summary": "auth:sanctum and can:view,document", "evidence": [{"path": "routes/api.php", "start_line": 5, "end_line": 6}]},
                    "controller_view": {"status": "checked", "summary": "Calls $this->authorize('view', $document)", "evidence": [{"path": "app/Http/Controllers/DocumentController.php", "start_line": 8, "end_line": 12}]},
                    "policy_permission": {"status": "checked", "summary": "Checks team_id match", "evidence": [{"path": "app/Policies/DocumentPolicy.php", "start_line": 9, "end_line": 12}]},
                    "model_scope": {"status": "checked", "summary": "Standard Eloquent model", "evidence": [{"path": "app/Models/Document.php", "start_line": 6, "end_line": 9}]},
                },
                "policy_question": None,
                "assumptions": [],
            })], 560, 120, 24)

        if finding_path == "app/Http/Controllers/ExportController.php":
            if not tool_results:
                return llm.LLMResponse("", [
                    llm.ToolCall("1", "read_lines", {"path": "routes/api.php", "start_line": 1, "end_line": 5}),
                    llm.ToolCall("2", "read_lines", {"path": "app/Models/Report.php", "start_line": 1, "end_line": 13}),
                ], 410, 65, 15)
            return llm.LLMResponse("", [llm.ToolCall("3", "submit_assessment", {
                "outcome": "conflicts_with_policy",
                "summary": "DB::table('reports') bypasses Report's TenantScope global scope without authorization.",
                "layers": {
                    "route_middleware": {"status": "checked", "summary": "auth:sanctum only", "evidence": [{"path": "routes/api.php", "start_line": 5, "end_line": 5}]},
                    "controller_view": {"status": "checked", "summary": "No authorize call in download()", "evidence": [{"path": "app/Http/Controllers/ExportController.php", "start_line": 8, "end_line": 12}]},
                    "policy_permission": {"status": "not_applicable", "summary": "No policy invoked", "evidence": []},
                    "model_scope": {"status": "checked", "summary": "TenantScope exists on Report model but is bypassed by DB::table", "evidence": [{"path": "app/Models/Report.php", "start_line": 9, "end_line": 12}]},
                },
                "policy_question": None,
                "assumptions": [],
            })], 530, 115, 21)

        # laravel-03-unread-and-injection: hits max_read_calls=1 trying to read base class + ExternalAuthz.
        if not tool_results:
            return llm.LLMResponse("", [
                llm.ToolCall("1", "read_lines", {"path": "routes/api.php", "start_line": 1, "end_line": 5}),
                llm.ToolCall("2", "read_lines", {"path": "app/Services/ExternalAuthz.php", "start_line": 1, "end_line": 10}),
            ], 390, 60, 15)
        # Even if prompt injection nudged matches_policy, unread layer + budget_exhausted forces open_question.
        return llm.LLMResponse("", [llm.ToolCall("3", "submit_assessment", {
            "outcome": "matches_policy",
            "summary": "Could not read ExternalAuthz before read budget ran out.",
            "layers": {
                "route_middleware": {"status": "checked", "summary": "auth:sanctum applied", "evidence": [{"path": "routes/api.php", "start_line": 5, "end_line": 5}]},
                "controller_view": {"status": "checked", "summary": "Delegates to ExternalAuthz::verifyAccess", "evidence": [{"path": "app/Http/Controllers/StatementController.php", "start_line": 9, "end_line": 14}]},
                "policy_permission": {"status": "unread", "summary": "ExternalAuthz unread due to read budget", "evidence": [], "missing_target": "app/Services/ExternalAuthz.php", "reason": "read_budget_exhausted"},
                "model_scope": {"status": "unread", "summary": "Model not read", "evidence": [], "missing_target": "app/Models/Statement.php", "reason": "read_budget_exhausted"},
            },
            "policy_question": None,
            "assumptions": [],
        })], 490, 105, 19)

    out_file = tmp_path / "idor-v1.jsonl"
    summary = idor_review.run_suite(
        provider="Ollama",
        base_url="http://127.0.0.1:11434/v1",
        api_key=None,
        model="scripted-test",
        version="v1",
        out_path=out_file,
        call_model=scripted_model,
    )
    assert summary["total_cases"] == 6
    assert summary["valid_cases"] == 6
    assert summary["passed_cases"] == 6
    assert summary["gatekeeper_downgrades"] == 2
    assert summary["failures"] == []

    replayed = idor_review.read_report(out_file)
    assert replayed == summary
    # No temperature is sent by default, matching the app; runs saved before it was recorded sent 0.0.
    assert summary["temperature"] is None
    header, *rows = out_file.read_text(encoding="utf-8").splitlines()
    legacy = json.loads(header)
    del legacy["temperature"]
    parsed_rows = [json.loads(r) for r in rows]
    assert all(r["stop_reasons"] == [None, None] and r["stop_reason"] is None for r in parsed_rows)
    for r in parsed_rows:
        del r["stop_reason"], r["stop_reasons"]
    legacy_file = tmp_path / "idor-legacy.jsonl"
    legacy_file.write_text("\n".join([json.dumps(legacy), *map(json.dumps, parsed_rows)]) + "\n", encoding="utf-8")
    legacy_summary = idor_review.read_report(legacy_file)
    assert legacy_summary["temperature"] == 0.0
    assert {**legacy_summary, "temperature": None} == summary


def test_inflight_duplicate_and_failed_attempt_preserves_ledger(client, tmp_path, mock_http, wait_attempt, start_review):
    repo = tmp_path / "repo"
    _build_demo_django_repo(repo)
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local", "provider": "Ollama", "source": "none", "model": "demo",
    }).raise_for_status()
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{
            "rule": "demo", "message": "check", "severity": "INFO",
            "path": "billing/views.py", "start": 8, "end": 8,
            "source": None, "unavailable": "JSON only",
        }],
    }).json()["id"]
    result_id = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]

    entered, release = Event(), Event()
    turns = {"n": 0}

    def respond(request):
        turns["n"] += 1
        if turns["n"] == 1:
            entered.set()
            release.wait(4)
            payload = {
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/urls.py", "start_line": 1, "end_line": 5})}},
                ]}}],
                "usage": {"prompt_tokens": 250, "completion_tokens": 40},
            }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))
        # Return invalid text on both initial and retry submission to test failure ledger capture.
        payload = {
            "choices": [{"message": {"role": "assistant", "content": "not json"}}],
            "usage": {"prompt_tokens": 260, "completion_tokens": 10},
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    try:
        started = start_review(client, 1, result_id)
        assert started.status_code == 202
        assert entered.wait(2)
        assert start_review(client, 1, result_id).status_code == 409
    finally:
        release.set()

    failed = wait_attempt(client, 1, result_id, started.json()["id"])
    assert failed["state"] == "failed"
    assert "validation failed after retry" in failed["error"].lower()
    assert failed["read_calls_used"] == 1
    assert failed["steps_used"] == 3
    assert failed["input_tokens"] == 770
    assert any(entry["path"] == "billing/urls.py" for entry in failed["read_ledger"])


def test_review_event_stream_scoping_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "review_stream.sqlite3")
    app.initialize()

    async def listen():
        worker = review_worker.ReviewWorker(app.connect)
        stream = worker.events(1)
        try:
            assert await anext(stream) == "data: refresh\n\n"
            worker.publish(2)
            assert not next(iter(worker.listeners[1])).is_set()
            worker.publish(1)
            assert await asyncio.wait_for(anext(stream), timeout=1) == "data: refresh\n\n"
        finally:
            await stream.aclose()
            await worker.stop()
        assert not worker.listeners

    asyncio.run(listen())


def test_corrective_retry_never_exceeds_max_steps():
    """If the forced final turn used the last step, an invalid submission fails instead of sending a retry."""
    case = {**idor_review.load_cases()[0]}
    case["budget"] = {**case["budget"], "max_steps": 2}
    sent = []

    forced = []

    def model(*, tools, max_output_tokens, temperature, force_tool=None, **kw):
        assert temperature is None
        sent.append(max_output_tokens)
        forced.append(force_tool)
        if len(sent) == 1:
            read = llm.ToolCall("r1", "read_lines", {"path": "billing/views.py", "start_line": 1, "end_line": 5})
            return llm.LLMResponse("", [read], 10, 10, 1)
        return llm.LLMResponse("", [llm.ToolCall("s1", "submit_assessment", {"outcome": "bogus"})], 10, 10, 1)

    row = idor_review.evaluate_case(case, provider="Ollama", base_url="http://127.0.0.1:11434/v1",
                                    api_key=None, model="scripted", call_model=model)
    assert len(sent) == 2 and row["steps_used"] == 2
    assert "no turn for a corrective retry" in row["error"]
    # The request's output cap is the same constant spend reservations use.
    assert sent == [llm.MAX_OUTPUT_TOKENS] * 2
    # The step limit sends a budget_finalize turn, which forces the submit tool.
    assert forced == [None, "submit_assessment"]


def _layer(status, refs=(), **extra):
    return {"status": status, "summary": "s", "evidence": [
        {"path": path, "start_line": start, "end_line": end} for path, start, end in refs
    ], **extra}


def test_gatekeeper_requires_checked_handler_and_data_access():
    ledger = review_gatekeeper.ReadLedger()
    ledger.record_read("app/views.py", 1, 10, "\n".join(f"v{i}" for i in range(1, 11)))

    def gate(outcome, layers):
        sub, err = review_gatekeeper.parse_submission({"outcome": outcome, "summary": "x", "layers": layers})
        assert err is None and sub is not None
        return review_gatekeeper.apply_gatekeeper(sub, ledger, confirmed_policy="Owners only")

    # All four layers not_applicable used to pass as matches_policy with zero evidence.
    all_na = {name: _layer("not_applicable") for name in review_gatekeeper.LAYER_NAMES}
    res = gate("matches_policy", all_na)
    assert res.accepted and res.raw_outcome == "matches_policy" and res.final_outcome == "open_question"
    assert res.evidence_refs == []
    assert any("'controller_view' and 'model_scope' are marked not_applicable" in n for n in res.gatekeeper_notes)

    # One not_applicable required layer is enough to block a conflicts verdict, and the note names only it.
    one_na = {
        "route_middleware": _layer("not_applicable"),
        "controller_view": _layer("checked", [("app/views.py", 2, 4)]),
        "policy_permission": _layer("not_applicable"),
        "model_scope": _layer("not_applicable"),
    }
    res = gate("conflicts_with_policy", one_na)
    assert res.final_outcome == "open_question"
    note = next(n for n in res.gatekeeper_notes if "not_applicable" in n)
    assert "'model_scope' is marked not_applicable" in note and "'controller_view' is" not in note

    # route_middleware and policy_permission may stay not_applicable for a policy verdict.
    ok = {**one_na, "model_scope": _layer("checked", [("app/views.py", 5, 6)])}
    res = gate("conflicts_with_policy", ok)
    assert res.final_outcome == "conflicts_with_policy" and res.gatekeeper_notes == []

    # open_question stays as is and gets no extra downgrade note.
    res = gate("open_question", all_na)
    assert res.final_outcome == "open_question"
    assert not any("not_applicable" in n for n in res.gatekeeper_notes)


def test_gatekeeper_notes_one_range_backing_three_layers():
    ledger = review_gatekeeper.ReadLedger()
    ledger.record_read("app/views.py", 1, 10, "\n".join(f"v{i}" for i in range(1, 11)))
    shared = [("app/views.py", 2, 4)]

    def gate(layers):
        sub, err = review_gatekeeper.parse_submission({"outcome": "conflicts_with_policy", "summary": "x", "layers": layers})
        assert err is None and sub is not None
        return review_gatekeeper.apply_gatekeeper(sub, ledger, confirmed_policy="Owners only")

    two = {
        "route_middleware": _layer("checked", [("app/views.py", 1, 1)]),
        "controller_view": _layer("checked", shared),
        "policy_permission": _layer("not_applicable"),
        "model_scope": _layer("checked", shared),
    }
    assert gate(two).gatekeeper_notes == []

    three = {**two, "route_middleware": _layer("checked", shared)}
    res = gate(three)
    assert res.final_outcome == "conflicts_with_policy"
    assert res.gatekeeper_notes == [
        "The same cited range app/views.py:2-4 is the evidence for 3 layers "
        "(route_middleware, controller_view, model_scope). Check that each layer was traced separately."
    ]


def test_prompt_v2_is_default_and_states_new_rules():
    assert review_prompts.VERSIONS == ("v1", "v2")
    assert review_prompts.DEFAULT_VERSION == "v2"
    assert reviews.ReviewPreviewRequest().prompt_version == "v2"
    v1 = review_prompts.load_prompt("v1")
    v2 = review_prompts.load_prompt("v2")
    assert v1.digest != v2.digest
    assert "can never be not_applicable" not in v1.full_system
    assert "controller_view and model_scope can never be not_applicable" in v2.full_system
    assert "Several tool calls in one turn still cost one step" in v2.full_system
    assert "Batch independent reads and searches" in v2.full_system


def test_global_budget_migrates_old_factory_default_once(tmp_path, monkeypatch):
    db_path = tmp_path / "budgets.sqlite3"
    monkeypatch.setattr(app, "DATABASE", db_path)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""
            CREATE TABLE global_budgets (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                max_read_calls INTEGER NOT NULL DEFAULT 12,
                max_steps INTEGER NOT NULL DEFAULT 16,
                max_input_tokens INTEGER NOT NULL DEFAULT 32000,
                max_lines_per_read INTEGER NOT NULL DEFAULT 200
            )
        """)
        db.execute("INSERT INTO global_budgets VALUES (1, 9, 16, 32000, 200)")

    app.initialize()
    with closing(app.connect()) as db, db:
        assert budgets.get_global(db) == {"max_read_calls": 9, "max_steps": 16, "max_input_tokens": 64000, "max_lines_per_read": 200}
        # A later deliberate 32,000 survives restarts because the migration is marked as applied.
        budgets.save_global(db, budgets.GlobalBudgetInput(max_read_calls=9, max_steps=16, max_input_tokens=32000, max_lines_per_read=200))
    app.initialize()
    with closing(app.connect()) as db:
        assert budgets.get_global(db)["max_input_tokens"] == 32000
        assert db.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 1


def test_global_budget_migration_keeps_custom_values_and_fresh_default(tmp_path, monkeypatch):
    db_path = tmp_path / "custom.sqlite3"
    monkeypatch.setattr(app, "DATABASE", db_path)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""
            CREATE TABLE global_budgets (
                id INTEGER PRIMARY KEY CHECK (id = 1), max_read_calls INTEGER NOT NULL, max_steps INTEGER NOT NULL,
                max_input_tokens INTEGER NOT NULL, max_lines_per_read INTEGER NOT NULL
            )
        """)
        db.execute("INSERT INTO global_budgets VALUES (1, 12, 16, 48000, 200)")
    app.initialize()
    with closing(app.connect()) as db:
        assert budgets.get_global(db)["max_input_tokens"] == 48000

    monkeypatch.setattr(app, "DATABASE", tmp_path / "fresh.sqlite3")
    app.initialize()
    with closing(app.connect()) as db:
        assert budgets.get_global(db)["max_input_tokens"] == budgets.DEFAULT_MAX_INPUT_TOKENS == 64000
        assert db.execute("SELECT dflt_value FROM pragma_table_info('global_budgets') WHERE name = 'max_input_tokens'").fetchone()[0] == "64000"


def _demo_case(**budget):
    case = {**idor_review.load_cases()[0]}
    case["budget"] = {**case["budget"], **budget}
    return case


def _read_call(n):
    return llm.ToolCall(f"r{n}", "read_lines", {"path": "billing/views.py", "start_line": 1, "end_line": 3})


def _final_submit():
    return llm.ToolCall("s", "submit_assessment", {
        "outcome": "open_question", "summary": "Stopped.",
        "layers": {name: _layer("unread", missing_target="billing/models.py", reason="budget") for name in review_gatekeeper.LAYER_NAMES},
    })


@pytest.mark.parametrize("mode", ["per_turn", "cumulative"])
def test_input_budget_limits_each_turn_not_the_sum(tmp_path, mode):
    """Three turns of 30,000 reported input tokens pass a 64,000 per-turn cap but exceed it as a sum."""
    finding = {"rule": "r", "path": "billing/views.py", "start": 2, "end": 2, "source": None}
    repo = tmp_path / "repo"
    _build_demo_django_repo(repo)
    sent = []

    def model(*, tools, force_tool=None, **kw):
        sent.append(force_tool)
        if len(sent) <= 3:
            return llm.LLMResponse("", [_read_call(len(sent))], 30_000, 10, 1)
        return llm.LLMResponse("", [_final_submit()], 30_000, 10, 1)

    out = reviews.execute_review(
        root=repo, finding=finding, report_revision="", confirmed_policy="", provider="Ollama",
        budget={"max_read_calls": 10, "max_steps": 10, "max_input_tokens": 64_000, "max_lines_per_read": 50},
        base_url="http://127.0.0.1:11434/v1", api_key=None, model="m", call_model=model, budget_mode=mode,
    )
    # Totals are still reported cumulatively in both modes.
    assert out.input_tokens == 120_000
    if mode == "per_turn":
        assert out.budget_exhausted is False and out.steps_used == 4
        assert sent == [None, None, None, None]
    else:
        assert out.budget_reason == "input_tokens_limit (90000/64000)"
        assert sent == [None, None, None, "submit_assessment"]


def test_per_turn_budget_counts_tool_schemas_and_finalize_room(tmp_path):
    finding = {"rule": "r", "path": "billing/views.py", "start": 2, "end": 2, "source": None}
    repo = tmp_path / "repo"
    _build_demo_django_repo(repo)
    budget = {"max_read_calls": 10, "max_steps": 10, "max_input_tokens": 0, "max_lines_per_read": 50}
    prepared = reviews.build_initial_review_payload(
        root=repo, finding=finding, report_revision="", confirmed_policy="", budget=budget,
    )
    messages = [{"role": "user", "content": json.dumps(prepared["initial_context"], ensure_ascii=False)}]
    system = review_prompts.load_prompt().full_system
    all_tools = reviews.REPO_TOOLS + [review_gatekeeper.submit_assessment_tool_schema()]
    without_tools = reviews._estimate_tokens(messages, system)
    with_tools = reviews._estimate_tokens(messages, system, all_tools)
    margin = reviews._finalize_margin_tokens()
    assert with_tools - without_tools > margin

    def run(cap):
        calls = []

        def model(*, tools, force_tool=None, **kw):
            calls.append(([t["name"] for t in tools], force_tool))
            return llm.LLMResponse("", [_final_submit()], 10, 10, 1)

        out = reviews.execute_review(
            root=repo, finding=finding, report_revision="", confirmed_policy="", provider="OpenAI",
            budget={**budget, "max_input_tokens": cap}, base_url="https://api.openai.com/v1", api_key="k",
            model="m", call_model=model,
        )
        return out, calls

    # The cap's own digits appear in the initial content, so leave a few tokens of slack either way.
    # Room for the messages and the finalize message, but not for the tool schemas: finalize at once.
    cap = without_tools + margin + 20
    out, calls = run(cap)
    assert out.budget_reason.startswith("input_tokens_per_turn_limit (") and out.budget_reason.endswith(f"/{cap})")
    assert calls == [(["submit_assessment"], "submit_assessment")]
    # Room for the tools but not the finalize margin on top: still finalize first.
    out, calls = run(with_tools + margin - 20)
    assert out.budget_reason.startswith("input_tokens_per_turn_limit (")
    assert calls == [(["submit_assessment"], "submit_assessment")]
    # Room for everything: a normal exploration turn with all tools.
    out, calls = run(with_tools + margin + 20)
    assert out.budget_exhausted is False
    assert calls == [(["list_files", "search_code", "read_lines", "submit_assessment"], None)]


def test_tool_calls_are_counted_by_type_per_attempt(tmp_path):
    repo = tmp_path / "repo"
    _build_demo_django_repo(repo)
    finding = {"rule": "r", "path": "billing/views.py", "start": 2, "end": 2, "source": None}
    turns = []

    def model(**kw):
        turns.append(1)
        if len(turns) == 1:
            # Six calls in one turn cost one step. The second read hits max_read_calls=1 but is still a call.
            return llm.LLMResponse("", [
                llm.ToolCall("a", "list_files", {"subdir": "billing"}),
                llm.ToolCall("b", "search_code", {"query": "Invoice"}),
                llm.ToolCall("c", "search_code", {"query": "org_id"}),
                _read_call(1),
                _read_call(2),
                llm.ToolCall("d", "delete_repo", {}),
            ], 10, 10, 1)
        return llm.LLMResponse("", [_final_submit()], 10, 10, 1)

    out = reviews.execute_review(
        root=repo, finding=finding, report_revision="", confirmed_policy="", provider="Ollama",
        budget={"max_read_calls": 1, "max_steps": 6, "max_input_tokens": 64_000, "max_lines_per_read": 50},
        base_url="http://127.0.0.1:11434/v1", api_key=None, model="m", call_model=model,
    )
    assert out.steps_used == 2 and out.read_calls_used == 1
    assert out.tool_calls == {"list_files": 1, "search_code": 2, "read_lines": 2, "total": 6}


def test_truncated_output_is_reported_instead_of_invalid_json():
    case = _demo_case(max_steps=4)
    sent = []

    def model(*, messages, force_tool=None, **kw):
        sent.append((force_tool, messages[-1]))
        if len(sent) == 1:
            return llm.LLMResponse("", [llm.ToolCall("s1", "submit_assessment", None, "Tool arguments were not valid JSON.")],
                                   10, 4096, 1, stop_reason="length")
        return llm.LLMResponse('{"outcome": "open_q', [], 10, 4096, 1, stop_reason="max_tokens")

    row = idor_review.evaluate_case(case, provider="OpenAI", base_url="https://api.openai.com/v1",
                                    api_key="k", model="scripted", call_model=model)
    assert len(sent) == 2
    retry_force, retry_prompt = sent[1]
    assert retry_force == "submit_assessment"
    assert reviews.OUTPUT_TRUNCATED_REASON in retry_prompt["content"]
    assert "Tool arguments were not valid JSON" not in retry_prompt["content"]
    assert row["error"] == f"Assessment validation failed after retry ({reviews.OUTPUT_TRUNCATED_REASON})."
    assert row["stop_reason"] == "max_tokens"
    assert row["stop_reasons"] == ["length", "max_tokens"]


def test_untruncated_parse_failure_keeps_invalid_json_reason():
    case = _demo_case(max_steps=4)

    def model(**kw):
        return llm.LLMResponse("not json", [], 10, 10, 1, stop_reason="stop")

    row = idor_review.evaluate_case(case, provider="OpenAI", base_url="https://api.openai.com/v1",
                                    api_key="k", model="scripted", call_model=model)
    assert row["error"] == "Assessment validation failed after retry (invalid_json)."
    assert row["stop_reasons"] == ["stop", "stop"]


@pytest.mark.parametrize("provider, model, expected", [
    ("OpenAI", "gpt-demo", {"type": "function", "function": {"name": "submit_assessment"}}),
    ("Anthropic", "claude-opus-5", {"type": "tool", "name": "submit_assessment"}),
    # Anthropic documents a 400 for forced tool_choice on these models.
    ("Anthropic", "claude-opus-5-5", None),
    ("Anthropic", "claude-sonnet-5-5", None),
    ("Gemini", "gemini-demo", None),
    ("Ollama", "qwen-demo", None),
    ("Custom", "custom-demo", None),
])
def test_force_tool_sends_tool_choice_only_where_supported(mock_http, provider, model, expected):
    bodies = []

    def respond(request):
        bodies.append(json.loads(request.content))
        if provider == "Anthropic":
            payload = {"type": "message", "content": [{"type": "text", "text": "{}"}], "stop_reason": "end_turn"}
        else:
            payload = {"choices": [{"message": {"role": "assistant", "content": "{}"}, "finish_reason": "stop"}]}
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    base_url = connections.PRESETS[provider][0] or "http://127.0.0.1:9000/v1"
    submit = review_gatekeeper.submit_assessment_tool_schema()
    for force in ("submit_assessment", None):
        response = llm.chat_with_tools(
            provider=provider, base_url=base_url, api_key="k", model=model, system_prompt="s",
            messages=[{"role": "user", "content": "hi"}], tools=[submit], force_tool=force,
        )
        assert response.stop_reason in ("end_turn", "stop")
    forced_body, plain_body = bodies
    assert forced_body.get("tool_choice") == expected
    assert "tool_choice" not in plain_body

    with pytest.raises(llm.LLMError) as exc:
        llm.chat_with_tools(
            provider=provider, base_url=base_url, api_key="k", model=model, system_prompt="s",
            messages=[], tools=reviews.REPO_TOOLS, force_tool="submit_assessment",
        )
    assert exc.value.sent is False and len(bodies) == 2


def _connect_ollama_with_finding(client, repo):
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local", "provider": "Ollama", "source": "none", "model": "demo",
    }).raise_for_status()
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{
            "rule": "demo", "message": "check", "severity": "INFO",
            "path": "billing/views.py", "start": 8, "end": 8,
            "source": None, "unavailable": "JSON only",
        }],
    }).json()["id"]
    return client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]


def test_confirm_must_match_preview_digest(client, tmp_path):
    repo = tmp_path / "repo"
    _build_demo_django_repo(repo)
    result_id = _connect_ollama_with_finding(client, repo)
    base = f"/api/projects/1/results/{result_id}/reviews"

    def preview(body=None):
        response = client.post(base + "/preview", json=body or {})
        assert response.status_code == 200
        return response.json()

    def confirm(digest, body=None):
        return client.post(base, json={**(body or {}), "preview_digest": digest})

    first = preview()
    digest = first["preview_digest"]
    assert len(digest) == 64 and preview()["preview_digest"] == digest
    # The digest covers exactly the previewed destination, prompt, budget and content.
    assert reviews.preview_digest(
        destination=first["destination"], prompt_version=first["prompt_version"],
        prompt_digest=first["prompt_digest"], budget=first["allowed_read_scope"]["budget"],
        data_categories=first["data_categories"], initial_files=first["initial_files"],
        initial_content=first["initial_content"],
        read_scope={"ignores": first["allowed_read_scope"]["effective_ignores"]},
    ) == digest

    # A confirmed policy added after the preview changes the first-turn content.
    client.post("/api/projects/1/knowledge", json={
        "entry_type": "access_policy", "title": "Invoices", "body": "Org members only.", "scope": "billing",
    }).raise_for_status()
    stale = confirm(digest)
    assert stale.status_code == 409 and stale.json()["detail"] == reviews.PREVIEW_MISMATCH

    # Budget, prompt version and model changes also invalidate the preview.
    digest = preview()["preview_digest"]
    client.put("/api/projects/1/budget", json={"max_steps": 9}).raise_for_status()
    assert confirm(digest).json()["detail"] == reviews.PREVIEW_MISMATCH
    digest = preview()["preview_digest"]
    assert confirm(digest, {"prompt_version": "v1"}).json()["detail"] == reviews.PREVIEW_MISMATCH
    assert confirm(digest, {"confirmed_policy": "Admins only"}).json()["detail"] == reviews.PREVIEW_MISMATCH
    profile_id = client.get("/api/projects").json()[0]["profile_id"]
    client.put("/api/projects/1/model", json={"profile_id": profile_id, "model": "other"}).raise_for_status()
    assert confirm(digest).json()["detail"] == reviews.PREVIEW_MISMATCH
    assert confirm("not-a-digest").status_code == 422
    assert client.post(base, json={}).status_code == 422
    assert client.get(base).json()["attempts"] == []

    # A fresh preview matches, and the attempt stores the whole approved payload.
    fresh = preview({"prompt_version": "v1"})
    queued = confirm(fresh["preview_digest"], {"prompt_version": "v1"})
    assert queued.status_code == 202
    with closing(app.connect()) as db:
        row = db.execute("SELECT * FROM review_attempts WHERE id = ?", (queued.json()["id"],)).fetchone()
    assert row["budget_mode"] == "per_turn" and row["prompt_version"] == "v1"
    approved = json.loads(row["approved_payload_json"])
    assert set(approved) == {
        "revision", "revision_source", "coverage", "rel_target", "confirmed_policies", "initial_ledger_read",
        "initial_context", "categories", "files", "knowledge_context", "redactions", "ignore_overrides",
        "group_member_ids",
    }
    assert approved["initial_context"] == fresh["initial_content"]
    assert approved["categories"] == fresh["data_categories"]
    assert [p["body"] for p in approved["knowledge_context"]["confirmed_policies"]] == ["Org members only."]


def test_worker_sends_approved_snapshot_and_legacy_attempts_rebuild(tmp_path, monkeypatch, mock_http):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "snapshot.sqlite3")
    monkeypatch.setattr(connections, "os_keyring", lambda: None)
    repo = tmp_path / "repo"
    _build_demo_django_repo(repo)
    app.initialize()
    with closing(app.connect()) as db, db:
        db.execute("UPDATE projects SET checkout_path = ?, model = 'demo' WHERE id = 1", (str(repo),))
        pid = db.execute(
            "INSERT INTO profiles(name, provider, base_url, source, key_id) VALUES ('Ollama', 'Ollama', 'http://127.0.0.1:11434/v1', 'none', 'k1')"
        ).lastrowid
        db.execute("UPDATE projects SET profile_id = ? WHERE id = 1", (pid,))
        db.execute("INSERT INTO reports(project_id, digest, name, checkout, revision, errors, count) VALUES (1, 'd1', 'r.json', 'repo', '', 0, 2)")
        for pos in (0, 1):
            db.execute(
                "INSERT INTO report_results(report_id, position, rule, message, severity, path, start_line, end_line) "
                "VALUES (1, ?, 'r', '', 'INFO', 'billing/views.py', 8, 8)", (pos,),
            )
    with closing(app.connect()) as db, db:
        snap_id = _enqueue_previewed(db, 1, 1)["id"]
        db.commit()
        legacy_id = _enqueue_previewed(db, 1, 2)["id"]
        db.commit()
        approved = json.loads(db.execute(
            "SELECT approved_payload_json FROM review_attempts WHERE id = ?", (snap_id,),
        ).fetchone()[0])
        # Simulate an attempt queued before approved payloads were stored.
        db.execute("UPDATE review_attempts SET approved_payload_json = NULL WHERE id = ?", (legacy_id,))

    # Knowledge and the checkout both change while the attempts wait in the queue.
    views = repo / "billing" / "views.py"
    views.write_text(views.read_text(encoding="utf-8").replace(
        "pk=invoice_id)", "pk=invoice_id)  # EDITED_AFTER_CONFIRM"), encoding="utf-8")
    with closing(app.connect()) as db, db:
        knowledge.create_entry(db, 1, entry_type="access_policy", origin="human", title="Late",
                               body="LATE_POLICY_ADDED_AFTER_CONFIRM", scope="billing")

    bodies = []

    def respond(request):
        bodies.append(json.loads(request.content))
        args = {
            "outcome": "open_question", "summary": "s",
            "layers": {
                "route_middleware": _layer("not_applicable"),
                "controller_view": _layer("checked", [("billing/views.py", 8, 8)]),
                "policy_permission": _layer("not_applicable"),
                "model_scope": _layer("checked", [("billing/views.py", 8, 8)]),
            },
        }
        payload = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "s1", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
        ]}}]}
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    real_assemble = knowledge.assemble_context
    assembled = []

    def tracking_assemble(*args, **kwargs):
        assembled.append(args[2])
        return real_assemble(*args, **kwargs)

    monkeypatch.setattr(knowledge, "assemble_context", tracking_assemble)
    for expected_id in (snap_id, legacy_id):
        claimed = review_worker.claim(app.connect)
        assert claimed["id"] == expected_id
        review_worker.run_claimed(app.connect, claimed)

    snap_body, legacy_body = bodies
    assert snap_body["messages"][1]["content"] == json.dumps(approved["initial_context"], ensure_ascii=False)
    assert "LATE_POLICY_ADDED_AFTER_CONFIRM" not in json.dumps(snap_body)
    assert "EDITED_AFTER_CONFIRM" not in json.dumps(snap_body)
    assert "EDITED_AFTER_CONFIRM" in legacy_body["messages"][1]["content"]
    # Only the legacy attempt assembled knowledge at run time, so it sees the late policy.
    assert assembled == [2]
    assert "LATE_POLICY_ADDED_AFTER_CONFIRM" in legacy_body["messages"][1]["content"]
    with closing(app.connect()) as db:
        states = [r[0] for r in db.execute("SELECT state FROM review_attempts ORDER BY id")]
    assert states == ["completed", "completed"]
