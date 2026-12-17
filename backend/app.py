"""Local archive of imported reports."""

import os
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import reports

ROOT = Path(__file__).resolve().parents[1]
DATABASE = Path(os.getenv("ISCAN_DB", ROOT / "iscan.sqlite3"))


def connect():
    db = sqlite3.connect(DATABASE)
    db.row_factory = sqlite3.Row
    return db


def initialize():
    with closing(connect()) as db, db:
        reports.initialize(db)


@asynccontextmanager
async def lifespan(app):
    initialize()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])


@app.post("/api/reports")
def save_report(report: reports.Report):
    with closing(connect()) as db, db:
        return {"id": reports.save(db, report)}


@app.get("/api/reports")
def list_reports():
    with closing(connect()) as db:
        return reports.summaries(db)


@app.get("/api/reports/{report_id}")
def open_report(report_id: int):
    with closing(connect()) as db:
        return reports.read(db, report_id)


if (ROOT / "dist").is_dir():
    app.mount("/", StaticFiles(directory=ROOT / "dist", html=True))
