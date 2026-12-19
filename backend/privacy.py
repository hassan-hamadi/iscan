"""Outbound privacy audit log, local interaction clearing, and destination classification."""

import json
import sqlite3
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException

from . import projects


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS outbound_transmissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            attempt_id INTEGER REFERENCES review_attempts(id) ON DELETE SET NULL,
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            provider TEXT NOT NULL,
            endpoint TEXT NOT NULL,
            model TEXT NOT NULL,
            kind TEXT NOT NULL,
            categories_json TEXT NOT NULL DEFAULT '[]',
            files_json TEXT NOT NULL DEFAULT '[]',
            input_tokens INTEGER,
            output_tokens INTEGER,
            note TEXT
        )
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(outbound_transmissions)")}
    if "note" not in columns:
        db.execute("ALTER TABLE outbound_transmissions ADD COLUMN note TEXT")
    if "redactions_json" not in columns:
        # Secret redactions by kind in the content first sent on this turn. NULL for rows recorded before.
        db.execute("ALTER TABLE outbound_transmissions ADD COLUMN redactions_json TEXT")
    db.execute("CREATE INDEX IF NOT EXISTS outbound_project ON outbound_transmissions(project_id, id)")


def is_local_destination(endpoint: str) -> bool:
    try:
        host = urlsplit(endpoint).hostname
    except ValueError:
        return False
    return host in {"localhost", "127.0.0.1", "::1"}


def record_transmission(
    db: sqlite3.Connection,
    *,
    project_id: int,
    attempt_id: int | None,
    provider: str,
    endpoint: str,
    model: str,
    kind: str,
    categories: list[str],
    files: list[str],
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    note: str | None = None,
    redactions: dict[str, int] | None = None,
) -> int:
    unique_cats = sorted({c for c in categories if c})
    unique_files = sorted({f for f in files if f})
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    return db.execute("""
        INSERT INTO outbound_transmissions(
            project_id, attempt_id, provider, endpoint, model, kind,
            categories_json, files_json, input_tokens, output_tokens, note, redactions_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        project_id,
        attempt_id,
        provider,
        endpoint,
        model,
        kind,
        json.dumps(unique_cats, ensure_ascii=False),
        json.dumps(unique_files, ensure_ascii=False),
        input_tokens,
        output_tokens,
        note,
        json.dumps(dict(sorted((redactions or {}).items())), ensure_ascii=False),
    )).lastrowid


def audit_log(db: sqlite3.Connection, project_id: int, before: int | None = None) -> dict[str, Any]:
    projects.get(db, project_id)
    rows = db.execute("""
        SELECT id, attempt_id, created, provider, endpoint, model, kind,
               categories_json, files_json, input_tokens, output_tokens, note, redactions_json
        FROM outbound_transmissions
        WHERE project_id = ? AND (? IS NULL OR id < ?)
        ORDER BY id DESC
        LIMIT 26
    """, (project_id, before, before)).fetchall()

    entries = [
        {
            "id": r["id"],
            "attempt_id": r["attempt_id"],
            "created": r["created"],
            "provider": r["provider"],
            "endpoint": r["endpoint"],
            "model": r["model"],
            "is_local": is_local_destination(r["endpoint"]),
            "kind": r["kind"],
            "categories": json.loads(r["categories_json"]),
            "files": json.loads(r["files_json"]),
            "input_tokens": r["input_tokens"],
            "output_tokens": r["output_tokens"],
            "note": r["note"],
            "redactions": json.loads(r["redactions_json"]) if r["redactions_json"] else {},
        }
        for r in rows[:25]
    ]

    all_rows = db.execute(
        "SELECT provider, categories_json, files_json, redactions_json FROM outbound_transmissions WHERE project_id = ?",
        (project_id,),
    ).fetchall()
    providers: dict[str, int] = {}
    categories: dict[str, int] = {}
    distinct_files: set[str] = set()
    redactions: dict[str, int] = {}
    for row in all_rows:
        for kind, count in (json.loads(row["redactions_json"]) if row["redactions_json"] else {}).items():
            redactions[kind] = redactions.get(kind, 0) + int(count)
        providers[row["provider"]] = providers.get(row["provider"], 0) + 1
        for cat in json.loads(row["categories_json"]):
            categories[cat] = categories.get(cat, 0) + 1
        for path in json.loads(row["files_json"]):
            distinct_files.add(path)

    return {
        "entries": entries,
        "more": len(rows) > 25,
        "totals": {
            "transmissions": len(all_rows),
            "providers": providers,
            "categories": categories,
            "distinct_files": len(distinct_files),
            "redactions": dict(sorted(redactions.items())),
        },
    }


def clear_interactions(db: sqlite3.Connection, project_id: int) -> dict[str, Any]:
    """Delete local model interaction records for a project while preserving reports, triage, and knowledge."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    projects.get(db, project_id)
    active = db.execute("""
        SELECT 1 FROM review_attempts a
        JOIN report_results rr ON rr.id = a.result_id
        JOIN reports r ON r.id = rr.report_id
        WHERE r.project_id = ? AND a.state IN ('queued', 'running', 'waiting')
        LIMIT 1
    """, (project_id,)).fetchone()
    if active is not None:
        raise HTTPException(
            409,
            "Wait for queued, running or waiting AI reviews in this project to finish, or cancel them, "
            "before clearing local interactions.",
        )

    transmissions_deleted = db.execute(
        "DELETE FROM outbound_transmissions WHERE project_id = ?", (project_id,),
    ).rowcount
    transcripts_deleted = db.execute(
        "DELETE FROM review_transcripts WHERE project_id = ?", (project_id,),
    ).rowcount
    tests_deleted = db.execute(
        "DELETE FROM connection_tests WHERE project_id = ?", (project_id,),
    ).rowcount
    attempts_deleted = db.execute("""
        DELETE FROM review_attempts
        WHERE result_id IN (
            SELECT rr.id FROM report_results rr
            JOIN reports r ON r.id = rr.report_id
            WHERE r.project_id = ?
        )
    """, (project_id,)).rowcount
    db.execute("DELETE FROM context_cache WHERE project_id = ?", (project_id,))

    return {
        "cleared": {
            "transmissions": transmissions_deleted,
            "connection_tests": tests_deleted,
            "review_attempts": attempts_deleted,
            "transcripts": transcripts_deleted,
        },
        "notice": (
            "Cleared locally stored model interactions in iscan. "
            "This deletes local copies only and does not remove data already received by an external provider. "
            "Saved reports, manual triage, manual evidence, knowledge entries, and active spending totals remain intact."
        ),
    }
