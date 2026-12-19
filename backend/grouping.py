"""Group findings that point at the same request handler so one review covers them all (I6).

The Django and Laravel packs flag the route, the view or controller, and the ORM lookup separately,
so one endpoint can produce several findings that ask the same authorization question."""

import ast
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from . import checkout

# Handler-level findings make the best group primary: they sit where the trace starts.
PRIMARY_SURFACES = ("drf-view", "controller-binding")
PHP_FUNCTION_RE = re.compile(r"\bfunction\s+(\w+)\s*\(")
PHP_CLASS_RE = re.compile(r"\bclass\s+(\w+)")
PHP_ROUTE_ARRAY_RE = re.compile(r"\[\s*\\?([\w\\]+)::class\s*,\s*['\"](\w+)['\"]\s*\]")
PHP_ROUTE_STRING_RE = re.compile(r"['\"]([\w\\]+)@(\w+)['\"]")


def initialize(db: sqlite3.Connection) -> None:
    # Groups cascade only through reports. A second foreign key path to report_results would break the
    # rename-and-drop upgrade in reports.initialize, and results are only ever deleted with their report.
    db.execute("""
        CREATE TABLE IF NOT EXISTS result_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
            label TEXT NOT NULL,
            primary_result_id INTEGER NOT NULL
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS result_groups_report ON result_groups(report_id)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS result_group_members (
            result_id INTEGER PRIMARY KEY,
            group_id INTEGER NOT NULL REFERENCES result_groups(id) ON DELETE CASCADE
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS result_group_members_group ON result_group_members(group_id)")


def _is_route(finding: dict[str, Any]) -> bool:
    surface = (finding.get("metadata") or {}).get("surface")
    return surface == "route" or ".route." in finding["rule"]


def _python_handler(tree: ast.Module, line: int) -> str | None:
    for node in tree.body:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            if first <= line <= (node.end_lineno or node.lineno):
                return node.name
    return None


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _python_route_target(tree: ast.Module, line: int) -> str | None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _call_name(node.func) not in ("path", "re_path"):
            continue
        if not (node.lineno <= line <= (node.end_lineno or node.lineno)) or len(node.args) < 2:
            continue
        target = node.args[1]
        if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute) and target.func.attr == "as_view":
            return _call_name(target.func.value)
        if isinstance(target, (ast.Name, ast.Attribute)):
            return _call_name(target)
    return None


def _php_handler(lines: list[str], line: int) -> tuple[str, str] | None:
    """(class, method) for the method whose body encloses the 1-based line, using brace depth."""
    target = min(line, len(lines))
    for fn_index in range(target - 1, -1, -1):
        match = PHP_FUNCTION_RE.search(lines[fn_index])
        if not match:
            continue
        depth, opened = 0, False
        for text in lines[fn_index:target - 1]:
            for char in text:
                if char == "{":
                    depth, opened = depth + 1, True
                elif char == "}":
                    depth -= 1
            if opened and depth <= 0:
                return None
        for class_index in range(fn_index, -1, -1):
            class_match = PHP_CLASS_RE.search(lines[class_index])
            if class_match:
                return class_match.group(1), match.group(1)
        return None
    return None


def _php_route_target(text: str) -> tuple[str, str] | None:
    match = PHP_ROUTE_ARRAY_RE.search(text) or PHP_ROUTE_STRING_RE.search(text)
    if not match:
        return None
    return match.group(1).rsplit("\\", 1)[-1], match.group(2)


def compute_groups(root: Path, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return groups of at least two findings sharing a handler: {label, primary_id, member_ids}."""
    parsed: dict[str, Any] = {}

    def load(path: str):
        if path not in parsed:
            resolved, _ = checkout.resolve_repo_file(root, path)
            lines = checkout.read_repo_lines(resolved) if resolved is not None else None
            if not isinstance(lines, list):
                parsed[path] = None
            elif path.endswith(".py"):
                try:
                    parsed[path] = ("py", ast.parse("\n".join(lines)), lines)
                except (SyntaxError, ValueError, RecursionError):
                    parsed[path] = None
            elif path.endswith(".php"):
                parsed[path] = ("php", None, lines)
            else:
                parsed[path] = None
        return parsed[path]

    keys: dict[int, tuple] = {}
    labels: dict[tuple, str] = {}
    routes: list[tuple[dict[str, Any], Any]] = []
    for finding in findings:
        loaded = load(finding["path"])
        if loaded is None:
            continue
        kind, tree, lines = loaded
        line = int(finding["start"])
        if _is_route(finding):
            target = (
                _python_route_target(tree, line) if kind == "py"
                else _php_route_target(lines[line - 1] if line <= len(lines) else "")
            )
            if target:
                routes.append((finding, target))
            continue
        if kind == "py":
            handler = _python_handler(tree, line)
            if handler:
                key = ("py", handler)
                keys[finding["id"]] = key
                labels[key] = handler
        else:
            handler = _php_handler(lines, line)
            if handler:
                key = ("php", handler[0], handler[1])
                keys[finding["id"]] = key
                labels[key] = f"{handler[0]}@{handler[1]}"

    # A route joins the handler it names only when exactly one handler key matches.
    for finding, target in routes:
        wanted = ("py", target) if isinstance(target, str) else ("php", target[0], target[1])
        if wanted in labels:
            keys[finding["id"]] = wanted

    by_key: dict[tuple, list[dict[str, Any]]] = {}
    for finding in findings:
        key = keys.get(finding["id"])
        if key is not None:
            by_key.setdefault(key, []).append(finding)

    groups = []
    for key, members in by_key.items():
        if len(members) < 2:
            continue
        ranked = sorted(
            members,
            key=lambda f: (
                0 if (f.get("metadata") or {}).get("surface") in PRIMARY_SURFACES else 1 if not _is_route(f) else 2,
                f["id"],
            ),
        )
        groups.append({
            "label": labels[key],
            "primary_id": ranked[0]["id"],
            "member_ids": sorted(f["id"] for f in members),
        })
    return groups


def assign(db: sqlite3.Connection, report_id: int, root: Path) -> int:
    """Compute and store groups for a report once. Returns the number of groups stored."""
    if db.execute("SELECT 1 FROM result_groups WHERE report_id = ? LIMIT 1", (report_id,)).fetchone():
        return 0
    findings = [
        {
            "id": row["id"],
            "rule": row["rule"],
            "path": row["path"],
            "start": row["start_line"],
            "metadata": json.loads(row["metadata"]) if row["metadata"] else None,
        }
        for row in db.execute(
            "SELECT id, rule, path, start_line, metadata FROM report_results WHERE report_id = ? ORDER BY id",
            (report_id,),
        )
    ]
    groups = compute_groups(root, findings)
    for group in groups:
        group_id = db.execute(
            "INSERT INTO result_groups(report_id, label, primary_result_id) VALUES (?, ?, ?)",
            (report_id, group["label"], group["primary_id"]),
        ).lastrowid
        db.executemany(
            "INSERT OR IGNORE INTO result_group_members(result_id, group_id) VALUES (?, ?)",
            [(rid, group_id) for rid in group["member_ids"]],
        )
    return len(groups)


def group_info(db: sqlite3.Connection, report_id: int) -> dict[int, dict[str, Any]]:
    rows = db.execute("""
        SELECT m.result_id, g.id AS group_id, g.label, g.primary_result_id,
               (SELECT count(*) FROM result_group_members x WHERE x.group_id = g.id) AS size
        FROM result_groups g JOIN result_group_members m ON m.group_id = g.id
        WHERE g.report_id = ?
    """, (report_id,)).fetchall()
    return {
        row["result_id"]: {
            "id": row["group_id"],
            "label": row["label"],
            "primary_result_id": row["primary_result_id"],
            "size": row["size"],
        }
        for row in rows
    }


def related_findings(db: sqlite3.Connection, result_id: int) -> list[dict[str, Any]]:
    """The other members of the group this result is primary of, as locations for the review's first message."""
    rows = db.execute("""
        SELECT rr.id, rr.rule, rr.path, rr.start_line, rr.end_line, rr.message
        FROM result_groups g
        JOIN result_group_members m ON m.group_id = g.id
        JOIN report_results rr ON rr.id = m.result_id
        WHERE g.primary_result_id = ? AND rr.id != ?
        ORDER BY rr.id
    """, (result_id, result_id)).fetchall()
    return [
        {
            "result_id": row["id"],
            "rule": row["rule"],
            "path": row["path"],
            "start_line": row["start_line"],
            "end_line": row["end_line"],
            "message": row["message"],
        }
        for row in rows
    ]
