"""Guarded read-only local checkout reader for report ingestion and AI review."""

from pathlib import Path
import re

from fastapi import HTTPException

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_LINES = 500
MAX_EXCERPT_UNITS = 65536
MAX_SNAPSHOT_UNITS = 16 * 1024 * 1024
CONTEXT_LINES = 10

BLOCKED_DIRS = {".git", "node_modules", "vendor"}
BLOCKED_SUFFIXES = (".pem", ".key")
ABS_PATH_RE = re.compile(r"^(/|[a-zA-Z]:/)")
LINE_SPLIT_RE = re.compile(r"\r\n|\n|\r")


def _normalize(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _is_blocked_parts(parts: tuple[str, ...]) -> bool:
    for part in parts:
        lower = part.lower()
        if part in BLOCKED_DIRS:
            return True
        if lower == ".env" or lower.startswith(".env."):
            return True
        if lower.endswith(BLOCKED_SUFFIXES):
            return True
    return False


def resolve_root(checkout_path: str) -> Path:
    raw = checkout_path.strip()
    if not raw or "\x00" in raw:
        raise HTTPException(400, "Enter a valid local checkout folder path.")
    try:
        root = Path(raw).expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(400, "Enter a valid local checkout folder path.") from exc
    if not root.exists() or not root.is_dir():
        raise HTTPException(400, "Local checkout folder was not found. Check the path and try again.")
    return root


def _relative_path(root: Path, reported_path: str, prefix: str) -> str | None:
    normalized = _normalize(reported_path.strip())
    if not normalized or "\x00" in normalized or ".." in normalized.split("/"):
        return None
    if not ABS_PATH_RE.match(normalized):
        return normalized
    root_base = _normalize(str(root)).rstrip("/") + "/"
    if normalized.startswith(root_base):
        return normalized[len(root_base):]
    if prefix.strip():
        prefix_base = _normalize(prefix.strip()).rstrip("/") + "/"
        if normalized.startswith(prefix_base):
            return normalized[len(prefix_base):]
    return None


def resolve_repo_file(root: Path, reported_path: str, prefix: str = "") -> tuple[Path | None, str | None]:
    rel = _relative_path(root, reported_path, prefix)
    if not rel:
        return None, "Path outside the selected checkout or missing original checkout path."
    rel_parts = tuple(p for p in rel.split("/") if p)
    if not rel_parts or _is_blocked_parts(rel_parts):
        return None, "Blocked sensitive or excluded path in checkout."
    try:
        resolved = (root / rel).resolve(strict=False)
    except OSError:
        return None, "Path outside the selected checkout or missing original checkout path."
    if not resolved.is_relative_to(root):
        return None, "Path outside the selected checkout or missing original checkout path."
    # Re-check denylist after symlink resolution so symlinks cannot bypass secret exclusions.
    resolved_rel = resolved.relative_to(root)
    if _is_blocked_parts(resolved_rel.parts):
        return None, "Blocked sensitive or excluded path in checkout."
    if not resolved.exists() or not resolved.is_file():
        return None, "File missing from the selected checkout."
    return resolved, None


def read_repo_lines(path: Path) -> list[str] | str:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return "Source file exceeds 8 MiB."
        raw = path.read_bytes()
    except OSError:
        return "The file could not be read from the selected checkout."
    if b"\x00" in raw:
        return "Binary source file."
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "The file could not be read as UTF-8."
    lines = LINE_SPLIT_RE.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def extract_excerpt(
    lines: list[str],
    start: int,
    end: int,
    remaining_units: int,
) -> tuple[str | None, int | None, int | None, str | None, int]:
    if end > len(lines):
        return None, None, None, "The reported range extends past the end of this file.", remaining_units
    if end - start >= MAX_LINES:
        return None, None, None, f"The reported range exceeds {MAX_LINES} lines.", remaining_units

    limit = min(MAX_EXCERPT_UNITS, remaining_units)
    ctx_start = max(1, start - CONTEXT_LINES)
    ctx_end = min(len(lines), end + CONTEXT_LINES)
    source: str | None = None
    source_start: int | None = None
    source_end: int | None = None

    if (ctx_start < start or ctx_end > end) and ctx_end - ctx_start < MAX_LINES:
        expanded = "\n".join(lines[ctx_start - 1 : ctx_end])
        expanded_units = _utf16_len(expanded)
        if len(expanded) <= MAX_EXCERPT_UNITS and expanded_units <= limit:
            source = expanded
            source_start = ctx_start
            source_end = ctx_end
            remaining_units -= expanded_units

    if source is None:
        exact = "\n".join(lines[start - 1 : end])
        exact_units = _utf16_len(exact)
        if len(exact) > MAX_EXCERPT_UNITS or exact_units > limit:
            return None, None, None, "This excerpt exceeds the local snapshot limit.", remaining_units
        source = exact
        remaining_units -= exact_units

    return source, source_start, source_end, None, remaining_units
