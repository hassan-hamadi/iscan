"""Global defaults and per-project overrides for AI review context budgets."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from . import projects

DEFAULT_MAX_READ_CALLS = 12
DEFAULT_MAX_STEPS = 16
# Limits the estimated input of each model turn, not the sum across turns.
DEFAULT_MAX_INPUT_TOKENS = 64_000
# The cumulative-budget factory default, migrated once to the per-turn default.
LEGACY_DEFAULT_MAX_INPUT_TOKENS = 32_000
DEFAULT_MAX_LINES_PER_READ = 200

EXTEND_READ_CALLS = 8
EXTEND_STEPS = 10
# Under per-turn semantics this raises the per-turn cap.
EXTEND_INPUT_TOKENS = 32_000

MAX_READ_CALLS_CAP = 200
MAX_STEPS_CAP = 250
MAX_INPUT_TOKENS_CAP = 500_000
MAX_LINES_PER_READ_CAP = 500

ReadCalls = Annotated[int, Field(ge=1, le=MAX_READ_CALLS_CAP)]
Steps = Annotated[int, Field(ge=2, le=MAX_STEPS_CAP)]
InputTokens = Annotated[int, Field(ge=2_000, le=MAX_INPUT_TOKENS_CAP)]
LinesPerRead = Annotated[int, Field(ge=20, le=MAX_LINES_PER_READ_CAP)]

PER_TURN_MIGRATION = "global_budget_per_turn_input_64000"

FIELDS = ("max_read_calls", "max_steps", "max_input_tokens", "max_lines_per_read")
FACTORY_DEFAULTS = {
    "max_read_calls": DEFAULT_MAX_READ_CALLS,
    "max_steps": DEFAULT_MAX_STEPS,
    "max_input_tokens": DEFAULT_MAX_INPUT_TOKENS,
    "max_lines_per_read": DEFAULT_MAX_LINES_PER_READ,
}


class GlobalBudgetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    max_read_calls: ReadCalls
    max_steps: Steps
    max_input_tokens: InputTokens
    max_lines_per_read: LinesPerRead


class ProjectBudgetOverride(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    max_read_calls: ReadCalls | None = None
    max_steps: Steps | None = None
    max_input_tokens: InputTokens | None = None
    max_lines_per_read: LinesPerRead | None = None


def initialize(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS global_budgets (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            max_read_calls INTEGER NOT NULL DEFAULT 12,
            max_steps INTEGER NOT NULL DEFAULT 16,
            max_input_tokens INTEGER NOT NULL DEFAULT 64000,
            max_lines_per_read INTEGER NOT NULL DEFAULT 200
        )
    """)
    db.execute("""
        INSERT OR IGNORE INTO global_budgets(id, max_read_calls, max_steps, max_input_tokens, max_lines_per_read)
        VALUES (1, ?, ?, ?, ?)
    """, (
        DEFAULT_MAX_READ_CALLS,
        DEFAULT_MAX_STEPS,
        DEFAULT_MAX_INPUT_TOKENS,
        DEFAULT_MAX_LINES_PER_READ,
    ))
    # Runs once per database. The marker keeps a value the user later sets to 32,000 on purpose.
    db.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            name TEXT PRIMARY KEY,
            applied TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
    """)
    if db.execute("SELECT 1 FROM schema_migrations WHERE name = ?", (PER_TURN_MIGRATION,)).fetchone() is None:
        db.execute(
            "UPDATE global_budgets SET max_input_tokens = ? WHERE id = 1 AND max_input_tokens = ?",
            (DEFAULT_MAX_INPUT_TOKENS, LEGACY_DEFAULT_MAX_INPUT_TOKENS),
        )
        db.execute("INSERT INTO schema_migrations(name) VALUES (?)", (PER_TURN_MIGRATION,))
    db.execute("""
        CREATE TABLE IF NOT EXISTS project_budgets (
            project_id INTEGER PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
            max_read_calls INTEGER,
            max_steps INTEGER,
            max_input_tokens INTEGER,
            max_lines_per_read INTEGER
        )
    """)


def get_global(db) -> dict:
    row = db.execute(
        "SELECT max_read_calls, max_steps, max_input_tokens, max_lines_per_read FROM global_budgets WHERE id = 1"
    ).fetchone()
    if row is None:
        return dict(FACTORY_DEFAULTS)
    return dict(row)


def save_global(db, data: GlobalBudgetInput) -> dict:
    db.execute("""
        INSERT INTO global_budgets(id, max_read_calls, max_steps, max_input_tokens, max_lines_per_read)
        VALUES (1, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            max_read_calls = excluded.max_read_calls,
            max_steps = excluded.max_steps,
            max_input_tokens = excluded.max_input_tokens,
            max_lines_per_read = excluded.max_lines_per_read
    """, (data.max_read_calls, data.max_steps, data.max_input_tokens, data.max_lines_per_read))
    return get_global(db)


def get_project_budget(db, project_id: int) -> dict:
    projects.get(db, project_id)
    defaults = get_global(db)
    row = db.execute("""
        SELECT max_read_calls, max_steps, max_input_tokens, max_lines_per_read
        FROM project_budgets WHERE project_id = ?
    """, (project_id,)).fetchone()
    override = dict(row) if row is not None else {field: None for field in FIELDS}
    effective = {
        field: override[field] if override[field] is not None else defaults[field]
        for field in FIELDS
    }
    return {
        "factory": dict(FACTORY_DEFAULTS),
        "defaults": defaults,
        "override": override,
        "effective": effective,
    }


def save_project_budget(db, project_id: int, data: ProjectBudgetOverride) -> dict:
    projects.get(db, project_id)
    values = data.model_dump()
    if all(values[field] is None for field in FIELDS):
        db.execute("DELETE FROM project_budgets WHERE project_id = ?", (project_id,))
    else:
        db.execute("""
            INSERT INTO project_budgets(project_id, max_read_calls, max_steps, max_input_tokens, max_lines_per_read)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(project_id) DO UPDATE SET
                max_read_calls = excluded.max_read_calls,
                max_steps = excluded.max_steps,
                max_input_tokens = excluded.max_input_tokens,
                max_lines_per_read = excluded.max_lines_per_read
        """, (
            project_id,
            values["max_read_calls"],
            values["max_steps"],
            values["max_input_tokens"],
            values["max_lines_per_read"],
        ))
    return get_project_budget(db, project_id)


def clear_project_budget(db, project_id: int) -> dict:
    projects.get(db, project_id)
    db.execute("DELETE FROM project_budgets WHERE project_id = ?", (project_id,))
    return get_project_budget(db, project_id)


def extend_budget(current: dict) -> dict:
    return {
        "max_read_calls": min(MAX_READ_CALLS_CAP, int(current["max_read_calls"]) + EXTEND_READ_CALLS),
        "max_steps": min(MAX_STEPS_CAP, int(current["max_steps"]) + EXTEND_STEPS),
        "max_input_tokens": min(MAX_INPUT_TOKENS_CAP, int(current["max_input_tokens"]) + EXTEND_INPUT_TOKENS),
        "max_lines_per_read": min(MAX_LINES_PER_READ_CAP, int(current["max_lines_per_read"])),
    }
