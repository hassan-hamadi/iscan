"""Project- and revision-scoped SQLite knowledge store with FTS5 search, versioning, and deletion scrubbing."""

import hashlib
import json
from pathlib import PurePosixPath
import re
import sqlite3
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StringConstraints

from . import projects, reports

EntryType = Literal["code_observation", "access_policy", "assumption", "question", "evidence_reference"]
ENTRY_TYPES = ("code_observation", "access_policy", "assumption", "question", "evidence_reference")
LinkRelation = Literal["answers", "promoted_from", "supports", "depends_on", "affects_result", "derived_from"]

TitleText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
BodyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16000)]
ScopeText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=256)]
ShortMeta = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]

TOKEN_RE = re.compile(r"[A-Za-z0-9_]{3,}")
SEARCH_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
STOP_WORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "only", "must",
    "verify", "check", "whether", "iscan", "django", "laravel", "info", "php", "src",
    "app", "http", "controllers", "controller", "views", "models", "routes", "urls",
    "object", "lookup", "route", "file", "line", "lines", "code", "user", "users",
}


class KnowledgeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entry_type: EntryType
    title: TitleText
    body: BodyText
    scope: ScopeText = ""
    revision: Annotated[str, StringConstraints(strip_whitespace=True, max_length=256)] = ""
    file_path: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1024)] = ""
    start_line: PositiveInt | None = None
    end_line: PositiveInt | None = None
    citation: ShortMeta = ""
    basis: ShortMeta = ""
    result_id: PositiveInt | None = None


class KnowledgeEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: TitleText
    body: BodyText
    scope: ScopeText = ""
    citation: ShortMeta = ""
    basis: ShortMeta = ""


class PromoteAssumptionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: TitleText
    body: BodyText
    scope: ScopeText = ""
    citation: ShortMeta = "Confirmed by reviewer"


class AnswerQuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy: BodyText
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)] = ""
    scope: ScopeText | None = None
    citation: ShortMeta = ""
    evidence_title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)] = ""
    evidence_text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=16000)] = ""


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            entry_type TEXT NOT NULL CHECK(entry_type IN (
                'code_observation', 'access_policy', 'assumption', 'question', 'evidence_reference'
            )),
            origin TEXT NOT NULL DEFAULT 'human' CHECK(origin IN ('human', 'model')),
            status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'open', 'answered')),
            scope TEXT NOT NULL DEFAULT '',
            revision TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL DEFAULT '',
            start_line INTEGER,
            end_line INTEGER,
            content_hash TEXT,
            current_version INTEGER NOT NULL DEFAULT 1,
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS knowledge_project_type ON knowledge_entries(project_id, entry_type, status)")
    db.execute("CREATE INDEX IF NOT EXISTS knowledge_project_scope ON knowledge_entries(project_id, scope)")

    db.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id INTEGER NOT NULL REFERENCES knowledge_entries(id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT '',
            citation TEXT NOT NULL DEFAULT '',
            basis TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            UNIQUE(entry_id, version)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS knowledge_versions_entry ON knowledge_versions(entry_id, version)")

    db.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
            entry_id UNINDEXED,
            project_id UNINDEXED,
            entry_type UNINDEXED,
            title,
            body,
            scope,
            file_path,
            citation
        )
    """)

    db.execute("""
        CREATE TABLE IF NOT EXISTS knowledge_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            source_entry_id INTEGER NOT NULL REFERENCES knowledge_entries(id) ON DELETE CASCADE,
            target_entry_id INTEGER REFERENCES knowledge_entries(id) ON DELETE CASCADE,
            result_id INTEGER REFERENCES report_results(id) ON DELETE CASCADE,
            relation TEXT NOT NULL CHECK(relation IN (
                'answers', 'promoted_from', 'supports', 'depends_on', 'affects_result', 'derived_from'
            )),
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            CHECK((target_entry_id IS NOT NULL) != (result_id IS NOT NULL))
        )
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS knowledge_link_entry_uniq
        ON knowledge_links(source_entry_id, target_entry_id, relation)
        WHERE target_entry_id IS NOT NULL
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS knowledge_link_result_uniq
        ON knowledge_links(source_entry_id, result_id, relation)
        WHERE result_id IS NOT NULL
    """)
    db.execute("CREATE INDEX IF NOT EXISTS knowledge_links_result ON knowledge_links(result_id)")
    db.execute("CREATE INDEX IF NOT EXISTS knowledge_links_target ON knowledge_links(target_entry_id)")

    db.execute("""
        CREATE TABLE IF NOT EXISTS attempt_knowledge_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id INTEGER NOT NULL REFERENCES review_attempts(id) ON DELETE CASCADE,
            entry_id INTEGER REFERENCES knowledge_entries(id) ON DELETE SET NULL,
            entry_ref_id INTEGER NOT NULL,
            version_id INTEGER REFERENCES knowledge_versions(id) ON DELETE SET NULL,
            version_number INTEGER NOT NULL,
            entry_type TEXT NOT NULL,
            relation TEXT NOT NULL CHECK(relation IN (
                'used_policy', 'used_observation', 'used_assumption',
                'produced_observation', 'produced_assumption', 'opened_question', 'cited_evidence'
            )),
            source_removed INTEGER NOT NULL DEFAULT 0,
            removed_at TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS attempt_knowledge_attempt ON attempt_knowledge_links(attempt_id, id)")
    db.execute("CREATE INDEX IF NOT EXISTS attempt_knowledge_entry ON attempt_knowledge_links(entry_id)")

    db.execute("""
        CREATE TABLE IF NOT EXISTS context_cache (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            result_id INTEGER NOT NULL REFERENCES report_results(id) ON DELETE CASCADE,
            revision TEXT NOT NULL,
            knowledge_digest TEXT NOT NULL,
            context_json TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            UNIQUE(project_id, result_id, revision, knowledge_digest)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS context_cache_project ON context_cache(project_id)")


# Bump when assemble_context's selection rules change, so cached contexts built under old rules are not reused.
CONTEXT_RULES_VERSION = 2


def normalize_scope(scope: str) -> str:
    return re.sub(r"\s+", " ", scope.strip().replace("\\", "/")).strip("/")


def derive_finding_scope(finding: dict[str, Any]) -> str:
    """Derive a stable resource/module scope so findings in the same area share one question."""
    raw_path = str(finding.get("path", "")).replace("\\", "/").strip()
    parts = [p for p in PurePosixPath(raw_path).parts if p not in ("", ".", "/")]
    if not parts:
        return "project"
    stem = PurePosixPath(parts[-1]).stem
    # Prefer meaningful controller/resource name (e.g. DocumentController -> document) or top app directory.
    cleaned_stem = re.sub(r"(Controller|ViewSet|View|Views|Policy|Model|Service|Handler)$", "", stem, flags=re.IGNORECASE)
    if cleaned_stem and cleaned_stem.lower() not in ("views", "api", "urls", "models", "index", "routes", "web"):
        return cleaned_stem.lower()
    for part in parts[:-1]:
        low = part.lower()
        if low not in ("app", "src", "http", "controllers", "models", "policies", "routes", "api", "services"):
            return low
    return stem.lower() or "project"


def _fts_sync(
    db: sqlite3.Connection,
    *,
    entry_id: int,
    project_id: int,
    entry_type: str,
    title: str,
    body: str,
    scope: str,
    file_path: str,
    citation: str,
) -> None:
    db.execute("DELETE FROM knowledge_fts WHERE entry_id = ?", (entry_id,))
    db.execute("""
        INSERT INTO knowledge_fts(entry_id, project_id, entry_type, title, body, scope, file_path, citation)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (entry_id, project_id, entry_type, title, body, scope, file_path, citation))


def _fts_query(raw: str, *, min_len: int = 3) -> str | None:
    pattern = TOKEN_RE if min_len >= 3 else SEARCH_TOKEN_RE
    tokens = []
    seen = set()
    for match in pattern.findall(raw.lower()):
        if len(match) < min_len:
            continue
        if match not in seen:
            seen.add(match)
            tokens.append(f'"{match}"')
        if len(tokens) >= 12:
            break
    return " OR ".join(tokens) if tokens else None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def invalidate_project_cache(db: sqlite3.Connection, project_id: int) -> None:
    db.execute("DELETE FROM context_cache WHERE project_id = ?", (project_id,))


def _project_knowledge_digest(db: sqlite3.Connection, project_id: int) -> str:
    rows = db.execute("""
        SELECT id, entry_type, status, current_version, scope, revision
        FROM knowledge_entries
        WHERE project_id = ?
        ORDER BY id ASC
    """, (project_id,)).fetchall()
    payload = [CONTEXT_RULES_VERSION, [tuple(row) for row in rows]]
    return hashlib.sha256(json.dumps(payload).encode("utf-8")).hexdigest()


def add_link(
    db: sqlite3.Connection,
    project_id: int,
    source_entry_id: int,
    relation: LinkRelation,
    *,
    target_entry_id: int | None = None,
    result_id: int | None = None,
) -> None:
    db.execute("""
        INSERT OR IGNORE INTO knowledge_links(project_id, source_entry_id, target_entry_id, result_id, relation)
        VALUES (?, ?, ?, ?, ?)
    """, (project_id, source_entry_id, target_entry_id, result_id, relation))


def create_entry(
    db: sqlite3.Connection,
    project_id: int,
    *,
    entry_type: EntryType,
    origin: Literal["human", "model"],
    title: str,
    body: str,
    scope: str = "",
    revision: str = "",
    file_path: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    content_hash: str | None = None,
    citation: str = "",
    basis: str = "",
    status: Literal["active", "open", "answered"] | None = None,
    result_id: int | None = None,
) -> dict[str, Any]:
    if start_line is not None and end_line is not None and end_line < start_line:
        raise HTTPException(422, "end_line must be greater than or equal to start_line.")
    if result_id is not None:
        reports.require_result(db, project_id, result_id)
    if entry_type == "access_policy":
        origin = "human"
    resolved_status = status or ("open" if entry_type == "question" else "active")
    clean_scope = normalize_scope(scope)
    clean_path = file_path.strip().replace("\\", "/")

    entry_id = db.execute("""
        INSERT INTO knowledge_entries(
            project_id, entry_type, origin, status, scope, revision,
            file_path, start_line, end_line, content_hash, current_version
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
    """, (
        project_id, entry_type, origin, resolved_status, clean_scope, revision.strip(),
        clean_path, start_line, end_line, content_hash,
    )).lastrowid

    version_id = db.execute("""
        INSERT INTO knowledge_versions(entry_id, version, title, body, scope, citation, basis)
        VALUES (?, 1, ?, ?, ?, ?, ?)
    """, (entry_id, title.strip(), body.strip(), clean_scope, citation.strip(), basis.strip())).lastrowid

    _fts_sync(
        db,
        entry_id=entry_id,
        project_id=project_id,
        entry_type=entry_type,
        title=title.strip(),
        body=body.strip(),
        scope=clean_scope,
        file_path=clean_path,
        citation=citation.strip(),
    )
    if result_id is not None:
        add_link(db, project_id, entry_id, "affects_result", result_id=result_id)
    invalidate_project_cache(db, project_id)
    return {"id": entry_id, "version_id": version_id, "version": 1}


def _require_entry(db: sqlite3.Connection, project_id: int, entry_id: int) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM knowledge_entries WHERE id = ? AND project_id = ?",
        (entry_id, project_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Knowledge entry unavailable.")
    return row


def _current_version_row(db: sqlite3.Connection, entry_id: int, version: int) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM knowledge_versions WHERE entry_id = ? AND version = ?",
        (entry_id, version),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Knowledge version unavailable.")
    return row


def _serialize_summary_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "entry_type": row["entry_type"],
        "origin": row["origin"],
        "status": row["status"],
        "scope": row["scope"],
        "revision": row["revision"],
        "file_path": row["file_path"],
        "start_line": row["start_line"],
        "end_line": row["end_line"],
        "content_hash": row["content_hash"],
        "current_version": row["current_version"],
        "version_id": row["version_id"],
        "title": row["title"],
        "body": row["body"],
        "citation": row["citation"],
        "basis": row["basis"],
        "created": row["created"],
        "updated": row["updated"],
    }


def list_entries(
    db: sqlite3.Connection,
    project_id: int,
    *,
    query: str = "",
    entry_type: str = "",
    status: str = "",
    scope: str = "",
) -> dict[str, Any]:
    projects.get(db, project_id)
    counts = {t: 0 for t in ENTRY_TYPES}
    for row in db.execute(
        "SELECT entry_type, count(*) AS c FROM knowledge_entries WHERE project_id = ? GROUP BY entry_type",
        (project_id,),
    ):
        counts[row["entry_type"]] = row["c"]
    counts["total"] = sum(counts.values())

    params: list[Any] = [project_id]
    where = ["e.project_id = ?"]
    if entry_type and entry_type in ENTRY_TYPES:
        where.append("e.entry_type = ?")
        params.append(entry_type)
    if status in ("active", "open", "answered"):
        where.append("e.status = ?")
        params.append(status)
    if scope.strip():
        where.append("lower(e.scope) LIKE ?")
        params.append(f"%{scope.strip().lower()}%")

    raw_query = query.strip()
    fts = _fts_query(raw_query, min_len=1) if raw_query else None
    if fts:
        rows = db.execute(f"""
            SELECT e.*, v.id AS version_id, v.title, v.body, v.citation, v.basis
            FROM knowledge_fts f
            JOIN knowledge_entries e ON e.id = f.entry_id
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE f.project_id = ? AND knowledge_fts MATCH ? AND {' AND '.join(where)}
            ORDER BY bm25(knowledge_fts), e.id DESC
            LIMIT 200
        """, [project_id, fts, *params]).fetchall()
    else:
        if raw_query:
            like = f"%{_escape_like(raw_query.lower())}%"
            where.append(
                "(lower(v.title) LIKE ? ESCAPE '\\' OR lower(v.body) LIKE ? ESCAPE '\\' "
                "OR lower(e.scope) LIKE ? ESCAPE '\\' OR lower(e.file_path) LIKE ? ESCAPE '\\' "
                "OR lower(v.citation) LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like, like, like])
        rows = db.execute(f"""
            SELECT e.*, v.id AS version_id, v.title, v.body, v.citation, v.basis
            FROM knowledge_entries e
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE {' AND '.join(where)}
            ORDER BY e.updated DESC, e.id DESC
            LIMIT 200
        """, params).fetchall()

    return {"counts": counts, "entries": [_serialize_summary_row(r) for r in rows]}


def get_entry_detail(db: sqlite3.Connection, project_id: int, entry_id: int) -> dict[str, Any]:
    projects.get(db, project_id)
    entry = _require_entry(db, project_id, entry_id)
    versions = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM knowledge_versions WHERE entry_id = ? ORDER BY version DESC",
            (entry_id,),
        ).fetchall()
    ]
    latest = versions[0]

    outgoing = [
        dict(r)
        for r in db.execute("""
            SELECT l.id, l.relation, l.target_entry_id AS entry_id, e.entry_type, e.status, e.current_version,
                   v.title, e.scope
            FROM knowledge_links l
            JOIN knowledge_entries e ON e.id = l.target_entry_id
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE l.source_entry_id = ? AND l.target_entry_id IS NOT NULL
            ORDER BY l.id DESC
        """, (entry_id,)).fetchall()
    ]
    incoming = [
        dict(r)
        for r in db.execute("""
            SELECT l.id, l.relation, l.source_entry_id AS entry_id, e.entry_type, e.status, e.current_version,
                   v.title, e.scope
            FROM knowledge_links l
            JOIN knowledge_entries e ON e.id = l.source_entry_id
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE l.target_entry_id = ?
            ORDER BY l.id DESC
        """, (entry_id,)).fetchall()
    ]
    affected_results = [
        dict(r)
        for r in db.execute("""
            SELECT DISTINCT rr.id AS result_id, rr.report_id, rr.rule, rr.path, rr.start_line AS start,
                   r.name AS report_name
            FROM knowledge_links l
            JOIN report_results rr ON rr.id = l.result_id
            JOIN reports r ON r.id = rr.report_id
            WHERE l.source_entry_id = ? AND l.result_id IS NOT NULL
            ORDER BY rr.id DESC
        """, (entry_id,)).fetchall()
    ]
    dependent_attempts = [
        {
            **dict(r),
            "needs_recheck": (
                r["version_number"] < entry["current_version"]
                or (r["relation"] == "opened_question" and entry["status"] == "answered")
            ),
        }
        for r in db.execute("""
            SELECT akl.attempt_id, akl.version_number, akl.relation,
                   a.result_id, a.state, a.final_outcome, a.finished,
                   rr.report_id, rr.rule, rr.path, rr.start_line AS start
            FROM attempt_knowledge_links akl
            JOIN review_attempts a ON a.id = akl.attempt_id
            JOIN report_results rr ON rr.id = a.result_id
            WHERE akl.entry_id = ?
            ORDER BY akl.attempt_id DESC
        """, (entry_id,)).fetchall()
    ]
    return {
        "id": entry["id"],
        "project_id": entry["project_id"],
        "entry_type": entry["entry_type"],
        "origin": entry["origin"],
        "status": entry["status"],
        "scope": entry["scope"],
        "revision": entry["revision"],
        "file_path": entry["file_path"],
        "start_line": entry["start_line"],
        "end_line": entry["end_line"],
        "content_hash": entry["content_hash"],
        "current_version": entry["current_version"],
        "version_id": latest["id"],
        "title": latest["title"],
        "body": latest["body"],
        "citation": latest["citation"],
        "basis": latest["basis"],
        "created": entry["created"],
        "updated": entry["updated"],
        "versions": versions,
        "outgoing_links": outgoing,
        "incoming_links": incoming,
        "affected_results": affected_results,
        "dependent_attempts": dependent_attempts,
    }


def edit_entry(db: sqlite3.Connection, project_id: int, entry_id: int, data: KnowledgeEdit) -> dict[str, Any]:
    db.execute("BEGIN IMMEDIATE")
    entry = _require_entry(db, project_id, entry_id)
    next_version = int(entry["current_version"]) + 1
    clean_scope = normalize_scope(data.scope)
    db.execute("""
        INSERT INTO knowledge_versions(entry_id, version, title, body, scope, citation, basis)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (entry_id, next_version, data.title, data.body, clean_scope, data.citation, data.basis))
    db.execute("""
        UPDATE knowledge_entries
        SET current_version = ?, scope = ?, updated = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE id = ?
    """, (next_version, clean_scope, entry_id))
    _fts_sync(
        db,
        entry_id=entry_id,
        project_id=project_id,
        entry_type=entry["entry_type"],
        title=data.title,
        body=data.body,
        scope=clean_scope,
        file_path=entry["file_path"],
        citation=data.citation,
    )
    invalidate_project_cache(db, project_id)
    return get_entry_detail(db, project_id, entry_id)


def promote_assumption(
    db: sqlite3.Connection,
    project_id: int,
    assumption_id: int,
    data: PromoteAssumptionInput,
) -> dict[str, Any]:
    db.execute("BEGIN IMMEDIATE")
    entry = _require_entry(db, project_id, assumption_id)
    if entry["entry_type"] != "assumption":
        raise HTTPException(400, "Only assumption entries can be promoted to confirmed access policy.")
    created = create_entry(
        db,
        project_id,
        entry_type="access_policy",
        origin="human",
        title=data.title,
        body=data.body,
        scope=data.scope or entry["scope"],
        revision=entry["revision"],
        file_path=entry["file_path"],
        start_line=entry["start_line"],
        end_line=entry["end_line"],
        citation=data.citation or f"Promoted from Assumption #{assumption_id}",
    )
    policy_id = created["id"]
    add_link(db, project_id, policy_id, "promoted_from", target_entry_id=assumption_id)
    # Propagate affected results from the assumption to the newly confirmed policy.
    for row in db.execute(
        "SELECT result_id FROM knowledge_links WHERE source_entry_id = ? AND result_id IS NOT NULL",
        (assumption_id,),
    ).fetchall():
        add_link(db, project_id, policy_id, "affects_result", result_id=row["result_id"])
    return get_entry_detail(db, project_id, policy_id)


def _scrub_text(text: str | None, fragments: list[str]) -> str | None:
    if not text:
        return text
    cleaned = text
    for frag in fragments:
        if frag and len(frag) >= 4 and frag in cleaned:
            cleaned = cleaned.replace(frag, "[Source removed]")
    return cleaned


def _scrub_json_value(value: Any, fragments: list[str]) -> Any:
    if isinstance(value, str):
        return _scrub_text(value, fragments)
    if isinstance(value, list):
        return [_scrub_json_value(item, fragments) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_json_value(v, fragments) for k, v in value.items()}
    return value


def delete_entry(db: sqlite3.Connection, project_id: int, entry_id: int) -> None:
    db.execute("BEGIN IMMEDIATE")
    entry = _require_entry(db, project_id, entry_id)

    # Collect all version text before deletion so copies in historical run details are scrubbed cleanly.
    version_rows = db.execute(
        "SELECT title, body, citation, basis FROM knowledge_versions WHERE entry_id = ?",
        (entry_id,),
    ).fetchall()
    raw_fragments: set[str] = set()
    for row in version_rows:
        for field in ("body", "title", "citation", "basis"):
            val = (row[field] or "").strip()
            if len(val) >= 4:
                raw_fragments.add(val)
    # Scrub longest strings first so full bodies are replaced before shorter titles.
    fragments = sorted(raw_fragments, key=len, reverse=True)
    # Checkpoints, approved payloads and transcripts hold model messages whose content is JSON encoded
    # as a string (the first turn, tool results). Quotes and newlines in the deleted text appear escaped
    # there, so those records are scrubbed for the escaped form as well.
    escaped = {json.dumps(frag, ensure_ascii=False)[1:-1] for frag in fragments} - set(fragments)
    message_fragments = sorted(set(fragments) | escaped, key=len, reverse=True)

    linked_attempts = [
        r["attempt_id"]
        for r in db.execute(
            "SELECT DISTINCT attempt_id FROM attempt_knowledge_links WHERE entry_id = ?",
            (entry_id,),
        ).fetchall()
    ]
    db.execute("""
        UPDATE attempt_knowledge_links
        SET source_removed = 1, removed_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE entry_id = ?
    """, (entry_id,))

    def _scrub_checkpoint(raw_cp: str | None) -> str | None:
        if not raw_cp:
            return raw_cp
        parsed_cp = _scrub_json_value(json.loads(raw_cp), message_fragments)
        if entry["entry_type"] == "access_policy" and isinstance(parsed_cp, dict):
            policies = parsed_cp.get("confirmed_policies")
            if isinstance(policies, list):
                parsed_cp["confirmed_policies"] = [
                    item for item in policies
                    if not (isinstance(item, dict) and item.get("entry_id") == entry_id)
                ]
        return json.dumps(parsed_cp, ensure_ascii=False)

    for attempt_id in linked_attempts:
        row = db.execute("""
            SELECT confirmed_policy, summary, policy_question, layers_json, assumptions_json,
                   gatekeeper_notes_json, checkpoint_json, approved_payload_json
            FROM review_attempts WHERE id = ?
        """, (attempt_id,)).fetchone()
        if row is None:
            continue
        new_confirmed = "" if entry["entry_type"] == "access_policy" else _scrub_text(row["confirmed_policy"], fragments)
        new_summary = _scrub_text(row["summary"], fragments)
        new_question = _scrub_text(row["policy_question"], fragments)
        if entry["entry_type"] == "question":
            new_question = "[Source removed]" if row["policy_question"] else None
        new_layers = row["layers_json"]
        if new_layers:
            new_layers = json.dumps(_scrub_json_value(json.loads(new_layers), fragments), ensure_ascii=False)
        new_assumptions = row["assumptions_json"]
        if new_assumptions:
            parsed = json.loads(new_assumptions)
            if entry["entry_type"] == "assumption":
                parsed = [
                    item for item in parsed
                    if item.get("statement") not in raw_fragments
                ]
            new_assumptions = json.dumps(_scrub_json_value(parsed, fragments), ensure_ascii=False)
        new_notes = row["gatekeeper_notes_json"]
        if new_notes:
            new_notes = json.dumps(_scrub_json_value(json.loads(new_notes), fragments), ensure_ascii=False)
        new_checkpoint = _scrub_checkpoint(row["checkpoint_json"])
        new_payload = _scrub_checkpoint(row["approved_payload_json"])
        db.execute("""
            UPDATE review_attempts
            SET confirmed_policy = ?, summary = ?, policy_question = ?, layers_json = ?,
                assumptions_json = ?, gatekeeper_notes_json = ?, checkpoint_json = ?,
                approved_payload_json = ?
            WHERE id = ?
        """, (
            new_confirmed or "", new_summary, new_question, new_layers, new_assumptions, new_notes,
            new_checkpoint, new_payload, attempt_id,
        ))

        # Scrub quoted deleted text from model-produced observations/assumptions created by the same attempt.
        derived_rows = db.execute("""
            SELECT DISTINCT e.id, e.entry_type, e.scope, e.file_path, e.current_version
            FROM attempt_knowledge_links akl
            JOIN knowledge_entries e ON e.id = akl.entry_id
            WHERE akl.attempt_id = ? AND akl.entry_id != ?
              AND akl.relation IN ('produced_observation', 'produced_assumption')
        """, (attempt_id, entry_id)).fetchall()
        for derived in derived_rows:
            d_versions = db.execute(
                "SELECT id, version, title, body, citation, basis FROM knowledge_versions WHERE entry_id = ?",
                (derived["id"],),
            ).fetchall()
            for dv in d_versions:
                n_title = _scrub_text(dv["title"], fragments) or "[Source removed]"
                n_body = _scrub_text(dv["body"], fragments) or "[Source removed]"
                n_cit = _scrub_text(dv["citation"], fragments) or ""
                n_basis = _scrub_text(dv["basis"], fragments) or ""
                if (n_title, n_body, n_cit, n_basis) != (dv["title"], dv["body"], dv["citation"], dv["basis"]):
                    db.execute("""
                        UPDATE knowledge_versions SET title = ?, body = ?, citation = ?, basis = ?
                        WHERE id = ?
                    """, (n_title, n_body, n_cit, n_basis, dv["id"]))
                    if dv["version"] == derived["current_version"]:
                        _fts_sync(
                            db,
                            entry_id=derived["id"],
                            project_id=project_id,
                            entry_type=derived["entry_type"],
                            title=n_title,
                            body=n_body,
                            scope=derived["scope"],
                            file_path=derived["file_path"],
                            citation=n_cit,
                        )

        # Remove matching evidence snapshot if an evidence_reference entry was deleted.
        if entry["entry_type"] == "evidence_reference" and entry["file_path"] and entry["start_line"] and entry["end_line"]:
            db.execute("""
                DELETE FROM review_evidence_refs
                WHERE attempt_id = ? AND path = ? AND start_line = ? AND end_line = ?
            """, (attempt_id, entry["file_path"], entry["start_line"], entry["end_line"]))

    # Also scrub queued, paused or failed attempts in this project that have not recorded
    # attempt_knowledge_links but still hold a checkpoint or an approved payload snapshot.
    linked_set = set(linked_attempts)
    unlinked_rows = db.execute("""
        SELECT a.id, a.checkpoint_json, a.approved_payload_json
        FROM review_attempts a
        JOIN report_results rr ON rr.id = a.result_id
        JOIN reports r ON r.id = rr.report_id
        WHERE r.project_id = ? AND (a.checkpoint_json IS NOT NULL OR a.approved_payload_json IS NOT NULL)
    """, (project_id,)).fetchall()
    for prow in unlinked_rows:
        if prow["id"] in linked_set:
            continue
        scrubbed_cp = _scrub_checkpoint(prow["checkpoint_json"])
        scrubbed_payload = _scrub_checkpoint(prow["approved_payload_json"])
        if (scrubbed_cp, scrubbed_payload) != (prow["checkpoint_json"], prow["approved_payload_json"]):
            db.execute(
                "UPDATE review_attempts SET checkpoint_json = ?, approved_payload_json = ? WHERE id = ?",
                (scrubbed_cp, scrubbed_payload, prow["id"]),
            )

    for trow in db.execute(
        "SELECT attempt_id, messages_json FROM review_transcripts WHERE project_id = ?", (project_id,),
    ).fetchall():
        scrubbed = json.dumps(
            _scrub_json_value(json.loads(trow["messages_json"]), message_fragments), ensure_ascii=False,
        )
        if scrubbed != trow["messages_json"]:
            db.execute(
                "UPDATE review_transcripts SET messages_json = ? WHERE attempt_id = ?", (scrubbed, trow["attempt_id"]),
            )

    db.execute("DELETE FROM knowledge_fts WHERE entry_id = ?", (entry_id,))
    db.execute("DELETE FROM knowledge_entries WHERE id = ?", (entry_id,))
    invalidate_project_cache(db, project_id)


def list_questions(db: sqlite3.Connection, project_id: int, status: str = "all") -> list[dict[str, Any]]:
    projects.get(db, project_id)
    where = ["e.project_id = ?", "e.entry_type = 'question'"]
    params: list[Any] = [project_id]
    if status in ("open", "answered"):
        where.append("e.status = ?")
        params.append(status)
    rows = db.execute(f"""
        SELECT e.*, v.id AS version_id, v.title, v.body, v.citation, v.basis
        FROM knowledge_entries e
        JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
        WHERE {' AND '.join(where)}
        ORDER BY CASE WHEN e.status = 'open' THEN 0 ELSE 1 END, e.updated DESC, e.id DESC
    """, params).fetchall()

    results = []
    for row in rows:
        item = _serialize_summary_row(row)
        affected = [
            dict(r)
            for r in db.execute("""
                SELECT DISTINCT rr.id AS result_id, rr.report_id, rr.rule, rr.path, rr.start_line AS start,
                       r.name AS report_name,
                       (SELECT a.final_outcome FROM review_attempts a WHERE a.result_id = rr.id ORDER BY a.id DESC LIMIT 1) AS latest_outcome,
                       (SELECT a.state FROM review_attempts a WHERE a.result_id = rr.id ORDER BY a.id DESC LIMIT 1) AS latest_state
                FROM knowledge_links l
                JOIN report_results rr ON rr.id = l.result_id
                JOIN reports r ON r.id = rr.report_id
                WHERE l.source_entry_id = ? AND l.result_id IS NOT NULL
                ORDER BY rr.id DESC
            """, (row["id"],)).fetchall()
        ]
        answer_policy = db.execute("""
            SELECT e.id, e.current_version, e.scope, v.title, v.body, v.citation, e.updated
            FROM knowledge_links l
            JOIN knowledge_entries e ON e.id = l.source_entry_id
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE l.target_entry_id = ? AND l.relation = 'answers'
            ORDER BY e.id DESC
            LIMIT 1
        """, (row["id"],)).fetchone()
        item["affected_results"] = affected
        item["answer_policy"] = dict(answer_policy) if answer_policy else None
        results.append(item)
    return results


def answer_question(
    db: sqlite3.Connection,
    project_id: int,
    question_id: int,
    data: AnswerQuestionInput,
) -> dict[str, Any]:
    db.execute("BEGIN IMMEDIATE")
    question = _require_entry(db, project_id, question_id)
    if question["entry_type"] != "question":
        raise HTTPException(400, "Target knowledge entry is not a question.")
    q_ver = _current_version_row(db, question_id, question["current_version"])
    resolved_scope = normalize_scope(data.scope if data.scope is not None else question["scope"])
    policy_title = data.title.strip() or f"Access policy: {q_ver['title']}"
    citation = data.citation.strip() or f"Answered in Question #{question_id}"

    created_policy = create_entry(
        db,
        project_id,
        entry_type="access_policy",
        origin="human",
        title=policy_title[:240],
        body=data.policy,
        scope=resolved_scope,
        revision=question["revision"],
        file_path=question["file_path"],
        start_line=question["start_line"],
        end_line=question["end_line"],
        citation=citation,
    )
    policy_id = created_policy["id"]
    add_link(db, project_id, policy_id, "answers", target_entry_id=question_id)

    if data.evidence_text.strip():
        ev_title = data.evidence_title.strip() or f"Supporting source for Policy #{policy_id}"
        ev_hash = hashlib.sha256(data.evidence_text.encode("utf-8")).hexdigest()
        ev = create_entry(
            db,
            project_id,
            entry_type="evidence_reference",
            origin="human",
            title=ev_title[:240],
            body=data.evidence_text,
            scope=resolved_scope,
            revision=question["revision"],
            content_hash=ev_hash,
            citation=f"Attached when answering Question #{question_id}",
        )
        add_link(db, project_id, ev["id"], "supports", target_entry_id=policy_id)

    affected_ids = [
        r["result_id"]
        for r in db.execute(
            "SELECT DISTINCT result_id FROM knowledge_links WHERE source_entry_id = ? AND result_id IS NOT NULL",
            (question_id,),
        ).fetchall()
    ]
    for result_id in affected_ids:
        add_link(db, project_id, policy_id, "affects_result", result_id=result_id)

    db.execute("""
        UPDATE knowledge_entries
        SET status = 'answered', scope = ?, updated = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE id = ?
    """, (resolved_scope, question_id))
    invalidate_project_cache(db, project_id)

    return {
        "question": get_entry_detail(db, project_id, question_id),
        "policy": get_entry_detail(db, project_id, policy_id),
        "unblocked_result_ids": affected_ids,
    }


def _scope_matches(entry_scope: str, finding_scope: str, file_path: str) -> bool:
    """Exact scope name, or a directory prefix of the finding's path on a segment boundary.

    Only a blank scope or "*" is project-wide. A matched access policy satisfies the
    gatekeeper's confirmed-policy check, so loose matches here would unlock verdicts.
    "project" is not a wildcard because derive_finding_scope uses it for findings without a path.
    """
    es = normalize_scope(entry_scope).lower()
    if es in ("", "*"):
        return True
    if es == normalize_scope(finding_scope).lower():
        return True
    fp = file_path.replace("\\", "/").strip("/").lower()
    return bool(fp) and (fp == es or fp.startswith(es + "/"))


def assemble_context(
    db: sqlite3.Connection,
    project_id: int,
    result_id: int,
    finding: dict[str, Any],
    revision: str,
    *,
    write_cache: bool = True,
) -> dict[str, Any]:
    """Assemble initial project knowledge via direct links first, then bounded FTS5, cached by revision + versions."""
    digest = _project_knowledge_digest(db, project_id)
    cached = db.execute("""
        SELECT context_json FROM context_cache
        WHERE project_id = ? AND result_id = ? AND revision = ? AND knowledge_digest = ?
    """, (project_id, result_id, revision, digest)).fetchone()
    if cached is not None:
        return json.loads(cached["context_json"])

    finding_scope = derive_finding_scope(finding)
    file_path = str(finding.get("path", "")).replace("\\", "/")

    selected: dict[int, dict[str, Any]] = {}

    def add_row(row: sqlite3.Row, retrieval: str):
        if row["id"] in selected:
            return
        selected[row["id"]] = {
            "entry_id": row["id"],
            "version_id": row["version_id"],
            "version": row["current_version"],
            "entry_type": row["entry_type"],
            "origin": row["origin"],
            "status": row["status"],
            "scope": row["scope"],
            "revision": row["revision"],
            "file_path": row["file_path"],
            "title": row["title"],
            "body": row["body"],
            "citation": row["citation"],
            "basis": row["basis"],
            "retrieval": retrieval,
        }

    # 1. Direct links to this result (including policies answering linked questions).
    direct_rows = db.execute("""
        SELECT e.*, v.id AS version_id, v.title, v.body, v.citation, v.basis
        FROM knowledge_links l
        JOIN knowledge_entries e ON e.id = l.source_entry_id
        JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
        WHERE l.project_id = ? AND l.result_id = ?
        ORDER BY e.updated DESC, e.id DESC
    """, (project_id, result_id)).fetchall()
    for row in direct_rows:
        add_row(row, "direct_link")

    # 2. Scoped confirmed policies and matching-file code observations / assumptions.
    scoped_rows = db.execute("""
        SELECT e.*, v.id AS version_id, v.title, v.body, v.citation, v.basis
        FROM knowledge_entries e
        JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
        WHERE e.project_id = ? AND e.entry_type IN ('access_policy', 'code_observation', 'assumption', 'question')
        ORDER BY e.updated DESC, e.id DESC
        LIMIT 80
    """, (project_id,)).fetchall()
    for row in scoped_rows:
        if row["entry_type"] == "access_policy":
            if _scope_matches(row["scope"], finding_scope, file_path):
                add_row(row, "scope_match")
        elif row["entry_type"] == "code_observation":
            same_rev = not revision or not row["revision"] or row["revision"] == revision
            if same_rev and (row["file_path"] == file_path or _scope_matches(row["scope"], finding_scope, file_path)):
                add_row(row, "scope_match")
        elif row["entry_type"] == "assumption":
            if _scope_matches(row["scope"], finding_scope, file_path):
                add_row(row, "scope_match")
        elif row["entry_type"] == "question" and row["status"] == "open":
            if _scope_matches(row["scope"], finding_scope, file_path):
                add_row(row, "scope_match")

    # 3. Bounded FTS5 keyword search when direct/scope links leave a gap. Access policies are
    # excluded: a keyword hit is not proof a policy applies, and any policy in context counts
    # as confirmed for the gatekeeper.
    meta = finding.get("metadata") or {}
    raw_terms = " ".join([
        finding_scope,
        file_path,
        str(finding.get("rule", "")),
        str(finding.get("message", "")),
        str(meta.get("surface", "")),
        " ".join(meta.get("check_hints") or []),
    ])
    keywords = [t for t in TOKEN_RE.findall(raw_terms.lower()) if t not in STOP_WORDS]
    if keywords:
        fts = _fts_query(" ".join(keywords))
        if fts:
            fts_rows = db.execute("""
                SELECT e.*, v.id AS version_id, v.title, v.body, v.citation, v.basis
                FROM knowledge_fts f
                JOIN knowledge_entries e ON e.id = f.entry_id
                JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
                WHERE f.project_id = ? AND knowledge_fts MATCH ?
                  AND e.entry_type IN ('code_observation', 'assumption')
                ORDER BY bm25(knowledge_fts)
                LIMIT 6
            """, (project_id, fts)).fetchall()
            for row in fts_rows:
                add_row(row, "fts_search")

    entries = list(selected.values())
    context = {
        "finding_scope": finding_scope,
        "knowledge_digest": digest,
        "confirmed_policies": [e for e in entries if e["entry_type"] == "access_policy" and e["origin"] == "human"][:10],
        "code_observations": [e for e in entries if e["entry_type"] == "code_observation"][:8],
        "assumptions": [e for e in entries if e["entry_type"] == "assumption"][:8],
        "open_questions": [e for e in entries if e["entry_type"] == "question" and e["status"] == "open"][:5],
    }

    if write_cache:
        db.execute("""
            INSERT OR REPLACE INTO context_cache(project_id, result_id, revision, knowledge_digest, context_json)
            VALUES (?, ?, ?, ?, ?)
        """, (project_id, result_id, revision, digest, json.dumps(context, ensure_ascii=False)))
    return context


def record_attempt_knowledge(
    db: sqlite3.Connection,
    *,
    project_id: int,
    result_id: int,
    attempt_id: int,
    finding: dict[str, Any],
    revision: str,
    context: dict[str, Any],
    summary: str | None,
    policy_question: str | None,
    assumptions: list[dict[str, Any]],
    evidence_refs: list[dict[str, Any]],
) -> None:
    """Link an attempt to exact knowledge versions used and persist deduplicated observations, assumptions, evidence, and questions."""
    finding_scope = context.get("finding_scope") or derive_finding_scope(finding)
    rel_path = str(finding.get("path", "")).replace("\\", "/")

    def link_attempt(entry_id: int, version_id: int, version_number: int, entry_type: str, relation: str):
        exists_entry = db.execute("SELECT 1 FROM knowledge_entries WHERE id = ?", (entry_id,)).fetchone()
        if exists_entry is None:
            db.execute("""
                INSERT INTO attempt_knowledge_links(
                    attempt_id, entry_id, entry_ref_id, version_id, version_number,
                    entry_type, relation, source_removed, removed_at
                )
                VALUES (?, NULL, ?, NULL, ?, ?, ?, 1, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            """, (attempt_id, entry_id, version_number, entry_type, relation))
            return
        exists_ver = db.execute("SELECT 1 FROM knowledge_versions WHERE id = ?", (version_id,)).fetchone()
        db.execute("""
            INSERT INTO attempt_knowledge_links(
                attempt_id, entry_id, entry_ref_id, version_id, version_number, entry_type, relation
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (attempt_id, entry_id, entry_id, version_id if exists_ver else None, version_number, entry_type, relation))

    # 1. Record exact versions of retrieved policies, observations, and assumptions.
    for item in context.get("confirmed_policies", []):
        link_attempt(item["entry_id"], item["version_id"], item["version"], "access_policy", "used_policy")
    for item in context.get("code_observations", []):
        link_attempt(item["entry_id"], item["version_id"], item["version"], "code_observation", "used_observation")
    for item in context.get("assumptions", []):
        link_attempt(item["entry_id"], item["version_id"], item["version"], "assumption", "used_assumption")

    # 2. Store cited evidence excerpts once per (project, revision, path, line range, hash).
    for ref in evidence_refs:
        existing_ev = db.execute("""
            SELECT e.id, e.current_version, v.id AS version_id
            FROM knowledge_entries e
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE e.project_id = ? AND e.entry_type = 'evidence_reference'
              AND e.file_path = ? AND e.start_line = ? AND e.end_line = ? AND e.content_hash = ?
            LIMIT 1
        """, (project_id, ref["path"], ref["start_line"], ref["end_line"], ref["content_hash"])).fetchone()
        if existing_ev:
            ev_id, ev_ver_id, ev_ver = existing_ev["id"], existing_ev["version_id"], existing_ev["current_version"]
        else:
            created = create_entry(
                db,
                project_id,
                entry_type="evidence_reference",
                origin="model",
                title=f"{ref['path']}:{ref['start_line']}-{ref['end_line']}",
                body=ref["text"],
                scope=finding_scope,
                revision=revision,
                file_path=ref["path"],
                start_line=ref["start_line"],
                end_line=ref["end_line"],
                content_hash=ref["content_hash"],
                citation=f"Read ledger SHA-256 {ref['content_hash'][:12]}",
            )
            ev_id, ev_ver_id, ev_ver = created["id"], created["version_id"], created["version"]
        add_link(db, project_id, ev_id, "affects_result", result_id=result_id)
        link_attempt(ev_id, ev_ver_id, ev_ver, "evidence_reference", "cited_evidence")

    # 3. Store a concise revision-scoped code observation for this finding (reusing if unchanged).
    if summary and summary.strip():
        obs_title = f"{finding['rule']} ({rel_path}:{finding['start']})"[:240]
        existing_obs = db.execute("""
            SELECT e.id, e.current_version, v.id AS version_id, v.body
            FROM knowledge_entries e
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE e.project_id = ? AND e.entry_type = 'code_observation'
              AND e.origin = 'model' AND e.revision = ? AND e.file_path = ?
              AND e.start_line = ? AND e.end_line = ?
            ORDER BY e.id DESC LIMIT 1
        """, (project_id, revision, rel_path, finding["start"], finding["end"])).fetchone()
        if existing_obs and existing_obs["body"] == summary.strip():
            obs_id, obs_ver_id, obs_ver = existing_obs["id"], existing_obs["version_id"], existing_obs["current_version"]
        else:
            created = create_entry(
                db,
                project_id,
                entry_type="code_observation",
                origin="model",
                title=obs_title,
                body=summary.strip(),
                scope=finding_scope,
                revision=revision,
                file_path=rel_path,
                start_line=finding["start"],
                end_line=finding["end"],
                citation=f"Attempt #{attempt_id}",
            )
            obs_id, obs_ver_id, obs_ver = created["id"], created["version_id"], created["version"]
        add_link(db, project_id, obs_id, "affects_result", result_id=result_id)
        link_attempt(obs_id, obs_ver_id, obs_ver, "code_observation", "produced_observation")

    # 4. Store/reuse model-inferred assumptions (clearly marked origin='model').
    for assumption in assumptions:
        stmt = (assumption.get("statement") or "").strip()
        if not stmt:
            continue
        a_scope = normalize_scope(assumption.get("scope") or finding_scope)
        a_basis = (assumption.get("basis") or "").strip()
        existing_a = db.execute("""
            SELECT e.id, e.current_version, v.id AS version_id
            FROM knowledge_entries e
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE e.project_id = ? AND e.entry_type = 'assumption' AND v.body = ? AND e.scope = ?
            LIMIT 1
        """, (project_id, stmt, a_scope)).fetchone()
        if existing_a:
            a_id, a_ver_id, a_ver = existing_a["id"], existing_a["version_id"], existing_a["current_version"]
        else:
            created = create_entry(
                db,
                project_id,
                entry_type="assumption",
                origin="model",
                title=stmt[:120],
                body=stmt,
                scope=a_scope,
                revision=revision,
                file_path=rel_path,
                start_line=finding["start"],
                end_line=finding["end"],
                basis=a_basis,
                citation=f"Proposed in Attempt #{attempt_id}",
            )
            a_id, a_ver_id, a_ver = created["id"], created["version_id"], created["version"]
        add_link(db, project_id, a_id, "affects_result", result_id=result_id)
        link_attempt(a_id, a_ver_id, a_ver, "assumption", "produced_assumption")

    # 5. Deduplicate shared policy question by (project_id, scope) when open, linking multiple affected results.
    if policy_question and policy_question.strip():
        q_body = policy_question.strip()
        existing_q = db.execute("""
            SELECT e.id, e.current_version, v.id AS version_id
            FROM knowledge_entries e
            JOIN knowledge_versions v ON v.entry_id = e.id AND v.version = e.current_version
            WHERE e.project_id = ? AND e.entry_type = 'question' AND e.status = 'open'
              AND (lower(e.scope) = lower(?) OR v.body = ?)
            ORDER BY e.id ASC LIMIT 1
        """, (project_id, finding_scope, q_body)).fetchone()
        if existing_q:
            q_id, q_ver_id, q_ver = existing_q["id"], existing_q["version_id"], existing_q["current_version"]
        else:
            created = create_entry(
                db,
                project_id,
                entry_type="question",
                origin="model",
                status="open",
                title=f"Access policy for {finding_scope}"[:240],
                body=q_body,
                scope=finding_scope,
                revision=revision,
                file_path=rel_path,
                start_line=finding["start"],
                end_line=finding["end"],
                citation=f"Prompted by {finding['rule']} ({rel_path}:{finding['start']})",
            )
            q_id, q_ver_id, q_ver = created["id"], created["version_id"], created["version"]
        add_link(db, project_id, q_id, "affects_result", result_id=result_id)
        link_attempt(q_id, q_ver_id, q_ver, "question", "opened_question")


def attempt_knowledge_state(db: sqlite3.Connection, attempt_id: int) -> dict[str, Any]:
    """Return linked knowledge version metadata and recheck invalidation status for one attempt."""
    rows = db.execute("""
        SELECT akl.id, akl.entry_id, akl.entry_ref_id, akl.version_id, akl.version_number,
               akl.entry_type, akl.relation, akl.source_removed, akl.removed_at,
               e.current_version, e.status AS entry_status, e.scope AS entry_scope,
               v.title AS linked_title, cur.title AS current_title
        FROM attempt_knowledge_links akl
        LEFT JOIN knowledge_entries e ON e.id = akl.entry_id
        LEFT JOIN knowledge_versions v ON v.id = akl.version_id
        LEFT JOIN knowledge_versions cur ON cur.entry_id = e.id AND cur.version = e.current_version
        WHERE akl.attempt_id = ?
        ORDER BY akl.id ASC
    """, (attempt_id,)).fetchall()

    links: list[dict[str, Any]] = []
    reasons: list[str] = []
    seen_reasons: set[str] = set()
    question_id: int | None = None
    question_status: str | None = None

    def add_reason(msg: str):
        if msg not in seen_reasons:
            seen_reasons.add(msg)
            reasons.append(msg)

    for row in rows:
        removed = bool(row["source_removed"]) or row["entry_id"] is None
        superseded = (not removed) and row["current_version"] is not None and row["current_version"] > row["version_number"]
        title = None if removed else (row["current_title"] or row["linked_title"])

        if row["relation"] == "opened_question" and not removed:
            question_id = row["entry_id"]
            question_status = row["entry_status"]

        if removed:
            add_reason(f"Linked {row['entry_type'].replace('_', ' ')} #{row['entry_ref_id']} was removed (Source removed).")
        elif superseded:
            add_reason(
                f"{row['entry_type'].replace('_', ' ').capitalize()} '{title}' changed from v{row['version_number']} to v{row['current_version']}."
            )
        elif row["relation"] == "opened_question" and row["entry_status"] == "answered":
            add_reason(f"Policy question '{title}' was answered. Recheck to apply the confirmed policy.")
        elif row["entry_type"] == "assumption" and not removed:
            promoted = db.execute("""
                SELECT 1 FROM knowledge_links
                WHERE target_entry_id = ? AND relation = 'promoted_from'
                LIMIT 1
            """, (row["entry_id"],)).fetchone()
            if promoted:
                add_reason(f"Assumption '{title}' was promoted to confirmed access policy. Recheck to apply.")

        links.append({
            "entry_id": row["entry_id"],
            "entry_ref_id": row["entry_ref_id"],
            "version_number": row["version_number"],
            "current_version": row["current_version"],
            "entry_type": row["entry_type"],
            "relation": row["relation"],
            "title": title,
            "scope": None if removed else row["entry_scope"],
            "status": None if removed else row["entry_status"],
            "source_removed": removed,
            "superseded": superseded,
        })

    return {
        "knowledge_links": links,
        "needs_recheck": bool(reasons),
        "recheck_reasons": reasons,
        "question_id": question_id,
        "question_status": question_status,
    }
