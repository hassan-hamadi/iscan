"""Manual evidence belongs to a saved result. A check compares two supplied strings."""

import hashlib
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints, field_validator

from .reports import require_result


class Quotation(BaseModel, extra="forbid"):
    quote: str = Field(min_length=1, max_length=4096)

    @field_validator("quote", "text", check_fields=False)
    @classmethod
    def normalize(cls, value: str):
        if not value.strip() or "\x00" in value:
            raise ValueError("Enter nonempty text.")
        return value.replace("\r\n", "\n").replace("\r", "\n")


class Evidence(Quotation):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    text: str = Field(min_length=1, max_length=65536)


def initialize(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS manual_evidence (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result_id INTEGER NOT NULL REFERENCES report_results(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            text TEXT NOT NULL,
            digest TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS evidence_result ON manual_evidence(result_id)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS quote_checks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            evidence_id INTEGER NOT NULL REFERENCES manual_evidence(id) ON DELETE CASCADE,
            quote TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued'
                CHECK(state IN ('queued', 'running', 'matched', 'unmatched', 'failed')),
            queued TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            started TEXT,
            finished TEXT,
            start_line INTEGER,
            end_line INTEGER,
            error TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS checks_evidence ON quote_checks(evidence_id)")
    db.execute("CREATE INDEX IF NOT EXISTS checks_queue ON quote_checks(id) WHERE state = 'queued'")
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_quote_check
        ON quote_checks(evidence_id) WHERE state IN ('queued', 'running')
    """)


def summary(db, project_id, report_id):
    if not db.execute("SELECT 1 FROM reports WHERE id = ? AND project_id = ?", (report_id, project_id)).fetchone():
        raise HTTPException(404, "Saved report unavailable.")
    rows = db.execute("""
        SELECT e.result_id, count(*) AS total,
               sum(c.state IN ('running','queued')) AS pending,
               sum(c.state IN ('failed','unmatched')) AS attention
        FROM report_results rr JOIN manual_evidence e ON e.result_id = rr.id
        JOIN quote_checks c ON c.id = (SELECT max(id) FROM quote_checks WHERE evidence_id = e.id)
        WHERE rr.report_id = ?
        GROUP BY e.result_id
    """, (report_id,))
    return {r["result_id"]: dict(r) for r in rows}


def recent(db, project_id):
    rows = db.execute("""
        SELECT c.id, e.title, c.state, c.start_line, c.end_line, c.queued,
               r.name AS report, r.id AS report_id, rr.id AS result_id
        FROM quote_checks c JOIN manual_evidence e ON e.id = c.evidence_id
        JOIN report_results rr ON rr.id = e.result_id JOIN reports r ON r.id = rr.report_id
        WHERE r.project_id = ? ORDER BY c.id DESC LIMIT 10
    """, (project_id,))
    return [dict(r) for r in rows]


def list_items(db, project_id, result_id):
    db.execute("BEGIN")
    require_result(db, project_id, result_id)
    items = {r["id"]: {**r, "checks": []} for r in db.execute("""
        SELECT id, title, text, digest, created FROM manual_evidence WHERE result_id = ? ORDER BY id DESC
    """, (result_id,))}
    for row in db.execute("""
        SELECT c.* FROM quote_checks c JOIN manual_evidence e ON e.id = c.evidence_id
        WHERE e.result_id = ? ORDER BY c.id DESC
    """, (result_id,)):
        items[row["evidence_id"]]["checks"].append(dict(row))
    return list(items.values())


def add(db, project_id, result_id, item: Evidence):
    db.execute("BEGIN IMMEDIATE")
    require_result(db, project_id, result_id)
    digest = hashlib.sha256(item.text.encode()).hexdigest()
    item_id = db.execute("""
        INSERT INTO manual_evidence(result_id, title, text, digest) VALUES (?, ?, ?, ?)
    """, (result_id, item.title, item.text, digest)).lastrowid
    return _enqueue(db, item_id, item.quote)


def _enqueue(db, item_id, quote):
    check = db.execute("""
        INSERT INTO quote_checks(evidence_id, quote) VALUES (?, ?) ON CONFLICT DO NOTHING
    """, (item_id, quote))
    if not check.rowcount:
        raise HTTPException(409, "A check is already in progress for this source.")
    return {"id": item_id, "check_id": check.lastrowid}


def retry(db, project_id, result_id, item_id, data: Quotation):
    db.execute("BEGIN IMMEDIATE")
    require_result(db, project_id, result_id)
    if not db.execute("SELECT 1 FROM manual_evidence WHERE id = ? AND result_id = ?",
                      (item_id, result_id)).fetchone():
        raise HTTPException(404, "Evidence unavailable.")
    return _enqueue(db, item_id, data.quote)


def remove(db, project_id, result_id, item_id):
    db.execute("BEGIN IMMEDIATE")
    require_result(db, project_id, result_id)
    if not db.execute("DELETE FROM manual_evidence WHERE id = ? AND result_id = ?",
                      (item_id, result_id)).rowcount:
        raise HTTPException(404, "Evidence unavailable.")


def match_quote(text, quote):
    start = text.find(quote)
    if start < 0:
        return "unmatched", None, None
    first = text.count("\n", 0, start) + 1
    return "matched", first, first + quote.removesuffix("\n").count("\n")
