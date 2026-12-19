"""Stored model conversations for AI review attempts: save, list, read and delete."""

import json
import sqlite3
from typing import Any

from fastapi import HTTPException

from . import projects

PAGE_SIZE = 25
# A transcript can be deleted only once nothing can add to it again.
FINAL_STATES = ("completed", "failed", "cancelled")


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_transcripts (
            attempt_id INTEGER PRIMARY KEY REFERENCES review_attempts(id) ON DELETE CASCADE,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            prompt_version TEXT NOT NULL,
            prompt_digest TEXT NOT NULL,
            messages_json TEXT NOT NULL,
            turns_json TEXT NOT NULL DEFAULT '[]',
            updated TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS review_transcripts_project ON review_transcripts(project_id, attempt_id)")


def save(db: sqlite3.Connection, attempt_id: int, messages: list[dict[str, Any]], turns: list[dict[str, Any]]) -> None:
    """Insert or replace the transcript inside the caller's transaction."""
    db.execute("""
        INSERT INTO review_transcripts(attempt_id, project_id, prompt_version, prompt_digest, messages_json, turns_json)
        SELECT a.id, r.project_id, a.prompt_version, a.prompt_digest, ?, ?
        FROM review_attempts a
        JOIN report_results rr ON rr.id = a.result_id
        JOIN reports r ON r.id = rr.report_id
        WHERE a.id = ?
        ON CONFLICT(attempt_id) DO UPDATE SET
            messages_json = excluded.messages_json,
            turns_json = excluded.turns_json,
            updated = strftime('%Y-%m-%dT%H:%M:%fZ','now')
    """, (json.dumps(messages, ensure_ascii=False), json.dumps(turns, ensure_ascii=False), attempt_id))


def _project_attempt(db: sqlite3.Connection, project_id: int, attempt_id: int) -> sqlite3.Row:
    projects.get(db, project_id)
    row = db.execute("""
        SELECT a.id, a.state FROM review_attempts a
        JOIN report_results rr ON rr.id = a.result_id
        JOIN reports r ON r.id = rr.report_id
        WHERE a.id = ? AND r.project_id = ?
    """, (attempt_id, project_id)).fetchone()
    if row is None:
        raise HTTPException(404, "Review attempt unavailable.")
    return row


def list_page(db: sqlite3.Connection, project_id: int, before: int | None = None) -> dict[str, Any]:
    projects.get(db, project_id)
    rows = db.execute("""
        SELECT t.attempt_id, t.updated, t.prompt_version,
               length(CAST(t.messages_json AS BLOB)) AS size_bytes,
               json_array_length(t.messages_json) AS message_count,
               a.result_id, a.provider, a.model, a.state, a.queued AS created,
               rr.report_id, rr.rule, rr.path, rr.start_line
        FROM review_transcripts t
        JOIN review_attempts a ON a.id = t.attempt_id
        JOIN report_results rr ON rr.id = a.result_id
        JOIN reports r ON r.id = rr.report_id
        WHERE r.project_id = ? AND (? IS NULL OR t.attempt_id < ?)
        ORDER BY t.attempt_id DESC
        LIMIT ?
    """, (project_id, before, before, PAGE_SIZE + 1)).fetchall()
    return {
        "transcripts": [dict(row) for row in rows[:PAGE_SIZE]],
        "more": len(rows) > PAGE_SIZE,
    }


def read(db: sqlite3.Connection, project_id: int, attempt_id: int) -> dict[str, Any]:
    attempt = _project_attempt(db, project_id, attempt_id)
    row = db.execute("SELECT * FROM review_transcripts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "No transcript is stored for this review attempt.")
    return {
        "attempt_id": attempt_id,
        "state": attempt["state"],
        "prompt_version": row["prompt_version"],
        "prompt_digest": row["prompt_digest"],
        "messages": json.loads(row["messages_json"]),
        "turns": json.loads(row["turns_json"]),
        "updated": row["updated"],
    }


def delete(db: sqlite3.Connection, project_id: int, attempt_id: int) -> None:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    attempt = _project_attempt(db, project_id, attempt_id)
    if attempt["state"] not in FINAL_STATES:
        raise HTTPException(409, "Cancel or finish this review before deleting its transcript.")
    if not db.execute("DELETE FROM review_transcripts WHERE attempt_id = ?", (attempt_id,)).rowcount:
        raise HTTPException(404, "No transcript is stored for this review attempt.")
