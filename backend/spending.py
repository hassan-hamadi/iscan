"""Configurable USD spending limits, model pricing, in-flight reservation, and reconciliation."""

from datetime import datetime, timezone
import sqlite3
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import connections

DEFAULT_PER_RUN_USD = 2.0
DEFAULT_PER_DAY_USD = 5.0
DEFAULT_PER_MONTH_USD = 25.0
DEFAULT_WARNING_PCT = 80
DEFAULT_MAX_CONCURRENCY = 2

FACTORY_LIMITS = {
    "per_run_usd": DEFAULT_PER_RUN_USD,
    "per_day_usd": DEFAULT_PER_DAY_USD,
    "per_month_usd": DEFAULT_PER_MONTH_USD,
    "warning_pct": DEFAULT_WARNING_PCT,
    "max_concurrency": DEFAULT_MAX_CONCURRENCY,
    "auto_increase": False,
}

UsdLimit = Annotated[float, Field(ge=0.0, le=100_000.0, allow_inf_nan=False)]
RatePerMillion = Annotated[float, Field(ge=0.0, le=1_000_000.0, allow_inf_nan=False)]
WarningPct = Annotated[int, Field(ge=1, le=100)]
Concurrency = Annotated[int, Field(ge=1, le=8)]


class SpendingLimitPaused(Exception):
    """Raised before sending an LLM request when reserving estimated spend would exceed an active limit."""

    def __init__(self, limit_kind: str, current_usd: float, limit_usd: float, estimated_turn_usd: float):
        self.limit_kind = limit_kind
        self.current_usd = current_usd
        self.limit_usd = limit_usd
        self.estimated_turn_usd = estimated_turn_usd
        labels = {"per_run": "Per-run", "per_day": "Daily", "per_month": "Monthly"}
        label = labels.get(limit_kind, limit_kind)
        super().__init__(
            f"{label} spending limit reached (${current_usd:.4f} used/reserved + "
            f"${estimated_turn_usd:.4f} estimated exceeds ${limit_usd:.2f}). "
            "Raise the limit manually to resume, resume later, or finish with unresolved items."
        )


def _reject_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("Numeric values cannot be booleans.")
    return value


class SpendingLimitsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    per_run_usd: UsdLimit
    per_day_usd: UsdLimit
    per_month_usd: UsdLimit
    warning_pct: WarningPct
    max_concurrency: Concurrency
    auto_increase: Literal[False] = False

    @field_validator("per_run_usd", "per_day_usd", "per_month_usd", "warning_pct", "max_concurrency", mode="before")
    @classmethod
    def reject_bool_limits(cls, value: Any) -> Any:
        return _reject_bool(value)


class ModelPricingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=256)
    input_rate: RatePerMillion
    output_rate: RatePerMillion

    @field_validator("input_rate", "output_rate", mode="before")
    @classmethod
    def reject_bool_rates(cls, value: Any) -> Any:
        return _reject_bool(value)


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS spending_limits (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            per_run_usd REAL NOT NULL DEFAULT 2.0,
            per_day_usd REAL NOT NULL DEFAULT 5.0,
            per_month_usd REAL NOT NULL DEFAULT 25.0,
            warning_pct INTEGER NOT NULL DEFAULT 80,
            max_concurrency INTEGER NOT NULL DEFAULT 2,
            auto_increase INTEGER NOT NULL DEFAULT 0 CHECK (auto_increase = 0)
        )
    """)
    db.execute("""
        INSERT OR IGNORE INTO spending_limits(
            id, per_run_usd, per_day_usd, per_month_usd, warning_pct, max_concurrency, auto_increase
        )
        VALUES (1, ?, ?, ?, ?, ?, 0)
    """, (
        DEFAULT_PER_RUN_USD,
        DEFAULT_PER_DAY_USD,
        DEFAULT_PER_MONTH_USD,
        DEFAULT_WARNING_PCT,
        DEFAULT_MAX_CONCURRENCY,
    ))
    db.execute("""
        CREATE TABLE IF NOT EXISTS model_pricing (
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            input_rate REAL NOT NULL,
            output_rate REAL NOT NULL,
            updated TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            PRIMARY KEY (provider, model)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS spend_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            attempt_id INTEGER REFERENCES review_attempts(id) ON DELETE SET NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('reserved', 'reconciled', 'released')),
            reserved_usd REAL NOT NULL DEFAULT 0.0,
            actual_usd REAL,
            input_tokens INTEGER,
            output_tokens INTEGER,
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            updated TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS spend_ledger_created ON spend_ledger(created, state)")
    db.execute("CREATE INDEX IF NOT EXISTS spend_ledger_attempt ON spend_ledger(attempt_id, state)")


def release_orphaned_reservations(db: sqlite3.Connection) -> None:
    """Release any stale reserved rows left over from a hard process crash on startup."""
    db.execute("""
        UPDATE spend_ledger
        SET state = 'released', reserved_usd = 0.0, actual_usd = 0.0,
            updated = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE state = 'reserved'
    """)


def get_limits(db: sqlite3.Connection) -> dict[str, Any]:
    row = db.execute("""
        SELECT per_run_usd, per_day_usd, per_month_usd, warning_pct, max_concurrency, auto_increase
        FROM spending_limits WHERE id = 1
    """).fetchone()
    if row is None:
        return dict(FACTORY_LIMITS)
    return {
        "per_run_usd": float(row["per_run_usd"]),
        "per_day_usd": float(row["per_day_usd"]),
        "per_month_usd": float(row["per_month_usd"]),
        "warning_pct": int(row["warning_pct"]),
        "max_concurrency": int(row["max_concurrency"]),
        "auto_increase": False,
    }


def save_limits(db: sqlite3.Connection, data: SpendingLimitsInput) -> dict[str, Any]:
    db.execute("""
        INSERT INTO spending_limits(
            id, per_run_usd, per_day_usd, per_month_usd, warning_pct, max_concurrency, auto_increase
        )
        VALUES (1, ?, ?, ?, ?, ?, 0)
        ON CONFLICT(id) DO UPDATE SET
            per_run_usd = excluded.per_run_usd,
            per_day_usd = excluded.per_day_usd,
            per_month_usd = excluded.per_month_usd,
            warning_pct = excluded.warning_pct,
            max_concurrency = excluded.max_concurrency,
            auto_increase = 0
    """, (
        data.per_run_usd,
        data.per_day_usd,
        data.per_month_usd,
        data.warning_pct,
        data.max_concurrency,
    ))
    return get_limits(db)


def list_pricing(db: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT provider, model, input_rate, output_rate, updated FROM model_pricing ORDER BY provider, model"
    ).fetchall()
    return [dict(r) for r in rows]


def get_model_pricing(db: sqlite3.Connection, provider: str, model: str) -> tuple[float | None, float | None]:
    row = db.execute(
        "SELECT input_rate, output_rate FROM model_pricing WHERE provider = ? AND model = ?",
        (provider, model),
    ).fetchone()
    if row is None:
        return None, None
    return float(row["input_rate"]), float(row["output_rate"])


def save_model_pricing(db: sqlite3.Connection, data: ModelPricingInput) -> dict[str, Any]:
    if data.provider not in connections.PRESETS:
        raise HTTPException(400, "Unknown provider preset.")
    model = data.model.strip()
    if not model:
        raise HTTPException(422, "Model ID is required.")
    db.execute("""
        INSERT INTO model_pricing(provider, model, input_rate, output_rate, updated)
        VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        ON CONFLICT(provider, model) DO UPDATE SET
            input_rate = excluded.input_rate,
            output_rate = excluded.output_rate,
            updated = excluded.updated
    """, (data.provider, model, data.input_rate, data.output_rate))
    return {
        "provider": data.provider,
        "model": model,
        "input_rate": data.input_rate,
        "output_rate": data.output_rate,
    }


def delete_model_pricing(db: sqlite3.Connection, provider: str, model: str) -> None:
    db.execute("DELETE FROM model_pricing WHERE provider = ? AND model = ?", (provider, model.strip()))


def _utc_bounds() -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    day_start = now.strftime("%Y-%m-%dT00:00:00.000Z")
    month_start = now.strftime("%Y-%m-01T00:00:00.000Z")
    return day_start, month_start


def _window_spend(db: sqlite3.Connection, since_iso: str) -> tuple[float, float]:
    row = db.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN state = 'reconciled' THEN COALESCE(actual_usd, 0.0) ELSE 0.0 END), 0.0) AS reconciled,
            COALESCE(SUM(CASE WHEN state = 'reserved' THEN reserved_usd ELSE 0.0 END), 0.0) AS reserved
        FROM spend_ledger
        WHERE created >= ?
    """, (since_iso,)).fetchone()
    return float(row["reconciled"]), float(row["reserved"])


def attempt_spend(db: sqlite3.Connection, attempt_id: int) -> tuple[float, float]:
    row = db.execute("""
        SELECT
            COALESCE(SUM(CASE WHEN state = 'reconciled' THEN COALESCE(actual_usd, 0.0) ELSE 0.0 END), 0.0) AS reconciled,
            COALESCE(SUM(CASE WHEN state = 'reserved' THEN reserved_usd ELSE 0.0 END), 0.0) AS reserved
        FROM spend_ledger
        WHERE attempt_id = ?
    """, (attempt_id,)).fetchone()
    return float(row["reconciled"]), float(row["reserved"])


def summary(db: sqlite3.Connection) -> dict[str, Any]:
    limits = get_limits(db)
    day_start, month_start = _utc_bounds()
    day_rec, day_res = _window_spend(db, day_start)
    month_rec, month_res = _window_spend(db, month_start)
    day_total = day_rec + day_res
    month_total = month_rec + month_res
    active_requests = db.execute(
        "SELECT count(*) FROM spend_ledger WHERE state = 'reserved'"
    ).fetchone()[0]

    day_pct = round((day_total / limits["per_day_usd"]) * 100, 1) if limits["per_day_usd"] > 0 else (100.0 if day_total > 0 else 0.0)
    month_pct = round((month_total / limits["per_month_usd"]) * 100, 1) if limits["per_month_usd"] > 0 else (100.0 if month_total > 0 else 0.0)

    warnings: list[str] = []
    warn = limits["warning_pct"]
    if day_pct >= warn:
        warnings.append(
            f"Daily spend is at {day_pct:.1f}% of your ${limits['per_day_usd']:.2f} limit "
            f"(${day_total:.4f} reconciled + reserved)."
        )
    if month_pct >= warn:
        warnings.append(
            f"Monthly spend is at {month_pct:.1f}% of your ${limits['per_month_usd']:.2f} limit "
            f"(${month_total:.4f} reconciled + reserved)."
        )

    return {
        "factory": dict(FACTORY_LIMITS),
        "limits": limits,
        "usage": {
            "day_reconciled_usd": round(day_rec, 6),
            "day_reserved_usd": round(day_res, 6),
            "day_total_usd": round(day_total, 6),
            "day_pct": day_pct,
            "month_reconciled_usd": round(month_rec, 6),
            "month_reserved_usd": round(month_res, 6),
            "month_total_usd": round(month_total, 6),
            "month_pct": month_pct,
            "active_requests": active_requests,
        },
        "warnings": warnings,
        "pricing": list_pricing(db),
    }


def estimate_usd(
    input_tokens: int,
    output_tokens: int,
    input_rate: float | None,
    output_rate: float | None,
) -> float | None:
    if input_rate is None or output_rate is None:
        return None
    return (input_rate * max(0, input_tokens) + output_rate * max(0, output_tokens)) / 1_000_000.0


def reserve_turn(
    db: sqlite3.Connection,
    *,
    project_id: int,
    attempt_id: int | None,
    provider: str,
    model: str,
    estimated_input_tokens: int,
    estimated_output_tokens: int,
    input_rate: float | None,
    output_rate: float | None,
) -> int:
    """Atomically check active spending limits and reserve estimated spend for one in-flight model call."""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    limits = get_limits(db)
    est = estimate_usd(estimated_input_tokens, estimated_output_tokens, input_rate, output_rate)
    reserved_amount = est if est is not None else 0.0

    if est is not None:
        if attempt_id is not None:
            run_rec, run_res = attempt_spend(db, attempt_id)
            run_used = run_rec + run_res
            if run_used + reserved_amount > limits["per_run_usd"] + 1e-12:
                raise SpendingLimitPaused("per_run", run_used, limits["per_run_usd"], reserved_amount)
        day_start, month_start = _utc_bounds()
        day_rec, day_res = _window_spend(db, day_start)
        day_used = day_rec + day_res
        if day_used + reserved_amount > limits["per_day_usd"] + 1e-12:
            raise SpendingLimitPaused("per_day", day_used, limits["per_day_usd"], reserved_amount)
        month_rec, month_res = _window_spend(db, month_start)
        month_used = month_rec + month_res
        if month_used + reserved_amount > limits["per_month_usd"] + 1e-12:
            raise SpendingLimitPaused("per_month", month_used, limits["per_month_usd"], reserved_amount)

    return db.execute("""
        INSERT INTO spend_ledger(project_id, attempt_id, provider, model, state, reserved_usd)
        VALUES (?, ?, ?, ?, 'reserved', ?)
    """, (project_id, attempt_id, provider, model, reserved_amount)).lastrowid


def reconcile_turn(
    db: sqlite3.Connection,
    ledger_id: int,
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    input_rate: float | None,
    output_rate: float | None,
) -> float | None:
    actual = (
        estimate_usd(input_tokens, output_tokens, input_rate, output_rate)
        if input_tokens is not None and output_tokens is not None
        else None
    )
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("""
        UPDATE spend_ledger
        SET state = 'reconciled', reserved_usd = 0.0, actual_usd = ?,
            input_tokens = ?, output_tokens = ?,
            updated = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE id = ?
    """, (actual, input_tokens, output_tokens, ledger_id))
    return actual


def release_turn(db: sqlite3.Connection, ledger_id: int) -> None:
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("""
        UPDATE spend_ledger
        SET state = 'released', reserved_usd = 0.0, actual_usd = 0.0,
            updated = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE id = ? AND state = 'reserved'
    """, (ledger_id,))
