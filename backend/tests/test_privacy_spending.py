from contextlib import closing
import json
from pathlib import Path
import sqlite3
from threading import Barrier, Event
import time

import httpx2
import pytest

from backend import app, connections, llm, spending


def _setup_repo_and_two_results(client, tmp_path: Path, monkeypatch, *, provider="OpenAI"):
    repo = tmp_path / "repo_2d"
    (repo / "billing").mkdir(parents=True)
    (repo / "billing" / "urls.py").write_text(
        "from django.urls import path\nfrom . import views\n"
        "urlpatterns = [\n"
        "    path('invoices/<int:id>/', views.detail),\n"
        "    path('invoices/<int:id>/export/', views.export),\n"
        "]\n",
        encoding="utf-8",
    )
    (repo / "billing" / "views.py").write_text(
        "from django.shortcuts import get_object_or_404\n"
        "from .models import Invoice\n"
        "def detail(request, id):\n"
        "    return get_object_or_404(Invoice, pk=id)\n"
        "def export(request, id):\n"
        "    return get_object_or_404(Invoice, pk=id)\n",
        encoding="utf-8",
    )
    (repo / "billing" / "models.py").write_text("class Invoice: pass\n", encoding="utf-8")

    secret = "privacy-test-secret-key"
    if provider == "OpenAI":
        monkeypatch.setenv("OPENAI_API_KEY", secret)
        src = "environment"
    else:
        src = "none"

    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": f"{provider} profile",
        "provider": provider,
        "source": src,
        "model": "gpt-demo",
    }).raise_for_status()

    # Add one confirmed Access policy in Knowledge graph so reviews can resolve cleanly.
    client.post("/api/projects/1/knowledge", json={
        "entry_type": "access_policy",
        "title": "Invoice access",
        "body": "Only org members may access invoices.",
        "scope": "billing",
    }).raise_for_status()

    report_id = client.post("/api/reports", json={
        "name": "scan.json",
        "checkout": "",
        "revision": "rev-1",
        "errors": 0,
        "checkout_path": str(repo),
        "results": [
            {
                "rule": "iscan.django.object-lookup.get-object-or-404",
                "message": "Detail lookup",
                "severity": "INFO",
                "path": "billing/views.py",
                "start": 4,
                "end": 4,
                "source": None,
                "unavailable": "pending",
                "metadata": {"stack": "django", "surface": "object-lookup"},
            },
            {
                "rule": "iscan.django.object-lookup.get-object-or-404",
                "message": "Export lookup",
                "severity": "INFO",
                "path": "billing/views.py",
                "start": 6,
                "end": 6,
                "source": None,
                "unavailable": "pending",
                "metadata": {"stack": "django", "surface": "object-lookup"},
            },
        ],
    }).json()["id"]
    results = client.get(f"/api/reports/{report_id}").json()["results"]
    return repo, report_id, [results[0]["id"], results[1]["id"]], secret


def test_outbound_preview_audit_log_and_clear_interactions(client, tmp_path, monkeypatch, mock_http, wait_attempt, start_review):
    _, report_id, (r1, _), secret = _setup_repo_and_two_results(client, tmp_path, monkeypatch, provider="OpenAI")
    p2 = client.post("/api/projects", json={"name": "Other Project"}).json()

    # Save human triage and manual evidence on r1 to prove clear-interactions leaves them intact.
    client.put(f"/api/results/{r1}/triage", json={"status": "open_question", "note": "Keep this triage"}).raise_for_status()

    # Configure custom pricing for OpenAI / gpt-demo.
    pricing = client.put("/api/settings/pricing", json={
        "provider": "OpenAI", "model": "gpt-demo", "input_rate": 2.5, "output_rate": 10.0,
    })
    assert pricing.status_code == 200
    assert any(item["model"] == "gpt-demo" for item in pricing.json()["pricing"])

    # 1. Preview outbound content before sending anything -> zero side effects, zero credentials!
    preview = client.post(f"/api/projects/1/results/{r1}/reviews/preview", json={})
    assert preview.status_code == 200
    p_data = preview.json()
    assert secret not in preview.text
    assert p_data["destination"]["provider"] == "OpenAI"
    assert p_data["destination"]["endpoint"] == "https://api.openai.com/v1/chat/completions"
    assert p_data["destination"]["is_local"] is False
    assert "confirmed_policies" in p_data["data_categories"]
    assert "source_excerpt" in p_data["data_categories"]
    assert p_data["initial_files"] == ["billing/views.py"]
    assert ".env" in p_data["allowed_read_scope"]["blocked_patterns"]
    assert p_data["pricing"] == {"input_rate": 2.5, "output_rate": 10.0}
    assert p_data["estimated_first_turn_usd"] is not None
    assert client.get("/api/projects/1/privacy/audit").json()["entries"] == []

    # 2. Run a multi-turn review (read_lines urls.py -> submit_assessment) and inspect automatic audit log.
    def respond(request):
        body = json.loads(request.content)
        has_tool = any(m["role"] == "tool" for m in body["messages"])
        if not has_tool:
            payload = {
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/urls.py", "start_line": 1, "end_line": 6})}},
                ]}}],
                "usage": {"prompt_tokens": 400, "completion_tokens": 50},
            }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))
        args = {
            "outcome": "conflicts_with_policy",
            "summary": "Unscoped lookup.",
            "layers": {
                "route_middleware": {"status": "checked", "summary": "No middleware", "evidence": [{"path": "billing/urls.py", "start_line": 3, "end_line": 6}]},
                "controller_view": {"status": "checked", "summary": "No check", "evidence": [{"path": "billing/views.py", "start_line": 3, "end_line": 4}]},
                "policy_permission": {"status": "not_applicable", "summary": "None", "evidence": []},
                "model_scope": {"status": "checked", "summary": "No filter", "evidence": [{"path": "billing/views.py", "start_line": 4, "end_line": 4}]},
            },
            "policy_question": None,
            "assumptions": [],
        }
        payload = {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
            ]}}],
            "usage": {"prompt_tokens": 600, "completion_tokens": 120},
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    aid = start_review(client, 1, r1).json()["id"]
    done = wait_attempt(client, 1, r1, aid)
    assert done["state"] == "completed"
    assert done["input_rate"] == 2.5 and done["output_rate"] == 10.0
    assert done["reconciled_usd"] == pytest.approx((2.5 * 1000 + 10.0 * 170) / 1_000_000.0)

    audit = client.get("/api/projects/1/privacy/audit").json()
    assert audit["totals"]["transmissions"] == 2
    assert audit["totals"]["providers"]["OpenAI"] == 2
    kinds = [e["kind"] for e in audit["entries"]]
    assert kinds == ["tool_followup", "initial_review"]
    assert "billing/urls.py" in audit["entries"][0]["files"]
    assert "source_code_read" in audit["entries"][0]["categories"]
    assert "billing/views.py" in audit["entries"][1]["files"]
    assert client.get(f"/api/projects/{p2['id']}/privacy/audit").json()["entries"] == []

    # 3. Clear local interactions -> removes transmissions + attempts, preserves reports/triage/knowledge/spending totals!
    cleared = client.post("/api/projects/1/privacy/clear-interactions")
    assert cleared.status_code == 200
    c_data = cleared.json()
    assert c_data["cleared"]["transmissions"] == 2
    assert c_data["cleared"]["review_attempts"] == 1
    assert "local copies only" in c_data["notice"].lower()
    assert client.get("/api/projects/1/privacy/audit").json()["entries"] == []
    assert client.get(f"/api/projects/1/results/{r1}/reviews").json()["attempts"] == []
    # Preserved data:
    assert client.get(f"/api/results/{r1}").json()["triage"]["note"] == "Keep this triage"
    assert len(client.get("/api/projects/1/knowledge", params={"type": "access_policy"}).json()["entries"]) == 1
    # Daily spending totals stay intact after clearing local interaction history!
    spend_after = client.get("/api/settings/spending").json()
    assert spend_after["usage"]["day_reconciled_usd"] == pytest.approx((2.5 * 1000 + 10.0 * 170) / 1_000_000.0)
    assert secret.encode() not in app.DATABASE.read_bytes()


def test_spending_pause_manual_raise_resume_and_finish_unresolved(client, tmp_path, monkeypatch, mock_http, wait_attempt, start_review):
    _, _, (r1, r2), _ = _setup_repo_and_two_results(client, tmp_path, monkeypatch, provider="OpenAI")

    # Verify default limits and reject automatic increases.
    defaults = client.get("/api/settings/spending").json()["limits"]
    assert defaults == spending.FACTORY_LIMITS
    assert client.put("/api/settings/spending", json={**defaults, "auto_increase": True}).status_code == 422

    # Set $500/1M rates. Each turn reserves its input estimate plus the full output cap (llm.MAX_OUTPUT_TOKENS).
    # Turn 1 (~1,560 + 4,096 tokens = ~$2.83 reserved, reconciles to $1.00 actual) succeeds,
    # then Turn 2 (~$2.91 reserved) exceeds per_run_usd=$3.20 ($1.00 + ~$2.91 > $3.20) and PAUSES!
    client.put("/api/settings/pricing", json={
        "provider": "OpenAI", "model": "gpt-demo", "input_rate": 500.0, "output_rate": 500.0,
    }).raise_for_status()
    client.put("/api/settings/spending", json={
        "per_run_usd": 3.20,
        "per_day_usd": 5.00,
        "per_month_usd": 25.00,
        "warning_pct": 80,
        "max_concurrency": 2,
        "auto_increase": False,
    }).raise_for_status()

    calls = {"count": 0}

    def respond(request):
        calls["count"] += 1
        body = json.loads(request.content)
        has_tool = any(m["role"] == "tool" for m in body["messages"])
        if not has_tool:
            payload = {
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/urls.py", "start_line": 1, "end_line": 6})}},
                ]}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 1000},  # $1.00 actual
            }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))
        args = {
            "outcome": "conflicts_with_policy",
            "summary": "Resumed cleanly from checkpoint and finished.",
            "layers": {
                "route_middleware": {"status": "checked", "summary": "No authz", "evidence": [{"path": "billing/urls.py", "start_line": 3, "end_line": 6}]},
                "controller_view": {"status": "checked", "summary": "No check", "evidence": [{"path": "billing/views.py", "start_line": 3, "end_line": 4}]},
                "policy_permission": {"status": "not_applicable", "summary": "None", "evidence": []},
                "model_scope": {"status": "checked", "summary": "Unscoped", "evidence": [{"path": "billing/views.py", "start_line": 4, "end_line": 4}]},
            },
            "policy_question": None,
            "assumptions": [],
        }
        payload = {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
            ]}}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 800},  # $1.00 actual
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)

    # Start r1 -> pauses BEFORE Turn 2 at per_run limit with Turn 1 progress preserved!
    a1_id = start_review(client, 1, r1).json()["id"]
    paused = wait_attempt(client, 1, r1, a1_id)
    assert paused["state"] == "paused"
    assert "per-run spending limit" in paused["pause_reason"].lower()
    assert paused["read_calls_used"] == 1 and paused["steps_used"] == 1
    assert calls["count"] == 1  # Turn 2 was NOT sent!

    # Manually raise per_run_usd to $5.00 and Resume -> continues directly from Turn 2 without redoing Turn 1!
    client.put("/api/settings/spending", json={
        "per_run_usd": 5.00,
        "per_day_usd": 5.00,
        "per_month_usd": 25.00,
        "warning_pct": 80,
        "max_concurrency": 2,
        "auto_increase": False,
    }).raise_for_status()

    resumed = client.post(f"/api/projects/1/results/{r1}/reviews/{a1_id}/resume")
    assert resumed.status_code == 202
    done = wait_attempt(client, 1, r1, a1_id)
    assert done["state"] == "completed"
    assert done["final_outcome"] == "conflicts_with_policy"
    assert done["read_calls_used"] == 1 and done["steps_used"] == 2
    assert calls["count"] == 2  # Exactly 1 extra turn!
    assert done["reconciled_usd"] == pytest.approx(2.0)

    # Lower the daily limit so daily spend is now $2.00 / $2.40 (83.3% >= 80% warning threshold)!
    client.put("/api/settings/spending", json={
        "per_run_usd": 5.00,
        "per_day_usd": 2.40,
        "per_month_usd": 25.00,
        "warning_pct": 80,
        "max_concurrency": 2,
        "auto_increase": False,
    }).raise_for_status()
    spend_now = client.get("/api/settings/spending").json()
    assert spend_now["usage"]["day_pct"] >= 80.0
    assert any("daily spend" in w.lower() for w in spend_now["warnings"])

    # Starting r2 hits daily limit ($2.00 + ~$2.83 > $2.40) -> pauses immediately; test Finish unresolved!
    a2_id = start_review(client, 1, r2).json()["id"]
    paused_r2 = wait_attempt(client, 1, r2, a2_id)
    assert paused_r2["state"] == "paused"
    assert "daily spending limit" in paused_r2["pause_reason"].lower()
    assert calls["count"] == 2  # Zero HTTP requests sent for r2!

    unresolved = client.post(f"/api/projects/1/results/{r2}/reviews/{a2_id}/finish-unresolved")
    assert unresolved.status_code == 200
    u_data = unresolved.json()
    assert u_data["state"] == "completed"
    assert u_data["final_outcome"] == "open_question"
    assert u_data["layers"]["route_middleware"]["reason"] == "spending_limit_paused"


def test_reservation_covers_full_output_cap(client, tmp_path, monkeypatch, mock_http, wait_attempt, start_review):
    """A limit that would fit a small output reservation but not the request's real cap pauses before sending."""
    _, _, (r1, _), _ = _setup_repo_and_two_results(client, tmp_path, monkeypatch, provider="OpenAI")
    client.put("/api/settings/pricing", json={
        "provider": "OpenAI", "model": "gpt-demo", "input_rate": 500.0, "output_rate": 500.0,
    }).raise_for_status()
    limits = {"per_day_usd": 10.00, "per_month_usd": 25.00, "warning_pct": 80, "max_concurrency": 1, "auto_increase": False}
    # Turn 1 is ~2,050 input tokens: ~$1.54 with 1,024 output tokens reserved, ~$3.07 with the full 4,096.
    client.put("/api/settings/spending", json={**limits, "per_run_usd": 2.00}).raise_for_status()
    bodies = []

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        line = json.loads(body["messages"][1]["content"])["finding"]["start_line"]
        args = {
            "outcome": "conflicts_with_policy",
            "summary": "Unscoped lookup.",
            "layers": {
                "route_middleware": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "controller_view": {"status": "checked", "summary": "No check", "evidence": [{"path": "billing/views.py", "start_line": line, "end_line": line}]},
                "policy_permission": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "model_scope": {"status": "not_applicable", "summary": "n/a", "evidence": []},
            },
            "policy_question": None,
            "assumptions": [],
        }
        payload = {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "s1", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
            ]}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 100},
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    a1 = start_review(client, 1, r1).json()["id"]
    paused = wait_attempt(client, 1, r1, a1)
    assert paused["state"] == "paused" and paused["steps_used"] == 0
    assert "per-run spending limit" in paused["pause_reason"].lower()
    assert bodies == []

    client.put("/api/settings/spending", json={**limits, "per_run_usd": 3.50}).raise_for_status()
    client.post(f"/api/projects/1/results/{r1}/reviews/{a1}/resume").raise_for_status()
    assert wait_attempt(client, 1, r1, a1)["state"] == "completed"
    assert [b["max_completion_tokens"] for b in bodies] == [llm.MAX_OUTPUT_TOKENS]


def test_concurrent_workers_and_inflight_reservation_coordination(client, tmp_path, monkeypatch, mock_http, wait_attempt, start_review):
    _, _, (r1, r2), _ = _setup_repo_and_two_results(client, tmp_path, monkeypatch, provider="Ollama")

    # Configure concurrency = 2 and test that two reviews genuinely run in parallel (barrier of 2!).
    barrier = Barrier(2, timeout=3)

    def respond(request):
        barrier.wait()
        body = json.loads(request.content)
        initial = json.loads(next(m["content"] for m in body["messages"] if m["role"] == "user"))
        line = initial["finding"]["start_line"]
        args = {
            "outcome": "conflicts_with_policy",
            "summary": "Unscoped lookup.",
            "layers": {
                "route_middleware": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "controller_view": {"status": "checked", "summary": "No check", "evidence": [{"path": "billing/views.py", "start_line": line, "end_line": line}]},
                "policy_permission": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "model_scope": {"status": "not_applicable", "summary": "n/a", "evidence": []},
            },
            "policy_question": None,
            "assumptions": [],
        }
        time.sleep(0.02)
        payload = {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "s1", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
            ]}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 100},
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    a1 = start_review(client, 1, r1).json()["id"]
    a2 = start_review(client, 1, r2).json()["id"]
    done1 = wait_attempt(client, 1, r1, a1)
    done2 = wait_attempt(client, 1, r2, a2)
    assert done1["state"] == "completed" and done2["state"] == "completed"
    # Local Ollama model with no rates reports estimated_usd=None and generation speed tokens_per_sec!
    assert done1["estimated_usd"] is None
    assert done1["tokens_per_sec"] is not None and done1["tokens_per_sec"] > 0


def test_inflight_reservation_blocks_second_concurrent_request_over_daily_limit(client, tmp_path, monkeypatch, mock_http, wait_attempt, start_review):
    _, _, (r1, r2), _ = _setup_repo_and_two_results(client, tmp_path, monkeypatch, provider="OpenAI")
    # $500/1M rates; each turn reserves ~$2.83. Daily limit $4.00 fits 1 in-flight request, NOT 2 simultaneously!
    client.put("/api/settings/pricing", json={
        "provider": "OpenAI", "model": "gpt-demo", "input_rate": 500.0, "output_rate": 500.0,
    }).raise_for_status()
    client.put("/api/settings/spending", json={
        "per_run_usd": 4.00,
        "per_day_usd": 4.00,
        "per_month_usd": 25.00,
        "warning_pct": 80,
        "max_concurrency": 2,
        "auto_increase": False,
    }).raise_for_status()

    entered, release = Event(), Event()
    http_calls = {"n": 0}

    def respond(request):
        http_calls["n"] += 1
        entered.set()
        release.wait(4)
        body = json.loads(request.content)
        initial = json.loads(next(m["content"] for m in body["messages"] if m["role"] == "user"))
        line = initial["finding"]["start_line"]
        args = {
            "outcome": "conflicts_with_policy",
            "summary": "Unscoped lookup.",
            "layers": {
                "route_middleware": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "controller_view": {"status": "checked", "summary": "No check", "evidence": [{"path": "billing/views.py", "start_line": line, "end_line": line}]},
                "policy_permission": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "model_scope": {"status": "not_applicable", "summary": "n/a", "evidence": []},
            },
            "policy_question": None,
            "assumptions": [],
        }
        payload = {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "s1", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
            ]}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 100},  # $0.50 actual
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    try:
        a1 = start_review(client, 1, r1).json()["id"]
        assert entered.wait(2)
        # While a1 is mid-flight holding a ~$2.83 reservation, enqueue a2 -> a2 MUST pause on daily limit!
        a2 = start_review(client, 1, r2).json()["id"]
        paused2 = wait_attempt(client, 1, r2, a2)
        assert paused2["state"] == "paused"
        assert "daily spending limit" in paused2["pause_reason"].lower()
        assert http_calls["n"] == 1
    finally:
        release.set()

    done1 = wait_attempt(client, 1, r1, a1)
    assert done1["state"] == "completed"
    # After a1 reconciles down from ~$2.83 reserved to $0.50 actual, resuming a2 now fits under $4.00 daily limit!
    client.post(f"/api/projects/1/results/{r2}/reviews/{a2}/resume").raise_for_status()
    done2 = wait_attempt(client, 1, r2, a2)
    assert done2["state"] == "completed"
    assert http_calls["n"] == 2


def test_spending_and_pricing_reject_booleans(client):
    base = dict(spending.FACTORY_LIMITS)
    for field in ("per_run_usd", "per_day_usd", "per_month_usd", "warning_pct", "max_concurrency"):
        assert client.put("/api/settings/spending", json={**base, field: True}).status_code == 422
    assert client.put("/api/settings/pricing", json={
        "provider": "OpenAI", "model": "gpt-demo", "input_rate": True, "output_rate": 1.0,
    }).status_code == 422
    assert client.put("/api/settings/pricing", json={
        "provider": "OpenAI", "model": "gpt-demo", "input_rate": 1.0, "output_rate": False,
    }).status_code == 422


def test_connection_test_privacy_audit_skips_local_credential_409(client, monkeypatch, mock_http):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    proj = client.post("/api/projects/1/profiles", json={
        "name": "OpenAI Env", "provider": "OpenAI", "source": "environment", "model": "gpt-demo",
    }).json()
    choice = {"profile_id": proj["profile_id"], "model": "gpt-demo"}

    # Missing env key fails locally with 409: connection-tests records the failure, privacy audit logs ZERO outbound sends!
    assert client.post("/api/projects/1/test", json=choice).status_code == 409
    assert client.get("/api/projects/1/privacy/audit").json()["entries"] == []
    assert len(client.get("/api/projects/1/connection-tests").json()["tests"]) == 1

    # Once key is set and HTTP runs, privacy audit records 1 connection_test transmission.
    monkeypatch.setenv("OPENAI_API_KEY", "test-only-key")
    payload = {"choices": [{"message": {"role": "assistant", "content": "OK"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}
    mock_http(lambda req: httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode())))
    assert client.post("/api/projects/1/test", json=choice).status_code == 200
    audit = client.get("/api/projects/1/privacy/audit").json()
    assert len(audit["entries"]) == 1
    assert audit["entries"][0]["kind"] == "connection_test"
    assert audit["entries"][0]["input_tokens"] == 5


def test_resume_after_policy_edit_and_delete_preserves_provenance(client, tmp_path, monkeypatch, mock_http, wait_attempt, start_review):
    _, _, (r1, r2), _ = _setup_repo_and_two_results(client, tmp_path, monkeypatch, provider="OpenAI")
    policy = client.get("/api/projects/1/knowledge", params={"type": "access_policy"}).json()["entries"][0]
    policy_id = policy["id"]

    # Configure rates and per-run cap so Turn 1 finishes ($1.00) and Turn 2 pauses cleanly.
    client.put("/api/settings/pricing", json={
        "provider": "OpenAI", "model": "gpt-demo", "input_rate": 500.0, "output_rate": 500.0,
    }).raise_for_status()
    client.put("/api/settings/spending", json={
        "per_run_usd": 3.20, "per_day_usd": 10.00, "per_month_usd": 25.00,
        "warning_pct": 80, "max_concurrency": 1, "auto_increase": False,
    }).raise_for_status()

    def respond(request):
        body = json.loads(request.content)
        has_tool = any(m["role"] == "tool" for m in body["messages"])
        initial = json.loads(next(m["content"] for m in body["messages"] if m["role"] == "user"))
        line = initial["finding"]["start_line"]
        if not has_tool:
            payload = {
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/urls.py", "start_line": 1, "end_line": 6})}},
                ]}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 1000},
            }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))
        args = {
            "outcome": "conflicts_with_policy",
            "summary": "Unscoped lookup against billing rule.",
            "layers": {
                "route_middleware": {"status": "checked", "summary": "No authz", "evidence": [{"path": "billing/urls.py", "start_line": 3, "end_line": 6}]},
                "controller_view": {"status": "checked", "summary": "No check", "evidence": [{"path": "billing/views.py", "start_line": line, "end_line": line}]},
                "policy_permission": {"status": "not_applicable", "summary": "None", "evidence": []},
                "model_scope": {"status": "checked", "summary": "Unscoped", "evidence": [{"path": "billing/views.py", "start_line": line, "end_line": line}]},
            },
            "policy_question": None,
            "assumptions": [],
        }
        payload = {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
            ]}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)

    # Case A: Edit policy (v1 -> v2) while attempt is paused; resumed attempt must record v1 and flag Needs recheck!
    a1_id = start_review(client, 1, r1).json()["id"]
    paused1 = wait_attempt(client, 1, r1, a1_id)
    assert paused1["state"] == "paused" and paused1["steps_used"] == 1

    edited_secret = "V2_STRICT_ADMIN_ONLY_POLICY_PHRASE"
    client.put(f"/api/projects/1/knowledge/{policy_id}", json={
        "title": "Invoice access",
        "body": edited_secret,
        "scope": "billing",
        "citation": "Spec v2",
        "basis": "",
    }).raise_for_status()

    client.put("/api/settings/spending", json={
        "per_run_usd": 5.00, "per_day_usd": 15.00, "per_month_usd": 25.00,
        "warning_pct": 80, "max_concurrency": 1, "auto_increase": False,
    }).raise_for_status()
    client.post(f"/api/projects/1/results/{r1}/reviews/{a1_id}/resume").raise_for_status()
    done1 = wait_attempt(client, 1, r1, a1_id)
    assert done1["state"] == "completed"
    pol_links = [lnk for lnk in done1["knowledge_links"] if lnk["entry_ref_id"] == policy_id]
    assert len(pol_links) == 1 and pol_links[0]["version_number"] == 1
    assert done1["needs_recheck"] is True
    assert any("v1 to v2" in reason for reason in done1["recheck_reasons"])

    # Case B: Delete policy while attempt on r2 is paused -> checkpoint scrubbed immediately, resume succeeds cleanly
    # without FK crash, marks source_removed, flags Needs recheck, and gatekeeper refuses conflicts_with_policy!
    client.put("/api/settings/spending", json={
        "per_run_usd": 3.20, "per_day_usd": 15.00, "per_month_usd": 25.00,
        "warning_pct": 80, "max_concurrency": 1, "auto_increase": False,
    }).raise_for_status()
    a2_id = start_review(client, 1, r2).json()["id"]
    paused2 = wait_attempt(client, 1, r2, a2_id)
    assert paused2["state"] == "paused" and paused2["steps_used"] == 1

    assert client.delete(f"/api/projects/1/knowledge/{policy_id}").status_code == 204
    with closing(app.connect()) as db:
        cp_raw = db.execute("SELECT checkpoint_json FROM review_attempts WHERE id = ?", (a2_id,)).fetchone()["checkpoint_json"]
        assert edited_secret not in cp_raw
        assert "[Source removed]" in cp_raw

    client.put("/api/settings/spending", json={
        "per_run_usd": 5.00, "per_day_usd": 20.00, "per_month_usd": 25.00,
        "warning_pct": 80, "max_concurrency": 1, "auto_increase": False,
    }).raise_for_status()
    client.post(f"/api/projects/1/results/{r2}/reviews/{a2_id}/resume").raise_for_status()
    done2 = wait_attempt(client, 1, r2, a2_id)
    assert done2["state"] == "completed"
    assert done2["final_outcome"] == "open_question"
    assert done2["needs_recheck"] is True
    removed_links = [lnk for lnk in done2["knowledge_links"] if lnk["entry_ref_id"] == policy_id]
    assert len(removed_links) == 1 and removed_links[0]["source_removed"] is True


def test_pre_2d_review_attempts_migration_preserves_data_and_links(tmp_path, monkeypatch):
    db_path = tmp_path / "pre_2d.sqlite3"
    monkeypatch.setattr(app, "DATABASE", db_path)
    monkeypatch.setattr(connections, "os_keyring", lambda: None)

    # Create a pre-2d database whose review_attempts lacks 'paused', pause_reason, and checkpoint_json.
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript("""
            CREATE TABLE profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE COLLATE NOCASE NOT NULL,
                provider TEXT NOT NULL, base_url TEXT NOT NULL, source TEXT NOT NULL, key_id TEXT NOT NULL
            );
            CREATE TABLE projects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE COLLATE NOCASE NOT NULL,
                checkout_path TEXT UNIQUE,
                profile_id INTEGER REFERENCES profiles(id),
                model TEXT
            );
            INSERT INTO projects(id, name) VALUES (1, 'Local');
            CREATE TABLE reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                digest TEXT NOT NULL, name TEXT NOT NULL, checkout TEXT NOT NULL,
                revision TEXT NOT NULL DEFAULT '', errors INTEGER NOT NULL DEFAULT 0, count INTEGER NOT NULL DEFAULT 0,
                results TEXT NOT NULL DEFAULT '[]'
            );
            INSERT INTO reports(id, project_id, digest, name, checkout, count) VALUES (1, 1, 'd1', 'scan.json', 'repo', 1);
            CREATE TABLE report_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
                position INTEGER NOT NULL, rule TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
                severity TEXT NOT NULL DEFAULT '', path TEXT NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
                start_col INTEGER, end_col INTEGER, source TEXT, source_start INTEGER, source_end INTEGER,
                unavailable TEXT, metadata TEXT
            );
            INSERT INTO report_results(id, report_id, position, rule, path, start_line, end_line)
            VALUES (1, 1, 0, 'r1', 'views.py', 1, 1);
            CREATE TABLE review_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                result_id INTEGER NOT NULL REFERENCES report_results(id) ON DELETE CASCADE,
                parent_attempt_id INTEGER REFERENCES review_attempts(id) ON DELETE SET NULL,
                profile_id INTEGER REFERENCES profiles(id) ON DELETE SET NULL,
                state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued', 'running', 'completed', 'failed')),
                provider TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL, prompt_digest TEXT NOT NULL,
                checkout_path TEXT NOT NULL, revision TEXT NOT NULL DEFAULT '', revision_source TEXT NOT NULL DEFAULT 'none',
                confirmed_policy TEXT NOT NULL DEFAULT '', max_read_calls INTEGER NOT NULL, max_steps INTEGER NOT NULL,
                max_input_tokens INTEGER NOT NULL, max_lines_per_read INTEGER NOT NULL,
                read_calls_used INTEGER NOT NULL DEFAULT 0, steps_used INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER, output_tokens INTEGER, elapsed_ms INTEGER,
                input_rate REAL, output_rate REAL, budget_exhausted INTEGER NOT NULL DEFAULT 0,
                budget_reason TEXT, coverage_json TEXT, raw_outcome TEXT, final_outcome TEXT,
                summary TEXT, layers_json TEXT, policy_question TEXT, assumptions_json TEXT,
                gatekeeper_notes_json TEXT, error TEXT,
                queued TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), started TEXT, finished TEXT
            );
            INSERT INTO review_attempts(
                id, result_id, state, provider, model, prompt_version, prompt_digest, checkout_path,
                max_read_calls, max_steps, max_input_tokens, max_lines_per_read, final_outcome, summary
            ) VALUES (7, 1, 'completed', 'OpenAI', 'gpt-demo', 'v1', 'dig', '/tmp/repo', 12, 16, 32000, 200, 'open_question', 'Legacy summary');
            CREATE TABLE review_read_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id INTEGER NOT NULL REFERENCES review_attempts(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL, tool TEXT NOT NULL, path TEXT, start_line INTEGER, end_line INTEGER,
                content_hash TEXT, detail TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO review_read_ledger(id, attempt_id, seq, tool, path, start_line, end_line, content_hash)
            VALUES (3, 7, 1, 'read_lines', 'views.py', 1, 1, 'abc');
            CREATE TABLE review_evidence_refs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id INTEGER NOT NULL REFERENCES review_attempts(id) ON DELETE CASCADE,
                path TEXT NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
                content_hash TEXT NOT NULL, text TEXT NOT NULL,
                UNIQUE(attempt_id, path, start_line, end_line)
            );
            INSERT INTO review_evidence_refs(id, attempt_id, path, start_line, end_line, content_hash, text)
            VALUES (5, 7, 'views.py', 1, 1, 'abc', 'pass');
            CREATE TABLE knowledge_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                entry_type TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'human', status TEXT NOT NULL DEFAULT 'active',
                scope TEXT NOT NULL DEFAULT '', revision TEXT NOT NULL DEFAULT '', file_path TEXT NOT NULL DEFAULT '',
                start_line INTEGER, end_line INTEGER, content_hash TEXT, current_version INTEGER NOT NULL DEFAULT 1,
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                updated TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );
            INSERT INTO knowledge_entries(id, project_id, entry_type, origin, scope) VALUES (4, 1, 'access_policy', 'human', 'billing');
            CREATE TABLE knowledge_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL REFERENCES knowledge_entries(id) ON DELETE CASCADE,
                version INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT '', citation TEXT NOT NULL DEFAULT '', basis TEXT NOT NULL DEFAULT '',
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                UNIQUE(entry_id, version)
            );
            INSERT INTO knowledge_versions(id, entry_id, version, title, body) VALUES (9, 4, 1, 'Rule', 'Org only');
            CREATE TABLE attempt_knowledge_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                attempt_id INTEGER NOT NULL REFERENCES review_attempts(id) ON DELETE CASCADE,
                entry_id INTEGER REFERENCES knowledge_entries(id) ON DELETE SET NULL,
                entry_ref_id INTEGER NOT NULL,
                version_id INTEGER REFERENCES knowledge_versions(id) ON DELETE SET NULL,
                version_number INTEGER NOT NULL, entry_type TEXT NOT NULL, relation TEXT NOT NULL,
                source_removed INTEGER NOT NULL DEFAULT 0, removed_at TEXT
            );
            INSERT INTO attempt_knowledge_links(id, attempt_id, entry_id, entry_ref_id, version_id, version_number, entry_type, relation)
            VALUES (11, 7, 4, 4, 9, 1, 'access_policy', 'used_policy');
        """)

    app.initialize()
    # Running the migrations again on the upgraded database changes nothing.
    app.initialize()

    with closing(app.connect()) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        row = db.execute("""
            SELECT id, summary, pause_reason, checkpoint_json, budget_mode, tool_calls_json, stop_reason,
                   approved_payload_json
            FROM review_attempts WHERE id = 7
        """).fetchone()
        assert row is not None and row["summary"] == "Legacy summary"
        # Older attempts were reviewed under the cumulative input budget.
        assert row["budget_mode"] == "cumulative"
        assert row["tool_calls_json"] is None and row["stop_reason"] is None and row["approved_payload_json"] is None
        assert db.execute("SELECT id, path FROM review_read_ledger WHERE attempt_id = 7").fetchall()[0]["id"] == 3
        assert db.execute("SELECT id, text FROM review_evidence_refs WHERE attempt_id = 7").fetchall()[0]["id"] == 5
        link = db.execute("SELECT id, entry_id, version_id FROM attempt_knowledge_links WHERE attempt_id = 7").fetchone()
        assert link is not None and link["id"] == 11 and link["entry_id"] == 4 and link["version_id"] == 9
        # Inserting a 'paused' attempt now succeeds with id > 7!
        new_id = db.execute("""
            INSERT INTO review_attempts(
                result_id, state, provider, model, prompt_version, prompt_digest, checkout_path,
                max_read_calls, max_steps, max_input_tokens, max_lines_per_read, pause_reason
            ) VALUES (1, 'paused', 'OpenAI', 'gpt-demo', 'v1', 'dig', '/tmp/repo', 12, 16, 32000, 200, 'Limit hit')
        """).lastrowid
        assert new_id > 7
