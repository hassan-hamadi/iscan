"""Durable Semgrep scan jobs for a project's connected checkout (I1)."""

import asyncio
from contextlib import closing
import json
import logging
import sqlite3
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from . import checkout, grouping, projects, reports, semgrep

logger = logging.getLogger(__name__)


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stack: Literal["django", "laravel"]


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS scans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued', 'running', 'completed', 'failed')),
            stack TEXT NOT NULL,
            checkout_path TEXT NOT NULL,
            ignore_overrides_json TEXT,
            semgrep_version TEXT,
            git_commit TEXT,
            report_id INTEGER REFERENCES reports(id) ON DELETE SET NULL,
            results_count INTEGER,
            errors_count INTEGER,
            error TEXT,
            queued TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            started TEXT,
            finished TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS scans_project ON scans(project_id, id)")
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_scan
        ON scans(project_id) WHERE state IN ('queued', 'running')
    """)


def overview(db: sqlite3.Connection, project_id: int) -> dict[str, Any]:
    project = projects.get(db, project_id)
    detected, candidates = None, []
    root = None
    if project["checkout_path"]:
        try:
            root = checkout.resolve_root(project["checkout_path"])
            detected, candidates = semgrep.detect_stack(root)
        except HTTPException:
            root = None
    rows = db.execute("""
        SELECT id, state, stack, semgrep_version, git_commit, report_id, results_count, errors_count,
               error, queued, started, finished
        FROM scans WHERE project_id = ? ORDER BY id DESC LIMIT 20
    """, (project_id,)).fetchall()
    return {
        "semgrep": semgrep.status(),
        "checkout_ready": root is not None,
        "detected_stack": detected,
        "stack_candidates": candidates,
        "scans": [dict(row) for row in rows],
    }


def enqueue(db: sqlite3.Connection, project_id: int, data: ScanRequest) -> dict[str, Any]:
    db.execute("BEGIN IMMEDIATE")
    project = projects.get(db, project_id)
    if not project["checkout_path"]:
        raise HTTPException(409, "Connect a local checkout folder in Settings before scanning.")
    root = checkout.resolve_root(project["checkout_path"])
    info = semgrep.status(refresh=True)
    if not info["available"]:
        raise HTTPException(409, info["message"])
    cursor = db.execute("""
        INSERT INTO scans(project_id, stack, checkout_path, ignore_overrides_json, semgrep_version)
        VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
    """, (
        project_id, data.stack, str(root),
        json.dumps(project.get("ignore_overrides") or {}, ensure_ascii=False), info["version"],
    ))
    if not cursor.rowcount:
        raise HTTPException(409, "A scan is already queued or running for this project.")
    return {"id": cursor.lastrowid}


def _claim(connect) -> dict[str, Any] | None:
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM scans WHERE state = 'queued' ORDER BY id LIMIT 1").fetchone()
        if row is None:
            return None
        db.execute("""
            UPDATE scans SET state = 'running', started = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = ?
        """, (row["id"],))
        return dict(row)


def _finish(connect, scan_id: int, **fields) -> None:
    columns = ", ".join(f"{key} = ?" for key in fields)
    with closing(connect()) as db, db:
        db.execute(
            f"UPDATE scans SET {columns}, finished = strftime('%Y-%m-%dT%H:%M:%fZ','now') "
            "WHERE id = ? AND state = 'running'",
            (*fields.values(), scan_id),
        )


def run_scan(connect, scan: dict[str, Any]) -> None:
    try:
        root = checkout.resolve_root(scan["checkout_path"])
        commit = checkout.inspect_revision(root)["commit"]
        overrides = json.loads(scan["ignore_overrides_json"]) if scan["ignore_overrides_json"] else None
        data = semgrep.run(root, scan["stack"], overrides)
        report = semgrep.parse_report(
            data,
            name=f"Semgrep {scan['stack']} scan",
            revision=commit[:12] if commit else "",
            checkout_path=str(root),
        )
        # Reading excerpts happens before the write transaction so the database is not held during file I/O.
        prepared = reports.prepare_import(report)
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            project_root = projects.get(db, scan["project_id"])["checkout_path"]
            if project_root != str(root):
                raise HTTPException(409, "The project's checkout changed during the scan. Scan again.")
            report_id = reports.save(db, scan["project_id"], prepared)
            if commit:
                db.execute(
                    "UPDATE reports SET scanned_commit = ? WHERE id = ? AND scanned_commit IS NULL", (commit, report_id),
                )
            grouping.assign(db, report_id, root)
            db.execute("""
                UPDATE scans SET state = 'completed', report_id = ?, git_commit = ?, results_count = ?,
                    errors_count = ?, finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE id = ? AND state = 'running'
            """, (report_id, commit, len(prepared.results), prepared.errors, scan["id"]))
    except semgrep.ScanError as exc:
        _finish(connect, scan["id"], state="failed", error=str(exc)[:1000])
    except HTTPException as exc:
        _finish(connect, scan["id"], state="failed", error=str(exc.detail)[:1000])
    except Exception:
        logger.exception("Unexpected error during Semgrep scan %s", scan["id"])
        _finish(connect, scan["id"], state="failed", error="The scan failed unexpectedly. Try again.")


class ScanWorker:
    """Runs one scan at a time. `notify(project_id)` pushes a refresh to the project's open tabs."""

    def __init__(self, connect, notify):
        self.connect = connect
        self.notify = notify
        self.wake = asyncio.Event()
        self.stopping = False
        with closing(connect()) as db, db:
            db.execute("""
                UPDATE scans SET state = 'failed', error = 'Interrupted by restart. Scan again.',
                    finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE state = 'running'
            """)
        self.task = asyncio.create_task(self.run())

    def changed(self):
        self.wake.set()

    async def run(self):
        while not self.stopping:
            try:
                self.wake.clear()
                scan = await asyncio.to_thread(_claim, self.connect)
                if scan is None:
                    await self.wake.wait()
                    continue
                self.notify(scan["project_id"])
                try:
                    await asyncio.to_thread(run_scan, self.connect, scan)
                finally:
                    self.notify(scan["project_id"])
            except sqlite3.OperationalError:
                await asyncio.sleep(1)

    async def stop(self):
        self.stopping = True
        self.wake.set()
        await self.task
