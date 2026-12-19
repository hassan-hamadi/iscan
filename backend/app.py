"""Local archive of imported reports."""

import os
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import (
    budgets, checkout, connections, evidence, grouping, knowledge, privacy, projects, redaction, reports, reviews,
    scans, semgrep, spending, staleness, transcripts, usage,
)
from .quote_worker import QuoteWorker
from .review_worker import ReviewWorker

ROOT = Path(__file__).resolve().parents[1]
DATABASE = Path(os.getenv("ISCAN_DB", ROOT / "iscan.sqlite3"))


def connect():
    db = sqlite3.connect(DATABASE, timeout=15.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 10000")
    return db


def initialize():
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        projects.initialize(db)
        budgets.initialize(db)
        reports.initialize(db)
        evidence.initialize(db)
        reviews.initialize(db)
        knowledge.initialize(db)
        spending.initialize(db)
        privacy.initialize(db)
        usage.initialize(db)
        grouping.initialize(db)
        scans.initialize(db)


@asynccontextmanager
async def lifespan(app):
    initialize()
    quote_worker = QuoteWorker(connect)
    review_worker = ReviewWorker(connect)
    scan_worker = scans.ScanWorker(connect, review_worker.changed)
    app.state.quotes = quote_worker
    app.state.reviews = review_worker
    app.state.scans = scan_worker
    try:
        yield
    finally:
        await scan_worker.stop()
        await review_worker.stop()
        await quote_worker.stop()


APP_HEADER = (b"x-iscan-request", b"1")
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class RequireAppHeader:
    """Reject state-changing API calls that lack the app's custom header.

    A cross-site page can submit a form POST without a CORS preflight, but it cannot add a
    custom header without one, and this app never grants CORS. So the header proves the
    request came from iscan's own UI or a local client, not from another site in the browser.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] == "http" and scope["method"] not in SAFE_METHODS
                and scope["path"].startswith("/api/") and APP_HEADER not in scope["headers"]):
            response = JSONResponse({"detail": "Missing the X-Iscan-Request header."}, status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(RequireAppHeader)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # FastAPI's default validation errors include the submitted input.
    if request.url.path.startswith(("/api/profiles", "/api/projects")):
        return JSONResponse({"detail": "Check the required fields and their lengths."}, status_code=422)
    return await request_validation_exception_handler(request, exc)


@app.get("/api/projects")
def list_projects():
    with closing(connect()) as db:
        return projects.list_all(db)


@app.post("/api/projects", status_code=201)
def create_project(project: projects.ProjectInput):
    with closing(connect()) as db, db:
        return projects.save(db, project)


@app.put("/api/projects/{project_id}")
def edit_project(project_id: int, project: projects.ProjectInput):
    with closing(connect()) as db, db:
        return projects.save(db, project, project_id)


@app.put("/api/projects/{project_id}/model")
def select_model(project_id: int, selection: projects.Selection):
    with closing(connect()) as db, db:
        return projects.select_model(db, project_id, selection)


@app.delete("/api/projects/{project_id}/model")
def disconnect_model(project_id: int, profile_id: int):
    with closing(connect()) as db, db:
        db.execute("UPDATE projects SET profile_id = NULL, model = NULL WHERE id = ? AND profile_id = ?",
                   (project_id, profile_id))
        return projects.get(db, project_id)


@app.get("/api/profiles")
def profile_settings():
    with closing(connect()) as db:
        return connections.settings(db)


@app.post("/api/projects/{project_id}/profiles", status_code=201)
def create_profile(project_id: int, data: connections.NewProfile):
    with closing(connect()) as db, db:
        return connections.create(db, project_id, data)


@app.delete("/api/profiles/{profile_id}", status_code=204)
def delete_profile(profile_id: int):
    with closing(connect()) as db, db:
        connections.remove(db, profile_id)
    return Response(status_code=204)


@app.post("/api/projects/{project_id}/test")
def test_connection(project_id: int, selection: usage.TestSelection):
    with closing(connect()) as db:
        project = projects.get(db, project_id)
        if project["profile_id"] != selection.profile_id or project["model"] != selection.model:
            raise HTTPException(409, "The selection changed. Reload before testing the connection.")
        row = connections.profile(db, selection.profile_id)
    started = time.monotonic()
    tokens = (None, None)
    error = "Connection test failed."
    sent_outbound = False
    try:
        key = connections.credential(row)
        sent_outbound = True
        tokens = connections.check(row, selection.model, api_key=key)
        error = None
    except HTTPException as exc:
        error = exc.detail
        raise
    finally:
        elapsed_ms = round((time.monotonic() - started) * 1000)
        with closing(connect()) as db, db:
            usage.record(db, project_id, row["provider"], selection, elapsed_ms, tokens, error)
            if sent_outbound:
                privacy.record_transmission(
                    db,
                    project_id=project_id,
                    attempt_id=None,
                    provider=row["provider"],
                    endpoint=connections.endpoint(row["provider"], row["base_url"]),
                    model=selection.model,
                    kind="connection_test",
                    categories=["fixed_connectivity_probe"],
                    files=[],
                    input_tokens=tokens[0],
                    output_tokens=tokens[1],
                )
    return {"connected": True}


@app.get("/api/settings/budgets")
def global_budgets():
    with closing(connect()) as db:
        return {"factory": dict(budgets.FACTORY_DEFAULTS), "defaults": budgets.get_global(db)}


@app.put("/api/settings/budgets")
def update_global_budgets(data: budgets.GlobalBudgetInput):
    with closing(connect()) as db, db:
        return {"factory": dict(budgets.FACTORY_DEFAULTS), "defaults": budgets.save_global(db, data)}


@app.get("/api/projects/{project_id}/budget")
def project_budget(project_id: int):
    with closing(connect()) as db:
        return budgets.get_project_budget(db, project_id)


@app.put("/api/projects/{project_id}/budget")
def update_project_budget(project_id: int, data: budgets.ProjectBudgetOverride):
    with closing(connect()) as db, db:
        return budgets.save_project_budget(db, project_id, data)


@app.delete("/api/projects/{project_id}/budget")
def reset_project_budget(project_id: int):
    with closing(connect()) as db, db:
        return budgets.clear_project_budget(db, project_id)


@app.get("/api/settings/review")
def review_settings():
    with closing(connect()) as db:
        return {"factory": dict(reviews.FACTORY_REVIEW_SETTINGS), **reviews.get_review_settings(db)}


@app.put("/api/settings/review")
def update_review_settings(data: reviews.ReviewSettingsInput):
    with closing(connect()) as db, db:
        return {"factory": dict(reviews.FACTORY_REVIEW_SETTINGS), **reviews.save_review_settings(db, data)}


@app.get("/api/settings/ignore-rules")
def ignore_rules():
    return {
        "default_ignores": list(checkout.DEFAULT_IGNORES),
        "blocked_dirs": sorted({*checkout.BLOCKED_DIRS, *checkout.SECRET_DIRS}),
        "blocked_patterns": list(checkout.SECRET_NAME_PATTERNS),
        "max_patterns": checkout.MAX_IGNORE_PATTERNS,
        "max_pattern_length": checkout.MAX_IGNORE_PATTERN_LENGTH,
    }


@app.get("/api/settings/spending")
def spending_settings():
    with closing(connect()) as db:
        return spending.summary(db)


@app.put("/api/settings/spending")
def update_spending_settings(data: spending.SpendingLimitsInput):
    with closing(connect()) as db, db:
        spending.save_limits(db, data)
        result = spending.summary(db)
    app.state.reviews.changed(None)
    return result


@app.put("/api/settings/pricing")
def update_model_pricing(data: spending.ModelPricingInput):
    with closing(connect()) as db, db:
        spending.save_model_pricing(db, data)
        return spending.summary(db)


@app.delete("/api/settings/pricing")
def remove_model_pricing(provider: str, model: str):
    with closing(connect()) as db, db:
        spending.delete_model_pricing(db, provider, model)
        return spending.summary(db)


@app.get("/api/projects/{project_id}/privacy/audit")
def privacy_audit(project_id: int, before: int | None = None):
    with closing(connect()) as db:
        return privacy.audit_log(db, project_id, before)


@app.post("/api/projects/{project_id}/privacy/clear-interactions")
def clear_project_interactions(project_id: int):
    with closing(connect()) as db, db:
        result = privacy.clear_interactions(db, project_id)
    app.state.reviews.changed(project_id)
    return result


@app.get("/api/projects/{project_id}/connection-tests")
def connection_tests(project_id: int, before: int | None = None):
    with closing(connect()) as db:
        return usage.history(db, project_id, before)


@app.post("/api/reports")
def save_report(report: reports.ReportImport, project_id: int = 1):
    with closing(connect()) as db, db:
        root = projects.get(db, project_id)["checkout_path"]
        prepared = reports.prepare_import(report, root)
        report_id = reports.save(db, project_id, prepared)
        if report.checkout_path and report.checkout_path.strip():
            checkout_root = checkout.resolve_root(report.checkout_path)
            commit = checkout.inspect_revision(checkout_root)["commit"]
            if commit:
                db.execute(
                    "UPDATE reports SET scanned_commit = ? WHERE id = ? AND scanned_commit IS NULL", (commit, report_id),
                )
            grouping.assign(db, report_id, checkout_root)
        return {"id": report_id}


@app.get("/api/reports")
def list_reports(project_id: int = 1):
    with closing(connect()) as db:
        projects.get(db, project_id)
        return reports.summaries(db, project_id)


@app.get("/api/reports/{report_id}")
def open_report(report_id: int, project_id: int = 1):
    with closing(connect()) as db:
        report = reports.read(db, project_id, report_id)
        groups = grouping.group_info(db, report_id)
        for item in report["results"]:
            if item["id"] in groups:
                item["group"] = groups[item["id"]]
        return report


@app.delete("/api/reports/{report_id}", status_code=204)
def delete_report(report_id: int, project_id: int = 1):
    with closing(connect()) as db, db:
        reports.remove(db, project_id, report_id)
    app.state.quotes.changed(project_id)
    app.state.reviews.changed(project_id)
    return Response(status_code=204)


@app.get("/api/results/{result_id}")
def open_result(result_id: int, project_id: int = 1):
    with closing(connect()) as db:
        return reports.read_result(db, project_id, result_id)


@app.put("/api/results/{result_id}/triage")
def update_triage(result_id: int, triage: reports.TriageInput, project_id: int = 1):
    with closing(connect()) as db, db:
        return reports.save_triage(db, project_id, result_id, triage)


@app.get("/api/projects/{project_id}/evidence-events")
def evidence_events(project_id: int):
    with closing(connect()) as db:
        projects.get(db, project_id)
    return StreamingResponse(app.state.quotes.events(project_id), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.get("/api/projects/{project_id}/reports/{report_id}/evidence")
def report_evidence(project_id: int, report_id: int):
    with closing(connect()) as db:
        return evidence.summary(db, project_id, report_id)


@app.get("/api/projects/{project_id}/history/evidence")
def recent_evidence(project_id: int):
    with closing(connect()) as db:
        projects.get(db, project_id)
        return evidence.recent(db, project_id)


@app.get("/api/projects/{project_id}/results/{result_id}/evidence")
def result_evidence(project_id: int, result_id: int):
    with closing(connect()) as db:
        return evidence.list_items(db, project_id, result_id)


@app.post("/api/projects/{project_id}/results/{result_id}/evidence", status_code=202)
def attach_evidence(project_id: int, result_id: int, item: evidence.Evidence):
    with closing(connect()) as db, db:
        saved = evidence.add(db, project_id, result_id, item)
    app.state.quotes.changed(project_id)
    return saved


@app.post("/api/projects/{project_id}/results/{result_id}/evidence/{item_id}/checks", status_code=202)
def check_quote(project_id: int, result_id: int, item_id: int, data: evidence.Quotation):
    with closing(connect()) as db, db:
        saved = evidence.retry(db, project_id, result_id, item_id, data)
    app.state.quotes.changed(project_id)
    return saved


@app.delete("/api/projects/{project_id}/results/{result_id}/evidence/{item_id}", status_code=204)
def delete_evidence(project_id: int, result_id: int, item_id: int):
    with closing(connect()) as db, db:
        evidence.remove(db, project_id, result_id, item_id)
    app.state.quotes.changed(project_id)
    return Response(status_code=204)


@app.get("/api/projects/{project_id}/review-events")
def review_events(project_id: int):
    with closing(connect()) as db:
        projects.get(db, project_id)
    return StreamingResponse(app.state.reviews.events(project_id), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.get("/api/projects/{project_id}/reports/{report_id}/reviews")
def report_reviews(project_id: int, report_id: int):
    with closing(connect()) as db:
        return reviews.report_summary(db, project_id, report_id)


@app.get("/api/projects/{project_id}/results/{result_id}/reviews")
def result_reviews(project_id: int, result_id: int):
    with closing(connect()) as db:
        return reviews.list_attempts(db, project_id, result_id)


@app.post("/api/projects/{project_id}/results/{result_id}/reviews/preview")
def preview_result_review(project_id: int, result_id: int, data: reviews.ReviewPreviewRequest):
    with closing(connect()) as db:
        return reviews.preview_review(db, project_id, result_id, data)


@app.post("/api/projects/{project_id}/results/{result_id}/reviews", status_code=202)
def start_review(project_id: int, result_id: int, data: reviews.ReviewRequest):
    with closing(connect()) as db, db:
        saved = reviews.enqueue(db, project_id, result_id, data)
    app.state.reviews.changed(project_id)
    return saved


@app.post("/api/projects/{project_id}/results/{result_id}/reviews/{attempt_id}/resume", status_code=202)
def resume_result_review(project_id: int, result_id: int, attempt_id: int, data: reviews.ResumeRequest | None = None):
    with closing(connect()) as db, db:
        saved = reviews.resume_attempt(db, project_id, result_id, attempt_id, data)
    app.state.reviews.changed(project_id)
    return saved


@app.post("/api/projects/{project_id}/results/{result_id}/reviews/{attempt_id}/cancel")
def cancel_result_review(project_id: int, result_id: int, attempt_id: int):
    with closing(connect()) as db, db:
        saved = reviews.cancel_attempt(db, project_id, result_id, attempt_id)
    app.state.reviews.changed(project_id)
    return saved


@app.get("/api/projects/{project_id}/transcripts")
def list_transcripts(project_id: int, before: int | None = None):
    with closing(connect()) as db:
        return transcripts.list_page(db, project_id, before)


@app.get("/api/projects/{project_id}/reviews/{attempt_id}/transcript")
def read_transcript(project_id: int, attempt_id: int):
    with closing(connect()) as db:
        return transcripts.read(db, project_id, attempt_id)


@app.delete("/api/projects/{project_id}/transcripts/{attempt_id}", status_code=204)
def delete_transcript(project_id: int, attempt_id: int):
    with closing(connect()) as db, db:
        transcripts.delete(db, project_id, attempt_id)
    app.state.reviews.changed(project_id)
    return Response(status_code=204)


@app.post("/api/projects/{project_id}/results/{result_id}/reviews/{attempt_id}/finish-unresolved")
def finish_paused_review(project_id: int, result_id: int, attempt_id: int):
    with closing(connect()) as db, db:
        finished = reviews.finish_unresolved(db, project_id, result_id, attempt_id)
    app.state.reviews.changed(project_id)
    return finished


@app.get("/api/projects/{project_id}/knowledge")
def list_knowledge(project_id: int, q: str = "", type: str = "", status: str = "", scope: str = ""):
    with closing(connect()) as db:
        return knowledge.list_entries(db, project_id, query=q, entry_type=type, status=status, scope=scope)


@app.post("/api/projects/{project_id}/knowledge", status_code=201)
def create_knowledge(project_id: int, data: knowledge.KnowledgeCreate):
    with closing(connect()) as db, db:
        projects.get(db, project_id)
        created = knowledge.create_entry(
            db,
            project_id,
            entry_type=data.entry_type,
            origin="human",
            title=data.title,
            body=data.body,
            scope=data.scope,
            revision=data.revision,
            file_path=data.file_path,
            start_line=data.start_line,
            end_line=data.end_line,
            citation=data.citation,
            basis=data.basis,
            result_id=data.result_id,
        )
        detail = knowledge.get_entry_detail(db, project_id, created["id"])
    app.state.reviews.changed(project_id)
    return detail


@app.get("/api/projects/{project_id}/knowledge/{entry_id}")
def get_knowledge_entry(project_id: int, entry_id: int):
    with closing(connect()) as db:
        return knowledge.get_entry_detail(db, project_id, entry_id)


@app.put("/api/projects/{project_id}/knowledge/{entry_id}")
def update_knowledge_entry(project_id: int, entry_id: int, data: knowledge.KnowledgeEdit):
    with closing(connect()) as db, db:
        detail = knowledge.edit_entry(db, project_id, entry_id, data)
    app.state.reviews.changed(project_id)
    return detail


@app.delete("/api/projects/{project_id}/knowledge/{entry_id}", status_code=204)
def remove_knowledge_entry(project_id: int, entry_id: int):
    with closing(connect()) as db, db:
        knowledge.delete_entry(db, project_id, entry_id)
    app.state.reviews.changed(project_id)
    return Response(status_code=204)


@app.post("/api/projects/{project_id}/knowledge/{entry_id}/promote", status_code=201)
def promote_knowledge_assumption(project_id: int, entry_id: int, data: knowledge.PromoteAssumptionInput):
    with closing(connect()) as db, db:
        detail = knowledge.promote_assumption(db, project_id, entry_id, data)
    app.state.reviews.changed(project_id)
    return detail


@app.get("/api/projects/{project_id}/questions")
def list_project_questions(project_id: int, status: str = "all"):
    with closing(connect()) as db:
        return knowledge.list_questions(db, project_id, status=status)


@app.post("/api/projects/{project_id}/questions/{question_id}/answer", status_code=201)
def answer_project_question(project_id: int, question_id: int, data: knowledge.AnswerQuestionInput):
    with closing(connect()) as db, db:
        answered = knowledge.answer_question(db, project_id, question_id, data)
    app.state.reviews.changed(project_id)
    return answered


def _multi_preview(db: sqlite3.Connection, project_id: int, candidates: list[dict], skipped: list[dict]) -> dict:
    """One outbound preview for several results: per-item digests plus totals. Active results are skipped."""
    items: list[dict] = []
    base_preview: dict | None = None
    file_sets: dict = {}
    for res in candidates:
        rid = res["result_id"]
        active = db.execute(
            f"SELECT 1 FROM review_attempts WHERE result_id = ? AND state IN {reviews.ACTIVE_STATES_SQL}",
            (rid,),
        ).fetchone()
        if active is not None:
            skipped.append({"result_id": rid, "reason": "An AI review is already queued or running for this result."})
            continue
        preview = reviews.preview_review(db, project_id, rid, reviews.ReviewPreviewRequest(), file_set_cache=file_sets)
        if base_preview is None:
            base_preview = preview
        items.append({
            "result_id": rid,
            "preview_digest": preview["preview_digest"],
            "report_id": res["report_id"],
            "rule": res["rule"],
            "path": res["path"],
            "start": res["start"],
            "data_categories": preview["data_categories"],
            "initial_files": preview["initial_files"],
            "estimated_initial_input_tokens": preview["estimated_initial_input_tokens"],
            "estimated_first_turn_usd": preview["estimated_first_turn_usd"],
            "initial_content": preview["initial_content"],
            "redactions": preview["redactions"],
        })
    if base_preview is None:
        raise HTTPException(409, skipped[0]["reason"] if skipped else "No review items can be queued right now.")
    usd_values = [item["estimated_first_turn_usd"] for item in items]
    return {
        "destination": base_preview["destination"],
        "allowed_read_scope": base_preview["allowed_read_scope"],
        "pricing": base_preview["pricing"],
        "spending": base_preview["spending"],
        "data_categories": sorted({c for item in items for c in item["data_categories"]}),
        "initial_files": sorted({f for item in items for f in item["initial_files"]}),
        "total_estimated_initial_input_tokens": sum(item["estimated_initial_input_tokens"] for item in items),
        "total_estimated_first_turn_usd": (
            round(sum(v for v in usd_values if v is not None), 6) if all(v is not None for v in usd_values) else None
        ),
        "total_redactions": redaction.merge_counts(*(item["redactions"] for item in items)),
        "items": items,
        "skipped": skipped,
    }


class RecheckItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_id: PositiveInt
    preview_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[RecheckItem] = Field(min_length=1, max_length=500)


def _enqueue_items(project_id: int, items: list[RecheckItem], allowed: set[int], not_allowed_reason: str) -> dict:
    queued: list[dict] = []
    skipped: list[dict] = []
    file_sets: dict = {}
    for item in items:
        rid = item.result_id
        if rid not in allowed:
            skipped.append({"result_id": rid, "reason": not_allowed_reason})
            continue
        try:
            with closing(connect()) as db, db:
                res = reviews.enqueue(
                    db, project_id, rid, reviews.ReviewRequest(preview_digest=item.preview_digest), file_set_cache=file_sets,
                )
                queued.append({"result_id": rid, "attempt_id": res["id"]})
        except HTTPException as exc:
            skipped.append({"result_id": rid, "reason": exc.detail})
    if queued:
        app.state.reviews.changed(project_id)
    return {"queued": queued, "queued_attempt_ids": [item["attempt_id"] for item in queued], "skipped": skipped}


def _question_affected(db: sqlite3.Connection, project_id: int, question_id: int) -> list[dict]:
    detail = knowledge.get_entry_detail(db, project_id, question_id)
    if detail["entry_type"] != "question":
        raise HTTPException(400, "Target knowledge entry is not a question.")
    return detail["affected_results"]


@app.post("/api/projects/{project_id}/questions/{question_id}/recheck/preview")
def preview_recheck_question_items(project_id: int, question_id: int):
    with closing(connect()) as db:
        affected = _question_affected(db, project_id, question_id)
        if not affected:
            raise HTTPException(409, "No affected review items to recheck.")
        return _multi_preview(db, project_id, affected, [])


@app.post("/api/projects/{project_id}/questions/{question_id}/recheck", status_code=202)
def recheck_question_items(project_id: int, question_id: int, data: RecheckRequest):
    with closing(connect()) as db:
        affected = {item["result_id"] for item in _question_affected(db, project_id, question_id)}
    return _enqueue_items(project_id, data.items, affected, "This result is not affected by the question.")


class BatchPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_ids: list[PositiveInt] = Field(min_length=1, max_length=500)


def _batch_candidates(db: sqlite3.Connection, project_id: int, result_ids: list[int]) -> tuple[list[dict], list[dict]]:
    """Results in this project, minus group members whose group primary is also in the batch."""
    wanted = list(dict.fromkeys(result_ids))
    rows = {
        row["id"]: row
        for row in db.execute(f"""
            SELECT rr.id, rr.report_id, rr.rule, rr.path, rr.start_line, g.primary_result_id
            FROM report_results rr JOIN reports r ON r.id = rr.report_id
            LEFT JOIN result_group_members m ON m.result_id = rr.id
            LEFT JOIN result_groups g ON g.id = m.group_id
            WHERE r.project_id = ? AND rr.id IN ({",".join("?" * len(wanted))})
        """, (project_id, *wanted))
    }
    candidates: list[dict] = []
    skipped: list[dict] = []
    for rid in wanted:
        row = rows.get(rid)
        if row is None:
            skipped.append({"result_id": rid, "reason": "Saved result unavailable."})
        elif row["primary_result_id"] not in (None, rid) and row["primary_result_id"] in rows:
            skipped.append({
                "result_id": rid,
                "reason": f"Covered by the group review of result #{row['primary_result_id']}.",
            })
        else:
            candidates.append({
                "result_id": rid, "report_id": row["report_id"], "rule": row["rule"],
                "path": row["path"], "start": row["start_line"],
            })
    return candidates, skipped


@app.post("/api/projects/{project_id}/reviews/batch/preview")
def preview_batch_review(project_id: int, data: BatchPreviewRequest):
    with closing(connect()) as db:
        projects.get(db, project_id)
        candidates, skipped = _batch_candidates(db, project_id, data.result_ids)
        if not candidates:
            raise HTTPException(409, skipped[0]["reason"] if skipped else "No review items selected.")
        return _multi_preview(db, project_id, candidates, skipped)


@app.post("/api/projects/{project_id}/reviews/batch", status_code=202)
def start_batch_review(project_id: int, data: RecheckRequest):
    with closing(connect()) as db:
        projects.get(db, project_id)
        candidates, _ = _batch_candidates(db, project_id, [item.result_id for item in data.items])
    allowed = {item["result_id"] for item in candidates}
    return _enqueue_items(project_id, data.items, allowed, "This result is unavailable or covered by its group review.")


@app.get("/api/settings/semgrep")
def semgrep_status():
    return semgrep.status(refresh=True)


@app.get("/api/projects/{project_id}/scans")
def project_scans(project_id: int):
    with closing(connect()) as db:
        return scans.overview(db, project_id)


@app.post("/api/projects/{project_id}/scans", status_code=202)
def start_scan(project_id: int, data: scans.ScanRequest):
    with closing(connect()) as db, db:
        saved = scans.enqueue(db, project_id, data)
    app.state.scans.changed()
    app.state.reviews.changed(project_id)
    return saved


def _report_root(db: sqlite3.Connection, project_id: int, report_id: int):
    if not db.execute("SELECT 1 FROM reports WHERE id = ? AND project_id = ?", (report_id, project_id)).fetchone():
        raise HTTPException(404, "Saved report unavailable.")
    project = projects.get(db, project_id)
    if not project["checkout_path"]:
        raise HTTPException(409, "Connect a local checkout folder in Settings to check excerpts.")
    return checkout.resolve_root(project["checkout_path"])


@app.get("/api/projects/{project_id}/reports/{report_id}/staleness")
def report_staleness(project_id: int, report_id: int):
    with closing(connect()) as db:
        root = _report_root(db, project_id, report_id)
        return staleness.check_report(db, report_id, root)


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_ids: list[PositiveInt] | None = Field(default=None, max_length=5000)


@app.post("/api/projects/{project_id}/reports/{report_id}/refresh")
def refresh_report_excerpts(project_id: int, report_id: int, data: RefreshRequest | None = None):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        root = _report_root(db, project_id, report_id)
        result = staleness.refresh_report(db, report_id, root, data.result_ids if data else None)
    app.state.reviews.changed(project_id)
    return result


if (ROOT / "dist").is_dir():
    app.mount("/", StaticFiles(directory=ROOT / "dist", html=True))
