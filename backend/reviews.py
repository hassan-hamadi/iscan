"""Single-item AI authorization review runner, outbound preview, pause/resume, and SQLite persistence."""

from dataclasses import dataclass, field, replace as dataclass_replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from . import (
    grouping,
    staleness,
    budgets,
    checkout,
    connections,
    knowledge,
    llm,
    privacy,
    projects,
    redaction,
    repo_map,
    reports,
    review_gatekeeper,
    review_prompts,
    spending,
    transcripts,
    usage,
)


class ReviewValidationError(Exception):
    """Raised when the model fails schema or citation verification after the permitted retry."""


class ReviewExecutionFailure(Exception):
    """Wraps a failed execution alongside partial usage stats and read ledger for auditability."""

    def __init__(self, message: str, partial: dict[str, Any], ledger: review_gatekeeper.ReadLedger):
        super().__init__(message)
        self.message = message
        self.partial = partial
        self.ledger = ledger


class ReviewPaused(Exception):
    """Raised when a review pauses mid-run with full checkpoint state preserved.

    pause_kind is 'spending' (a USD limit), 'budget' (the read or step allowance, awaiting
    Continue or Finalize) or 'rate_limit' (timed retries used up)."""

    def __init__(
        self,
        reason: str,
        limit_kind: str,
        checkpoint: dict[str, Any],
        partial: dict[str, Any],
        ledger: review_gatekeeper.ReadLedger,
        pause_kind: str = "spending",
    ):
        super().__init__(reason)
        self.reason = reason
        self.limit_kind = limit_kind
        self.checkpoint = checkpoint
        self.partial = partial
        self.ledger = ledger
        self.pause_kind = pause_kind


class ReviewRetryScheduled(Exception):
    """Raised when a model call failed in a way worth retrying later. The checkpoint was taken
    before the failed turn, so resuming from it repeats that turn."""

    def __init__(
        self,
        reason: str,
        retry_kind: str,
        delay_seconds: float,
        checkpoint: dict[str, Any],
        partial: dict[str, Any],
        ledger: review_gatekeeper.ReadLedger,
    ):
        super().__init__(reason)
        self.reason = reason
        self.retry_kind = retry_kind
        self.delay_seconds = delay_seconds
        self.checkpoint = checkpoint
        self.partial = partial
        self.ledger = ledger


class ReviewCancelled(Exception):
    """Raised at a turn boundary after the user asked to cancel a running review."""

    def __init__(self, partial: dict[str, Any], ledger: review_gatekeeper.ReadLedger):
        super().__init__("Cancelled by the user.")
        self.partial = partial
        self.ledger = ledger


class ReviewPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed_policy: str | None = Field(default=None, max_length=4000)
    prices: usage.Prices | None = None
    extend_from_attempt_id: PositiveInt | None = None
    prompt_version: str = Field(default=review_prompts.DEFAULT_VERSION, max_length=32)


class ReviewRequest(ReviewPreviewRequest):
    preview_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


PREVIEW_MISMATCH = "The review content changed since the preview. Preview again."
OUTPUT_TRUNCATED_REASON = "output_truncated (the reply hit the output token limit)"
BUDGET_MODES = ("cumulative", "per_turn")
COUNTED_TOOLS = ("list_files", "search_code", "read_lines")

# Active attempts hold the result's single active slot (see one_active_review_attempt).
ACTIVE_STATES_SQL = "('queued', 'running', 'waiting')"
BUDGET_ACTIONS = ("ask", "continue", "finalize")
RESUME_ACTIONS = ("continue", "finalize")
# Automatic continue stops here so a model with no pricing cannot loop past every USD limit.
MAX_AUTO_CONTINUES = 2
# Waits before each retry, in seconds. A provider's Retry-After header replaces the planned wait.
RETRY_DELAYS: dict[str, tuple[float, ...]] = {
    "rate_limit": (30.0, 120.0, 300.0),
    "server_error": (5.0, 30.0),
    "timeout": (5.0,),
}
TOKEN_CAP_NOTE = (
    "Continue was not offered because the conversation reached the input token cap. Resetting the read "
    "and step allowance cannot make the conversation smaller, so the review finalized automatically."
)

# Tables whose foreign keys point at review_attempts. SQLite rewrites those references when
# review_attempts is renamed, so a rebuild must rename and recreate them too, or dropping the old
# table would cascade into their rows.
ATTEMPT_CHILD_TABLES = (
    "review_read_ledger",
    "review_evidence_refs",
    "review_transcripts",
    "attempt_knowledge_links",
    "spend_ledger",
    "outbound_transmissions",
)


class ReviewSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    budget_reached_action: Literal["ask", "continue", "finalize"]
    # Omitted means unchanged, so clients that only set the budget action keep the stale-refresh choice.
    auto_refresh_stale: bool | None = None


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["continue", "finalize"] | None = None


REPO_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_files",
        "description": "List non-excluded files in the local repository or a subdirectory.",
        "parameters": {
            "type": "object",
            "properties": {
                "subdir": {"type": "string", "description": "Optional repository-relative subdirectory."},
                "glob": {"type": "string", "description": "Optional filename or path glob pattern (e.g. '*.py')."},
                "limit": {"type": "integer", "minimum": 1, "maximum": checkout.MAX_LIST_LIMIT},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "search_code",
        "description": (
            "Search for literal text (a symbol, route, decorator, middleware, policy, or scope name) across "
            "repository files. The query is matched as plain text, not as a regular expression."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Literal text to search for. Not a regular expression."},
                "subdir": {"type": "string"},
                "glob": {"type": "string"},
                "case_sensitive": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": checkout.MAX_SEARCH_LIMIT},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_lines",
        "description": "Read a bounded 1-based line range from a repository file. Only read lines can be cited.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repository-relative file path."},
                "start_line": {"type": "integer", "minimum": 1},
                "end_line": {"type": "integer", "minimum": 1},
            },
            "required": ["path", "start_line", "end_line"],
            "additionalProperties": False,
        },
    },
]


def _create_attempt_tables(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result_id INTEGER NOT NULL REFERENCES report_results(id) ON DELETE CASCADE,
            parent_attempt_id INTEGER REFERENCES review_attempts(id) ON DELETE SET NULL,
            profile_id INTEGER REFERENCES profiles(id) ON DELETE SET NULL,
            state TEXT NOT NULL DEFAULT 'queued'
                CHECK(state IN ('queued', 'running', 'waiting', 'paused', 'completed', 'failed', 'cancelled')),
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            prompt_digest TEXT NOT NULL,
            checkout_path TEXT NOT NULL,
            revision TEXT NOT NULL DEFAULT '',
            revision_source TEXT NOT NULL DEFAULT 'none',
            confirmed_policy TEXT NOT NULL DEFAULT '',
            max_read_calls INTEGER NOT NULL,
            max_steps INTEGER NOT NULL,
            max_input_tokens INTEGER NOT NULL,
            max_lines_per_read INTEGER NOT NULL,
            read_calls_used INTEGER NOT NULL DEFAULT 0,
            steps_used INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER,
            output_tokens INTEGER,
            elapsed_ms INTEGER,
            input_rate REAL,
            output_rate REAL,
            budget_exhausted INTEGER NOT NULL DEFAULT 0,
            budget_reason TEXT,
            coverage_json TEXT,
            raw_outcome TEXT,
            final_outcome TEXT,
            summary TEXT,
            layers_json TEXT,
            policy_question TEXT,
            assumptions_json TEXT,
            gatekeeper_notes_json TEXT,
            pause_reason TEXT,
            checkpoint_json TEXT,
            error TEXT,
            queued TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            started TEXT,
            finished TEXT,
            -- Rows from before per-turn budgets read as 'cumulative'.
            budget_mode TEXT NOT NULL DEFAULT 'cumulative',
            tool_calls_json TEXT,
            stop_reason TEXT,
            approved_payload_json TEXT,
            pause_kind TEXT CHECK(pause_kind IS NULL OR pause_kind IN ('spending', 'budget', 'rate_limit')),
            retry_at TEXT,
            retry_kind TEXT CHECK(retry_kind IS NULL OR retry_kind IN ('rate_limit', 'server_error', 'timeout')),
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            allowance_resets INTEGER NOT NULL DEFAULT 0,
            group_member_ids_json TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS review_attempts_result ON review_attempts(result_id, id)")
    db.execute("CREATE INDEX IF NOT EXISTS review_attempts_queue ON review_attempts(id) WHERE state = 'queued'")
    db.execute("CREATE INDEX IF NOT EXISTS review_attempts_waiting ON review_attempts(retry_at) WHERE state = 'waiting'")
    db.execute(f"""
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_review_attempt
        ON review_attempts(result_id) WHERE state IN {ACTIVE_STATES_SQL}
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_read_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id INTEGER NOT NULL REFERENCES review_attempts(id) ON DELETE CASCADE,
            seq INTEGER NOT NULL,
            tool TEXT NOT NULL,
            path TEXT,
            start_line INTEGER,
            end_line INTEGER,
            content_hash TEXT,
            detail TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS review_ledger_attempt ON review_read_ledger(attempt_id, seq)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_evidence_refs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id INTEGER NOT NULL REFERENCES review_attempts(id) ON DELETE CASCADE,
            path TEXT NOT NULL,
            start_line INTEGER NOT NULL,
            end_line INTEGER NOT NULL,
            content_hash TEXT NOT NULL,
            text TEXT NOT NULL,
            UNIQUE(attempt_id, path, start_line, end_line)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS review_evidence_attempt ON review_evidence_refs(attempt_id, id)")
    transcripts.initialize(db)


def _create_attempt_dependents(db: sqlite3.Connection) -> None:
    """Create the other modules' tables that reference review_attempts. Their initializers are idempotent."""
    knowledge.initialize(db)
    spending.initialize(db)
    privacy.initialize(db)


def _columns(db: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in db.execute(f"PRAGMA table_info({table})")]


# Columns added after the last review_attempts rebuild. CREATE TABLE already includes them for new
# databases; this adds them in place to databases created before they existed.
ADDED_COLUMNS = (
    ("review_attempts", "group_member_ids_json", "TEXT"),
    ("review_settings", "auto_refresh_stale", "INTEGER NOT NULL DEFAULT 0"),
)


def _ensure_columns(db: sqlite3.Connection) -> None:
    for table, column, ddl in ADDED_COLUMNS:
        if column not in _columns(db, table):
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def initialize(db: sqlite3.Connection):
    existing = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'"))
    # One rebuild brings any older review_attempts table (without 'paused', or without 'waiting'
    # and 'cancelled') to the current state list and columns. The check makes it run once.
    rebuild = "review_attempts" in existing and "'waiting'" not in (existing["review_attempts"] or "")
    if not rebuild:
        _create_attempt_tables(db)
        _create_review_settings(db)
        _ensure_columns(db)
        return

    moved = ["review_attempts"] + [name for name in ATTEMPT_CHILD_TABLES if name in existing]
    sequences = dict(db.execute("SELECT name, seq FROM sqlite_sequence")) if "sqlite_sequence" in existing else {}
    for name in moved:
        db.execute(f"ALTER TABLE {name} RENAME TO old_{name}")
    _create_attempt_tables(db)
    _create_attempt_dependents(db)
    for name in moved:
        new_columns = set(_columns(db, name))
        shared = ", ".join(col for col in _columns(db, f"old_{name}") if col in new_columns)
        db.execute(f"INSERT INTO {name}({shared}) SELECT {shared} FROM old_{name}")
    db.execute("UPDATE review_attempts SET pause_kind = 'spending' WHERE state = 'paused' AND pause_kind IS NULL")
    for name in moved:
        if name not in sequences:
            continue
        updated = db.execute(
            "UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = ?", (sequences[name], name),
        ).rowcount
        if not updated:
            db.execute("INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)", (name, sequences[name]))
    for name in reversed(moved):
        db.execute(f"DROP TABLE old_{name}")
    # Renamed tables kept their index names until the drop, which blocked CREATE INDEX IF NOT EXISTS.
    _create_attempt_tables(db)
    _create_attempt_dependents(db)
    _create_review_settings(db)
    _ensure_columns(db)


def _create_review_settings(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS review_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            budget_reached_action TEXT NOT NULL DEFAULT 'ask'
                CHECK(budget_reached_action IN ('ask', 'continue', 'finalize')),
            auto_refresh_stale INTEGER NOT NULL DEFAULT 0
        )
    """)
    db.execute("INSERT OR IGNORE INTO review_settings(id) VALUES (1)")


FACTORY_REVIEW_SETTINGS = {"budget_reached_action": "ask", "auto_refresh_stale": False}


def get_review_settings(db: sqlite3.Connection) -> dict[str, Any]:
    row = db.execute("SELECT budget_reached_action, auto_refresh_stale FROM review_settings WHERE id = 1").fetchone()
    if row is None:
        return dict(FACTORY_REVIEW_SETTINGS)
    return {"budget_reached_action": row["budget_reached_action"], "auto_refresh_stale": bool(row["auto_refresh_stale"])}


def save_review_settings(db: sqlite3.Connection, data: ReviewSettingsInput) -> dict[str, Any]:
    current = get_review_settings(db)
    auto_refresh = current["auto_refresh_stale"] if data.auto_refresh_stale is None else data.auto_refresh_stale
    db.execute("""
        INSERT INTO review_settings(id, budget_reached_action, auto_refresh_stale) VALUES (1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            budget_reached_action = excluded.budget_reached_action,
            auto_refresh_stale = excluded.auto_refresh_stale
    """, (data.budget_reached_action, 1 if auto_refresh else 0))
    return get_review_settings(db)


def _number_lines(text: str, start_line: int) -> str:
    return "\n".join(f"{start_line + idx}: {line}" for idx, line in enumerate(text.split("\n")))


def _estimate_tokens(
    messages: list[dict[str, Any]],
    system_prompt: str,
    tools: list[dict[str, Any]] | None = None,
) -> int:
    raw = system_prompt + "\n" + json.dumps(messages, ensure_ascii=False)
    if tools:
        raw += "\n" + json.dumps(tools, ensure_ascii=False)
    return max(1, len(raw) // 4)


def preview_digest(
    *,
    destination: dict[str, Any],
    prompt_version: str,
    prompt_digest: str,
    budget: dict[str, int],
    data_categories: list[str],
    initial_files: list[str],
    initial_content: dict[str, Any],
    read_scope: dict[str, Any] | None = None,
) -> str:
    """SHA-256 of everything the user approves in the outbound preview, in canonical JSON. read_scope holds the
    effective ignore rules, so changing them after the preview also requires a new preview."""
    canonical = {
        "destination": {
            "provider": destination["provider"],
            "endpoint": destination["endpoint"],
            "model": destination["model"],
        },
        "prompt_version": prompt_version,
        "prompt_digest": prompt_digest,
        "budget": {key: budget[key] for key in budgets.FIELDS},
        "data_categories": data_categories,
        "initial_files": initial_files,
        "initial_content": initial_content,
    }
    if read_scope is not None:
        canonical["read_scope"] = read_scope
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def resolve_pinned_revision(root: Path, report_revision: str) -> tuple[str, str]:
    git_rev = checkout.inspect_revision(root)
    if git_rev["commit"]:
        revision = git_rev["commit"][:12] + (f" ({git_rev['ref']})" if git_rev["ref"] else "")
        return revision, "git"
    if report_revision.strip():
        return report_revision.strip(), "report"
    return "", "none"


def build_initial_review_payload(
    *,
    root: Path,
    finding: dict[str, Any],
    report_revision: str,
    confirmed_policy: str,
    budget: dict[str, int],
    knowledge_context: dict[str, Any] | None = None,
    ignore_overrides: dict[str, Any] | None = None,
    file_set: checkout.FileSet | None = None,
    related_findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the exact initial outgoing review context, categories, files, and initial read-ledger entry.

    Every string sent to the model is redacted, and the initial ledger entry holds the same redacted excerpt."""
    if file_set is None:
        file_set = checkout.allowed_files(root, ignore_overrides)
    revision, revision_source = resolve_pinned_revision(root, report_revision)
    coverage = checkout.scan_coverage_summary(file_set)
    resolved_target, _ = checkout.resolve_repo_file(root, finding["path"])
    rel_target = (
        resolved_target.relative_to(root).as_posix()
        if resolved_target is not None
        else review_gatekeeper.normalize_citation_path(finding["path"])
    )
    # Readable files equal listable files: a saved excerpt of a file the reader refuses is not sent either.
    withheld_reason = (
        file_set.refusal(rel_target) if resolved_target is not None and rel_target not in file_set else None
    )
    redactions: dict[str, int] = {}

    # A saved excerpt is only sent while it still matches the checkout. When the finding's own lines
    # moved, read them at their new place; when they changed, send no excerpt rather than stale code.
    excerpt_status: dict[str, Any] | None = None
    read_start, read_end = int(finding["start"]), int(finding["end"])
    if withheld_reason is None and finding.get("source") is not None and resolved_target is not None:
        found = staleness.excerpt_state(root, finding)
        if found["state"] == staleness.RELOCATABLE:
            read_start, read_end = read_start + found["delta"], read_end + found["delta"]
            excerpt_status = {"status": "relocated", "start_line": read_start, "end_line": read_end}
        elif found["state"] == staleness.STALE:
            excerpt_status = {
                "status": "stale",
                "detail": "The saved excerpt no longer matches the checkout, so it was not sent. Rescan recommended.",
            }

    initial_excerpt_payload: dict[str, Any] | None = None
    initial_ledger_read: dict[str, Any] | None = None
    if withheld_reason is None and finding.get("source") is not None and excerpt_status is None:
        src_start = int(finding.get("source_start") or finding["start"])
        src_end = int(finding.get("source_end") or finding["end"])
        source_text, source_redactions = redaction.redact(finding["source"])
        redactions = redaction.merge_counts(redactions, source_redactions)
        initial_ledger_read = {
            "path": rel_target,
            "start_line": src_start,
            "end_line": src_end,
            "text": source_text,
            "content_hash": None,
            "tool": "initial_excerpt",
            "detail": "Saved finding excerpt",
        }
        initial_excerpt_payload = {
            "path": rel_target,
            "start_line": src_start,
            "end_line": src_end,
            "numbered_lines": _number_lines(source_text, src_start),
        }
    elif withheld_reason is None and resolved_target is not None and (excerpt_status or {}).get("status") != "stale":
        initial_read = checkout.read_lines(
            file_set,
            rel_target,
            max(1, read_start - checkout.CONTEXT_LINES),
            read_end + checkout.CONTEXT_LINES,
            max_lines=budget["max_lines_per_read"],
        )
        if "error" not in initial_read:
            redactions = redaction.merge_counts(redactions, initial_read["redactions"])
            initial_ledger_read = {
                "path": initial_read["path"],
                "start_line": initial_read["start_line"],
                "end_line": initial_read["end_line"],
                "text": initial_read["text"],
                "content_hash": initial_read["content_hash"],
                "tool": "initial_excerpt",
                "detail": "Loaded finding excerpt from checkout",
            }
            initial_excerpt_payload = {
                "path": initial_read["path"],
                "start_line": initial_read["start_line"],
                "end_line": initial_read["end_line"],
                "numbered_lines": _number_lines(initial_read["text"], initial_read["start_line"]),
            }

    metadata = finding.get("metadata") or {}
    stack = metadata.get("stack") if isinstance(metadata, dict) else None
    repository_map = repo_map.build_repo_map(root, stack if isinstance(stack, str) else None, file_set.files)

    kc = knowledge_context or {}
    confirmed_policies = kc.get("confirmed_policies") or []
    code_observations = kc.get("code_observations") or []
    assumptions = kc.get("assumptions") or []
    open_questions = kc.get("open_questions") or []

    initial_context = {
        "finding": {
            "rule": finding["rule"],
            "message": finding.get("message", ""),
            "severity": finding.get("severity", ""),
            "path": rel_target,
            "start_line": finding["start"],
            "end_line": finding["end"],
            "metadata": finding.get("metadata") or {},
        },
        "initial_excerpt": initial_excerpt_payload,
        **({"initial_excerpt_withheld": withheld_reason} if withheld_reason is not None else {}),
        **({"excerpt_status": excerpt_status} if excerpt_status is not None else {}),
        # Other findings on the same handler. This review's verdict covers them too (I6).
        **({"related_findings": related_findings} if related_findings else {}),
        "confirmed_policy": confirmed_policy.strip() or None,
        "project_knowledge": {
            "confirmed_policies": [
                {
                    "id": p["entry_id"],
                    "version": p["version"],
                    "title": p["title"],
                    "scope": p["scope"],
                    "policy": p["body"],
                    "citation": p["citation"],
                }
                for p in confirmed_policies
            ],
            "code_observations": [
                {
                    "id": o["entry_id"],
                    "version": o["version"],
                    "origin": o["origin"],
                    "revision": o["revision"],
                    "file_path": o["file_path"],
                    "title": o["title"],
                    "summary": o["body"],
                }
                for o in code_observations
            ],
            "assumptions": [
                {
                    "id": a["entry_id"],
                    "version": a["version"],
                    "status": "model_inferred_unconfirmed",
                    "scope": a["scope"],
                    "statement": a["body"],
                    "basis": a["basis"],
                }
                for a in assumptions
            ],
            "open_questions": [
                {
                    "id": q["entry_id"],
                    "scope": q["scope"],
                    "question": q["body"],
                }
                for q in open_questions
            ],
        },
        "repository": {
            "name": root.name,
            "revision": revision or None,
            "skipped_dirs": coverage["skipped_dirs"],
            "map": repository_map,
        },
        "budget": {
            "max_read_calls": budget["max_read_calls"],
            "max_steps": budget["max_steps"],
            "max_input_tokens": budget["max_input_tokens"],
            "max_lines_per_read": budget["max_lines_per_read"],
        },
    }

    # The excerpt was redacted above with the same text the ledger holds; every other string is redacted here.
    excerpt_redactions: dict[str, int] = {}
    initial_context = redaction.redact_strings(initial_context, excerpt_redactions, frozenset({"numbered_lines"}))
    redactions = redaction.merge_counts(redactions, excerpt_redactions)

    categories = ["semgrep_finding", "repository_metadata"]
    if repository_map["lists"]:
        categories.append("repository_map")
    if related_findings:
        categories.append("related_findings")
    files: list[str] = []
    if initial_excerpt_payload is not None:
        categories.append("source_excerpt")
        files.append(initial_excerpt_payload["path"])
    if confirmed_policies or confirmed_policy.strip():
        categories.append("confirmed_policies")
    if code_observations:
        categories.append("code_observations")
    if assumptions:
        categories.append("assumptions")
    if open_questions:
        categories.append("open_questions")

    return {
        "revision": revision,
        "revision_source": revision_source,
        "coverage": coverage,
        "rel_target": rel_target,
        "confirmed_policies": confirmed_policies,
        "initial_ledger_read": initial_ledger_read,
        "initial_context": initial_context,
        "categories": categories,
        "files": files,
        "redactions": redactions,
        "ignore_overrides": checkout.validate_ignore_overrides(ignore_overrides),
    }


def _serialize_ledger_state(ledger: review_gatekeeper.ReadLedger) -> dict[str, Any]:
    return {
        "entries": ledger.serialized_entries(),
        "lines_by_path": {
            path: {str(k): v for k, v in lines.items()}
            for path, lines in ledger._lines_by_path.items()
        },
    }


def _restore_ledger_state(data: dict[str, Any]) -> review_gatekeeper.ReadLedger:
    ledger = review_gatekeeper.ReadLedger()
    for item in data.get("entries", []):
        ledger.entries.append(review_gatekeeper.LedgerEntry(
            seq=item["seq"],
            tool=item["tool"],
            path=item.get("path"),
            start_line=item.get("start_line"),
            end_line=item.get("end_line"),
            content_hash=item.get("content_hash"),
            detail=item.get("detail", ""),
        ))
    for path, lines in (data.get("lines_by_path") or {}).items():
        ledger._lines_by_path[path] = {int(k): v for k, v in lines.items()}
    return ledger


@dataclass
class ExecutionOutput:
    gatekeeper: review_gatekeeper.GatekeeperResult
    ledger: review_gatekeeper.ReadLedger
    coverage: dict[str, Any]
    revision: str
    revision_source: str
    read_calls_used: int
    steps_used: int
    input_tokens: int | None
    output_tokens: int | None
    elapsed_ms: int
    budget_exhausted: bool
    budget_reason: str | None
    knowledge_context: dict[str, Any]
    tool_calls: dict[str, int] = field(default_factory=dict)
    stop_reasons: list[str | None] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    turns: list[dict[str, Any]] = field(default_factory=list)
    allowance_resets: int = 0

    @property
    def stop_reason(self) -> str | None:
        return self.stop_reasons[-1] if self.stop_reasons else None


def _empty_tool_calls() -> dict[str, int]:
    return {name: 0 for name in (*COUNTED_TOOLS, "total")}


def _finalize_margin_tokens() -> int:
    """Room left in the per-turn cap for the finalize message, which resends the whole history."""
    sample = review_prompts.BUDGET_FINALIZE_MESSAGE.format(
        budget_reason=f"input_tokens_per_turn_limit ({budgets.MAX_INPUT_TOKENS_CAP}/{budgets.MAX_INPUT_TOKENS_CAP})"
    )
    return len(json.dumps({"role": "user", "content": sample}, ensure_ascii=False)) // 4 + 1


def retry_kind_for(error: llm.LLMError) -> str | None:
    """429 is a rate limit, any 5xx (including Anthropic's 529 overload) a server error. Other 4xx never retry."""
    if error.status == 429:
        return "rate_limit"
    if error.status is not None and error.status >= 500:
        return "server_error"
    if error.timed_out:
        return "timeout"
    return None


def _retry_problem(kind: str, error: llm.LLMError) -> str:
    if kind == "rate_limit":
        return "Rate limited by the provider (HTTP 429)."
    if kind == "server_error":
        return f"The provider returned a server error (HTTP {error.status})."
    return "The model request timed out. The provider may still have processed and billed it."


def _is_token_limit(reason: str | None) -> bool:
    return bool(reason) and reason.startswith("input_tokens")


def execute_review(
    *,
    root: Path,
    finding: dict[str, Any],
    report_revision: str,
    confirmed_policy: str,
    budget: dict[str, int],
    provider: str,
    base_url: str,
    api_key: str | None,
    model: str,
    prompt_version: str = review_prompts.DEFAULT_VERSION,
    temperature: float | None = None,
    knowledge_context: dict[str, Any] | None = None,
    approved_payload: dict[str, Any] | None = None,
    checkpoint: dict[str, Any] | None = None,
    ignore_overrides: dict[str, Any] | None = None,
    budget_mode: str = "per_turn",
    budget_reached_action: str = "finalize",
    before_model_call: Callable[[int, int], int | None] | None = None,
    after_model_call: Callable[..., None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    call_model=llm.chat_with_tools,
) -> ExecutionOutput:
    """Run one review. A checkpoint resumes a paused or waiting run; otherwise an approved payload snapshot,
    when given, is sent exactly as previewed instead of rebuilding the first turn.

    When the read or step allowance runs out, budget_reached_action decides: 'finalize' asks for the final
    answer, 'continue' resets the allowance (at most MAX_AUTO_CONTINUES times, then pauses) and 'ask' pauses.
    A checkpoint's 'resume_action' is the user's own choice for a budget pause and is not capped.

    The tools read only the allowed file set, built once per run from the ignore overrides saved in the checkpoint
    or the approved payload, else from ignore_overrides."""
    if budget_mode not in BUDGET_MODES:
        raise ValueError(f"Unknown budget mode: {budget_mode}")
    if budget_reached_action not in BUDGET_ACTIONS:
        raise ValueError(f"Unknown budget action: {budget_reached_action}")
    prompt = review_prompts.load_prompt(prompt_version)
    submit_tool = review_gatekeeper.submit_assessment_tool_schema()
    all_tools = REPO_TOOLS + [submit_tool]

    max_read_calls = int(budget["max_read_calls"])
    max_steps = int(budget["max_steps"])
    max_input_tokens = int(budget["max_input_tokens"])
    max_lines_per_read = int(budget["max_lines_per_read"])
    finalize_margin = _finalize_margin_tokens()

    saved_overrides = next(
        (
            source["ignore_overrides"]
            for source in (checkpoint, approved_payload)
            if isinstance(source, dict) and isinstance(source.get("ignore_overrides"), dict)
        ),
        ignore_overrides,
    )
    active_overrides = checkout.validate_ignore_overrides(saved_overrides)
    file_set = checkout.allowed_files(root, active_overrides)

    if checkpoint is not None:
        revision = checkpoint["revision"]
        revision_source = checkpoint["revision_source"]
        coverage = checkpoint["coverage"]
        rel_target = checkpoint["rel_target"]
        confirmed_policies = checkpoint["confirmed_policies"]
        active_knowledge_context: dict[str, Any] = (
            checkpoint["knowledge_context"]
            if isinstance(checkpoint.get("knowledge_context"), dict)
            else dict(knowledge_context or {})
        )
        ledger = _restore_ledger_state(checkpoint["ledger"])
        messages: list[dict[str, Any]] = list(checkpoint["messages"])
        read_calls_used = int(checkpoint["read_calls_used"])
        steps_used = int(checkpoint["steps_used"])
        reported_input_tokens = int(checkpoint["reported_input_tokens"])
        reported_output_tokens = int(checkpoint["reported_output_tokens"])
        input_tokens_known = bool(checkpoint["input_tokens_known"])
        output_tokens_known = bool(checkpoint["output_tokens_known"])
        estimated_input_tokens = int(checkpoint["estimated_input_tokens"])
        total_elapsed_ms = int(checkpoint["total_elapsed_ms"])
        budget_exhausted = bool(checkpoint["budget_exhausted"])
        budget_reason = checkpoint.get("budget_reason")
        correction_used = bool(checkpoint["correction_used"])
        next_turn_kind = str(checkpoint.get("next_turn_kind") or "tool_followup")
        next_turn_categories = list(checkpoint.get("next_turn_categories") or [])
        next_turn_files = list(checkpoint.get("next_turn_files") or [])
        next_turn_redactions: dict[str, int] = dict(checkpoint.get("next_turn_redactions") or {})
        # Older checkpoints lack the keys below. Their windows equal the totals, and they only paused
        # with the budget exhausted after finalizing had been decided.
        tool_calls = {**_empty_tool_calls(), **(checkpoint.get("tool_calls") or {})}
        stop_reasons: list[str | None] = list(checkpoint.get("stop_reasons") or [])
        window_read_calls = int(checkpoint.get("window_read_calls", read_calls_used))
        window_steps = int(checkpoint.get("window_steps", steps_used))
        auto_continues = int(checkpoint.get("auto_continues", 0))
        allowance_resets = int(checkpoint.get("allowance_resets", 0))
        finalize_chosen = bool(checkpoint.get("finalize_chosen", budget_exhausted))
        retries: dict[str, int] = dict(checkpoint.get("retries") or {})
        turns: list[dict[str, Any]] = list(checkpoint.get("turns") or [])
        pending_action = checkpoint.get("resume_action")
    else:
        if approved_payload is not None:
            prepared = approved_payload
            active_knowledge_context = dict(approved_payload.get("knowledge_context") or {})
        else:
            active_knowledge_context = dict(knowledge_context or {})
            prepared = build_initial_review_payload(
                root=root,
                finding=finding,
                report_revision=report_revision,
                confirmed_policy=confirmed_policy,
                budget=budget,
                knowledge_context=active_knowledge_context,
                ignore_overrides=active_overrides,
                file_set=file_set,
            )
        revision = prepared["revision"]
        revision_source = prepared["revision_source"]
        coverage = prepared["coverage"]
        rel_target = prepared["rel_target"]
        confirmed_policies = prepared["confirmed_policies"]
        ledger = review_gatekeeper.ReadLedger()
        if prepared["initial_ledger_read"] is not None:
            init_r = prepared["initial_ledger_read"]
            ledger.record_read(
                init_r["path"],
                init_r["start_line"],
                init_r["end_line"],
                init_r["text"],
                content_hash=init_r["content_hash"],
                tool=init_r["tool"],
                detail=init_r["detail"],
            )
        messages = [{"role": "user", "content": json.dumps(prepared["initial_context"], ensure_ascii=False)}]
        read_calls_used = 0
        steps_used = 0
        reported_input_tokens = 0
        reported_output_tokens = 0
        input_tokens_known = True
        output_tokens_known = True
        estimated_input_tokens = 0
        total_elapsed_ms = 0
        budget_exhausted = False
        budget_reason = None
        correction_used = False
        next_turn_kind = "initial_review"
        next_turn_categories = list(prepared["categories"])
        next_turn_files = list(prepared["files"])
        next_turn_redactions = dict(prepared.get("redactions") or {})
        tool_calls = _empty_tool_calls()
        stop_reasons = []
        window_read_calls = 0
        window_steps = 0
        auto_continues = 0
        allowance_resets = 0
        finalize_chosen = False
        retries = {}
        turns = []
        pending_action = None

    def partial_stats() -> dict[str, Any]:
        return {
            "revision": revision,
            "revision_source": revision_source,
            "coverage": coverage,
            "read_calls_used": read_calls_used,
            "steps_used": steps_used,
            "input_tokens": reported_input_tokens if input_tokens_known else None,
            "output_tokens": reported_output_tokens if output_tokens_known else None,
            "elapsed_ms": total_elapsed_ms,
            "budget_exhausted": budget_exhausted,
            "budget_reason": budget_reason,
            "tool_calls": dict(tool_calls),
            "stop_reasons": list(stop_reasons),
            "stop_reason": stop_reasons[-1] if stop_reasons else None,
            "allowance_resets": allowance_resets,
            "messages": list(messages),
            "turns": list(turns),
        }

    def snapshot_checkpoint(turn_kind: str, turn_categories: list[str], turn_files: list[str]) -> dict[str, Any]:
        return {
            "revision": revision,
            "revision_source": revision_source,
            "coverage": coverage,
            "rel_target": rel_target,
            "confirmed_policies": confirmed_policies,
            "knowledge_context": active_knowledge_context,
            "ledger": _serialize_ledger_state(ledger),
            "messages": list(messages),
            "read_calls_used": read_calls_used,
            "steps_used": steps_used,
            "reported_input_tokens": reported_input_tokens,
            "reported_output_tokens": reported_output_tokens,
            "input_tokens_known": input_tokens_known,
            "output_tokens_known": output_tokens_known,
            "estimated_input_tokens": estimated_input_tokens,
            "total_elapsed_ms": total_elapsed_ms,
            "budget_exhausted": budget_exhausted,
            "budget_reason": budget_reason,
            "correction_used": correction_used,
            "next_turn_kind": turn_kind,
            "next_turn_categories": list(turn_categories),
            "next_turn_files": list(turn_files),
            "next_turn_redactions": dict(next_turn_redactions),
            "ignore_overrides": active_overrides,
            "tool_calls": dict(tool_calls),
            "stop_reasons": list(stop_reasons),
            "window_read_calls": window_read_calls,
            "window_steps": window_steps,
            "auto_continues": auto_continues,
            "allowance_resets": allowance_resets,
            "finalize_chosen": finalize_chosen,
            "retries": dict(retries),
            "turns": list(turns),
        }

    def check_cancel() -> None:
        if should_cancel is not None and should_cancel():
            raise ReviewCancelled(partial_stats(), ledger)

    def schedule_retry(error: llm.LLMError, turn_kind: str, turn_categories: list[str], turn_files: list[str]):
        kind = retry_kind_for(error)
        if kind is None:
            raise error
        plan = RETRY_DELAYS[kind]
        used = int(retries.get(kind, 0))
        problem = _retry_problem(kind, error)
        if used < len(plan):
            retries[kind] = used + 1
            delay = error.retry_after if error.retry_after is not None else plan[used]
            raise ReviewRetryScheduled(
                f"{problem} Retry {used + 1} of {len(plan)}.",
                kind,
                delay,
                snapshot_checkpoint(turn_kind, turn_categories, turn_files),
                partial_stats(),
                ledger,
            ) from error
        retries.clear()
        raise ReviewPaused(
            f"{problem} All {len(plan)} automatic retries were used. Resume to try again.",
            kind,
            snapshot_checkpoint(turn_kind, turn_categories, turn_files),
            partial_stats(),
            ledger,
            pause_kind="rate_limit",
        ) from error

    def invoke(
        tools_for_turn: list[dict[str, Any]],
        *,
        turn_kind: str,
        turn_categories: list[str],
        turn_files: list[str],
        turn_redactions: dict[str, int],
        force_tool: str | None = None,
    ) -> llm.LLMResponse:
        nonlocal steps_used, window_steps, reported_input_tokens, reported_output_tokens
        nonlocal input_tokens_known, output_tokens_known, estimated_input_tokens, total_elapsed_ms
        check_cancel()
        turn_estimate = _estimate_tokens(messages, prompt.full_system)
        ledger_id: int | None = None
        if before_model_call is not None:
            try:
                ledger_id = before_model_call(turn_estimate, llm.MAX_OUTPUT_TOKENS)
            except spending.SpendingLimitPaused as exc:
                raise ReviewPaused(
                    str(exc),
                    exc.limit_kind,
                    snapshot_checkpoint(turn_kind, turn_categories, turn_files),
                    partial_stats(),
                    ledger,
                ) from exc

        response: llm.LLMResponse | None = None
        error: llm.LLMError | None = None
        sent_outbound = False
        try:
            response = call_model(
                provider=provider,
                base_url=base_url,
                api_key=api_key,
                model=model,
                system_prompt=prompt.full_system,
                messages=messages,
                tools=tools_for_turn,
                max_output_tokens=llm.MAX_OUTPUT_TOKENS,
                temperature=temperature,
                force_tool=force_tool,
            )
            sent_outbound = True
        except llm.LLMError as exc:
            sent_outbound = exc.sent
            error = exc
        finally:
            if after_model_call is not None:
                after_model_call(
                    ledger_id, response, turn_kind, turn_categories, turn_files, sent_outbound, error,
                    redactions=turn_redactions,
                )

        if error is not None:
            turns.append({
                "kind": turn_kind,
                "stop_reason": None,
                "input_tokens": None,
                "output_tokens": None,
                "elapsed_ms": None,
                "error": str(error),
                "status": error.status,
            })
            schedule_retry(error, turn_kind, turn_categories, turn_files)
        assert response is not None

        steps_used += 1
        window_steps += 1
        retries.clear()
        stop_reasons.append(response.stop_reason)
        turns.append({
            "kind": turn_kind,
            "stop_reason": response.stop_reason,
            "input_tokens": response.input_tokens,
            "output_tokens": response.output_tokens,
            "elapsed_ms": response.elapsed_ms,
        })
        total_elapsed_ms += response.elapsed_ms
        if response.input_tokens is None:
            input_tokens_known = False
            estimated_input_tokens += turn_estimate
        else:
            reported_input_tokens += response.input_tokens
            estimated_input_tokens += response.input_tokens
        if response.output_tokens is None:
            output_tokens_known = False
        else:
            reported_output_tokens += response.output_tokens
        return response

    def validate_candidate(candidate: dict[str, Any] | str) -> tuple[review_gatekeeper.GatekeeperResult | None, str | None]:
        submission, parse_err = review_gatekeeper.parse_submission(candidate)
        if parse_err or submission is None:
            return None, parse_err or "invalid_schema"
        result = review_gatekeeper.apply_gatekeeper(
            submission,
            ledger,
            budget_exhausted=budget_exhausted,
            budget_reason=budget_reason,
            confirmed_policy=confirmed_policy,
            confirmed_policies=confirmed_policies,
            finding_rule=finding["rule"],
            finding_path=rel_target,
        )
        if not result.accepted:
            return None, result.rejection_reason or "invalid_citations"
        return result, None

    def make_output(gk: review_gatekeeper.GatekeeperResult) -> ExecutionOutput:
        if budget_exhausted and _is_token_limit(budget_reason):
            gk = dataclass_replace(gk, gatekeeper_notes=[*gk.gatekeeper_notes, TOKEN_CAP_NOTE])
        return ExecutionOutput(
            gatekeeper=gk,
            ledger=ledger,
            coverage=coverage,
            revision=revision,
            revision_source=revision_source,
            read_calls_used=read_calls_used,
            steps_used=steps_used,
            input_tokens=reported_input_tokens if input_tokens_known else None,
            output_tokens=reported_output_tokens if output_tokens_known else None,
            elapsed_ms=total_elapsed_ms,
            budget_exhausted=budget_exhausted,
            budget_reason=budget_reason,
            knowledge_context=active_knowledge_context,
            tool_calls=dict(tool_calls),
            stop_reasons=list(stop_reasons),
            messages=list(messages),
            turns=list(turns),
            allowance_resets=allowance_resets,
        )

    def explain_failure(response: llm.LLMResponse, reason: str, parse_failed: bool) -> str:
        # A reply cut off at the output cap fails to parse; say so instead of blaming the JSON.
        if parse_failed and response.stop_reason in llm.TRUNCATED_STOP_REASONS:
            return OUTPUT_TRUNCATED_REASON
        return reason

    def handle_submit_turn(response: llm.LLMResponse, submit_call: llm.ToolCall | None) -> tuple[ExecutionOutput | None, str]:
        if submit_call is not None:
            messages.append({
                "role": "assistant",
                "text": response.text,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments if tc.arguments is not None else {}}
                    for tc in response.tool_calls
                ],
            })
            if submit_call.parse_error or submit_call.arguments is None:
                reason = submit_call.parse_error or "invalid_schema"
                parse_failed = True
                gk = None
            else:
                gk, reason = validate_candidate(submit_call.arguments)
                parse_failed = bool(reason) and reason.startswith(("invalid_json", "invalid_schema"))
            if gk is not None:
                return make_output(gk), ""
            reason = explain_failure(response, reason or "invalid_schema", parse_failed)
            for tc in response.tool_calls:
                err_msg = reason if tc.id == submit_call.id else "Skipped because submit_assessment failed validation."
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": tc.name,
                    "content": json.dumps({"error": err_msg}),
                })
            return None, reason

        messages.append({"role": "assistant", "text": response.text})
        gk, reason = validate_candidate(response.text)
        if gk is not None:
            return make_output(gk), ""
        reason = reason or "invalid_json"
        return None, explain_failure(response, reason, reason.startswith(("invalid_json", "invalid_schema")))

    def corrective_turn() -> ExecutionOutput:
        retry_response = invoke(
            [submit_tool],
            turn_kind="corrective_retry",
            turn_categories=["validation_retry"],
            turn_files=[],
            turn_redactions={},
            force_tool=submit_tool["name"],
        )
        retry_submit = next((tc for tc in retry_response.tool_calls if tc.name == "submit_assessment"), None)
        out, retry_err = handle_submit_turn(retry_response, retry_submit)
        if out is not None:
            return out
        raise ReviewValidationError(f"Assessment validation failed after retry ({retry_err}).")

    def run_correction(reason: str) -> ExecutionOutput:
        nonlocal correction_used
        if correction_used:
            raise ReviewValidationError(f"Assessment validation failed after retry ({reason}).")
        if window_steps >= max_steps:
            raise ReviewValidationError(
                f"Assessment validation failed ({reason}) and the step budget leaves no turn for a corrective retry."
            )
        correction_used = True
        messages.append({"role": "user", "content": review_prompts.CORRECTION_TEMPLATE.format(reason=reason)})
        return corrective_turn()

    def decide_budget() -> str:
        nonlocal pending_action, auto_continues
        if pending_action in RESUME_ACTIONS:
            action, pending_action = pending_action, None
            return action
        if budget_reached_action == "finalize":
            return "finalize"
        if budget_reached_action == "continue" and auto_continues < MAX_AUTO_CONTINUES:
            auto_continues += 1
            return "continue"
        if budget_reached_action == "continue":
            reason = (
                f"Automatic continue was already used {MAX_AUTO_CONTINUES} times in this review ({budget_reason}). "
                "Choose Continue or Finalize."
            )
        else:
            reason = (
                f"The review allowance was reached ({budget_reason}). Choose Continue to reset the read and "
                "step allowance, or Finalize to ask for the final answer now."
            )
        raise ReviewPaused(
            reason,
            "budget",
            snapshot_checkpoint(next_turn_kind, next_turn_categories, next_turn_files),
            partial_stats(),
            ledger,
            pause_kind="budget",
        )

    def reset_allowance() -> None:
        nonlocal window_read_calls, window_steps, budget_exhausted, budget_reason, allowance_resets
        window_read_calls = 0
        window_steps = 0
        budget_exhausted = False
        budget_reason = None
        allowance_resets += 1
        messages.append({
            "role": "user",
            "content": review_prompts.ALLOWANCE_RESET_MESSAGE.format(max_read_calls=max_read_calls, max_steps=max_steps),
        })

    try:
        # A run that paused or waited on its corrective turn resumes exactly there.
        if next_turn_kind == "corrective_retry":
            return corrective_turn()

        # Exploration loop. The last turn of each allowance window is kept for the final answer.
        while True:
            if budget_exhausted and not finalize_chosen:
                if decide_budget() == "finalize":
                    finalize_chosen = True
                else:
                    reset_allowance()
            if finalize_chosen:
                break
            # The input token cap cannot be continued past: resetting counters does not shrink the conversation.
            if budget_mode == "cumulative":
                if estimated_input_tokens >= max_input_tokens:
                    budget_exhausted, finalize_chosen = True, True
                    budget_reason = f"input_tokens_limit ({estimated_input_tokens}/{max_input_tokens})"
                    break
            else:
                next_turn_estimate = _estimate_tokens(messages, prompt.full_system, all_tools)
                if next_turn_estimate > max_input_tokens - finalize_margin:
                    budget_exhausted, finalize_chosen = True, True
                    budget_reason = f"input_tokens_per_turn_limit ({next_turn_estimate}/{max_input_tokens})"
                    break
            if window_steps >= max_steps - 1:
                budget_exhausted = True
                budget_reason = f"steps_limit ({window_steps}/{max_steps})"
                continue

            response = invoke(
                all_tools,
                turn_kind=next_turn_kind,
                turn_categories=next_turn_categories,
                turn_files=next_turn_files,
                turn_redactions=next_turn_redactions,
            )
            submit_call = next((tc for tc in response.tool_calls if tc.name == "submit_assessment"), None)
            if submit_call is not None or not response.tool_calls:
                out, err = handle_submit_turn(response, submit_call)
                if out is not None:
                    return out
                return run_correction(err)

            messages.append({
                "role": "assistant",
                "text": response.text,
                "tool_calls": [
                    {"id": tc.id, "name": tc.name, "arguments": tc.arguments if tc.arguments is not None else {}}
                    for tc in response.tool_calls
                ],
            })
            next_turn_kind = "tool_followup"
            next_turn_categories = []
            next_turn_files = []
            next_turn_redactions = {}

            for tc in response.tool_calls:
                tool_calls["total"] += 1
                if tc.name in COUNTED_TOOLS:
                    tool_calls[tc.name] += 1
                if tc.parse_error or tc.arguments is None:
                    tool_result: dict[str, Any] = {"error": tc.parse_error or "Invalid tool arguments."}
                elif tc.name == "list_files":
                    subdir = str(tc.arguments.get("subdir", "")) if isinstance(tc.arguments.get("subdir", ""), str) else ""
                    glob = str(tc.arguments.get("glob", "")) if isinstance(tc.arguments.get("glob", ""), str) else ""
                    raw_limit = tc.arguments.get("limit", 100)
                    limit = raw_limit if type(raw_limit) is int else 100
                    tool_result = checkout.list_files(file_set, subdir=subdir, glob=glob, limit=limit)
                    count = len(tool_result.get("files", [])) if "error" not in tool_result else 0
                    detail = tool_result.get("error") or f"listed {count} files" + (f" ({glob})" if glob else "")
                    ledger.record_action("list_files", detail, path=subdir or None)
                    if "error" not in tool_result:
                        next_turn_categories.append("file_listing")
                        next_turn_files.extend(tool_result.get("files", [])[:30])
                elif tc.name == "search_code":
                    query = tc.arguments.get("query", "")
                    subdir = str(tc.arguments.get("subdir", "")) if isinstance(tc.arguments.get("subdir", ""), str) else ""
                    glob = str(tc.arguments.get("glob", "")) if isinstance(tc.arguments.get("glob", ""), str) else ""
                    case_sensitive = bool(tc.arguments.get("case_sensitive", False))
                    raw_limit = tc.arguments.get("limit", 30)
                    limit = raw_limit if type(raw_limit) is int else 30
                    tool_result = checkout.search_code(
                        file_set,
                        query=query if isinstance(query, str) else "",
                        subdir=subdir,
                        glob=glob,
                        case_sensitive=case_sensitive,
                        limit=limit,
                    )
                    hit_count = len(tool_result.get("matches", [])) if "error" not in tool_result else 0
                    detail = tool_result.get("error") or f"query={str(query)[:80]!r} ({hit_count} matches)"
                    ledger.record_action("search_code", detail, path=subdir or None)
                    if "error" not in tool_result:
                        next_turn_redactions = redaction.merge_counts(
                            next_turn_redactions, tool_result.pop("redactions"),
                        )
                        next_turn_categories.append("code_search_results")
                        next_turn_files.extend(m["path"] for m in tool_result.get("matches", []))
                elif tc.name == "read_lines":
                    if window_read_calls >= max_read_calls:
                        budget_exhausted = True
                        budget_reason = f"read_calls_limit ({window_read_calls}/{max_read_calls})"
                        tool_result = {
                            "error": "Read call budget exhausted. Stop reading files and submit your assessment with unread layers marked."
                        }
                        ledger.record_action("read_lines", "budget exhausted", path=str(tc.arguments.get("path", "")) or None)
                    else:
                        req_path = tc.arguments.get("path", "")
                        req_start = tc.arguments.get("start_line")
                        req_end = tc.arguments.get("end_line")
                        read_calls_used += 1
                        window_read_calls += 1
                        if not isinstance(req_path, str):
                            tool_result = {"error": "path must be a string."}
                            ledger.record_action("read_lines", "error: invalid path")
                        else:
                            raw_read = checkout.read_lines(
                                file_set,
                                req_path,
                                req_start,
                                req_end,
                                max_lines=max_lines_per_read,
                            )
                            if "error" in raw_read:
                                tool_result = raw_read
                                ledger.record_action("read_lines", f"error: {raw_read['error']}", path=req_path)
                            else:
                                ledger.record_read(
                                    raw_read["path"],
                                    raw_read["start_line"],
                                    raw_read["end_line"],
                                    raw_read["text"],
                                    content_hash=raw_read["content_hash"],
                                    tool="read_lines",
                                    detail="truncated" if raw_read["truncated"] else "",
                                )
                                next_turn_redactions = redaction.merge_counts(
                                    next_turn_redactions, raw_read["redactions"],
                                )
                                next_turn_categories.append("source_code_read")
                                next_turn_files.append(raw_read["path"])
                                tool_result = {
                                    "path": raw_read["path"],
                                    "start_line": raw_read["start_line"],
                                    "end_line": raw_read["end_line"],
                                    "total_lines": raw_read["total_lines"],
                                    "truncated": raw_read["truncated"],
                                    "content_hash": raw_read["content_hash"],
                                    "numbered_lines": _number_lines(raw_read["text"], raw_read["start_line"]),
                                }
                else:
                    tool_result = {"error": f"Unknown tool: {tc.name}"}
                    ledger.record_action(tc.name, "unknown tool")

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": tc.name,
                    "content": json.dumps(tool_result, ensure_ascii=False),
                })

            check_cancel()

        # Finalize after reaching a read, step, or token budget limit.
        if not (messages and messages[-1]["role"] == "user" and "budget has been reached" in messages[-1]["content"]):
            messages.append({
                "role": "user",
                "content": review_prompts.BUDGET_FINALIZE_MESSAGE.format(budget_reason=budget_reason or "budget reached"),
            })
        final_response = invoke(
            [submit_tool],
            turn_kind="budget_finalize",
            turn_categories=next_turn_categories + ["budget_finalization"],
            turn_files=next_turn_files,
            turn_redactions=next_turn_redactions,
            force_tool=submit_tool["name"],
        )
        final_submit = next((tc for tc in final_response.tool_calls if tc.name == "submit_assessment"), None)
        out, err = handle_submit_turn(final_response, final_submit)
        if out is not None:
            return out
        return run_correction(err)
    except (ReviewPaused, ReviewRetryScheduled, ReviewCancelled):
        raise
    except (llm.LLMError, ReviewValidationError) as exc:
        raise ReviewExecutionFailure(str(exc), partial_stats(), ledger) from exc


def _compute_estimated_usd(row: sqlite3.Row) -> float | None:
    if (
        row["input_rate"] is None
        or row["output_rate"] is None
        or row["input_tokens"] is None
        or row["output_tokens"] is None
    ):
        return None
    return (row["input_rate"] * row["input_tokens"] + row["output_rate"] * row["output_tokens"]) / 1_000_000.0


def _compute_tokens_per_sec(output_tokens: int | None, elapsed_ms: int | None) -> float | None:
    if output_tokens is None or elapsed_ms is None or elapsed_ms <= 0 or output_tokens <= 0:
        return None
    return round(output_tokens / (elapsed_ms / 1000.0), 1)


def _serialize_attempt(db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    ledger_rows = db.execute("""
        SELECT seq, tool, path, start_line, end_line, content_hash, detail
        FROM review_read_ledger WHERE attempt_id = ? ORDER BY seq ASC
    """, (row["id"],)).fetchall()
    evidence_rows = db.execute("""
        SELECT id, path, start_line, end_line, content_hash, text
        FROM review_evidence_refs WHERE attempt_id = ? ORDER BY id ASC
    """, (row["id"],)).fetchall()
    kstate = knowledge.attempt_knowledge_state(db, row["id"])
    rec_usd, res_usd = spending.attempt_spend(db, row["id"])
    computed_usd = _compute_estimated_usd(row)
    return {
        "id": row["id"],
        "result_id": row["result_id"],
        "parent_attempt_id": row["parent_attempt_id"],
        "state": row["state"],
        "provider": row["provider"],
        "model": row["model"],
        "prompt_version": row["prompt_version"],
        "prompt_digest": row["prompt_digest"],
        "checkout_path": row["checkout_path"],
        "revision": row["revision"],
        "revision_source": row["revision_source"],
        "confirmed_policy": row["confirmed_policy"],
        "budget": {
            "max_read_calls": row["max_read_calls"],
            "max_steps": row["max_steps"],
            "max_input_tokens": row["max_input_tokens"],
            "max_lines_per_read": row["max_lines_per_read"],
        },
        "extended_budget": budgets.extend_budget({
            "max_read_calls": row["max_read_calls"],
            "max_steps": row["max_steps"],
            "max_input_tokens": row["max_input_tokens"],
            "max_lines_per_read": row["max_lines_per_read"],
        }),
        "budget_mode": row["budget_mode"],
        "read_calls_used": row["read_calls_used"],
        "steps_used": row["steps_used"],
        "tool_calls": json.loads(row["tool_calls_json"]) if row["tool_calls_json"] else None,
        "stop_reason": row["stop_reason"],
        "input_tokens": row["input_tokens"],
        "output_tokens": row["output_tokens"],
        "elapsed_ms": row["elapsed_ms"],
        "tokens_per_sec": _compute_tokens_per_sec(row["output_tokens"], row["elapsed_ms"]),
        "input_rate": row["input_rate"],
        "output_rate": row["output_rate"],
        "estimated_usd": computed_usd if computed_usd is not None else (rec_usd if rec_usd > 0 else None),
        "reconciled_usd": round(rec_usd, 6),
        "reserved_usd": round(res_usd, 6),
        "budget_exhausted": bool(row["budget_exhausted"]),
        "budget_reason": row["budget_reason"],
        "pause_reason": row["pause_reason"],
        "pause_kind": row["pause_kind"],
        "continue_available": row["pause_kind"] == "budget" and not _is_token_limit(row["budget_reason"]),
        "retry_at": row["retry_at"],
        "retry_kind": row["retry_kind"],
        "cancel_requested": bool(row["cancel_requested"]),
        "allowance_resets": row["allowance_resets"],
        "has_transcript": db.execute(
            "SELECT 1 FROM review_transcripts WHERE attempt_id = ?", (row["id"],),
        ).fetchone() is not None,
        "coverage": json.loads(row["coverage_json"]) if row["coverage_json"] else None,
        "raw_outcome": row["raw_outcome"],
        "final_outcome": row["final_outcome"],
        "summary": row["summary"],
        "layers": json.loads(row["layers_json"]) if row["layers_json"] else None,
        "policy_question": row["policy_question"],
        "assumptions": json.loads(row["assumptions_json"]) if row["assumptions_json"] else [],
        "gatekeeper_notes": json.loads(row["gatekeeper_notes_json"]) if row["gatekeeper_notes_json"] else [],
        "error": row["error"],
        "queued": row["queued"],
        "started": row["started"],
        "finished": row["finished"],
        "read_ledger": [dict(item) for item in ledger_rows],
        "evidence_refs": [dict(item) for item in evidence_rows],
        "knowledge_links": kstate["knowledge_links"],
        "needs_recheck": kstate["needs_recheck"],
        "recheck_reasons": kstate["recheck_reasons"],
        "question_id": kstate["question_id"],
        "question_status": kstate["question_status"],
    }


def readiness(db: sqlite3.Connection, project: dict[str, Any]) -> dict[str, Any]:
    reasons: list[str] = []
    checkout_ok = False
    if not project["checkout_path"]:
        reasons.append("Connect a local checkout folder in Settings to run AI review.")
    else:
        try:
            checkout.resolve_root(project["checkout_path"])
            checkout_ok = True
        except HTTPException:
            reasons.append("The connected local checkout folder was not found on disk. Update it in Settings.")

    provider = None
    endpoint_url = None
    model = project["model"]
    profile_ready = False
    if not project["profile_id"] or not model:
        reasons.append("Select a model connection in Settings before running AI review.")
    else:
        row = db.execute("SELECT * FROM profiles WHERE id = ?", (project["profile_id"],)).fetchone()
        if row is None:
            reasons.append("The selected connection profile is unavailable. Choose one in Settings.")
        else:
            provider = row["provider"]
            endpoint_url = connections.endpoint(row["provider"], row["base_url"])
            try:
                connections.credential(row)
                profile_ready = True
            except HTTPException as exc:
                reasons.append(exc.detail)

    saved_rates = spending.get_model_pricing(db, provider, model) if provider and model else (None, None)
    return {
        "ready": checkout_ok and profile_ready,
        "checkout_path": project["checkout_path"],
        "provider": provider,
        "endpoint": endpoint_url,
        "is_local": privacy.is_local_destination(endpoint_url) if endpoint_url else False,
        "model": model,
        "pricing": (
            {"input_rate": saved_rates[0], "output_rate": saved_rates[1]}
            if saved_rates[0] is not None and saved_rates[1] is not None
            else None
        ),
        "reasons": reasons,
    }


def _prepare_review(
    db: sqlite3.Connection,
    project_id: int,
    result_id: int,
    req: ReviewPreviewRequest,
    *,
    write_cache: bool,
    file_set_cache: dict | None = None,
) -> dict[str, Any]:
    """Build the exact first-turn payload and its digest. Preview and enqueue both call this, so they cannot drift.

    file_set_cache lets several items in one request share the checkout's allowed file set."""
    finding = reports.read_result(db, project_id, result_id)
    if req.prompt_version not in review_prompts.VERSIONS:
        raise HTTPException(400, "Unknown reviewer prompt version.")
    project = projects.get(db, project_id)
    if not project["checkout_path"]:
        raise HTTPException(409, "Connect a local checkout folder in Settings before running AI review.")
    root = checkout.resolve_root(project["checkout_path"])
    if not project["profile_id"] or not project["model"]:
        raise HTTPException(409, "Select a model connection in Settings before running AI review.")
    profile_row = connections.profile(db, project["profile_id"])
    endpoint_url = connections.endpoint(profile_row["provider"], profile_row["base_url"])

    budget = budgets.get_project_budget(db, project_id)["effective"]
    confirmed_policy = (req.confirmed_policy or "").strip()
    parent_id = None
    if req.extend_from_attempt_id is not None:
        prev = db.execute(
            "SELECT * FROM review_attempts WHERE id = ? AND result_id = ?",
            (req.extend_from_attempt_id, result_id),
        ).fetchone()
        if prev is None:
            raise HTTPException(404, "Previous review attempt unavailable.")
        parent_id = prev["id"]
        budget = budgets.extend_budget({
            "max_read_calls": prev["max_read_calls"],
            "max_steps": prev["max_steps"],
            "max_input_tokens": prev["max_input_tokens"],
            "max_lines_per_read": prev["max_lines_per_read"],
        })
        if req.confirmed_policy is None:
            confirmed_policy = prev["confirmed_policy"]

    report_row = db.execute("SELECT revision FROM reports WHERE id = ?", (finding["report_id"],)).fetchone()
    report_rev = report_row["revision"] if report_row else ""
    pinned_rev, _ = resolve_pinned_revision(root, report_rev)
    kc = knowledge.assemble_context(db, project_id, result_id, finding, pinned_rev, write_cache=write_cache)
    overrides = project["ignore_overrides"]
    file_set = checkout.allowed_files(root, overrides, cache=file_set_cache)
    related = grouping.related_findings(db, result_id)
    prepared = build_initial_review_payload(
        root=root,
        finding=finding,
        report_revision=report_rev,
        confirmed_policy=confirmed_policy,
        budget=budget,
        knowledge_context=kc,
        ignore_overrides=overrides,
        file_set=file_set,
        related_findings=related,
    )
    prepared["knowledge_context"] = kc
    prepared["group_member_ids"] = [item["result_id"] for item in related]
    prompt = review_prompts.load_prompt(req.prompt_version)
    destination = {
        "provider": profile_row["provider"],
        "endpoint": endpoint_url,
        "model": project["model"],
    }
    if req.prices is not None:
        in_rate, out_rate = req.prices.input, req.prices.output
    else:
        in_rate, out_rate = spending.get_model_pricing(db, profile_row["provider"], project["model"])
    return {
        "root": root,
        "file_set": file_set,
        "profile_row": profile_row,
        "destination": destination,
        "budget": budget,
        "confirmed_policy": confirmed_policy,
        "parent_id": parent_id,
        "prompt": prompt,
        "prepared": prepared,
        "in_rate": in_rate,
        "out_rate": out_rate,
        "digest": preview_digest(
            destination=destination,
            prompt_version=prompt.version,
            prompt_digest=prompt.digest,
            budget=budget,
            data_categories=prepared["categories"],
            initial_files=prepared["files"],
            initial_content=prepared["initial_context"],
            read_scope={"ignores": file_set.ignores},
        ),
    }


def preview_review(
    db: sqlite3.Connection,
    project_id: int,
    result_id: int,
    req: ReviewPreviewRequest,
    file_set_cache: dict | None = None,
) -> dict[str, Any]:
    """Build a zero-side-effect outbound preview before sending any request to a model provider."""
    ctx = _prepare_review(db, project_id, result_id, req, write_cache=False, file_set_cache=file_set_cache)
    root: Path = ctx["root"]
    prepared = ctx["prepared"]
    prompt = ctx["prompt"]
    budget = ctx["budget"]
    in_rate, out_rate = ctx["in_rate"], ctx["out_rate"]
    est_in = _estimate_tokens(
        [{"role": "user", "content": json.dumps(prepared["initial_context"], ensure_ascii=False)}],
        prompt.full_system,
    )
    est_first_turn_usd = spending.estimate_usd(est_in, llm.MAX_OUTPUT_TOKENS, in_rate, out_rate)
    spend_state = spending.summary(db)

    return {
        "destination": {
            **ctx["destination"],
            "is_local": privacy.is_local_destination(ctx["destination"]["endpoint"]),
        },
        "prompt_version": prompt.version,
        "prompt_digest": prompt.digest,
        "preview_digest": ctx["digest"],
        "allowed_read_scope": {
            "checkout_path": str(root),
            "checkout_name": root.name,
            "revision": prepared["revision"],
            "revision_source": prepared["revision_source"],
            "allowed_tools": list(COUNTED_TOOLS),
            **checkout.read_scope(ctx["file_set"], prepared["ignore_overrides"]),
            "skipped_dirs": prepared["coverage"]["skipped_dirs"],
            "budget": budget,
        },
        "redactions": prepared["redactions"],
        "data_categories": prepared["categories"],
        "initial_files": prepared["files"],
        "initial_content": prepared["initial_context"],
        "estimated_initial_input_tokens": est_in,
        "pricing": (
            {"input_rate": in_rate, "output_rate": out_rate}
            if in_rate is not None and out_rate is not None
            else None
        ),
        "estimated_first_turn_usd": round(est_first_turn_usd, 6) if est_first_turn_usd is not None else None,
        "spending": spend_state,
    }


SUMMARY_COLUMNS = """
    a.id, a.result_id, a.state, a.raw_outcome, a.final_outcome, a.budget_exhausted,
    a.layers_json, a.policy_question, a.model, a.finished, a.error, a.pause_reason,
    a.pause_kind, a.retry_at, a.retry_kind, a.cancel_requested
"""


def _summary_entry(db: sqlite3.Connection, project_id: int, row: sqlite3.Row) -> dict[str, Any]:
    unread = 0
    if row["layers_json"]:
        layers = json.loads(row["layers_json"])
        unread = sum(1 for item in layers.values() if isinstance(item, dict) and item.get("status") == "unread")
    kstate = knowledge.attempt_knowledge_state(db, row["id"])
    q_id = kstate["question_id"]
    q_status = kstate["question_status"]
    if q_id is None:
        q_row = db.execute("""
            SELECT e.id, e.status FROM knowledge_links l
            JOIN knowledge_entries e ON e.id = l.source_entry_id
            WHERE l.project_id = ? AND l.result_id = ? AND e.entry_type = 'question'
            ORDER BY CASE WHEN e.status = 'open' THEN 0 ELSE 1 END, e.id DESC
            LIMIT 1
        """, (project_id, row["result_id"])).fetchone()
        if q_row is not None:
            q_id, q_status = q_row["id"], q_row["status"]
    return {
        "id": row["id"],
        "state": row["state"],
        "raw_outcome": row["raw_outcome"],
        "final_outcome": row["final_outcome"],
        "budget_exhausted": bool(row["budget_exhausted"]),
        "pause_reason": row["pause_reason"],
        "pause_kind": row["pause_kind"],
        "retry_at": row["retry_at"],
        "retry_kind": row["retry_kind"],
        "cancel_requested": bool(row["cancel_requested"]),
        "unread_layers": unread,
        "has_policy_question": bool(row["policy_question"]) or q_id is not None,
        "question_id": q_id,
        "question_status": q_status,
        "needs_recheck": kstate["needs_recheck"],
        "recheck_reasons": kstate["recheck_reasons"],
        "model": row["model"],
        "finished": row["finished"],
        "error": row["error"],
        "covered_by_result_id": None,
    }


def report_summary(db: sqlite3.Connection, project_id: int, report_id: int) -> dict[int, dict[str, Any]]:
    if not db.execute("SELECT 1 FROM reports WHERE id = ? AND project_id = ?", (report_id, project_id)).fetchone():
        raise HTTPException(404, "Saved report unavailable.")
    rows = db.execute(f"""
        SELECT {SUMMARY_COLUMNS}
        FROM report_results rr
        JOIN review_attempts a ON a.id = (SELECT max(id) FROM review_attempts WHERE result_id = rr.id)
        WHERE rr.report_id = ?
    """, (report_id,)).fetchall()
    out: dict[int, dict[str, Any]] = {row["result_id"]: _summary_entry(db, project_id, row) for row in rows}

    # A group review covers the other members of its group unless a member has a newer review of its own.
    covering = db.execute(f"""
        SELECT {SUMMARY_COLUMNS}, j.value AS member_id
        FROM review_attempts a
        JOIN report_results rr ON rr.id = a.result_id, json_each(a.group_member_ids_json) j
        WHERE rr.report_id = ? AND a.group_member_ids_json IS NOT NULL
        ORDER BY a.id
    """, (report_id,)).fetchall()
    for row in covering:
        member = int(row["member_id"])
        if member in out and out[member]["id"] >= row["id"]:
            continue
        out[member] = {**_summary_entry(db, project_id, row), "covered_by_result_id": row["result_id"]}
    return out


def _resolve_optional_root(checkout_path: str | None) -> Path | None:
    if not checkout_path:
        return None
    raw = checkout_path.strip()
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


def list_attempts(db: sqlite3.Connection, project_id: int, result_id: int) -> dict[str, Any]:
    finding = reports.read_result(db, project_id, result_id)
    project = projects.get(db, project_id)
    budget_info = budgets.get_project_budget(db, project_id)
    rows = db.execute(
        "SELECT * FROM review_attempts WHERE result_id = ? ORDER BY id DESC",
        (result_id,),
    ).fetchall()
    report_row = db.execute("SELECT revision FROM reports WHERE id = ?", (finding["report_id"],)).fetchone()
    revision = report_row["revision"] if report_row else ""
    optional_root = _resolve_optional_root(project["checkout_path"])
    if optional_root is not None:
        revision, _ = resolve_pinned_revision(optional_root, revision)
    assembled = knowledge.assemble_context(db, project_id, result_id, finding, revision, write_cache=False)
    return {
        "readiness": readiness(db, project),
        "budget": budget_info["effective"],
        "spending": spending.summary(db),
        "applicable_policies": assembled["confirmed_policies"],
        "attempts": [_serialize_attempt(db, row) for row in rows],
    }


def enqueue(
    db: sqlite3.Connection,
    project_id: int,
    result_id: int,
    req: ReviewRequest,
    file_set_cache: dict | None = None,
) -> dict[str, Any]:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    ctx = _prepare_review(db, project_id, result_id, req, write_cache=True, file_set_cache=file_set_cache)
    profile_row = ctx["profile_row"]
    connections.credential(profile_row)
    if ctx["digest"] != req.preview_digest:
        raise HTTPException(409, PREVIEW_MISMATCH)
    budget = ctx["budget"]
    prompt = ctx["prompt"]
    cursor = db.execute("""
        INSERT INTO review_attempts(
            result_id, parent_attempt_id, profile_id, provider, model, prompt_version, prompt_digest,
            checkout_path, confirmed_policy, max_read_calls, max_steps, max_input_tokens,
            max_lines_per_read, input_rate, output_rate, budget_mode, approved_payload_json, group_member_ids_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'per_turn', ?, ?)
        ON CONFLICT DO NOTHING
    """, (
        result_id,
        ctx["parent_id"],
        profile_row["id"],
        profile_row["provider"],
        ctx["destination"]["model"],
        prompt.version,
        prompt.digest,
        str(ctx["root"]),
        ctx["confirmed_policy"],
        budget["max_read_calls"],
        budget["max_steps"],
        budget["max_input_tokens"],
        budget["max_lines_per_read"],
        ctx["in_rate"],
        ctx["out_rate"],
        json.dumps(ctx["prepared"], ensure_ascii=False),
        json.dumps(ctx["prepared"]["group_member_ids"]) if ctx["prepared"]["group_member_ids"] else None,
    ))
    if not cursor.rowcount:
        raise HTTPException(409, "An AI review is already queued or running for this result.")
    return {"id": cursor.lastrowid}


def _attempt_for_result(db: sqlite3.Connection, project_id: int, result_id: int, attempt_id: int) -> sqlite3.Row:
    reports.require_result(db, project_id, result_id)
    row = db.execute(
        "SELECT * FROM review_attempts WHERE id = ? AND result_id = ?",
        (attempt_id, result_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Review attempt unavailable.")
    return row


def resume_attempt(
    db: sqlite3.Connection,
    project_id: int,
    result_id: int,
    attempt_id: int,
    req: ResumeRequest | None = None,
) -> dict[str, Any]:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    row = _attempt_for_result(db, project_id, result_id, attempt_id)
    if row["state"] != "paused":
        raise HTTPException(409, "Only a paused review attempt can be resumed.")
    action = req.action if req is not None else None
    if row["pause_kind"] == "budget":
        if action is None:
            raise HTTPException(400, "Choose Continue or Finalize to resume this review.")
        if action == "continue" and _is_token_limit(row["budget_reason"]):
            raise HTTPException(409, "Continue is unavailable after the input token cap. Choose Finalize.")
    elif action is not None:
        raise HTTPException(400, "Continue and Finalize apply only to a review paused at its allowance.")
    if not row["profile_id"]:
        raise HTTPException(409, "Connection profile unavailable. Reconnect a model in Settings.")
    profile_row = connections.profile(db, row["profile_id"])
    connections.credential(profile_row)
    checkout.resolve_root(row["checkout_path"])

    active = db.execute(
        f"SELECT 1 FROM review_attempts WHERE result_id = ? AND state IN {ACTIVE_STATES_SQL}",
        (result_id,),
    ).fetchone()
    if active is not None:
        raise HTTPException(409, "Another review is already queued or running for this result.")

    saved_checkpoint = json.loads(row["checkpoint_json"]) if row["checkpoint_json"] else None
    if isinstance(saved_checkpoint, dict):
        # Any resume starts with fresh retry counters. The action is the user's budget choice.
        saved_checkpoint["retries"] = {}
        saved_checkpoint.pop("resume_action", None)
        if action is not None:
            saved_checkpoint["resume_action"] = action
    db.execute("""
        UPDATE review_attempts
        SET state = 'queued', pause_reason = NULL, pause_kind = NULL, error = NULL, checkpoint_json = ?
        WHERE id = ? AND state = 'paused'
    """, (json.dumps(saved_checkpoint, ensure_ascii=False) if saved_checkpoint is not None else None, attempt_id))
    return {"id": attempt_id, "state": "queued"}


def cancel_attempt(db: sqlite3.Connection, project_id: int, result_id: int, attempt_id: int) -> dict[str, Any]:
    """Queued, waiting and paused attempts cancel now. A running one cancels at its next turn boundary."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    row = _attempt_for_result(db, project_id, result_id, attempt_id)
    if row["state"] in ("queued", "waiting", "paused"):
        db.execute("""
            UPDATE review_attempts
            SET state = 'cancelled', checkpoint_json = NULL, retry_at = NULL, retry_kind = NULL,
                pause_kind = NULL, pause_reason = NULL,
                finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE id = ?
        """, (attempt_id,))
        return {"id": attempt_id, "state": "cancelled", "cancel_requested": False}
    if row["state"] == "running":
        db.execute("UPDATE review_attempts SET cancel_requested = 1 WHERE id = ?", (attempt_id,))
        return {"id": attempt_id, "state": "running", "cancel_requested": True}
    raise HTTPException(409, "Only a queued, running, waiting or paused review can be cancelled.")


def finish_unresolved(db: sqlite3.Connection, project_id: int, result_id: int, attempt_id: int) -> dict[str, Any]:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    finding = reports.read_result(db, project_id, result_id)
    row = db.execute(
        "SELECT * FROM review_attempts WHERE id = ? AND result_id = ?",
        (attempt_id, result_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Review attempt unavailable.")
    if row["state"] != "paused" or row["pause_kind"] != "spending":
        raise HTTPException(409, "Only a review paused at a spending limit can be finished as unresolved.")

    pause_note = row["pause_reason"] or "Paused at spending limit."
    layers = {
        name: {
            "status": "unread",
            "summary": "Not completed because the review paused at a spending limit.",
            "evidence": [],
            "missing_target": finding["path"],
            "reason": "spending_limit_paused",
        }
        for name in review_gatekeeper.LAYER_NAMES
    }
    db.execute("""
        UPDATE review_attempts
        SET state = 'completed',
            raw_outcome = 'open_question',
            final_outcome = 'open_question',
            summary = 'Finished with unresolved items after pausing at a spending limit.',
            layers_json = ?,
            gatekeeper_notes_json = ?,
            checkpoint_json = NULL,
            pause_kind = NULL,
            finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE id = ? AND state = 'paused'
    """, (
        json.dumps(layers, ensure_ascii=False),
        json.dumps([pause_note], ensure_ascii=False),
        attempt_id,
    ))
    updated = db.execute("SELECT * FROM review_attempts WHERE id = ?", (attempt_id,)).fetchone()
    return _serialize_attempt(db, updated)


def _replace_ledger(db: sqlite3.Connection, attempt_id: int, ledger: review_gatekeeper.ReadLedger) -> None:
    db.execute("DELETE FROM review_read_ledger WHERE attempt_id = ?", (attempt_id,))
    if ledger.entries:
        db.executemany("""
            INSERT INTO review_read_ledger(attempt_id, seq, tool, path, start_line, end_line, content_hash, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, [
            (attempt_id, item.seq, item.tool, item.path, item.start_line, item.end_line, item.content_hash, item.detail)
            for item in ledger.entries
        ])


def utc_timestamp(moment: datetime) -> str:
    """Same text format as SQLite's strftime('%Y-%m-%dT%H:%M:%fZ'), so stored times compare as strings."""
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_utc_timestamp(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def _save_interrupted(
    db: sqlite3.Connection,
    attempt_id: int,
    *,
    state: str,
    partial: dict[str, Any],
    ledger: review_gatekeeper.ReadLedger,
    checkpoint: dict[str, Any] | None = None,
    pause_kind: str | None = None,
    pause_reason: str | None = None,
    retry_at: str | None = None,
    retry_kind: str | None = None,
    error: str | None = None,
) -> str | None:
    """Move a running attempt to paused, waiting, cancelled or failed with its partial stats, ledger and
    transcript. A cancel requested while the last turn was in flight wins over pausing or waiting.
    Returns the saved state, or None when the attempt was no longer running."""
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT state, cancel_requested FROM review_attempts WHERE id = ?", (attempt_id,)).fetchone()
    if row is None or row["state"] != "running":
        return None
    if row["cancel_requested"] and state in ("paused", "waiting"):
        state, checkpoint, pause_kind, pause_reason, retry_at, retry_kind = "cancelled", None, None, None, None, None
    db.execute("""
        UPDATE review_attempts SET
            state = ?,
            revision = ?,
            revision_source = ?,
            coverage_json = ?,
            read_calls_used = ?,
            steps_used = ?,
            input_tokens = ?,
            output_tokens = ?,
            elapsed_ms = ?,
            budget_exhausted = ?,
            budget_reason = ?,
            tool_calls_json = ?,
            stop_reason = ?,
            allowance_resets = ?,
            checkpoint_json = ?,
            pause_kind = ?,
            pause_reason = ?,
            retry_at = ?,
            retry_kind = ?,
            error = ?,
            finished = CASE WHEN ? IN ('cancelled', 'failed') THEN strftime('%Y-%m-%dT%H:%M:%fZ','now') END
        WHERE id = ?
    """, (
        state,
        partial["revision"],
        partial["revision_source"],
        json.dumps(partial["coverage"], ensure_ascii=False),
        partial["read_calls_used"],
        partial["steps_used"],
        partial["input_tokens"],
        partial["output_tokens"],
        partial["elapsed_ms"],
        1 if partial["budget_exhausted"] else 0,
        partial["budget_reason"],
        json.dumps(partial["tool_calls"]),
        partial["stop_reason"],
        partial.get("allowance_resets", 0),
        json.dumps(checkpoint, ensure_ascii=False) if checkpoint is not None else None,
        pause_kind,
        pause_reason[:1000] if pause_reason else None,
        retry_at,
        retry_kind,
        error[:1000] if error else None,
        state,
        attempt_id,
    ))
    _replace_ledger(db, attempt_id, ledger)
    transcripts.save(db, attempt_id, partial.get("messages") or [], partial.get("turns") or [])
    return state


def save_paused(db: sqlite3.Connection, attempt_id: int, paused: ReviewPaused) -> str | None:
    return _save_interrupted(
        db,
        attempt_id,
        state="paused",
        partial=paused.partial,
        ledger=paused.ledger,
        checkpoint=paused.checkpoint,
        pause_kind=paused.pause_kind,
        pause_reason=paused.reason,
    )


def save_waiting(
    db: sqlite3.Connection,
    attempt_id: int,
    retry: ReviewRetryScheduled,
    now: datetime | None = None,
) -> str | None:
    retry_at = (now or datetime.now(timezone.utc)) + timedelta(seconds=retry.delay_seconds)
    return _save_interrupted(
        db,
        attempt_id,
        state="waiting",
        partial=retry.partial,
        ledger=retry.ledger,
        checkpoint=retry.checkpoint,
        pause_reason=retry.reason,
        retry_at=utc_timestamp(retry_at),
        retry_kind=retry.retry_kind,
    )


def save_cancelled(db: sqlite3.Connection, attempt_id: int, cancelled: ReviewCancelled) -> str | None:
    return _save_interrupted(db, attempt_id, state="cancelled", partial=cancelled.partial, ledger=cancelled.ledger)


def save_success(
    db: sqlite3.Connection,
    attempt_id: int,
    output: ExecutionOutput,
    *,
    project_id: int | None = None,
    result_id: int | None = None,
    finding: dict[str, Any] | None = None,
    knowledge_context: dict[str, Any] | None = None,
) -> None:
    gk = output.gatekeeper
    db.execute("BEGIN IMMEDIATE")
    updated = db.execute("""
        UPDATE review_attempts SET
            state = 'completed',
            revision = ?,
            revision_source = ?,
            read_calls_used = ?,
            steps_used = ?,
            input_tokens = ?,
            output_tokens = ?,
            elapsed_ms = ?,
            budget_exhausted = ?,
            budget_reason = ?,
            tool_calls_json = ?,
            stop_reason = ?,
            allowance_resets = ?,
            coverage_json = ?,
            raw_outcome = ?,
            final_outcome = ?,
            summary = ?,
            layers_json = ?,
            policy_question = ?,
            assumptions_json = ?,
            gatekeeper_notes_json = ?,
            pause_reason = NULL,
            pause_kind = NULL,
            checkpoint_json = NULL,
            error = NULL,
            finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE id = ? AND state = 'running'
    """, (
        output.revision,
        output.revision_source,
        output.read_calls_used,
        output.steps_used,
        output.input_tokens,
        output.output_tokens,
        output.elapsed_ms,
        1 if output.budget_exhausted else 0,
        output.budget_reason,
        json.dumps(output.tool_calls),
        output.stop_reason,
        output.allowance_resets,
        json.dumps(output.coverage, ensure_ascii=False),
        gk.raw_outcome,
        gk.final_outcome,
        gk.summary,
        json.dumps(gk.layers, ensure_ascii=False),
        gk.policy_question,
        json.dumps(gk.assumptions, ensure_ascii=False),
        json.dumps(gk.gatekeeper_notes, ensure_ascii=False),
        attempt_id,
    )).rowcount
    if not updated:
        return
    _replace_ledger(db, attempt_id, output.ledger)
    transcripts.save(db, attempt_id, output.messages, output.turns)
    db.executemany("""
        INSERT OR IGNORE INTO review_evidence_refs(attempt_id, path, start_line, end_line, content_hash, text)
        VALUES (?, ?, ?, ?, ?, ?)
    """, [
        (attempt_id, ref["path"], ref["start_line"], ref["end_line"], ref["content_hash"], ref["text"])
        for ref in gk.evidence_refs
    ])
    if project_id is not None and result_id is not None and finding is not None:
        knowledge.record_attempt_knowledge(
            db,
            project_id=project_id,
            result_id=result_id,
            attempt_id=attempt_id,
            finding=finding,
            revision=output.revision,
            context=knowledge_context or {},
            summary=gk.summary,
            policy_question=gk.policy_question,
            assumptions=gk.assumptions,
            evidence_refs=gk.evidence_refs,
        )
        member_row = db.execute(
            "SELECT group_member_ids_json FROM review_attempts WHERE id = ?", (attempt_id,),
        ).fetchone()
        members = json.loads(member_row["group_member_ids_json"]) if member_row and member_row["group_member_ids_json"] else []
        # The group's question and observation apply to every member, so answering once unblocks all of them.
        for entry in db.execute("""
            SELECT DISTINCT entry_id FROM attempt_knowledge_links
            WHERE attempt_id = ? AND entry_id IS NOT NULL AND relation IN ('opened_question', 'produced_observation')
        """, (attempt_id,)).fetchall():
            for member in members:
                knowledge.add_link(db, project_id, entry["entry_id"], "affects_result", result_id=member)


def save_failure(
    db: sqlite3.Connection,
    attempt_id: int,
    error: str,
    ledger: review_gatekeeper.ReadLedger | None = None,
    partial: dict[str, Any] | None = None,
) -> None:
    if partial is not None and ledger is not None:
        _save_interrupted(db, attempt_id, state="failed", partial=partial, ledger=ledger, error=error)
        return
    db.execute("BEGIN IMMEDIATE")
    db.execute("""
        UPDATE review_attempts SET
            state = 'failed',
            checkpoint_json = NULL,
            error = ?,
            finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE id = ? AND state = 'running'
    """, (error[:1000], attempt_id))
