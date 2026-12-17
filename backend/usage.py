"""Project-local accounting for explicit connection tests."""

from typing import Annotated

from pydantic import BaseModel, Field

from . import projects

Rate = Annotated[float, Field(ge=0, le=1_000_000, allow_inf_nan=False)]


class Prices(BaseModel):
    input: Rate
    output: Rate


class TestSelection(projects.Selection):
    prices: Prices | None = None


def initialize(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS connection_tests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            elapsed_ms INTEGER NOT NULL,
            error TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            input_rate REAL,
            output_rate REAL
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS tests_project ON connection_tests(project_id, id)")


def record(db, project_id, provider, selection, elapsed_ms, tokens, error):
    prices = selection.prices
    db.execute("""
        INSERT INTO connection_tests(project_id, provider, model, elapsed_ms, error, input_tokens, output_tokens,
                                     input_rate, output_rate)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (project_id, provider, selection.model, elapsed_ms, error, *tokens,
          prices.input if prices else None, prices.output if prices else None))


def history(db, project_id, before):
    projects.get(db, project_id)
    rows = db.execute("""
        SELECT id, created, provider, model, elapsed_ms, error, input_tokens, output_tokens,
               input_rate, output_rate,
               (input_rate * input_tokens + output_rate * output_tokens) / 1000000.0 AS estimated_usd
        FROM connection_tests WHERE project_id = ? AND (? IS NULL OR id < ?)
        ORDER BY id DESC LIMIT 21
    """, (project_id, before, before)).fetchall()
    return {"tests": [dict(r) for r in rows[:20]], "more": len(rows) > 20}
