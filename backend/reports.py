"""SQLite archive for user-supplied report snapshots."""

from collections.abc import Iterable
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, PositiveInt, StringConstraints, model_validator

from . import checkout

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
Hint = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
TriageStatus = Literal["untriaged", "matches_policy", "conflicts_with_policy", "open_question"]


class TriageInput(BaseModel):
    status: TriageStatus
    note: str = Field(default="", max_length=4096)

    @model_validator(mode="after")
    def clean_note(self):
        self.note = self.note.strip()
        return self


class RuleMetadata(BaseModel):
    iscan_role: Label | None = None
    stack: Label | None = None
    surface: Label | None = None
    check_hints: list[Hint] = Field(default_factory=list, max_length=20)
    category: Label | None = None
    cwe: list[Reference] = Field(default_factory=list, max_length=20)
    owasp: list[Reference] = Field(default_factory=list, max_length=20)

    def is_empty(self) -> bool:
        return not self.model_dump(exclude_defaults=True)


class Result(BaseModel):
    rule: Name
    message: str
    severity: str
    path: Name
    start: PositiveInt
    end: PositiveInt
    start_col: PositiveInt | None = None
    end_col: PositiveInt | None = None
    source: str | None = Field(max_length=65536)
    source_start: PositiveInt | None = None
    source_end: PositiveInt | None = None
    unavailable: str | None
    origin: Literal["report"] | None = None
    metadata: RuleMetadata | None = None

    @model_validator(mode="after")
    def check_range(self):
        if self.end < self.start:
            raise ValueError("Invalid line range")
        if (self.start_col is None) != (self.end_col is None):
            raise ValueError("Column bounds must include both start and end")
        if self.start_col is not None and self.start == self.end and self.end_col < self.start_col:
            raise ValueError("Invalid column range")
        if self.metadata is not None and self.metadata.is_empty():
            self.metadata = None
        if (self.source_start is None) != (self.source_end is None):
            raise ValueError("Excerpt bounds must include both start and end")
        if self.source is None:
            if self.origin or self.source_start is not None or not self.unavailable:
                raise ValueError("Missing source status")
            return self
        if self.unavailable:
            raise ValueError("Excerpt does not match the line range")
        excerpt_start = self.source_start if self.source_start is not None else self.start
        excerpt_end = self.source_end if self.source_end is not None else self.end
        if excerpt_start > self.start or excerpt_end < self.end:
            raise ValueError("Excerpt bounds must contain the reported line range")
        if self.source.count("\n") != excerpt_end - excerpt_start:
            raise ValueError("Excerpt does not match the line range")
        # Omit redundant bounds so exact-range imports keep a single canonical digest.
        if self.source_start == self.start and self.source_end == self.end:
            self.source_start = None
            self.source_end = None
        return self


class Report(BaseModel):
    name: Name
    checkout: str = Field(max_length=4096)
    revision: str = Field(max_length=256)
    errors: int = Field(ge=0)
    results: list[Result]


class ReportImport(Report):
    checkout_path: str | None = Field(default=None, max_length=4096)
    path_prefix: str = Field(default="", max_length=4096)


def prepare_import(payload: ReportImport, project_root: str | None = None) -> Report:
    if not payload.checkout_path or not payload.checkout_path.strip():
        return Report(
            name=payload.name,
            checkout=payload.checkout,
            revision=payload.revision,
            errors=payload.errors,
            results=payload.results,
        )

    root = checkout.resolve_root(payload.checkout_path)
    if project_root and str(root) != project_root:
        raise HTTPException(400, "Use the connected checkout or change it in Settings.")
    file_cache: dict[Path, list[str] | str] = {}
    remaining = checkout.MAX_SNAPSHOT_UNITS
    enriched: list[Result] = []

    for item in payload.results:
        base = item.model_dump(exclude={"source", "source_start", "source_end", "unavailable", "origin"})
        resolved, reason = checkout.resolve_repo_file(root, item.path, payload.path_prefix)
        source: str | None = None
        source_start: int | None = None
        source_end: int | None = None

        if resolved is not None:
            if resolved not in file_cache:
                file_cache[resolved] = checkout.read_repo_lines(resolved)
            lines = file_cache[resolved]
            if isinstance(lines, str):
                reason = lines
            else:
                source, source_start, source_end, reason, remaining = checkout.extract_excerpt(
                    lines, item.start, item.end, remaining,
                )

        if reason is None and source is not None:
            enriched.append(Result(
                **base,
                source=source,
                source_start=source_start,
                source_end=source_end,
                unavailable=None,
                origin=None,
            ))
            continue

        # Fall back to an embedded Semgrep excerpt when the local file cannot supply one.
        if item.origin == "report" and item.source is not None:
            units = len(item.source.encode("utf-16-le")) // 2
            if units <= remaining:
                remaining -= units
                enriched.append(item)
                continue
            reason = "This excerpt exceeds the local snapshot limit."

        enriched.append(Result(
            **base,
            source=None,
            source_start=None,
            source_end=None,
            unavailable=reason or "File missing from the selected checkout.",
            origin=None,
        ))

    return Report(
        name=payload.name,
        checkout=root.name,
        revision=payload.revision,
        errors=payload.errors,
        results=enriched,
    )


def initialize(db: sqlite3.Connection):
    # Rebuild the linked tables together so existing IDs and notes survive the upgrade.
    tables = ["reports", "report_results", "result_triage"]
    existing = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'"))
    upgrade = "reports" in existing and "project_id" not in existing["reports"]
    if upgrade:
        # Retain high-water marks even when the most recent IDs were deleted.
        sequences = dict(db.execute("SELECT name, seq FROM sqlite_sequence"))
        for name in tables:
            if name in existing:
                db.execute(f"ALTER TABLE {name} RENAME TO old_{name}")

    db.execute("""
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            project_id INTEGER NOT NULL REFERENCES projects(id),
            digest TEXT NOT NULL,
            name TEXT NOT NULL,
            checkout TEXT NOT NULL,
            revision TEXT NOT NULL,
            errors INTEGER NOT NULL,
            count INTEGER NOT NULL,
            results TEXT NOT NULL DEFAULT '[]',
            scanned_commit TEXT,
            UNIQUE(project_id, digest)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS report_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            rule TEXT NOT NULL,
            message TEXT NOT NULL,
            severity TEXT NOT NULL,
            path TEXT NOT NULL,
            start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            start_col INTEGER,
            end_col INTEGER,
            source TEXT,
            source_start INTEGER,
            source_end INTEGER,
            unavailable TEXT,
            origin TEXT,
            metadata TEXT,
            stale_state TEXT,
            UNIQUE(report_id, position)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS result_triage (
            result_id INTEGER PRIMARY KEY REFERENCES report_results(id) ON DELETE CASCADE,
            status TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            updated TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
    """)
    if upgrade:
        for name in tables:
            if name not in existing:
                continue
            if name == "reports":
                db.execute("""
                    INSERT INTO reports(id, project_id, created, digest, name, checkout, revision, errors, count, results)
                    SELECT id, 1, created, digest, name, checkout, revision, errors, count, results FROM old_reports
                """)
            else:
                new_columns = {row[1] for row in db.execute(f"PRAGMA table_info({name})")}
                shared = ", ".join(
                    row[1] for row in db.execute(f"PRAGMA table_info(old_{name})") if row[1] in new_columns
                )
                db.execute(f"INSERT INTO {name}({shared}) SELECT {shared} FROM old_{name}")
            if name in sequences:
                db.execute("UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = ?", (sequences[name], name))
        for name in reversed(tables):
            if name in existing:
                db.execute(f"DROP TABLE old_{name}")

    # One-time backfill for snapshots stored before report_results existed.
    legacy = db.execute("""
        SELECT r.id, r.results
        FROM reports r
        WHERE r.count > 0
          AND r.results != '[]'
          AND NOT EXISTS (SELECT 1 FROM report_results rr WHERE rr.report_id = r.id)
    """).fetchall()
    for row in legacy:
        _insert_results(db, row["id"], json.loads(row["results"]))
        db.execute("UPDATE reports SET results = '[]' WHERE id = ?", (row["id"],))

    # The git commit the checkout was at when the report was imported or scanned, and each result's
    # stale-excerpt state. Both are added in place so existing rows keep their IDs.
    for table, column in (("reports", "scanned_commit TEXT"), ("report_results", "stale_state TEXT")):
        if column.split()[0] not in [row[1] for row in db.execute(f"PRAGMA table_info({table})")]:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")


SUMMARY = "id, created, name, checkout, revision, errors, count, scanned_commit"
RESULT_SELECT = """
    SELECT
        rr.id, rr.report_id, rr.rule, rr.message, rr.severity, rr.path,
        rr.start_line AS start, rr.end_line AS end, rr.start_col, rr.end_col,
        rr.source, rr.source_start, rr.source_end, rr.unavailable, rr.origin, rr.metadata, rr.stale_state,
        rt.status AS triage_status, rt.note AS triage_note, rt.updated AS triage_updated
    FROM report_results rr
    LEFT JOIN result_triage rt ON rt.result_id = rr.id
"""


def _insert_results(db: sqlite3.Connection, report_id: int, items: Iterable[dict]):
    def rows():
        for position, item in enumerate(items):
            metadata = item.get("metadata")
            yield (
                report_id, position, item["rule"], item.get("message", ""),
                item.get("severity", ""), item["path"], item["start"], item["end"],
                item.get("start_col"), item.get("end_col"), item.get("source"),
                item.get("source_start"), item.get("source_end"), item.get("unavailable"),
                item.get("origin"), json.dumps(metadata) if metadata else None,
            )

    db.executemany("""
        INSERT INTO report_results(
            report_id, position, rule, message, severity, path, start_line, end_line,
            start_col, end_col, source, source_start, source_end, unavailable, origin, metadata
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, rows())


def _serialize_result(row: sqlite3.Row) -> dict:
    required = ("id", "rule", "message", "severity", "path", "start", "end", "source", "unavailable")
    item = {key: row[key] for key in required}
    for key in ("start_col", "end_col", "source_start", "source_end", "origin", "stale_state"):
        if row[key] is not None:
            item[key] = row[key]
    if row["metadata"] is not None:
        item["metadata"] = json.loads(row["metadata"])
    if row["triage_status"] is not None:
        item["triage"] = {
            "status": row["triage_status"],
            "note": row["triage_note"],
            "updated": row["triage_updated"],
        }
    return item


def summaries(db, project_id):
    return [dict(row) for row in db.execute(
        f"SELECT {SUMMARY} FROM reports WHERE project_id = ? ORDER BY id DESC", (project_id,),
    )]


def read(db, project_id, report_id):
    row = db.execute(f"SELECT {SUMMARY} FROM reports WHERE id = ? AND project_id = ?",
                     (report_id, project_id)).fetchone()
    if row is None:
        raise HTTPException(404, "Saved report unavailable.")
    rows = db.execute(
        f"{RESULT_SELECT} WHERE rr.report_id = ? ORDER BY rr.position ASC",
        (report_id,),
    )
    return {**row, "results": [_serialize_result(item) for item in rows]}


def read_result(db, project_id, result_id):
    row = db.execute(
        f"{RESULT_SELECT} JOIN reports r ON r.id = rr.report_id WHERE rr.id = ? AND r.project_id = ?",
        (result_id, project_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Saved result unavailable.")
    return {**_serialize_result(row), "report_id": row["report_id"]}


def require_result(db, project_id, result_id):
    exists = db.execute("""
        SELECT 1 FROM report_results rr JOIN reports r ON r.id = rr.report_id
        WHERE rr.id = ? AND r.project_id = ?
    """, (result_id, project_id)).fetchone()
    if exists is None:
        raise HTTPException(404, "Saved result unavailable.")


def save_triage(db: sqlite3.Connection, project_id: int, result_id: int, triage: TriageInput):
    db.execute("BEGIN IMMEDIATE")
    require_result(db, project_id, result_id)
    if triage.status == "untriaged" and not triage.note:
        db.execute("DELETE FROM result_triage WHERE result_id = ?", (result_id,))
        return {"triage": None}
    db.execute("""
        INSERT INTO result_triage(result_id, status, note, updated)
        VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        ON CONFLICT(result_id) DO UPDATE SET
            status = excluded.status,
            note = excluded.note,
            updated = excluded.updated
    """, (result_id, triage.status, triage.note))
    row = db.execute(
        "SELECT status, note, updated FROM result_triage WHERE result_id = ?",
        (result_id,),
    ).fetchone()
    return {"triage": dict(row)}


def remove(db, project_id, report_id):
    deleted = db.execute("DELETE FROM reports WHERE id = ? AND project_id = ?", (report_id, project_id)).rowcount
    if deleted == 0:
        raise HTTPException(404, "Saved report unavailable.")


def save(db, project_id, report: Report):
    # A retry of the same snapshot should reopen the original import.
    digest = hashlib.sha256(report.model_dump_json(exclude_defaults=True).encode()).hexdigest()
    cursor = db.execute("""
        INSERT INTO reports(project_id, digest, name, checkout, revision, errors, count, results)
        VALUES (?, ?, ?, ?, ?, ?, ?, '[]') ON CONFLICT(project_id, digest) DO NOTHING
    """, (project_id, digest, report.name, report.checkout, report.revision, report.errors, len(report.results)))
    if cursor.rowcount == 1:
        report_id = cursor.lastrowid
        _insert_results(db, report_id, (item.model_dump(exclude_defaults=True) for item in report.results))
        return report_id
    return db.execute("SELECT id FROM reports WHERE project_id = ? AND digest = ?", (project_id, digest)).fetchone()["id"]
