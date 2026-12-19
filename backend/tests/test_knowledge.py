from contextlib import closing
import json
from pathlib import Path

import httpx2

from backend import app, knowledge


def _setup_two_billing_findings(client, tmp_path: Path):
    repo = tmp_path / "billing_repo"
    (repo / "billing").mkdir(parents=True)
    (repo / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo / ".git" / "refs" / "heads" / "main").write_text("d" * 40 + "\n", encoding="utf-8")
    (repo / "billing" / "urls.py").write_text(
        "from django.urls import path\nfrom . import views\n"
        "urlpatterns = [\n"
        "    path('invoices/<int:invoice_id>/', views.invoice_detail),\n"
        "    path('invoices/<int:invoice_id>/pdf/', views.invoice_pdf),\n"
        "]\n",
        encoding="utf-8",
    )
    (repo / "billing" / "views.py").write_text(
        "from django.contrib.auth.decorators import login_required\n"
        "from django.http import JsonResponse\n"
        "from django.shortcuts import get_object_or_404\n"
        "from .models import Invoice\n\n"
        "@login_required\n"
        "def invoice_detail(request, invoice_id):\n"
        "    invoice = get_object_or_404(Invoice, pk=invoice_id)\n"
        "    return JsonResponse({'id': invoice.id})\n\n"
        "@login_required\n"
        "def invoice_pdf(request, invoice_id):\n"
        "    invoice = get_object_or_404(Invoice, pk=invoice_id)\n"
        "    return JsonResponse({'pdf': invoice.id})\n",
        encoding="utf-8",
    )
    (repo / "billing" / "models.py").write_text(
        "from django.db import models\nclass Invoice(models.Model):\n    org_id = models.IntegerField()\n",
        encoding="utf-8",
    )

    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local Ollama", "provider": "Ollama", "source": "none", "model": "model-a",
    }).raise_for_status()

    report_id = client.post("/api/reports", json={
        "name": "billing-scan.json",
        "checkout": "",
        "revision": "",
        "errors": 0,
        "checkout_path": str(repo),
        "results": [
            {
                "rule": "iscan.django.object-lookup.get-object-or-404",
                "message": "Invoice detail lookup",
                "severity": "INFO",
                "path": "billing/views.py",
                "start": 8,
                "end": 8,
                "source": None,
                "unavailable": "pending",
                "metadata": {"stack": "django", "surface": "object-lookup"},
            },
            {
                "rule": "iscan.django.object-lookup.get-object-or-404",
                "message": "Invoice PDF lookup",
                "severity": "INFO",
                "path": "billing/views.py",
                "start": 13,
                "end": 13,
                "source": None,
                "unavailable": "pending",
                "metadata": {"stack": "django", "surface": "object-lookup"},
            },
        ],
    }).json()["id"]
    results = client.get(f"/api/reports/{report_id}").json()["results"]
    return repo, report_id, [results[0]["id"], results[1]["id"]]


def test_shared_question_unblocks_multiple_items_edit_and_delete_scrubbing(client, tmp_path, mock_http, wait_attempt, start_review):
    _, report_id, (r1, r2) = _setup_two_billing_findings(client, tmp_path)

    # Scripted model reads urls.py once, then submits assessment; if confirmed_policies exist in project_knowledge,
    # it quotes the confirmed policy text in its summary so we can verify deletion scrubbing too!
    def respond(request):
        body = json.loads(request.content)
        msgs = body["messages"]
        initial = json.loads(next(m["content"] for m in msgs if m["role"] == "user"))
        policies = initial["project_knowledge"]["confirmed_policies"]
        has_tool = any(m["role"] == "tool" for m in msgs)
        finding_line = initial["finding"]["start_line"]

        if not has_tool:
            payload = {
                "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "t1", "type": "function", "function": {"name": "read_lines", "arguments": json.dumps({"path": "billing/urls.py", "start_line": 1, "end_line": 6})}},
                ]}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 40},
            }
            return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

        quoted_policy = policies[0]["policy"] if policies else ""
        summary = (
            f"Unscoped Invoice lookup at line {finding_line} violates confirmed rule: {quoted_policy}"
            if quoted_policy
            else f"Unscoped Invoice lookup at line {finding_line} only checks @login_required."
        )
        args = {
            "outcome": "conflicts_with_policy" if policies else "open_question",
            "summary": summary,
            "layers": {
                "route_middleware": {"status": "checked", "summary": "No route authz", "evidence": [{"path": "billing/urls.py", "start_line": 3, "end_line": 6}]},
                "controller_view": {"status": "checked", "summary": f"Only @login_required at line {finding_line}", "evidence": [{"path": "billing/views.py", "start_line": finding_line, "end_line": finding_line}]},
                "policy_permission": {"status": "not_applicable", "summary": "No policy helper", "evidence": []},
                "model_scope": {"status": "checked", "summary": "No org filter", "evidence": [{"path": "billing/views.py", "start_line": finding_line, "end_line": finding_line}]},
            },
            "policy_question": None if policies else "Who should be allowed to view billing invoices?",
            "assumptions": [] if policies else [
                {"statement": "Billing views probably restrict access to invoice org members.", "scope": "billing", "basis": "Invoice has org_id"}
            ],
        }
        payload = {
            "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "t2", "type": "function", "function": {"name": "submit_assessment", "arguments": json.dumps(args)}},
            ]}}],
            "usage": {"prompt_tokens": 450, "completion_tokens": 110},
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)

    # 1. Run AI review on BOTH billing findings with empty knowledge store.
    a1_id = start_review(client, 1, r1).json()["id"]
    a1 = wait_attempt(client, 1, r1, a1_id)
    a2_id = start_review(client, 1, r2).json()["id"]
    a2 = wait_attempt(client, 1, r2, a2_id)
    assert a1["final_outcome"] == "open_question"
    assert a2["final_outcome"] == "open_question"

    # Both findings share ONE deduplicated open question in the Questions tab!
    questions = client.get("/api/projects/1/questions").json()
    assert len(questions) == 1
    q = questions[0]
    assert q["status"] == "open"
    assert q["scope"] == "billing"
    assert {item["result_id"] for item in q["affected_results"]} == {r1, r2}

    # Model-inferred assumption is stored visibly as origin='model' and NOT treated as confirmed policy.
    assumptions = client.get("/api/projects/1/knowledge", params={"type": "assumption"}).json()["entries"]
    assert len(assumptions) == 1 and assumptions[0]["origin"] == "model"

    # 2. Answer that single question -> creates confirmed Access policy + supporting Evidence reference.
    secret_policy_phrase = "CONFIDENTIAL_BILLING_RULE_ONLY_ORG_ADMINS_VIEW_INVOICES"
    answered = client.post(f"/api/projects/1/questions/{q['id']}/answer", json={
        "policy": secret_policy_phrase,
        "citation": "Internal Billing Spec v2",
        "evidence_title": "Billing spec quote",
        "evidence_text": "Only org admins can view or export billing invoices.",
    })
    assert answered.status_code == 201
    ans_data = answered.json()
    policy_id = ans_data["policy"]["id"]
    assert set(ans_data["unblocked_result_ids"]) == {r1, r2}

    # Earlier open_question attempts are immediately flagged Needs recheck!
    summary_after_answer = client.get(f"/api/projects/1/reports/{report_id}/reviews").json()
    assert summary_after_answer[str(r1)]["needs_recheck"] is True
    assert summary_after_answer[str(r2)]["needs_recheck"] is True
    assert summary_after_answer[str(r1)]["question_status"] == "answered"

    # Switching project model preserves all knowledge entries and links.
    profile_id = client.get("/api/projects").json()[0]["profile_id"]
    client.put("/api/projects/1/model", json={"profile_id": profile_id, "model": "model-b"}).raise_for_status()
    assert client.get(f"/api/projects/1/knowledge/{policy_id}").json()["body"] == secret_policy_phrase

    # 3. Preview outbound recheck BEFORE sending -> zero extra outbound transmissions recorded!
    audit_before = client.get("/api/projects/1/privacy/audit").json()["totals"]["transmissions"]
    recheck_preview = client.post(f"/api/projects/1/questions/{q['id']}/recheck/preview")
    assert recheck_preview.status_code == 200
    rp = recheck_preview.json()
    assert rp["destination"]["provider"] == "Ollama"
    assert rp["destination"]["model"] == "model-b"
    assert {item["result_id"] for item in rp["items"]} == {r1, r2}
    assert "confirmed_policies" in rp["data_categories"]
    assert client.get("/api/projects/1/privacy/audit").json()["totals"]["transmissions"] == audit_before

    # Recheck BOTH affected items via the Question recheck endpoint -> both resolve to conflicts_with_policy!
    # Recheck confirms each item against its own preview digest. Stale digests and unrelated results are skipped.
    assert all(len(item["preview_digest"]) == 64 for item in rp["items"])
    assert client.post(f"/api/projects/1/questions/{q['id']}/recheck").status_code == 422
    stale = client.post(f"/api/projects/1/questions/{q['id']}/recheck", json={"items": [
        {"result_id": r1, "preview_digest": "0" * 64},
        {"result_id": 999, "preview_digest": rp["items"][0]["preview_digest"]},
    ]})
    assert stale.status_code == 202
    assert stale.json()["queued"] == []
    assert stale.json()["skipped"] == [
        {"result_id": r1, "reason": "The review content changed since the preview. Preview again."},
        {"result_id": 999, "reason": "This result is not affected by the question."},
    ]
    recheck = client.post(f"/api/projects/1/questions/{q['id']}/recheck", json={
        "items": [{"result_id": item["result_id"], "preview_digest": item["preview_digest"]} for item in rp["items"]],
    })
    assert recheck.status_code == 202
    by_result = {item["result_id"]: item["attempt_id"] for item in recheck.json()["queued"]}
    assert set(by_result) == {r1, r2}

    a1_v2 = wait_attempt(client, 1, r1, by_result[r1])
    a2_v2 = wait_attempt(client, 1, r2, by_result[r2])
    assert a1_v2["final_outcome"] == "conflicts_with_policy"
    assert a2_v2["final_outcome"] == "conflicts_with_policy"
    assert a1_v2["needs_recheck"] is False
    assert secret_policy_phrase in a1_v2["summary"]
    policy_links = [lnk for lnk in a1_v2["knowledge_links"] if lnk["entry_id"] == policy_id]
    assert len(policy_links) == 1 and policy_links[0]["version_number"] == 1

    # Context cache stores assembled context for current revision + knowledge digest and invalidates on edit.
    with closing(app.connect()) as db, db:
        r1_row = client.get(f"/api/results/{r1}").json()
        ctx_first = knowledge.assemble_context(db, 1, r1, r1_row, a1_v2["revision"])
        assert db.execute("SELECT count(*) FROM context_cache WHERE project_id = 1").fetchone()[0] == 1
        ctx_second = knowledge.assemble_context(db, 1, r1, r1_row, a1_v2["revision"])
        assert ctx_second == ctx_first

    # 4. Edit the confirmed Access policy (v1 -> v2) -> dependent attempts immediately flag Needs recheck and cache clears!
    edited_phrase = "UPDATED_BILLING_RULE_ORG_MEMBERS_ONLY"
    edited = client.put(f"/api/projects/1/knowledge/{policy_id}", json={
        "title": "Billing invoice access",
        "body": edited_phrase,
        "scope": "billing",
        "citation": "Updated spec v3",
        "basis": "",
    })
    assert edited.status_code == 200
    assert edited.json()["current_version"] == 2
    assert len(edited.json()["versions"]) == 2
    with closing(app.connect()) as db:
        assert db.execute("SELECT count(*) FROM context_cache WHERE project_id = 1").fetchone()[0] == 0

    rechecked_state = client.get(f"/api/projects/1/results/{r1}/reviews").json()["attempts"][0]
    assert rechecked_state["needs_recheck"] is True
    assert any("v1 to v2" in reason for reason in rechecked_state["recheck_reasons"])

    # FTS5 search finds the updated policy and handles special characters safely.
    fts_hit = client.get("/api/projects/1/knowledge", params={"q": "UPDATED_BILLING_RULE_ORG_MEMBERS_ONLY"}).json()
    assert [e["id"] for e in fts_hit["entries"]] == [policy_id]
    assert client.get("/api/projects/1/knowledge", params={"q": 'AND NOT "broken:/*'}).status_code == 200

    # 5. Delete the Access policy -> content scrubbed from past run details, Source removed marker left, Needs recheck stays true!
    assert client.delete(f"/api/projects/1/knowledge/{policy_id}").status_code == 204
    assert client.get(f"/api/projects/1/knowledge/{policy_id}").status_code == 404
    assert client.get("/api/projects/1/knowledge", params={"q": edited_phrase}).json()["entries"] == []
    assert client.get("/api/projects/1/knowledge", params={"q": secret_policy_phrase}).json()["entries"] == []

    # The approved payload snapshot quoted the policy, so deletion scrubs it there too.
    with closing(app.connect()) as db:
        payloads = [row[0] for row in db.execute(
            "SELECT approved_payload_json FROM review_attempts WHERE approved_payload_json IS NOT NULL"
        )]
    assert len(payloads) == 4
    assert any("[Source removed]" in payload for payload in payloads)
    assert not any(secret_policy_phrase in payload or edited_phrase in payload for payload in payloads)
    assert all(json.loads(payload)["confirmed_policies"] == [] for payload in payloads)

    after_delete = client.get(f"/api/projects/1/results/{r1}/reviews").json()["attempts"][0]
    assert after_delete["needs_recheck"] is True
    assert secret_policy_phrase not in (after_delete["summary"] or "")
    assert "[Source removed]" in (after_delete["summary"] or "")
    removed_links = [lnk for lnk in after_delete["knowledge_links"] if lnk["entry_ref_id"] == policy_id]
    assert len(removed_links) == 1 and removed_links[0]["source_removed"] is True and removed_links[0]["title"] is None
    assert any("Source removed" in r for r in after_delete["recheck_reasons"])


def test_project_isolation_and_assumption_promotion(client):
    p2 = client.post("/api/projects", json={"name": "Second Repo"}).json()
    created = client.post("/api/projects/1/knowledge", json={
        "entry_type": "assumption",
        "title": "Workspace members can read drafts",
        "body": "Assumed all workspace members may read draft documents.",
        "scope": "documents",
        "basis": "Controller checks workspace_id only",
    })
    assert created.status_code == 201
    entry_id = created.json()["id"]

    # Project 2 is completely isolated from Project 1's knowledge entries and questions.
    assert client.get(f"/api/projects/{p2['id']}/knowledge").json()["entries"] == []
    assert client.get(f"/api/projects/{p2['id']}/knowledge/{entry_id}").status_code == 404
    assert client.delete(f"/api/projects/{p2['id']}/knowledge/{entry_id}").status_code == 404
    assert client.post(f"/api/projects/{p2['id']}/knowledge/{entry_id}/promote", json={
        "title": "Promoted", "body": "Confirmed", "scope": "documents",
    }).status_code == 404

    # Promote assumption in Project 1 to confirmed access_policy.
    promoted = client.post(f"/api/projects/1/knowledge/{entry_id}/promote", json={
        "title": "Confirmed draft access",
        "body": "Only workspace members invited to the project may read drafts.",
        "scope": "documents",
        "citation": "Product doc section 4",
    })
    assert promoted.status_code == 201
    pol = promoted.json()
    assert pol["entry_type"] == "access_policy"
    assert pol["origin"] == "human"
    assert any(lnk["entry_id"] == entry_id and lnk["relation"] == "promoted_from" for lnk in pol["outgoing_links"])

    # Non-assumptions cannot be promoted.
    assert client.post(f"/api/projects/1/knowledge/{pol['id']}/promote", json={
        "title": "No", "body": "No", "scope": "documents",
    }).status_code == 400


def test_short_and_punctuation_knowledge_search(client):
    e1 = client.post("/api/projects/1/knowledge", json={
        "entry_type": "code_observation",
        "title": "Raw lookup check",
        "body": "Controller queries DB::table by raw id parameter.",
        "scope": "orders",
    }).json()["id"]
    e2 = client.post("/api/projects/1/knowledge", json={
        "entry_type": "access_policy",
        "title": "Billing rule",
        "body": "Only finance admins may view invoices.",
        "scope": "billing",
    }).json()["id"]
    assert e1 != e2

    # 2-character search filters via FTS5 instead of returning all entries unfiltered.
    short_hits = client.get("/api/projects/1/knowledge", params={"q": "id"}).json()["entries"]
    assert [e["id"] for e in short_hits] == [e1]

    # Punctuation-only search falls back to LIKE filtering instead of returning all entries.
    punct_hits = client.get("/api/projects/1/knowledge", params={"q": "::"}).json()["entries"]
    assert [e["id"] for e in punct_hits] == [e1]

    # Non-matching short query returns empty list.
    assert client.get("/api/projects/1/knowledge", params={"q": "zz"}).json()["entries"] == []


def test_policy_scope_matching_is_exact_or_path_prefix(client):
    """An unrelated policy must not reach confirmed_policies, since that unlocks gatekeeper verdicts."""
    item = dict(rule="demo", path="app/users/views.py", start=1, end=1, severity="INFO",
                message="Unscoped invoice lookup", source="x = 1", unavailable=None)
    report = client.post("/api/reports", json=dict(name="r.json", checkout="demo", revision="", errors=0, results=[item]))
    result = client.get(f"/api/reports/{report.json()['id']}").json()["results"][0]
    assert knowledge.derive_finding_scope(result) == "users"

    def policy(title, scope):
        body = "Only invoice owners may view users invoice records."
        created = client.post("/api/projects/1/knowledge", json={
            "entry_type": "access_policy", "title": title, "body": body, "scope": scope,
        })
        assert created.status_code == 201

    # Text matching FTS keywords does not help: policies are retrieved by scope or direct link only.
    for title, scope in [("substring", "user"), ("superstring", "users_admin"), ("path substring", "sers/views"),
                         ("fallback scope", "project"), ("partial segment", "app/user"), ("other", "billing")]:
        policy(title, scope)
    for title, scope in [("exact", "Users"), ("directory", "app/users"), ("file", "app/users/views.py"),
                         ("blank", ""), ("star", "*")]:
        policy(title, scope)

    with closing(app.connect()) as db, db:
        context = knowledge.assemble_context(db, 1, result["id"], result, "", write_cache=False)
    assert sorted(p["title"] for p in context["confirmed_policies"]) == ["blank", "directory", "exact", "file", "star"]



def test_delete_scrubs_escaped_text_from_paused_checkpoint_messages(client):
    body = 'Only "owners" may read invoices.\nAdmins may read all.'
    entry = client.post("/api/projects/1/knowledge", json={
        "entry_type": "access_policy", "title": "Invoices", "body": body, "scope": "billing",
    }).json()
    item = dict(rule="r", path="a.py", start=1, end=1, message="m", severity="INFO", source=None, unavailable="x")
    report_id = client.post("/api/reports", json=dict(name="n", checkout="", revision="", errors=0, results=[item])).json()["id"]
    result_id = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]
    # Model messages carry the first turn as a JSON string, so the policy text appears escaped inside it.
    checkpoint = {"messages": [{"role": "user", "content": json.dumps({"policy": body})}]}
    assert json.dumps(body)[1:-1] in checkpoint["messages"][0]["content"]
    with closing(app.connect()) as db, db:
        attempt_id = db.execute("""
            INSERT INTO review_attempts(result_id, state, provider, model, prompt_version, prompt_digest, checkout_path,
                                        max_read_calls, max_steps, max_input_tokens, max_lines_per_read, checkpoint_json,
                                        pause_kind)
            VALUES (?, 'paused', 'Ollama', 'm', 'v2', 'd', '/repo', 1, 2, 3, 4, ?, 'spending')
        """, (result_id, json.dumps(checkpoint))).lastrowid

    assert client.delete(f"/api/projects/1/knowledge/{entry['id']}").status_code == 204
    with closing(app.connect()) as db:
        saved = db.execute("SELECT checkpoint_json FROM review_attempts WHERE id = ?", (attempt_id,)).fetchone()[0]
    content = json.loads(saved)["messages"][0]["content"]
    assert "owners" not in content and "Admins may read all" not in content and "[Source removed]" in content
