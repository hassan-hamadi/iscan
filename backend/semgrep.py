"""Run the bundled IDOR candidate packs with a locally installed Semgrep and parse its JSON (I1).

iscan does not bundle Semgrep. It looks for `semgrep` on PATH and reports when it is missing.
The parser mirrors parseResult and fillMissingExcerpts in frontend/src/reports.ts; keep them in step."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any

from . import checkout, reports

RULES = Path(__file__).resolve().parents[1] / "rules" / "idor-candidates"
PACKS = {"django": RULES / "django.yaml", "laravel": RULES / "laravel.yaml"}
SCAN_TIMEOUT_SECONDS = 20 * 60
PER_FILE_TIMEOUT_SECONDS = 30
MAX_OUTPUT_BYTES = 20 * 1024 * 1024
STATUS_CACHE_SECONDS = 60
NOT_FOUND = (
    "Semgrep not found. Install it (for example `uv tool install semgrep` or `brew install semgrep`), "
    "make sure `semgrep` is on the PATH of the iscan server, then check again."
)
MISSING_FILE = "File missing from the selected checkout."

_status_cache: dict[str, Any] = {}


class ScanError(Exception):
    """A user-safe scan failure message."""


def _process_env(root: Path | None = None) -> dict[str, str]:
    env = checkout.git_process_env(root) if root is not None else dict(os.environ)
    env["SEMGREP_SEND_METRICS"] = "off"
    return env


def status(refresh: bool = False) -> dict[str, Any]:
    now = time.monotonic()
    if not refresh and _status_cache and now - _status_cache["at"] < STATUS_CACHE_SECONDS:
        return _status_cache["value"]
    path = shutil.which("semgrep")
    value: dict[str, Any] = {"available": False, "path": path, "version": None, "message": NOT_FOUND}
    if path:
        try:
            done = subprocess.run(
                [path, "--version"], capture_output=True, text=True, timeout=30, env=_process_env(),
            )
            version = done.stdout.strip().splitlines()[-1][:64] if done.stdout.strip() else ""
            if done.returncode == 0 and version:
                value = {"available": True, "path": path, "version": version, "message": None}
            else:
                value["message"] = f"Semgrep was found at {path}, but `semgrep --version` failed."
        except (OSError, subprocess.TimeoutExpired):
            value["message"] = f"Semgrep was found at {path}, but it could not be started."
    _status_cache.update({"at": now, "value": value})
    return value


def detect_stack(root: Path) -> tuple[str | None, list[str]]:
    """Return (stack, candidates). The stack is None unless exactly one candidate is found."""
    found: list[str] = []
    subdirs = []
    try:
        subdirs = [p for p in sorted(root.iterdir())[:500] if p.is_dir() and not p.name.startswith(".")]
    except OSError:
        pass
    if (root / "manage.py").is_file() or any((p / "manage.py").is_file() for p in subdirs):
        found.append("django")
    composer = root / "composer.json"
    laravel_composer = False
    if composer.is_file():
        try:
            laravel_composer = "laravel/framework" in composer.read_text(encoding="utf-8", errors="ignore")[:500_000]
        except OSError:
            pass
    if (root / "artisan").is_file() or laravel_composer:
        found.append("laravel")
    return (found[0] if len(found) == 1 else None), found


def _tail(text: str) -> str:
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return (" " + lines[-1][:300]) if lines else ""


def run(root: Path, stack: str, overrides: dict[str, Any] | None) -> dict[str, Any]:
    info = status()
    if not info["available"]:
        raise ScanError(info["message"])
    pack = PACKS.get(stack)
    if pack is None:
        raise ScanError("Choose Django or Laravel.")
    with tempfile.TemporaryDirectory(prefix="iscan-scan-") as tmp:
        out = Path(tmp) / "report.json"
        command = [
            info["path"], "scan", "--config", str(pack), "--json", "--output", str(out),
            "--metrics=off", "--disable-version-check", "--timeout", str(PER_FILE_TIMEOUT_SECONDS), "--quiet",
            *checkout.semgrep_exclude_args(overrides), ".",
        ]
        try:
            done = subprocess.run(
                command, cwd=root, env=_process_env(root), capture_output=True, text=True,
                timeout=SCAN_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise ScanError("Semgrep did not finish within 20 minutes.") from None
        except OSError:
            raise ScanError("Semgrep could not be started.") from None
        if not out.is_file():
            raise ScanError(f"Semgrep exited with code {done.returncode} and wrote no report.{_tail(done.stderr)}")
        if out.stat().st_size > MAX_OUTPUT_BYTES:
            raise ScanError("Semgrep's report is larger than 20 MiB.")
        try:
            data = json.loads(out.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ScanError(f"Semgrep exited with code {done.returncode} and its report could not be read.") from None
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ScanError("Semgrep's report has no results list.")
    # Given a config file path, Semgrep prefixes each rule ID with that path in dotted form, such as
    # "home.user.iscan.rules.idor-candidates.iscan.django...". Rule IDs are sent to the model, so keep
    # only the pack's own ID.
    prefix = ".".join(part for part in pack.parent.parts if part not in ("/", "\\")) + "."
    for row in data["results"]:
        rule = row.get("check_id") if isinstance(row, dict) else None
        if isinstance(rule, str):
            row["check_id"] = rule.removeprefix(prefix)
    return data


def _short_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed[:limit] if trimmed else None


def _text_list(value: Any, max_items: int, limit: int) -> list[str] | None:
    raw = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    items: list[str] = []
    for entry in raw:
        cleaned = _short_text(entry, limit)
        if cleaned:
            items.append(cleaned)
        if len(items) >= max_items:
            break
    return items or None


def _metadata(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("iscan_role", "stack", "surface", "category"):
        text = _short_text(value.get(key), 128)
        if text:
            out[key] = text
    for key, limit in (("check_hints", 512), ("cwe", 256), ("owasp", 256)):
        items = _text_list(value.get(key), 20, limit)
        if items:
            out[key] = items
    return out or None


def _line(value: Any) -> bool:
    return type(value) is int and value > 0


def _report_excerpt(row: dict[str, Any], start: int, end: int) -> tuple[str | None, str]:
    """The excerpt Semgrep embedded in extra.lines, when it matches the line range and size limits."""
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    text = extra.get("lines")
    if not isinstance(text, str):
        return None, MISSING_FILE
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip() or text.strip() == "requires login":
        return None, MISSING_FILE
    lines = text.split("\n")
    count = end - start + 1
    if len(lines) == count + 1 and lines[-1] == "":
        lines.pop()
    if len(lines) != count:
        return None, "The excerpt in the report does not match the reported line range."
    if count > checkout.MAX_LINES or len(text) > checkout.MAX_EXCERPT_UNITS:
        return None, "This excerpt exceeds the local snapshot limit."
    return "\n".join(lines), ""


def parse_report(data: dict[str, Any], *, name: str, revision: str, checkout_path: str) -> reports.ReportImport:
    results = []
    for index, row in enumerate(data.get("results") or []):
        start = row.get("start") if isinstance(row, dict) else None
        end = row.get("end") if isinstance(row, dict) else None
        if (
            not isinstance(row, dict) or not isinstance(row.get("check_id"), str) or not row["check_id"].strip()
            or not isinstance(row.get("path"), str) or not row["path"].strip()
            or not isinstance(start, dict) or not _line(start.get("line"))
            or not isinstance(end, dict) or not _line(end.get("line")) or end["line"] < start["line"]
        ):
            raise ScanError(f"Check the rule, file path and line range in result {index + 1}.")
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        item: dict[str, Any] = {
            "rule": row["check_id"],
            "message": extra.get("message") if isinstance(extra.get("message"), str) else "",
            "severity": extra.get("severity") if isinstance(extra.get("severity"), str) else "",
            "path": row["path"],
            "start": start["line"],
            "end": end["line"],
        }
        start_col, end_col = start.get("col"), end.get("col")
        if _line(start_col) and _line(end_col) and (end["line"] > start["line"] or end_col >= start_col):
            item["start_col"], item["end_col"] = start_col, end_col
        metadata = _metadata(extra.get("metadata"))
        if metadata:
            item["metadata"] = metadata
        source, unavailable = _report_excerpt(row, item["start"], item["end"])
        if source is not None:
            item.update(source=source, unavailable=None, origin="report")
        else:
            item.update(source=None, unavailable=unavailable)
        results.append(item)
    errors = data.get("errors")
    return reports.ReportImport(
        name=name,
        checkout="",
        revision=revision,
        errors=len(errors) if isinstance(errors, list) else 0,
        results=results,
        checkout_path=checkout_path,
    )
