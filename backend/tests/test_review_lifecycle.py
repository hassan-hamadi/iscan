"""Attempt states (waiting, cancelled), budget choices, timed retries, cancel and transcripts."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from threading import Barrier, Event, Thread
import time

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx2
import pytest

from backend import app, connections, knowledge, llm, privacy, review_prompts, review_worker, reviews, spending, transcripts
from evaluation import idor_review

OLLAMA_URL = "http://127.0.0.1:11434/v1"
FINDING = {"rule": "r", "path": "billing/views.py", "start": 2, "end": 2, "source": None}


def _build_repo(root: Path) -> Path:
    (root / "billing").mkdir(parents=True)
    (root / "billing" / "urls.py").write_text(
        "from django.urls import path\nfrom . import views\n"
        "urlpatterns = [path('invoices/<int:invoice_id>/', views.invoice_detail)]\n",
        encoding="utf-8",
    )
    (root / "billing" / "views.py").write_text(
        "from django.shortcuts import get_object_or_404\n"
        "from .models import Invoice\n\n"
        "def invoice_detail(request, invoice_id):\n"
        "    invoice = get_object_or_404(Invoice, pk=invoice_id)\n"
        "    return invoice\n",
        encoding="utf-8",
    )
    (root / "billing" / "models.py").write_text("class Invoice:\n    org_id = 1\n", encoding="utf-8")
    return root


def _layer(status, refs=()):
    return {
        "status": status,
        "summary": status,
        "evidence": [{"path": p, "start_line": s, "end_line": e} for p, s, e in refs],
        **({"missing_target": "billing/models.py", "reason": "budget"} if status == "unread" else {}),
    }


def _submit_args():
    return {
        "outcome": "open_question",
        "summary": "Needs a policy.",
        "layers": {
            "route_middleware": _layer("not_applicable"),
            "controller_view": _layer("checked", [("billing/views.py", 4, 5)]),
            "policy_permission": _layer("not_applicable"),
            "model_scope": _layer("checked", [("billing/views.py", 5, 5)]),
        },
        "policy_question": "Who may view invoices?",
        "assumptions": [],
    }


def _read(n, path="billing/models.py"):
    return llm.ToolCall(f"r{n}", "read_lines", {"path": path, "start_line": 1, "end_line": 2})


def _submit():
    return llm.ToolCall("s", "submit_assessment", _submit_args())


def _run(repo, model, *, checkpoint=None, budget=None, action="finalize", **kw):
    return reviews.execute_review(
        root=repo, finding=FINDING, report_revision="", confirmed_policy="", provider="Ollama",
        budget={"max_read_calls": 1, "max_steps": 10, "max_input_tokens": 64_000, "max_lines_per_read": 50, **(budget or {})},
        base_url=OLLAMA_URL, api_key=None, model="m", call_model=model, checkpoint=checkpoint,
        budget_reached_action=action, **kw,
    )


def _openai(tool_calls=None, content=None, usage=(100, 20)):
    payload = {
        "choices": [{"message": {"role": "assistant", "content": content, "tool_calls": tool_calls or []}}],
        "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]},
    }
    return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))


def _openai_read(n, path="billing/models.py"):
    return _openai([{"id": f"r{n}", "type": "function", "function": {
        "name": "read_lines", "arguments": json.dumps({"path": path, "start_line": 1, "end_line": 2})}}])


def _openai_submit():
    return _openai([{"id": "s1", "type": "function", "function": {
        "name": "submit_assessment", "arguments": json.dumps(_submit_args())}}])


# --- Worker-level helpers on a temporary database, driving claim and run_claimed directly. ---

@pytest.fixture
def worker_db(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "lifecycle.sqlite3")
    monkeypatch.setattr(connections, "os_keyring", lambda: None)
    repo = _build_repo(tmp_path / "repo")
    app.initialize()
    with closing(app.connect()) as db, db:
        db.execute("UPDATE projects SET checkout_path = ?, model = 'demo' WHERE id = 1", (str(repo),))
        pid = db.execute(
            "INSERT INTO profiles(name, provider, base_url, source, key_id) VALUES ('Ollama', 'Ollama', ?, 'none', 'k1')",
            (OLLAMA_URL,),
        ).lastrowid
        db.execute("UPDATE projects SET profile_id = ? WHERE id = 1", (pid,))
        db.execute("INSERT INTO reports(project_id, digest, name, checkout, revision, errors, count) VALUES (1, 'd1', 'r.json', 'repo', '', 0, 2)")
        for pos in (0, 1):
            db.execute(
                "INSERT INTO report_results(report_id, position, rule, message, severity, path, start_line, end_line) "
                "VALUES (1, ?, 'r', '', 'INFO', 'billing/views.py', 5, 5)", (pos,),
            )
    return repo


def _enqueue(result_id=1):
    with closing(app.connect()) as db, db:
        req = reviews.ReviewPreviewRequest()
        digest = reviews.preview_review(db, 1, result_id, req)["preview_digest"]
        return reviews.enqueue(db, 1, result_id, reviews.ReviewRequest(preview_digest=digest))["id"]


def _run_next(now=None):
    claimed = review_worker.claim(app.connect, now)
    assert claimed is not None
    review_worker.run_claimed(app.connect, claimed)
    return claimed["id"]


def _attempt(attempt_id):
    with closing(app.connect()) as db:
        return dict(db.execute("SELECT * FROM review_attempts WHERE id = ?", (attempt_id,)).fetchone())


def _ledger_states(attempt_id):
    with closing(app.connect()) as db:
        return [r[0] for r in db.execute("SELECT state FROM spend_ledger WHERE attempt_id = ? ORDER BY id", (attempt_id,))]


def _transcript(attempt_id):
    with closing(app.connect()) as db:
        row = db.execute("SELECT * FROM review_transcripts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    return None if row is None else {**dict(row), "messages": json.loads(row["messages_json"]), "turns": json.loads(row["turns_json"])}


def _respond_sequence(mock_http, responses):
    """Serve the given responses (callables or Response objects) in order, recording request bodies."""
    bodies = []

    def respond(request):
        bodies.append(json.loads(request.content))
        item = responses[len(bodies) - 1]
        return item(request) if callable(item) else item

    mock_http(respond)
    return bodies


def _http_error(status, headers=None):
    return httpx2.Response(status, headers=headers or {}, stream=httpx2.ByteStream(b"{}"))


# --- Migration ---

PHASE_1A_ATTEMPTS = """
    CREATE TABLE review_attempts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        result_id INTEGER NOT NULL REFERENCES report_results(id) ON DELETE CASCADE,
        parent_attempt_id INTEGER REFERENCES review_attempts(id) ON DELETE SET NULL,
        profile_id INTEGER REFERENCES profiles(id) ON DELETE SET NULL,
        state TEXT NOT NULL DEFAULT 'queued'
            CHECK(state IN ('queued', 'running', 'paused', 'completed', 'failed')),
        provider TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL, prompt_digest TEXT NOT NULL,
        checkout_path TEXT NOT NULL, revision TEXT NOT NULL DEFAULT '', revision_source TEXT NOT NULL DEFAULT 'none',
        confirmed_policy TEXT NOT NULL DEFAULT '', max_read_calls INTEGER NOT NULL, max_steps INTEGER NOT NULL,
        max_input_tokens INTEGER NOT NULL, max_lines_per_read INTEGER NOT NULL,
        read_calls_used INTEGER NOT NULL DEFAULT 0, steps_used INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER, output_tokens INTEGER, elapsed_ms INTEGER, input_rate REAL, output_rate REAL,
        budget_exhausted INTEGER NOT NULL DEFAULT 0, budget_reason TEXT, coverage_json TEXT, raw_outcome TEXT,
        final_outcome TEXT, summary TEXT, layers_json TEXT, policy_question TEXT, assumptions_json TEXT,
        gatekeeper_notes_json TEXT, pause_reason TEXT, checkpoint_json TEXT, error TEXT,
        queued TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), started TEXT, finished TEXT
    );
    ALTER TABLE review_attempts ADD COLUMN budget_mode TEXT NOT NULL DEFAULT 'cumulative';
    ALTER TABLE review_attempts ADD COLUMN tool_calls_json TEXT;
    ALTER TABLE review_attempts ADD COLUMN stop_reason TEXT;
    ALTER TABLE review_attempts ADD COLUMN approved_payload_json TEXT;
    CREATE INDEX review_attempts_result ON review_attempts(result_id, id);
    CREATE UNIQUE INDEX one_active_review_attempt ON review_attempts(result_id) WHERE state IN ('queued', 'running');
"""


def test_attempt_state_migration_preserves_every_column_and_linked_rows(tmp_path, monkeypatch):
    db_path = tmp_path / "phase1a.sqlite3"
    monkeypatch.setattr(app, "DATABASE", db_path)
    monkeypatch.setattr(connections, "os_keyring", lambda: None)
    # Build the current schema, then swap review_attempts for the Phase 1a definition with real rows.
    app.initialize()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("PRAGMA foreign_keys = OFF")
        db.execute("DROP TABLE review_transcripts")
        db.execute("DROP TABLE review_settings")
        db.execute("DROP TABLE review_attempts")
        db.executescript(PHASE_1A_ATTEMPTS)
        db.execute("INSERT INTO reports(id, project_id, digest, name, checkout, revision, errors, count) VALUES (1, 1, 'd', 'r.json', 'repo', '', 0, 1)")
        db.execute("INSERT INTO report_results(id, report_id, position, rule, message, severity, path, start_line, end_line) VALUES (1, 1, 0, 'r', '', 'INFO', 'v.py', 1, 1)")
        db.execute("""
            INSERT INTO review_attempts(
                id, result_id, state, provider, model, prompt_version, prompt_digest, checkout_path,
                max_read_calls, max_steps, max_input_tokens, max_lines_per_read, summary,
                budget_mode, tool_calls_json, stop_reason, approved_payload_json
            ) VALUES (7, 1, 'completed', 'OpenAI', 'gpt', 'v2', 'dig', '/repo', 12, 16, 64000, 200, 'Done',
                      'per_turn', '{"total": 3}', 'tool_calls', '{"snapshot": true}')
        """)
        db.execute("""
            INSERT INTO review_attempts(
                id, result_id, parent_attempt_id, state, provider, model, prompt_version, prompt_digest, checkout_path,
                max_read_calls, max_steps, max_input_tokens, max_lines_per_read, pause_reason, checkpoint_json
            ) VALUES (9, 1, 7, 'paused', 'OpenAI', 'gpt', 'v2', 'dig', '/repo', 12, 16, 64000, 200,
                      'Per-run spending limit reached', '{"messages": []}')
        """)
        # A deleted attempt left the sequence above the highest remaining id.
        db.execute("UPDATE sqlite_sequence SET seq = 20 WHERE name = 'review_attempts'")
        db.execute("INSERT INTO review_read_ledger(id, attempt_id, seq, tool, path) VALUES (3, 7, 1, 'read_lines', 'v.py')")
        db.execute("INSERT INTO review_evidence_refs(id, attempt_id, path, start_line, end_line, content_hash, text) VALUES (4, 7, 'v.py', 1, 1, 'h', 'x')")
        db.execute("INSERT INTO spend_ledger(id, project_id, attempt_id, provider, model, state, actual_usd) VALUES (5, 1, 7, 'OpenAI', 'gpt', 'reconciled', 0.5)")
        db.execute("INSERT INTO outbound_transmissions(id, project_id, attempt_id, provider, endpoint, model, kind) VALUES (6, 1, 9, 'OpenAI', 'https://x', 'gpt', 'initial_review')")
        db.execute("INSERT INTO knowledge_entries(id, project_id, entry_type) VALUES (8, 1, 'access_policy')")
        db.execute("INSERT INTO knowledge_versions(id, entry_id, version, title, body) VALUES (2, 8, 1, 'T', 'B')")
        db.execute("""
            INSERT INTO attempt_knowledge_links(id, attempt_id, entry_id, entry_ref_id, version_id, version_number, entry_type, relation)
            VALUES (11, 7, 8, 8, 2, 1, 'access_policy', 'used_policy')
        """)

    app.initialize()
    app.initialize()  # Idempotent: the second run changes nothing.

    with closing(app.connect()) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        done = db.execute("SELECT * FROM review_attempts WHERE id = 7").fetchone()
        assert (done["summary"], done["budget_mode"], done["tool_calls_json"], done["stop_reason"], done["approved_payload_json"]) == (
            "Done", "per_turn", '{"total": 3}', "tool_calls", '{"snapshot": true}')
        assert done["pause_kind"] is None and done["cancel_requested"] == 0 and done["retry_at"] is None
        paused = db.execute("SELECT * FROM review_attempts WHERE id = 9").fetchone()
        assert paused["pause_kind"] == "spending" and paused["parent_attempt_id"] == 7
        assert paused["checkpoint_json"] == '{"messages": []}' and paused["pause_reason"].startswith("Per-run")
        # Rows in tables that reference attempts keep their links instead of being nulled or deleted.
        assert db.execute("SELECT attempt_id FROM spend_ledger WHERE id = 5").fetchone()[0] == 7
        assert db.execute("SELECT attempt_id FROM outbound_transmissions WHERE id = 6").fetchone()[0] == 9
        assert db.execute("SELECT attempt_id FROM review_read_ledger WHERE id = 3").fetchone()[0] == 7
        assert db.execute("SELECT attempt_id FROM review_evidence_refs WHERE id = 4").fetchone()[0] == 7
        assert db.execute("SELECT attempt_id FROM attempt_knowledge_links WHERE id = 11").fetchone()[0] == 7
        schema = dict(db.execute("SELECT name, sql FROM sqlite_master"))
        assert not [name for name in schema if name.startswith("old_")]
        assert all("old_review_attempts" not in (sql or "") for sql in schema.values())
        for index in ("one_active_review_attempt", "review_attempts_result", "review_ledger_attempt",
                      "spend_ledger_attempt", "outbound_project", "attempt_knowledge_attempt", "review_transcripts_project"):
            assert index in schema, index
        assert "'waiting'" in schema["one_active_review_attempt"]
        assert db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'review_attempts'").fetchone()[0] == 20
        assert reviews.get_review_settings(db) == {"budget_reached_action": "ask", "auto_refresh_stale": False}

    with closing(app.connect()) as db, db:
        insert = """
            INSERT INTO review_attempts(result_id, state, provider, model, prompt_version, prompt_digest, checkout_path,
                                        max_read_calls, max_steps, max_input_tokens, max_lines_per_read)
            VALUES (1, ?, 'OpenAI', 'gpt', 'v2', 'd', '/repo', 1, 2, 3, 4)
        """
        assert db.execute(insert, ("cancelled",)).lastrowid == 21
        db.execute(insert, ("waiting",))
        # Waiting holds the result's one active slot, like queued and running.
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(insert, ("queued",))


def test_review_settings_endpoints(client):
    assert client.get("/api/settings/review").json() == {
        "factory": {"budget_reached_action": "ask", "auto_refresh_stale": False},
        "budget_reached_action": "ask", "auto_refresh_stale": False,
    }
    saved = client.put("/api/settings/review", json={"budget_reached_action": "continue"})
    assert saved.status_code == 200 and saved.json()["budget_reached_action"] == "continue"
    assert client.get("/api/settings/review").json()["budget_reached_action"] == "continue"
    # Omitting auto_refresh_stale keeps it; setting it persists independently of the budget action.
    assert client.put("/api/settings/review", json={"budget_reached_action": "continue", "auto_refresh_stale": True}).json()[
        "auto_refresh_stale"] is True
    assert client.put("/api/settings/review", json={"budget_reached_action": "ask"}).json()["auto_refresh_stale"] is True
    assert client.put("/api/settings/review", json={"budget_reached_action": "forever"}).status_code == 422
    assert client.put("/api/settings/review", json={"budget_reached_action": "ask", "x": 1}).status_code == 422
    assert client.put("/api/settings/review", json={"budget_reached_action": "ask"},
                      headers={"X-Iscan-Request": ""}).status_code == 403


# --- I8 budget-reached choice ---

def test_ask_pauses_at_allowance_and_manual_continue_resets_the_window(tmp_path):
    repo = _build_repo(tmp_path / "repo")
    sent = []

    def model(*, messages, tools, force_tool=None, **kw):
        sent.append({"messages": list(messages), "tools": [t["name"] for t in tools], "force": force_tool})
        n = len(sent)
        # Turn 2 asks for a second read against max_read_calls=1, so the allowance runs out.
        return llm.LLMResponse("", [_read(n)] if n <= 3 else [_submit()], 10, 10, 1)

    with pytest.raises(reviews.ReviewPaused) as paused:
        _run(repo, model, action="ask")
    assert paused.value.pause_kind == "budget" and len(sent) == 2
    assert paused.value.partial["read_calls_used"] == 1
    assert paused.value.checkpoint["budget_reason"] == "read_calls_limit (1/1)"
    assert "Continue" in paused.value.reason and "Finalize" in paused.value.reason

    checkpoint = {**paused.value.checkpoint, "resume_action": "continue"}
    out = _run(repo, model, checkpoint=checkpoint, action="ask")
    reset = sent[2]["messages"][-1]
    assert reset["role"] == "user" and "allowance was reset" in reset["content"]
    assert sent[2]["force"] is None and "read_lines" in sent[2]["tools"]
    # The reset window allowed one more read, so the total passes max_read_calls while the window does not.
    assert out.read_calls_used == 2 and out.allowance_resets == 1
    assert out.budget_exhausted is False and out.steps_used == 4


def test_manual_finalize_from_a_budget_pause_forces_the_final_answer(tmp_path):
    repo = _build_repo(tmp_path / "repo")
    sent = []

    def model(*, messages, tools, force_tool=None, **kw):
        sent.append(([t["name"] for t in tools], force_tool, messages[-1]))
        return llm.LLMResponse("", [_read(len(sent))] if len(sent) <= 2 else [_submit()], 10, 10, 1)

    with pytest.raises(reviews.ReviewPaused) as paused:
        _run(repo, model, action="ask", budget={"max_read_calls": 10, "max_steps": 3})
    assert paused.value.checkpoint["budget_reason"] == "steps_limit (2/3)"
    out = _run(repo, model, checkpoint={**paused.value.checkpoint, "resume_action": "finalize"}, action="ask")
    assert sent[2][0] == ["submit_assessment"] and sent[2][1] == "submit_assessment"
    assert "budget has been reached" in sent[2][2]["content"]
    assert out.budget_exhausted is True and out.steps_used == 3


def test_automatic_continue_is_capped_then_asks_and_manual_continue_is_not(tmp_path):
    repo = _build_repo(tmp_path / "repo")
    sent = []

    def model(*, messages, **kw):
        sent.append(messages[-1])
        return llm.LLMResponse("", [_read(len(sent))] if len(sent) <= 7 else [_submit()], 10, 10, 1)

    with pytest.raises(reviews.ReviewPaused) as paused:
        _run(repo, model, action="continue")
    # Reads alternate allowed and refused: two automatic resets, then the third exhaustion pauses.
    assert len(sent) == 6 and paused.value.pause_kind == "budget"
    assert paused.value.partial["allowance_resets"] == 2 and paused.value.partial["read_calls_used"] == 3
    assert "Automatic continue was already used 2 times" in paused.value.reason
    assert sum("allowance was reset" in str(m.get("content")) for m in paused.value.checkpoint["messages"]) == 2

    out = _run(repo, model, checkpoint={**paused.value.checkpoint, "resume_action": "continue"}, action="continue")
    assert out.allowance_resets == 3 and out.read_calls_used == 4


def test_input_token_cap_finalizes_whatever_the_setting_with_a_note(tmp_path):
    repo = _build_repo(tmp_path / "repo")
    calls = []

    def model(*, tools, force_tool=None, **kw):
        calls.append(force_tool)
        return llm.LLMResponse("", [_submit()], 10, 10, 1)

    for action in ("ask", "continue"):
        calls.clear()
        out = _run(repo, model, action=action, budget={"max_input_tokens": 2000})
        assert out.budget_reason.startswith("input_tokens_per_turn_limit (")
        assert calls == ["submit_assessment"]
        assert out.gatekeeper.gatekeeper_notes[-1] == reviews.TOKEN_CAP_NOTE


def test_allowance_reset_message_is_part_of_the_v2_digest_only():
    v1, v2 = review_prompts.load_prompt("v1"), review_prompts.load_prompt("v2")
    original = review_prompts.ALLOWANCE_RESET_MESSAGE
    try:
        review_prompts.ALLOWANCE_RESET_MESSAGE = original + " changed"
        assert review_prompts.load_prompt("v1").digest == v1.digest
        assert review_prompts.load_prompt("v2").digest != v2.digest
    finally:
        review_prompts.ALLOWANCE_RESET_MESSAGE = original


def test_budget_pause_resume_api_requires_a_choice(client, tmp_path, mock_http, wait_attempt, start_review):
    repo = _build_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local Ollama", "provider": "Ollama", "source": "none", "model": "qwen-test",
    }).raise_for_status()
    client.put("/api/projects/1/budget", json={"max_read_calls": 1, "max_steps": 8}).raise_for_status()
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{"rule": "r", "message": "", "severity": "INFO", "path": "billing/views.py",
                     "start": 5, "end": 5, "source": None, "unavailable": "JSON only"}],
    }).json()["id"]
    rid = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]
    _respond_sequence(mock_http, [_openai_read(1), _openai_read(2), _openai_read(3), _openai_submit()])

    aid = start_review(client, 1, rid).json()["id"]
    paused = wait_attempt(client, 1, rid, aid)
    assert paused["state"] == "paused" and paused["pause_kind"] == "budget" and paused["continue_available"] is True
    base = f"/api/projects/1/results/{rid}/reviews/{aid}"
    assert client.post(base + "/resume").status_code == 400
    assert client.post(base + "/resume", json={"action": "later"}).status_code == 422
    # Finish unresolved is only for spending pauses.
    assert client.post(base + "/finish-unresolved").status_code == 409
    assert client.post(base + "/resume", json={"action": "continue"}).status_code == 202
    done = wait_attempt(client, 1, rid, aid)
    assert done["state"] == "completed" and done["allowance_resets"] == 1 and done["read_calls_used"] == 2
    assert done["has_transcript"] is True


# --- I10 timed retries ---

def test_parse_retry_after_seconds_dates_and_clamps():
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    assert llm.parse_retry_after("7", now) == 7.0
    assert llm.parse_retry_after("0", now) == 1.0
    assert llm.parse_retry_after("86400", now) == 900.0
    assert llm.parse_retry_after("Fri, 18 Dec 2026 12:02:00 GMT", now) == 120.0
    assert llm.parse_retry_after("Fri, 18 Dec 2026 11:00:00 GMT", now) == 1.0
    assert llm.parse_retry_after("soon", now) is None
    assert llm.parse_retry_after(None, now) is None
    assert llm.parse_retry_after("-5", now) is None


def test_llm_error_reports_status_retry_after_and_timeout(mock_http):
    kwargs = dict(provider="Ollama", base_url=OLLAMA_URL, api_key=None, model="m", system_prompt="s",
                  messages=[{"role": "user", "content": "hi"}], tools=[])
    mock_http(lambda request: _http_error(429, {"Retry-After": "12"}))
    with pytest.raises(llm.LLMError) as limited:
        llm.chat_with_tools(**kwargs)
    assert (limited.value.status, limited.value.retry_after, limited.value.timed_out) == (429, 12.0, False)

    def timeout(request):
        raise httpx2.ReadTimeout("slow", request=request)

    mock_http(timeout)
    with pytest.raises(llm.LLMError) as timed:
        llm.chat_with_tools(**kwargs)
    assert timed.value.timed_out is True and timed.value.status is None


@pytest.mark.parametrize("status, kind, delays", [
    (429, "rate_limit", [30.0, 120.0, 300.0]),
    (503, "server_error", [5.0, 30.0]),
    (529, "server_error", [5.0, 30.0]),
    (None, "timeout", [5.0]),
])
def test_retry_plan_per_error_kind_then_pause(tmp_path, status, kind, delays):
    repo = _build_repo(tmp_path / "repo")
    calls = []

    def model(**kw):
        calls.append(1)
        raise llm.LLMError("boom", status=status, timed_out=status is None)

    checkpoint, seen, paused = None, [], None
    while paused is None:
        try:
            _run(repo, model, checkpoint=checkpoint)
        except reviews.ReviewRetryScheduled as retry:
            assert retry.retry_kind == kind
            seen.append(retry.delay_seconds)
            checkpoint = retry.checkpoint
        except reviews.ReviewPaused as exc:
            paused = exc
    assert paused.pause_kind == "rate_limit" and paused.checkpoint["retries"] == {}
    assert "automatic retries were used" in paused.reason
    assert seen == delays and len(calls) == len(delays) + 1
    # The failed turns are recorded but never counted as steps.
    assert paused.partial["steps_used"] == 0 and len(paused.partial["turns"]) == len(delays) + 1


def test_retry_after_overrides_the_planned_wait_and_counters_reset_after_success(tmp_path):
    repo = _build_repo(tmp_path / "repo")
    script = [llm.LLMError("x", status=429, retry_after=7.0), "read", llm.LLMError("x", status=429), "submit"]

    def model(**kw):
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return llm.LLMResponse("", [_read(1)] if step == "read" else [_submit()], 10, 10, 1)

    with pytest.raises(reviews.ReviewRetryScheduled) as first:
        _run(repo, model, budget={"max_read_calls": 5})
    assert first.value.delay_seconds == 7.0 and first.value.checkpoint["retries"] == {"rate_limit": 1}
    with pytest.raises(reviews.ReviewRetryScheduled) as second:
        _run(repo, model, checkpoint=first.value.checkpoint, budget={"max_read_calls": 5})
    # The successful read in between reset the counter, so this is retry 1 again with the 30 s plan.
    assert second.value.delay_seconds == 30.0 and second.value.checkpoint["retries"] == {"rate_limit": 1}
    out = _run(repo, model, checkpoint=second.value.checkpoint, budget={"max_read_calls": 5})
    assert out.steps_used == 2 and [t.get("status") for t in out.turns] == [429, None, 429, None]


def test_other_client_errors_never_retry(tmp_path):
    repo = _build_repo(tmp_path / "repo")

    def model(**kw):
        raise llm.LLMError("bad request", status=400)

    with pytest.raises(reviews.ReviewExecutionFailure):
        _run(repo, model)


def test_worker_waits_releases_reservation_and_spending_pause_after_retry(worker_db, mock_http):
    with closing(app.connect()) as db, db:
        spending.save_model_pricing(db, spending.ModelPricingInput(provider="Ollama", model="demo", input_rate=1.0, output_rate=1.0))
    aid = _enqueue()
    _respond_sequence(mock_http, [_http_error(429, {"Retry-After": "40"}), _openai_submit()])

    before = datetime.now(timezone.utc)
    _run_next()
    waiting = _attempt(aid)
    assert waiting["state"] == "waiting" and waiting["retry_kind"] == "rate_limit"
    retry_at = reviews.parse_utc_timestamp(waiting["retry_at"])
    assert before + timedelta(seconds=39) < retry_at < datetime.now(timezone.utc) + timedelta(seconds=41)
    assert "Retry 1 of 3" in waiting["pause_reason"]
    assert _ledger_states(aid) == ["released"]
    assert _transcript(aid)["turns"][0]["status"] == 429
    # Not due yet, so no claim; due later, it is claimed again.
    assert review_worker.claim(app.connect) is None

    # A spending limit hit when the retry runs pauses with kind 'spending' and keeps the checkpoint.
    with closing(app.connect()) as db, db:
        spending.save_limits(db, spending.SpendingLimitsInput(per_run_usd=0.0, per_day_usd=5, per_month_usd=25, warning_pct=80, max_concurrency=2))
    assert _run_next(now=retry_at + timedelta(seconds=1)) == aid
    paused = _attempt(aid)
    assert paused["state"] == "paused" and paused["pause_kind"] == "spending" and paused["retry_at"] is None
    assert json.loads(paused["checkpoint_json"])["retries"] == {"rate_limit": 1}

    with closing(app.connect()) as db, db:
        spending.save_limits(db, spending.SpendingLimitsInput(per_run_usd=2, per_day_usd=5, per_month_usd=25, warning_pct=80, max_concurrency=2))
        reviews.resume_attempt(db, 1, 1, aid)
        assert json.loads(db.execute("SELECT checkpoint_json FROM review_attempts WHERE id = ?", (aid,)).fetchone()[0])["retries"] == {}
    _run_next()
    done = _attempt(aid)
    assert done["state"] == "completed" and done["steps_used"] == 1
    assert _ledger_states(aid) == ["released", "reconciled"]


def test_retries_used_up_pause_and_resume_requeues_with_fresh_counters(worker_db, mock_http):
    aid = _enqueue()
    bodies = _respond_sequence(mock_http, [_http_error(503)] * 3 + [_http_error(503), _openai_submit()])
    far = datetime.now(timezone.utc) + timedelta(hours=1)
    _run_next()
    _run_next(now=far)
    assert _attempt(aid)["state"] == "waiting"
    _run_next(now=far)
    paused = _attempt(aid)
    assert paused["state"] == "paused" and paused["pause_kind"] == "rate_limit"
    assert "HTTP 503" in paused["pause_reason"] and len(bodies) == 3
    with closing(app.connect()) as db, db:
        with pytest.raises(HTTPException) as wrong:
            reviews.resume_attempt(db, 1, 1, aid, reviews.ResumeRequest(action="continue"))
        assert wrong.value.status_code == 400
    with closing(app.connect()) as db, db:
        reviews.resume_attempt(db, 1, 1, aid)
    _run_next()
    # A fresh budget of retries: one more 503 waits instead of pausing at once.
    assert _attempt(aid)["state"] == "waiting"
    _run_next(now=far)
    assert _attempt(aid)["state"] == "completed"


def test_timeout_retries_once_and_audit_notes_possible_billing(worker_db, mock_http):
    aid = _enqueue()

    def timeout(request):
        raise httpx2.ReadTimeout("slow", request=request)

    _respond_sequence(mock_http, [timeout, _openai_submit()])
    _run_next()
    assert _attempt(aid)["retry_kind"] == "timeout"
    _run_next(now=datetime.now(timezone.utc) + timedelta(seconds=6))
    assert _attempt(aid)["state"] == "completed"
    with closing(app.connect()) as db:
        notes = [r[0] for r in db.execute("SELECT note FROM outbound_transmissions WHERE attempt_id = ? ORDER BY id", (aid,))]
    assert notes == [review_worker.TIMEOUT_AUDIT_NOTE, None]
    assert "may still have processed and billed" in notes[0]


def test_two_workers_never_claim_the_same_due_attempt(worker_db):
    aid = _enqueue()
    with closing(app.connect()) as db, db:
        db.execute("UPDATE review_attempts SET state = 'waiting', retry_at = '2000-01-01T00:00:00.000Z' WHERE id = ?", (aid,))
    barrier = Barrier(4)
    results = []

    def worker():
        barrier.wait()
        results.append(review_worker.claim(app.connect))

    threads = [Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    claimed = [r for r in results if r is not None]
    assert len(claimed) == 1 and claimed[0]["id"] == aid
    assert _attempt(aid)["state"] == "running" and _attempt(aid)["retry_at"] is None


def test_worker_wakes_itself_for_a_due_retry_without_busy_looping(client, tmp_path, mock_http, monkeypatch, wait_attempt, start_review):
    monkeypatch.setattr(reviews, "RETRY_DELAYS", {**reviews.RETRY_DELAYS, "rate_limit": (0.4, 0.4, 0.4)})
    repo = _build_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local Ollama", "provider": "Ollama", "source": "none", "model": "qwen-test",
    }).raise_for_status()
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{"rule": "r", "message": "", "severity": "INFO", "path": "billing/views.py",
                     "start": 5, "end": 5, "source": None, "unavailable": "JSON only"}],
    }).json()["id"]
    rid = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]
    _respond_sequence(mock_http, [_http_error(429), _openai_submit()])
    real_claim = review_worker.claim
    claims = []
    monkeypatch.setattr(review_worker, "claim", lambda connect, now=None: claims.append(1) or real_claim(connect, now))

    aid = start_review(client, 1, rid).json()["id"]
    waiting = wait_attempt(client, 1, rid, aid)
    assert waiting["state"] == "waiting" and waiting["retry_kind"] == "rate_limit"
    # Nothing calls changed() from here on: the worker's own timer must pick the attempt up.
    for _ in range(300):
        state = client.get(f"/api/projects/1/results/{rid}/reviews").json()["attempts"][0]["state"]
        if state == "completed":
            break
        time.sleep(0.01)
    assert state == "completed"
    assert len(claims) <= 8


def test_waiting_attempt_survives_restart_and_cancelled_running_attempt_on_restart(tmp_path, monkeypatch, mock_http, wait_attempt):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "restart.sqlite3")
    monkeypatch.setattr(connections, "os_keyring", lambda: None)
    repo = _build_repo(tmp_path / "repo")
    with TestClient(app.app, headers={"X-Iscan-Request": "1"}) as client:
        client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
        client.post("/api/projects/1/profiles", json={
            "name": "Local Ollama", "provider": "Ollama", "source": "none", "model": "qwen-test",
        }).raise_for_status()
        report_id = client.post("/api/reports", json={
            "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
            "results": [{"rule": "r", "message": "", "severity": "INFO", "path": "billing/views.py",
                         "start": 5, "end": 5, "source": None, "unavailable": "JSON only"} for _ in range(2)],
        }).json()["id"]
        r1, r2 = [r["id"] for r in client.get(f"/api/reports/{report_id}").json()["results"]]
        _respond_sequence(mock_http, [_http_error(429, {"Retry-After": "600"}), _openai_submit()])
        base = f"/api/projects/1/results/{r1}/reviews"
        aid = client.post(base, json={"preview_digest": client.post(base + "/preview", json={}).json()["preview_digest"]}).json()["id"]
        assert wait_attempt(client, 1, r1, aid)["state"] == "waiting"

    with closing(app.connect()) as db, db:
        assert db.execute("SELECT state FROM review_attempts WHERE id = ?", (aid,)).fetchone()[0] == "waiting"
        db.execute("UPDATE review_attempts SET retry_at = '2000-01-01T00:00:00.000Z' WHERE id = ?", (aid,))
        # A second attempt was running with a cancel request when the process stopped.
        digest = reviews.preview_review(db, 1, r2, reviews.ReviewPreviewRequest())["preview_digest"]
        running_id = reviews.enqueue(db, 1, r2, reviews.ReviewRequest(preview_digest=digest))["id"]
        db.execute("UPDATE review_attempts SET state = 'running', cancel_requested = 1 WHERE id = ?", (running_id,))

    with TestClient(app.app, headers={"X-Iscan-Request": "1"}) as client:
        for _ in range(300):
            state = client.get(f"/api/projects/1/results/{r1}/reviews").json()["attempts"][0]["state"]
            if state == "completed":
                break
            time.sleep(0.01)
        assert state == "completed"
        stopped = client.get(f"/api/projects/1/results/{r2}/reviews").json()["attempts"][0]
        assert stopped["state"] == "cancelled" and stopped["error"] is None


# --- I12 cancel ---

def test_cancel_queued_and_waiting_attempts_immediately(worker_db, mock_http):
    queued = _enqueue(1)
    with closing(app.connect()) as db, db:
        assert reviews.cancel_attempt(db, 1, 1, queued)["state"] == "cancelled"
    assert review_worker.claim(app.connect) is None
    assert _attempt(queued)["finished"] is not None

    waiting = _enqueue(1)  # A cancelled attempt frees the result for a retry.
    _respond_sequence(mock_http, [_http_error(429)])
    _run_next()
    assert _attempt(waiting)["state"] == "waiting"
    with closing(app.connect()) as db, db:
        assert reviews.cancel_attempt(db, 1, 1, waiting)["state"] == "cancelled"
    cancelled = _attempt(waiting)
    assert cancelled["retry_at"] is None and cancelled["checkpoint_json"] is None
    assert review_worker.claim(app.connect, datetime.now(timezone.utc) + timedelta(days=1)) is None
    assert _transcript(waiting) is not None
    with closing(app.connect()) as db, db:
        with pytest.raises(HTTPException) as again:
            reviews.cancel_attempt(db, 1, 1, waiting)
        assert again.value.status_code == 409


def _run_blocking(mock_http, final_response):
    """Run the next claimed attempt in a thread whose single model call blocks until released."""
    entered, release = Event(), Event()

    def respond(request):
        entered.set()
        assert release.wait(5)
        return final_response

    mock_http(respond)
    claimed = review_worker.claim(app.connect)
    thread = Thread(target=review_worker.run_claimed, args=(app.connect, claimed))
    thread.start()
    assert entered.wait(5)
    return claimed["id"], release, thread


def test_cancel_running_attempt_at_the_next_turn_boundary(worker_db, mock_http):
    with closing(app.connect()) as db, db:
        spending.save_model_pricing(db, spending.ModelPricingInput(provider="Ollama", model="demo", input_rate=1.0, output_rate=1.0))
    _enqueue()
    aid, release, thread = _run_blocking(mock_http, _openai_read(1))
    with closing(app.connect()) as db, db:
        assert reviews.cancel_attempt(db, 1, 1, aid) == {"id": aid, "state": "running", "cancel_requested": True}
    with closing(app.connect()) as db:
        listed = reviews.list_attempts(db, 1, 1)["attempts"][0]
    assert listed["state"] == "running" and listed["cancel_requested"] is True
    release.set()
    thread.join(5)
    cancelled = _attempt(aid)
    # The in-flight call finished and was billed and its tool results kept; no second call was made.
    assert cancelled["state"] == "cancelled" and cancelled["steps_used"] == 1 and cancelled["read_calls_used"] == 1
    assert cancelled["finished"] is not None and cancelled["checkpoint_json"] is None
    assert _ledger_states(aid) == ["reconciled"]
    transcript = _transcript(aid)
    assert [m["role"] for m in transcript["messages"]] == ["user", "assistant", "tool"]
    with closing(app.connect()) as db:
        ledger = [r[0] for r in db.execute("SELECT tool FROM review_read_ledger WHERE attempt_id = ? ORDER BY seq", (aid,))]
    assert ledger == ["initial_excerpt", "read_lines"]


def test_cancel_wins_over_a_retry_that_arrives_with_the_in_flight_call(worker_db, mock_http):
    _enqueue()
    aid, release, thread = _run_blocking(mock_http, _http_error(429))
    with closing(app.connect()) as db, db:
        reviews.cancel_attempt(db, 1, 1, aid)
    release.set()
    thread.join(5)
    cancelled = _attempt(aid)
    assert cancelled["state"] == "cancelled" and cancelled["retry_at"] is None and cancelled["checkpoint_json"] is None
    assert _ledger_states(aid) == ["released"]


def test_cancel_endpoint_checks_project_and_cancelled_attempts_can_be_retried(client, tmp_path, mock_http, start_review, wait_attempt):
    repo = _build_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local Ollama", "provider": "Ollama", "source": "none", "model": "qwen-test",
    }).raise_for_status()
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{"rule": "r", "message": "", "severity": "INFO", "path": "billing/views.py",
                     "start": 5, "end": 5, "source": None, "unavailable": "JSON only"}],
    }).json()["id"]
    rid = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]
    other = client.post("/api/projects", json={"name": "Other"}).json()["id"]
    with closing(app.connect()) as db, db:
        digest = reviews.preview_review(db, 1, rid, reviews.ReviewPreviewRequest())["preview_digest"]
        # Paused in the same transaction, so the worker never sees it queued.
        aid = reviews.enqueue(db, 1, rid, reviews.ReviewRequest(preview_digest=digest))["id"]
        db.execute("UPDATE review_attempts SET state = 'paused', pause_kind = 'budget' WHERE id = ?", (aid,))
    assert client.post(f"/api/projects/{other}/results/{rid}/reviews/{aid}/cancel").status_code == 404
    assert client.post(f"/api/projects/1/results/{rid}/reviews/{aid}/cancel", headers={"X-Iscan-Request": ""}).status_code == 403
    cancelled = client.post(f"/api/projects/1/results/{rid}/reviews/{aid}/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
    summary = client.get(f"/api/projects/1/reports/{report_id}/reviews").json()[str(rid)]
    assert summary["state"] == "cancelled"
    _respond_sequence(mock_http, [_openai_submit()])
    retried = start_review(client, 1, rid)
    assert retried.status_code == 202
    assert wait_attempt(client, 1, rid, retried.json()["id"])["state"] == "completed"


# --- I11 transcripts ---

def test_transcripts_store_sent_messages_and_endpoints_check_the_project(client, tmp_path, mock_http, wait_attempt, start_review):
    repo = _build_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local Ollama", "provider": "Ollama", "source": "none", "model": "qwen-test",
    }).raise_for_status()
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{"rule": "r", "message": "", "severity": "INFO", "path": "billing/views.py",
                     "start": 5, "end": 5, "source": None, "unavailable": "JSON only"}],
    }).json()["id"]
    rid = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]
    other = client.post("/api/projects", json={"name": "Other"}).json()["id"]

    bodies = _respond_sequence(mock_http, [lambda r: _openai_read(1, "billing/urls.py"), lambda r: _openai_submit()] * 2)
    first = start_review(client, 1, rid).json()["id"]
    assert wait_attempt(client, 1, rid, first)["state"] == "completed"
    second = start_review(client, 1, rid).json()["id"]
    assert wait_attempt(client, 1, rid, second)["state"] == "completed"

    transcript = client.get(f"/api/projects/1/reviews/{first}/transcript").json()
    # Exactly what was sent: the second request's messages (after the system message) plus the final reply.
    sent = bodies[1]["messages"][1:]
    assert transcript["messages"][0]["content"] == sent[0]["content"]
    assert transcript["messages"][2]["content"] == sent[2]["content"]
    assert [m["role"] for m in transcript["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert transcript["messages"][-1]["tool_calls"][0]["name"] == "submit_assessment"
    assert [t["kind"] for t in transcript["turns"]] == ["initial_review", "tool_followup"]
    assert transcript["turns"][0]["input_tokens"] == 100 and transcript["prompt_version"] == "v2"

    listing = client.get("/api/projects/1/transcripts").json()
    assert [t["attempt_id"] for t in listing["transcripts"]] == [second, first] and listing["more"] is False
    assert listing["transcripts"][0]["message_count"] == 4 and listing["transcripts"][0]["size_bytes"] > 100
    assert listing["transcripts"][0]["rule"] == "r" and listing["transcripts"][0]["state"] == "completed"
    assert [t["attempt_id"] for t in client.get(f"/api/projects/1/transcripts?before={second}").json()["transcripts"]] == [first]

    assert client.get(f"/api/projects/{other}/transcripts").json()["transcripts"] == []
    assert client.get(f"/api/projects/{other}/reviews/{first}/transcript").status_code == 404
    assert client.delete(f"/api/projects/{other}/transcripts/{first}").status_code == 404
    assert client.delete(f"/api/projects/1/transcripts/{first}", headers={"X-Iscan-Request": ""}).status_code == 403
    assert client.delete(f"/api/projects/1/transcripts/{first}").status_code == 204
    assert client.get(f"/api/projects/1/reviews/{first}/transcript").status_code == 404
    assert client.delete(f"/api/projects/1/transcripts/{first}").status_code == 404
    attempts = {a["id"]: a for a in client.get(f"/api/projects/1/results/{rid}/reviews").json()["attempts"]}
    assert attempts[first]["has_transcript"] is False and attempts[second]["has_transcript"] is True

    with closing(app.connect()) as db, db:
        db.execute("UPDATE review_attempts SET state = 'paused', pause_kind = 'spending' WHERE id = ?", (second,))
    assert client.delete(f"/api/projects/1/transcripts/{second}").status_code == 409


def test_paginates_transcripts(worker_db):
    with closing(app.connect()) as db, db:
        for n in range(27):
            aid = db.execute("""
                INSERT INTO review_attempts(result_id, state, provider, model, prompt_version, prompt_digest, checkout_path,
                                            max_read_calls, max_steps, max_input_tokens, max_lines_per_read)
                VALUES (1, 'failed', 'Ollama', 'demo', 'v2', 'd', '/r', 1, 2, 3, 4)
            """).lastrowid
            transcripts.save(db, aid, [{"role": "user", "content": str(n)}], [])
    with closing(app.connect()) as db:
        page = transcripts.list_page(db, 1)
        assert len(page["transcripts"]) == 25 and page["more"] is True
        rest = transcripts.list_page(db, 1, page["transcripts"][-1]["attempt_id"])
        assert len(rest["transcripts"]) == 2 and rest["more"] is False


def test_deleting_knowledge_scrubs_transcripts_including_escaped_text(worker_db, mock_http):
    policy = 'Only "finance" staff\nmay open invoices of their org.'
    with closing(app.connect()) as db, db:
        entry_id = knowledge.create_entry(db, 1, entry_type="access_policy", origin="human", title="Invoice rule",
                                          body=policy, scope="billing")["id"]
    aid = _enqueue()
    _respond_sequence(mock_http, [_openai_submit()])
    _run_next()
    raw = _transcript(aid)["messages_json"]
    escaped = json.dumps(json.dumps(policy, ensure_ascii=False)[1:-1], ensure_ascii=False)[1:-1]
    assert escaped in raw  # The policy sits inside the JSON-encoded first message.

    with closing(app.connect()) as db, db:
        knowledge.delete_entry(db, 1, entry_id)
    scrubbed = _transcript(aid)
    assert policy not in scrubbed["messages_json"] and escaped not in scrubbed["messages_json"]
    assert "finance" not in scrubbed["messages_json"]
    assert "[Source removed]" in json.loads(scrubbed["messages"][0]["content"])["project_knowledge"]["confirmed_policies"][0]["policy"]


def test_clear_interactions_removes_transcripts_and_waits_for_waiting_reviews(worker_db, mock_http):
    aid = _enqueue()
    _respond_sequence(mock_http, [_http_error(429)])
    _run_next()
    with closing(app.connect()) as db, db:
        with pytest.raises(HTTPException) as blocked:
            privacy.clear_interactions(db, 1)
        assert blocked.value.status_code == 409
    with closing(app.connect()) as db, db:
        reviews.cancel_attempt(db, 1, 1, aid)
    with closing(app.connect()) as db, db:
        cleared = privacy.clear_interactions(db, 1)
    assert cleared["cleared"]["transcripts"] == 1 and cleared["cleared"]["review_attempts"] == 1
    with closing(app.connect()) as db:
        assert db.execute("SELECT count(*) FROM review_transcripts").fetchone()[0] == 0


# --- Evaluation ---

def test_evaluation_sleeps_and_resumes_on_retries_then_records_a_pause(tmp_path):
    case = idor_review.load_cases()[0]
    real = []

    def model(**kw):
        real.append(1)
        if len(real) <= 2:
            raise llm.LLMError("limited", status=429, retry_after=3.0 if len(real) == 2 else None)
        raise llm.LLMError("down", status=500)

    slept = []
    row = idor_review.evaluate_case(case, provider="Ollama", base_url=OLLAMA_URL, api_key=None, model="m",
                                    call_model=model, sleep=slept.append)
    # Two 429 waits (planned 30 s, then Retry-After 3 s), then the planned 5xx waits. The third 5xx
    # uses up the server error retries, so the review pauses and the row records it as an error.
    assert slept == [30.0, 3.0, 5.0, 30.0]
    assert row["error"].startswith("The provider returned a server error (HTTP 500).")
    assert row["errors"] == ["execution_failed"]
