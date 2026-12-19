"""Detect and refresh saved finding excerpts that no longer match the checkout (I7).

Semgrep line numbers belong to the commit that was scanned. After edits the same numbers can point at
different code, so a refresh relocates the finding's own lines instead of re-reading the old numbers."""

import sqlite3
from pathlib import Path
from typing import Any

from . import checkout

FRESH = "fresh"
RELOCATABLE = "relocatable"
STALE = "stale"
UNKNOWN = "unknown"
RESCAN = "rescan_recommended"


def excerpt_state(root: Path, finding: dict[str, Any]) -> dict[str, Any]:
    """Compare a saved excerpt with the current file.

    Returns {state, delta, lines}: fresh when the saved text still sits at its lines, relocatable when the
    finding's own lines occur exactly once elsewhere (delta is the line shift), stale otherwise, and
    unknown when there is no saved excerpt to compare."""
    source = finding.get("source")
    if source is None:
        return {"state": UNKNOWN, "delta": 0, "lines": None}
    resolved, _ = checkout.resolve_repo_file(root, finding["path"])
    lines = checkout.read_repo_lines(resolved) if resolved is not None else None
    if not isinstance(lines, list):
        return {"state": STALE, "delta": 0, "lines": None}
    start, end = int(finding["start"]), int(finding["end"])
    saved = source.split("\n")
    saved_start = int(finding.get("source_start") or start)
    if lines[saved_start - 1 : saved_start - 1 + len(saved)] == saved:
        return {"state": FRESH, "delta": 0, "lines": lines}
    matched = saved[start - saved_start : end - saved_start + 1]
    if not matched:
        return {"state": STALE, "delta": 0, "lines": lines}
    hits = [
        index for index in range(len(lines) - len(matched) + 1)
        if lines[index : index + len(matched)] == matched
    ]
    if len(hits) != 1:
        return {"state": STALE, "delta": 0, "lines": lines}
    # A zero delta means only the surrounding context changed; the refresh re-extracts it.
    return {"state": RELOCATABLE, "delta": hits[0] + 1 - start, "lines": lines}


def _result_rows(db: sqlite3.Connection, report_id: int, result_ids: list[int] | None) -> list[sqlite3.Row]:
    rows = db.execute("""
        SELECT id, path, start_line AS start, end_line AS end, source, source_start, source_end, stale_state
        FROM report_results WHERE report_id = ? ORDER BY id
    """, (report_id,)).fetchall()
    if result_ids is not None:
        wanted = set(result_ids)
        rows = [row for row in rows if row["id"] in wanted]
    return rows


def check_report(db: sqlite3.Connection, report_id: int, root: Path) -> dict[str, Any]:
    report = db.execute("SELECT scanned_commit FROM reports WHERE id = ?", (report_id,)).fetchone()
    head = checkout.inspect_revision(root)["commit"]
    states: dict[int, str] = {}
    for row in _result_rows(db, report_id, None):
        state = excerpt_state(root, dict(row))["state"]
        states[row["id"]] = RESCAN if state == STALE else state
    counts = {key: 0 for key in (FRESH, RELOCATABLE, RESCAN, UNKNOWN)}
    for state in states.values():
        counts[state] += 1
    scanned = report["scanned_commit"] if report else None
    return {
        "head": head,
        "scanned_commit": scanned,
        "head_changed": bool(head and scanned and head != scanned),
        "counts": counts,
        "results": states,
    }


def refresh_report(
    db: sqlite3.Connection, report_id: int, root: Path, result_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Relocate and re-extract excerpts that can be refreshed, and flag the rest for a rescan."""
    refreshed = flagged = 0
    for row in _result_rows(db, report_id, result_ids):
        found = excerpt_state(root, dict(row))
        if found["state"] == FRESH:
            if row["stale_state"] is not None:
                db.execute("UPDATE report_results SET stale_state = NULL WHERE id = ?", (row["id"],))
            continue
        if found["state"] == UNKNOWN:
            continue
        if found["state"] == RELOCATABLE:
            start, end = row["start"] + found["delta"], row["end"] + found["delta"]
            source, source_start, source_end, reason, _ = checkout.extract_excerpt(
                found["lines"], start, end, checkout.MAX_EXCERPT_UNITS,
            )
            if reason is None and source is not None:
                db.execute("""
                    UPDATE report_results
                    SET start_line = ?, end_line = ?, source = ?, source_start = ?, source_end = ?, stale_state = NULL
                    WHERE id = ?
                """, (start, end, source, source_start, source_end, row["id"]))
                refreshed += 1
                continue
        db.execute("UPDATE report_results SET stale_state = ? WHERE id = ?", (RESCAN, row["id"]))
        flagged += 1

    status = check_report(db, report_id, root)
    if status["head"] and status["counts"][RELOCATABLE] == 0 and status["counts"][RESCAN] == 0:
        db.execute("UPDATE reports SET scanned_commit = ? WHERE id = ?", (status["head"], report_id))
        status = check_report(db, report_id, root)
    return {**status, "refreshed": refreshed, "flagged": flagged}
