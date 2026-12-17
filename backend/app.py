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
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import connections, evidence, projects, reports, usage
from .quote_worker import QuoteWorker

ROOT = Path(__file__).resolve().parents[1]
DATABASE = Path(os.getenv("ISCAN_DB", ROOT / "iscan.sqlite3"))


def connect():
    db = sqlite3.connect(DATABASE)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize():
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        projects.initialize(db)
        reports.initialize(db)
        evidence.initialize(db)
        usage.initialize(db)


@asynccontextmanager
async def lifespan(app):
    initialize()
    worker = QuoteWorker(connect)
    app.state.quotes = worker
    try:
        yield
    finally:
        await worker.stop()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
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
        return [dict(row) for row in db.execute("SELECT * FROM projects ORDER BY id")]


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
    try:
        tokens = connections.check(row, selection.model)
        error = None
    except HTTPException as exc:
        error = exc.detail
        raise
    finally:
        elapsed_ms = round((time.monotonic() - started) * 1000)
        with closing(connect()) as db, db:
            usage.record(db, project_id, row["provider"], selection, elapsed_ms, tokens, error)
    return {"connected": True}


@app.get("/api/projects/{project_id}/connection-tests")
def connection_tests(project_id: int, before: int | None = None):
    with closing(connect()) as db:
        return usage.history(db, project_id, before)


@app.post("/api/reports")
def save_report(report: reports.ReportImport, project_id: int = 1):
    with closing(connect()) as db, db:
        root = projects.get(db, project_id)["checkout_path"]
        prepared = reports.prepare_import(report, root)
        return {"id": reports.save(db, project_id, prepared)}


@app.get("/api/reports")
def list_reports(project_id: int = 1):
    with closing(connect()) as db:
        projects.get(db, project_id)
        return reports.summaries(db, project_id)


@app.get("/api/reports/{report_id}")
def open_report(report_id: int, project_id: int = 1):
    with closing(connect()) as db:
        return reports.read(db, project_id, report_id)


@app.delete("/api/reports/{report_id}", status_code=204)
def delete_report(report_id: int, project_id: int = 1):
    with closing(connect()) as db, db:
        reports.remove(db, project_id, report_id)
    app.state.quotes.changed(project_id)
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


if (ROOT / "dist").is_dir():
    app.mount("/", StaticFiles(directory=ROOT / "dist", html=True))
