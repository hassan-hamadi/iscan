"""Guarded read-only local checkout reader for report ingestion and AI review."""

from fnmatch import fnmatch
import hashlib
import os
from pathlib import Path
import re

from fastapi import HTTPException

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_LINES = 500
MAX_EXCERPT_UNITS = 65536
MAX_SNAPSHOT_UNITS = 16 * 1024 * 1024
CONTEXT_LINES = 10

MAX_LIST_LIMIT = 200
MAX_LIST_WALK = 20_000
MAX_SEARCH_LIMIT = 100
MAX_SEARCH_FILES = 2_000
MAX_SEARCH_PER_FILE = 10
MAX_SEARCH_LINE_CHARS = 300

BLOCKED_DIRS = {".git", "node_modules", "vendor"}
BLOCKED_SUFFIXES = (".pem", ".key")
ABS_PATH_RE = re.compile(r"^(/|[a-zA-Z]:/)")
LINE_SPLIT_RE = re.compile(r"\r\n|\n|\r")
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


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


def resolve_repo_dir(root: Path, subdir: str = "") -> tuple[Path | None, str, str | None]:
    clean = _normalize(subdir.strip()).strip("/")
    if not clean:
        return root, "", None
    if "\x00" in clean or ABS_PATH_RE.match(clean) or ".." in clean.split("/"):
        return None, "", "Directory path is outside the selected checkout."
    rel_parts = tuple(p for p in clean.split("/") if p)
    if not rel_parts or _is_blocked_parts(rel_parts):
        return None, "", "Blocked sensitive or excluded directory in checkout."
    try:
        resolved = (root / clean).resolve(strict=False)
    except OSError:
        return None, "", "Directory path is outside the selected checkout."
    if not resolved.is_relative_to(root):
        return None, "", "Directory path is outside the selected checkout."
    resolved_rel = resolved.relative_to(root)
    if resolved_rel.parts and _is_blocked_parts(resolved_rel.parts):
        return None, "", "Blocked sensitive or excluded directory in checkout."
    if not resolved.exists() or not resolved.is_dir():
        return None, "", "Directory not found in the selected checkout."
    return resolved, resolved_rel.as_posix(), None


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


def _iter_repo_files(root: Path, target_dir: Path, max_walk: int = MAX_LIST_WALK):
    """Yield (rel_posix, resolved_path) inside root while pruning blocked paths and symlink escapes."""
    skipped_dirs: set[str] = set()
    blocked_files = 0
    outside_root = 0
    walked = 0
    walk_truncated = False

    def _finish():
        return {
            "skipped_dirs": sorted(skipped_dirs)[:20],
            "blocked_files": blocked_files,
            "outside_root": outside_root,
            "walk_truncated": walk_truncated,
        }

    for dirpath, dirnames, filenames in os.walk(target_dir, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames.sort()
        filenames.sort()

        kept_dirs: list[str] = []
        for name in dirnames:
            candidate = current / name
            rel = candidate.relative_to(root)
            if _is_blocked_parts(rel.parts):
                skipped_dirs.add(rel.as_posix())
                continue
            if candidate.is_symlink():
                try:
                    resolved_dir = candidate.resolve(strict=False)
                except OSError:
                    outside_root += 1
                    continue
                if not resolved_dir.is_relative_to(root):
                    outside_root += 1
                    continue
                if _is_blocked_parts(resolved_dir.relative_to(root).parts):
                    skipped_dirs.add(rel.as_posix())
                    continue
                # Never descend into symlinked directories to avoid traversal cycles.
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for fname in filenames:
            walked += 1
            if walked > max_walk:
                walk_truncated = True
                return _finish()
            candidate = current / fname
            rel = candidate.relative_to(root)
            if _is_blocked_parts(rel.parts):
                blocked_files += 1
                continue
            try:
                resolved = candidate.resolve(strict=False)
            except OSError:
                outside_root += 1
                continue
            if not resolved.is_relative_to(root):
                outside_root += 1
                continue
            resolved_rel = resolved.relative_to(root)
            if _is_blocked_parts(resolved_rel.parts):
                blocked_files += 1
                continue
            if not resolved.exists() or not resolved.is_file():
                continue
            yield rel.as_posix(), resolved

    return _finish()


def list_files(root: Path, subdir: str = "", glob: str = "", limit: int = 100) -> dict:
    target_dir, clean_subdir, error = resolve_repo_dir(root, subdir)
    if error or target_dir is None:
        return {"error": error or "Directory not found in the selected checkout."}
    pattern = glob.strip()[:128]
    max_items = max(1, min(int(limit), MAX_LIST_LIMIT))
    files: list[str] = []
    matched = 0

    gen = _iter_repo_files(root, target_dir)
    stats = {"skipped_dirs": [], "blocked_files": 0, "outside_root": 0, "walk_truncated": False}
    try:
        while True:
            rel_posix, _ = next(gen)
            if pattern and not (fnmatch(rel_posix, pattern) or fnmatch(Path(rel_posix).name, pattern)):
                continue
            matched += 1
            if len(files) < max_items:
                files.append(rel_posix)
    except StopIteration as stop:
        if isinstance(stop.value, dict):
            stats = stop.value

    return {
        "subdir": clean_subdir,
        "files": files,
        "total_matched": matched,
        "truncated": matched > len(files) or stats["walk_truncated"],
        "skipped": {
            "blocked_dirs": stats["skipped_dirs"],
            "blocked_files": stats["blocked_files"],
            "outside_root": stats["outside_root"],
        },
    }


def search_code(
    root: Path,
    query: str,
    subdir: str = "",
    glob: str = "",
    regex: bool = False,
    case_sensitive: bool = False,
    limit: int = 30,
) -> dict:
    if not isinstance(query, str) or not query.strip() or "\x00" in query or len(query) > 256:
        return {"error": "Provide a non-empty search query up to 256 characters."}
    target_dir, clean_subdir, error = resolve_repo_dir(root, subdir)
    if error or target_dir is None:
        return {"error": error or "Directory not found in the selected checkout."}
    pattern_glob = glob.strip()[:128]
    max_matches = max(1, min(int(limit), MAX_SEARCH_LIMIT))

    compiled = None
    needle = query if case_sensitive else query.lower()
    if regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            compiled = re.compile(query, flags)
        except re.error:
            return {"error": "Invalid regular expression in search query."}

    matches: list[dict] = []
    files_scanned = 0
    files_skipped = 0
    truncated = False

    gen = _iter_repo_files(root, target_dir)
    try:
        while True:
            rel_posix, resolved = next(gen)
            if pattern_glob and not (fnmatch(rel_posix, pattern_glob) or fnmatch(Path(rel_posix).name, pattern_glob)):
                continue
            if files_scanned >= MAX_SEARCH_FILES:
                truncated = True
                break
            lines = read_repo_lines(resolved)
            if isinstance(lines, str):
                files_skipped += 1
                continue
            files_scanned += 1
            file_hits = 0
            for idx, line in enumerate(lines, start=1):
                hit = bool(compiled.search(line)) if compiled is not None else (
                    needle in (line if case_sensitive else line.lower())
                )
                if not hit:
                    continue
                matches.append({
                    "path": rel_posix,
                    "line": idx,
                    "text": line[:MAX_SEARCH_LINE_CHARS],
                })
                file_hits += 1
                if len(matches) >= max_matches:
                    truncated = True
                    break
                if file_hits >= MAX_SEARCH_PER_FILE:
                    break
            if truncated:
                break
    except StopIteration as stop:
        if isinstance(stop.value, dict) and stop.value.get("walk_truncated"):
            truncated = True

    return {
        "query": query,
        "subdir": clean_subdir,
        "matches": matches,
        "truncated": truncated,
        "files_scanned": files_scanned,
        "files_skipped": files_skipped,
    }


def read_lines(
    root: Path,
    reported_path: str,
    start_line: int,
    end_line: int,
    max_lines: int = 200,
    prefix: str = "",
) -> dict:
    if type(start_line) is not int or type(end_line) is not int or start_line < 1 or end_line < start_line:
        return {"error": "Invalid line range. Provide positive integers with end_line >= start_line."}
    resolved, reason = resolve_repo_file(root, reported_path, prefix)
    if reason or resolved is None:
        return {"error": reason or "File missing from the selected checkout."}
    lines = read_repo_lines(resolved)
    if isinstance(lines, str):
        return {"error": lines}
    if not lines:
        return {"error": "Source file is empty."}
    if start_line > len(lines):
        return {"error": f"start_line {start_line} exceeds file length ({len(lines)} lines)."}

    window = max(1, min(int(max_lines), MAX_LINES))
    bounded_end = min(end_line, len(lines), start_line + window - 1)
    truncated = bounded_end < min(end_line, len(lines))

    # Trim line count if UTF-16 length exceeds the per-excerpt snapshot limit.
    actual_end = bounded_end
    text = "\n".join(lines[start_line - 1 : actual_end])
    while actual_end > start_line and (len(text) > MAX_EXCERPT_UNITS or _utf16_len(text) > MAX_EXCERPT_UNITS):
        actual_end -= 1
        truncated = True
        text = "\n".join(lines[start_line - 1 : actual_end])
    if len(text) > MAX_EXCERPT_UNITS or _utf16_len(text) > MAX_EXCERPT_UNITS:
        return {"error": "Requested line exceeds the excerpt size limit."}

    rel_posix = resolved.relative_to(root).as_posix()
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "path": rel_posix,
        "start_line": start_line,
        "end_line": actual_end,
        "total_lines": len(lines),
        "truncated": truncated,
        "content_hash": content_hash,
        "text": text,
    }


def _resolve_git_dir(root: Path) -> Path | None:
    dot_git = root / ".git"
    try:
        if dot_git.is_dir():
            return dot_git.resolve(strict=False)
        if dot_git.is_file():
            content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            if content.startswith("gitdir:"):
                raw_target = content[len("gitdir:"):].strip()
                target = Path(raw_target)
                if not target.is_absolute():
                    target = root / target
                resolved = target.resolve(strict=False)
                if resolved.is_dir():
                    return resolved
    except OSError:
        return None
    return None


def inspect_revision(root: Path) -> dict:
    """Read-only inspection of .git/HEAD without invoking external git commands."""
    git_dir = _resolve_git_dir(root)
    if git_dir is None:
        return {"commit": None, "ref": None, "source": "none"}
    head_file = git_dir / "HEAD"
    try:
        head = head_file.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return {"commit": None, "ref": None, "source": "none"}
    if HEX_SHA_RE.match(head):
        return {"commit": head.lower(), "ref": None, "source": "git"}
    if not head.startswith("ref:"):
        return {"commit": None, "ref": None, "source": "none"}
    ref = head[len("ref:"):].strip()
    if not ref or ".." in ref.split("/") or ref.startswith("/"):
        return {"commit": None, "ref": None, "source": "none"}

    # Check loose ref first, then packed-refs (including commondir for worktrees).
    search_dirs = [git_dir]
    commondir_file = git_dir / "commondir"
    try:
        if commondir_file.is_file():
            raw_common = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            common = (git_dir / raw_common).resolve(strict=False)
            if common.is_dir() and common not in search_dirs:
                search_dirs.append(common)
    except OSError:
        pass

    for base in search_dirs:
        ref_path = (base / ref).resolve(strict=False)
        if ref_path.is_relative_to(base) and ref_path.is_file():
            try:
                sha = ref_path.read_text(encoding="utf-8", errors="ignore").strip()
                if HEX_SHA_RE.match(sha):
                    return {"commit": sha.lower(), "ref": ref, "source": "git"}
            except OSError:
                pass
        packed = base / "packed-refs"
        if packed.is_file():
            try:
                for line in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line or line.startswith(("#", "^")):
                        continue
                    parts = line.split(" ", 1)
                    if len(parts) == 2 and parts[1].strip() == ref and HEX_SHA_RE.match(parts[0]):
                        return {"commit": parts[0].lower(), "ref": ref, "source": "git"}
            except OSError:
                pass
    return {"commit": None, "ref": ref, "source": "git"}


def scan_coverage_summary(root: Path, max_walk: int = 5000) -> dict:
    readable_files = 0
    gen = _iter_repo_files(root, root, max_walk=max_walk)
    stats = {"skipped_dirs": [], "blocked_files": 0, "outside_root": 0, "walk_truncated": False}
    try:
        while True:
            next(gen)
            readable_files += 1
    except StopIteration as stop:
        if isinstance(stop.value, dict):
            stats = stop.value
    return {
        "checkout": root.name,
        "readable_files": readable_files,
        "walk_truncated": stats["walk_truncated"],
        "skipped_dirs": stats["skipped_dirs"],
        "blocked_files": stats["blocked_files"],
        "outside_root": stats["outside_root"],
    }
