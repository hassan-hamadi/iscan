"""Single-item AI authorization review runner, outbound preview, pause/resume, and SQLite persistence."""

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from . import (
    budgets,
    checkout,
    connections,
    knowledge,
    llm,
    privacy,
    projects,
    reports,
    review_gatekeeper,
    review_prompts,
    spending,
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
    """Raised when a spending limit pauses a review mid-run with full checkpoint state preserved."""

    def __init__(
        self,
        reason: str,
        limit_kind: str,
        checkpoint: dict[str, Any],
        partial: dict[str, Any],
        ledger: review_gatekeeper.ReadLedger,
    ):
        super().__init__(reason)
        self.reason = reason
        self.limit_kind = limit_kind
        self.checkpoint = checkpoint
        self.partial = partial
        self.ledger = ledger


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed_policy: str | None = Field(default=None, max_length=4000)
    prices: usage.Prices | None = None
    extend_from_attempt_id: PositiveInt | None = None
    prompt_version: str = Field(default=review_prompts.DEFAULT_VERSION, max_length=32)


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
        "description": "Search for a symbol, route, decorator, middleware, policy, or scope across repository files.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Literal text or regular expression to search for."},
                "subdir": {"type": "string"},
                "glob": {"type": "string"},
                "regex": {"type": "boolean"},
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


def initialize(db: sqlite3.Connection):
    existing = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'"))
    upgrade_paused = "review_attempts" in existing and "'paused'" not in (existing["review_attempts"] or "")
    linked_tables = ["review_attempts", "review_read_ledger", "review_evidence_refs", "attempt_knowledge_links"]
    sequences: dict[str, int] = {}
    if upgrade_paused:
        sequences = dict(db.execute("SELECT name, seq FROM sqlite_sequence"))
        for name in linked_tables:
            if name in existing:
                db.execute(f"ALTER TABLE {name} RENAME TO old_{name}")

    db.execute("""
        CREATE TABLE IF NOT EXISTS review_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            result_id INTEGER NOT NULL REFERENCES report_results(id) ON DELETE CASCADE,
            parent_attempt_id INTEGER REFERENCES review_attempts(id) ON DELETE SET NULL,
            profile_id INTEGER REFERENCES profiles(id) ON DELETE SET NULL,
            state TEXT NOT NULL DEFAULT 'queued'
                CHECK(state IN ('queued', 'running', 'paused', 'completed', 'failed')),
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
            finished TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS review_attempts_result ON review_attempts(result_id, id)")
    db.execute("CREATE INDEX IF NOT EXISTS review_attempts_queue ON review_attempts(id) WHERE state = 'queued'")
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_review_attempt
        ON review_attempts(result_id) WHERE state IN ('queued', 'running')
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

    if upgrade_paused:
        db.execute("""
            INSERT INTO review_attempts(
                id, result_id, parent_attempt_id, profile_id, state, provider, model, prompt_version,
                prompt_digest, checkout_path, revision, revision_source, confirmed_policy,
                max_read_calls, max_steps, max_input_tokens, max_lines_per_read,
                read_calls_used, steps_used, input_tokens, output_tokens, elapsed_ms,
                input_rate, output_rate, budget_exhausted, budget_reason, coverage_json,
                raw_outcome, final_outcome, summary, layers_json, policy_question,
                assumptions_json, gatekeeper_notes_json, error, queued, started, finished
            )
            SELECT
                id, result_id, parent_attempt_id, profile_id, state, provider, model, prompt_version,
                prompt_digest, checkout_path, revision, revision_source, confirmed_policy,
                max_read_calls, max_steps, max_input_tokens, max_lines_per_read,
                read_calls_used, steps_used, input_tokens, output_tokens, elapsed_ms,
                input_rate, output_rate, budget_exhausted, budget_reason, coverage_json,
                raw_outcome, final_outcome, summary, layers_json, policy_question,
                assumptions_json, gatekeeper_notes_json, error, queued, started, finished
            FROM old_review_attempts
        """)
        for name in ("review_read_ledger", "review_evidence_refs"):
            if name in existing:
                db.execute(f"INSERT INTO {name} SELECT * FROM old_{name}")
        if "attempt_knowledge_links" in existing:
            knowledge.initialize(db)
            db.execute("INSERT INTO attempt_knowledge_links SELECT * FROM old_attempt_knowledge_links")
        for name in linked_tables:
            if name in sequences:
                db.execute("UPDATE sqlite_sequence SET seq = max(seq, ?) WHERE name = ?", (sequences[name], name))
        for name in reversed(linked_tables):
            if name in existing:
                db.execute(f"DROP TABLE old_{name}")


def _number_lines(text: str, start_line: int) -> str:
    return "\n".join(f"{start_line + idx}: {line}" for idx, line in enumerate(text.split("\n")))


def _estimate_tokens(messages: list[dict[str, Any]], system_prompt: str) -> int:
    raw = system_prompt + "\n" + json.dumps(messages, ensure_ascii=False)
    return max(1, len(raw) // 4)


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
) -> dict[str, Any]:
    """Build the exact initial outgoing review context, categories, files, and initial read-ledger entry."""
    revision, revision_source = resolve_pinned_revision(root, report_revision)
    coverage = checkout.scan_coverage_summary(root)
    resolved_target, _ = checkout.resolve_repo_file(root, finding["path"])
    rel_target = (
        resolved_target.relative_to(root).as_posix()
        if resolved_target is not None
        else review_gatekeeper.normalize_citation_path(finding["path"])
    )

    initial_excerpt_payload: dict[str, Any] | None = None
    initial_ledger_read: dict[str, Any] | None = None
    if finding.get("source") is not None:
        src_start = int(finding.get("source_start") or finding["start"])
        src_end = int(finding.get("source_end") or finding["end"])
        initial_ledger_read = {
            "path": rel_target,
            "start_line": src_start,
            "end_line": src_end,
            "text": finding["source"],
            "content_hash": None,
            "tool": "initial_excerpt",
            "detail": "Saved finding excerpt",
        }
        initial_excerpt_payload = {
            "path": rel_target,
            "start_line": src_start,
            "end_line": src_end,
            "numbered_lines": _number_lines(finding["source"], src_start),
        }
    elif resolved_target is not None:
        initial_read = checkout.read_lines(
            root,
            rel_target,
            max(1, int(finding["start"]) - checkout.CONTEXT_LINES),
            int(finding["end"]) + checkout.CONTEXT_LINES,
            max_lines=budget["max_lines_per_read"],
        )
        if "error" not in initial_read:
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
        },
        "budget": {
            "max_read_calls": budget["max_read_calls"],
            "max_steps": budget["max_steps"],
            "max_input_tokens": budget["max_input_tokens"],
            "max_lines_per_read": budget["max_lines_per_read"],
        },
    }

    categories = ["semgrep_finding", "repository_metadata"]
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
    checkpoint: dict[str, Any] | None = None,
    before_model_call: Callable[[int, int], int | None] | None = None,
    after_model_call: Callable[[int | None, llm.LLMResponse | None, str, list[str], list[str], bool], None] | None = None,
    call_model=llm.chat_with_tools,
) -> ExecutionOutput:
    prompt = review_prompts.load_prompt(prompt_version)
    submit_tool = review_gatekeeper.submit_assessment_tool_schema()
    all_tools = REPO_TOOLS + [submit_tool]

    max_read_calls = int(budget["max_read_calls"])
    max_steps = int(budget["max_steps"])
    max_input_tokens = int(budget["max_input_tokens"])
    max_lines_per_read = int(budget["max_lines_per_read"])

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
    else:
        active_knowledge_context = dict(knowledge_context or {})
        prepared = build_initial_review_payload(
            root=root,
            finding=finding,
            report_revision=report_revision,
            confirmed_policy=confirmed_policy,
            budget=budget,
            knowledge_context=active_knowledge_context,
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
            "messages": messages,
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
            "next_turn_categories": turn_categories,
            "next_turn_files": turn_files,
        }

    def invoke(
        tools_for_turn: list[dict[str, Any]],
        *,
        turn_kind: str,
        turn_categories: list[str],
        turn_files: list[str],
    ) -> llm.LLMResponse:
        nonlocal steps_used, reported_input_tokens, reported_output_tokens
        nonlocal input_tokens_known, output_tokens_known, estimated_input_tokens, total_elapsed_ms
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
            )
            sent_outbound = True
        except llm.LLMError as exc:
            sent_outbound = exc.sent
            raise
        finally:
            if after_model_call is not None:
                after_model_call(ledger_id, response, turn_kind, turn_categories, turn_files, sent_outbound)

        steps_used += 1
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
        )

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
                gk = None
            else:
                gk, reason = validate_candidate(submit_call.arguments)
            if gk is not None:
                return make_output(gk), ""
            for tc in response.tool_calls:
                err_msg = reason if tc.id == submit_call.id else "Skipped because submit_assessment failed validation."
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": tc.name,
                    "content": json.dumps({"error": err_msg}),
                })
            return None, reason or "invalid_schema"

        messages.append({"role": "assistant", "text": response.text})
        gk, reason = validate_candidate(response.text)
        if gk is not None:
            return make_output(gk), ""
        return None, reason or "invalid_json"

    def run_correction(reason: str) -> ExecutionOutput:
        nonlocal correction_used
        if correction_used:
            raise ReviewValidationError(f"Assessment validation failed after retry ({reason}).")
        if steps_used >= max_steps:
            raise ReviewValidationError(
                f"Assessment validation failed ({reason}) and the step budget leaves no turn for a corrective retry."
            )
        correction_used = True
        messages.append({"role": "user", "content": review_prompts.CORRECTION_TEMPLATE.format(reason=reason)})
        retry_response = invoke(
            [submit_tool],
            turn_kind="corrective_retry",
            turn_categories=["validation_retry"],
            turn_files=[],
        )
        retry_submit = next((tc for tc in retry_response.tool_calls if tc.name == "submit_assessment"), None)
        out, retry_err = handle_submit_turn(retry_response, retry_submit)
        if out is not None:
            return out
        raise ReviewValidationError(f"Assessment validation failed after retry ({retry_err}).")

    # Main exploration loop (reserves final turn for forced submission when limits hit).
    try:
        while True:
            if budget_exhausted:
                break
            if estimated_input_tokens >= max_input_tokens:
                budget_exhausted = True
                budget_reason = f"input_tokens_limit ({estimated_input_tokens}/{max_input_tokens})"
                break
            if steps_used >= max_steps - 1:
                budget_exhausted = True
                budget_reason = f"steps_limit ({steps_used}/{max_steps})"
                break

            tools_for_step = [submit_tool] if next_turn_kind == "corrective_retry" else all_tools
            response = invoke(
                tools_for_step,
                turn_kind=next_turn_kind,
                turn_categories=next_turn_categories,
                turn_files=next_turn_files,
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

            for tc in response.tool_calls:
                if tc.parse_error or tc.arguments is None:
                    tool_result: dict[str, Any] = {"error": tc.parse_error or "Invalid tool arguments."}
                elif tc.name == "list_files":
                    subdir = str(tc.arguments.get("subdir", "")) if isinstance(tc.arguments.get("subdir", ""), str) else ""
                    glob = str(tc.arguments.get("glob", "")) if isinstance(tc.arguments.get("glob", ""), str) else ""
                    raw_limit = tc.arguments.get("limit", 100)
                    limit = raw_limit if type(raw_limit) is int else 100
                    tool_result = checkout.list_files(root, subdir=subdir, glob=glob, limit=limit)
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
                    regex = bool(tc.arguments.get("regex", False))
                    case_sensitive = bool(tc.arguments.get("case_sensitive", False))
                    raw_limit = tc.arguments.get("limit", 30)
                    limit = raw_limit if type(raw_limit) is int else 30
                    tool_result = checkout.search_code(
                        root,
                        query=query if isinstance(query, str) else "",
                        subdir=subdir,
                        glob=glob,
                        regex=regex,
                        case_sensitive=case_sensitive,
                        limit=limit,
                    )
                    hit_count = len(tool_result.get("matches", [])) if "error" not in tool_result else 0
                    detail = tool_result.get("error") or f"query={str(query)[:80]!r} ({hit_count} matches)"
                    ledger.record_action("search_code", detail, path=subdir or None)
                    if "error" not in tool_result:
                        next_turn_categories.append("code_search_results")
                        next_turn_files.extend(m["path"] for m in tool_result.get("matches", []))
                elif tc.name == "read_lines":
                    if read_calls_used >= max_read_calls:
                        budget_exhausted = True
                        budget_reason = f"read_calls_limit ({read_calls_used}/{max_read_calls})"
                        tool_result = {
                            "error": "Read call budget exhausted. Stop reading files and submit your assessment with unread layers marked."
                        }
                        ledger.record_action("read_lines", "budget exhausted", path=str(tc.arguments.get("path", "")) or None)
                    else:
                        req_path = tc.arguments.get("path", "")
                        req_start = tc.arguments.get("start_line")
                        req_end = tc.arguments.get("end_line")
                        read_calls_used += 1
                        if not isinstance(req_path, str):
                            tool_result = {"error": "path must be a string."}
                            ledger.record_action("read_lines", "error: invalid path")
                        else:
                            raw_read = checkout.read_lines(
                                root,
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

            if budget_exhausted:
                break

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
        )
        final_submit = next((tc for tc in final_response.tool_calls if tc.name == "submit_assessment"), None)
        out, err = handle_submit_turn(final_response, final_submit)
        if out is not None:
            return out
        return run_correction(err)
    except ReviewPaused:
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
        "read_calls_used": row["read_calls_used"],
        "steps_used": row["steps_used"],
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


def preview_review(db: sqlite3.Connection, project_id: int, result_id: int, req: ReviewRequest) -> dict[str, Any]:
    """Build a zero-side-effect outbound preview before sending any request to a model provider."""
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
    if req.extend_from_attempt_id is not None:
        prev = db.execute(
            "SELECT * FROM review_attempts WHERE id = ? AND result_id = ?",
            (req.extend_from_attempt_id, result_id),
        ).fetchone()
        if prev is None:
            raise HTTPException(404, "Previous review attempt unavailable.")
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
    kc = knowledge.assemble_context(db, project_id, result_id, finding, pinned_rev, write_cache=False)
    prepared = build_initial_review_payload(
        root=root,
        finding=finding,
        report_revision=report_rev,
        confirmed_policy=confirmed_policy,
        budget=budget,
        knowledge_context=kc,
    )
    prompt = review_prompts.load_prompt(req.prompt_version)
    est_in = _estimate_tokens(
        [{"role": "user", "content": json.dumps(prepared["initial_context"], ensure_ascii=False)}],
        prompt.full_system,
    )
    if req.prices is not None:
        in_rate, out_rate = req.prices.input, req.prices.output
    else:
        in_rate, out_rate = spending.get_model_pricing(db, profile_row["provider"], project["model"])
    est_first_turn_usd = spending.estimate_usd(est_in, llm.MAX_OUTPUT_TOKENS, in_rate, out_rate)
    spend_state = spending.summary(db)

    return {
        "destination": {
            "provider": profile_row["provider"],
            "endpoint": endpoint_url,
            "model": project["model"],
            "is_local": privacy.is_local_destination(endpoint_url),
        },
        "prompt_version": prompt.version,
        "prompt_digest": prompt.digest,
        "allowed_read_scope": {
            "checkout_path": str(root),
            "checkout_name": root.name,
            "revision": prepared["revision"],
            "revision_source": prepared["revision_source"],
            "allowed_tools": ["list_files", "search_code", "read_lines"],
            "blocked_dirs": sorted(checkout.BLOCKED_DIRS),
            "blocked_patterns": [".env", ".env.*", "*.pem", "*.key"],
            "skipped_dirs": prepared["coverage"]["skipped_dirs"],
            "budget": budget,
        },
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


def report_summary(db: sqlite3.Connection, project_id: int, report_id: int) -> dict[int, dict[str, Any]]:
    if not db.execute("SELECT 1 FROM reports WHERE id = ? AND project_id = ?", (report_id, project_id)).fetchone():
        raise HTTPException(404, "Saved report unavailable.")
    rows = db.execute("""
        SELECT a.id, a.result_id, a.state, a.raw_outcome, a.final_outcome, a.budget_exhausted,
               a.layers_json, a.policy_question, a.model, a.finished, a.error, a.pause_reason
        FROM report_results rr
        JOIN review_attempts a ON a.id = (SELECT max(id) FROM review_attempts WHERE result_id = rr.id)
        WHERE rr.report_id = ?
    """, (report_id,)).fetchall()
    out: dict[int, dict[str, Any]] = {}
    for row in rows:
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
        out[row["result_id"]] = {
            "id": row["id"],
            "state": row["state"],
            "raw_outcome": row["raw_outcome"],
            "final_outcome": row["final_outcome"],
            "budget_exhausted": bool(row["budget_exhausted"]),
            "pause_reason": row["pause_reason"],
            "unread_layers": unread,
            "has_policy_question": bool(row["policy_question"]) or q_id is not None,
            "question_id": q_id,
            "question_status": q_status,
            "needs_recheck": kstate["needs_recheck"],
            "recheck_reasons": kstate["recheck_reasons"],
            "model": row["model"],
            "finished": row["finished"],
            "error": row["error"],
        }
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


def enqueue(db: sqlite3.Connection, project_id: int, result_id: int, req: ReviewRequest) -> dict[str, Any]:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    reports.require_result(db, project_id, result_id)
    if req.prompt_version not in review_prompts.VERSIONS:
        raise HTTPException(400, "Unknown reviewer prompt version.")
    project = projects.get(db, project_id)
    if not project["checkout_path"]:
        raise HTTPException(409, "Connect a local checkout folder in Settings before running AI review.")
    root = checkout.resolve_root(project["checkout_path"])
    if not project["profile_id"] or not project["model"]:
        raise HTTPException(409, "Select a model connection in Settings before running AI review.")
    profile_row = connections.profile(db, project["profile_id"])
    connections.credential(profile_row)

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

    if req.prices is not None:
        in_rate, out_rate = req.prices.input, req.prices.output
    else:
        in_rate, out_rate = spending.get_model_pricing(db, profile_row["provider"], project["model"])

    prompt = review_prompts.load_prompt(req.prompt_version)
    cursor = db.execute("""
        INSERT INTO review_attempts(
            result_id, parent_attempt_id, profile_id, provider, model, prompt_version, prompt_digest,
            checkout_path, confirmed_policy, max_read_calls, max_steps, max_input_tokens,
            max_lines_per_read, input_rate, output_rate
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT DO NOTHING
    """, (
        result_id,
        parent_id,
        profile_row["id"],
        profile_row["provider"],
        project["model"],
        prompt.version,
        prompt.digest,
        str(root),
        confirmed_policy,
        budget["max_read_calls"],
        budget["max_steps"],
        budget["max_input_tokens"],
        budget["max_lines_per_read"],
        in_rate,
        out_rate,
    ))
    if not cursor.rowcount:
        raise HTTPException(409, "An AI review is already queued or running for this result.")
    return {"id": cursor.lastrowid}


def resume_attempt(db: sqlite3.Connection, project_id: int, result_id: int, attempt_id: int) -> dict[str, Any]:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    reports.require_result(db, project_id, result_id)
    row = db.execute(
        "SELECT * FROM review_attempts WHERE id = ? AND result_id = ?",
        (attempt_id, result_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Review attempt unavailable.")
    if row["state"] != "paused":
        raise HTTPException(409, "Only a paused review attempt can be resumed.")
    if not row["profile_id"]:
        raise HTTPException(409, "Connection profile unavailable. Reconnect a model in Settings.")
    profile_row = connections.profile(db, row["profile_id"])
    connections.credential(profile_row)
    checkout.resolve_root(row["checkout_path"])

    active = db.execute(
        "SELECT 1 FROM review_attempts WHERE result_id = ? AND state IN ('queued', 'running')",
        (result_id,),
    ).fetchone()
    if active is not None:
        raise HTTPException(409, "Another review is already queued or running for this result.")

    db.execute("""
        UPDATE review_attempts
        SET state = 'queued', pause_reason = NULL, error = NULL
        WHERE id = ? AND state = 'paused'
    """, (attempt_id,))
    return {"id": attempt_id, "state": "queued"}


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
    if row["state"] != "paused":
        raise HTTPException(409, "Only a paused review attempt can be finished as unresolved.")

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


def save_paused(
    db: sqlite3.Connection,
    attempt_id: int,
    pause_reason: str,
    checkpoint: dict[str, Any],
    partial: dict[str, Any],
    ledger: review_gatekeeper.ReadLedger,
) -> None:
    db.execute("BEGIN IMMEDIATE")
    updated = db.execute("""
        UPDATE review_attempts SET
            state = 'paused',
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
            pause_reason = ?,
            checkpoint_json = ?,
            error = NULL
        WHERE id = ? AND state = 'running'
    """, (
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
        pause_reason[:1000],
        json.dumps(checkpoint, ensure_ascii=False),
        attempt_id,
    )).rowcount
    if updated:
        _replace_ledger(db, attempt_id, ledger)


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
            coverage_json = ?,
            raw_outcome = ?,
            final_outcome = ?,
            summary = ?,
            layers_json = ?,
            policy_question = ?,
            assumptions_json = ?,
            gatekeeper_notes_json = ?,
            pause_reason = NULL,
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


def save_failure(
    db: sqlite3.Connection,
    attempt_id: int,
    error: str,
    ledger: review_gatekeeper.ReadLedger | None = None,
    partial: dict[str, Any] | None = None,
) -> None:
    db.execute("BEGIN IMMEDIATE")
    if partial is not None:
        updated = db.execute("""
            UPDATE review_attempts SET
                state = 'failed',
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
                checkpoint_json = NULL,
                error = ?,
                finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE id = ? AND state = 'running'
        """, (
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
            error[:1000],
            attempt_id,
        )).rowcount
    else:
        updated = db.execute("""
            UPDATE review_attempts SET
                state = 'failed',
                checkpoint_json = NULL,
                error = ?,
                finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE id = ? AND state = 'running'
        """, (error[:1000], attempt_id)).rowcount
    if updated and ledger is not None:
        _replace_ledger(db, attempt_id, ledger)
