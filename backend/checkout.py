"""Guarded read-only local checkout reader for report ingestion and AI review."""

from dataclasses import dataclass, field
from fnmatch import fnmatch, fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from time import monotonic
from typing import Any

from fastapi import HTTPException

from . import redaction

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_LINES = 500
MAX_EXCERPT_UNITS = 65536
MAX_SNAPSHOT_UNITS = 16 * 1024 * 1024
CONTEXT_LINES = 10

MAX_LIST_LIMIT = 200
MAX_INDEXED_FILES = 100_000
MAX_SEARCH_LIMIT = 100
MAX_SEARCH_FILES = 2_000
MAX_SEARCH_PER_FILE = 10
MAX_SEARCH_LINE_CHARS = 300
SEARCH_TIME_LIMIT_SECONDS = 10.0
GIT_TIMEOUT_SECONDS = 20.0

# Secret denylist: never readable, never overridable. Names match any path segment, ignoring case.
BLOCKED_DIRS = {".git", "node_modules", "vendor"}
SECRET_DIRS = (".aws", ".ssh")
SECRET_NAME_PATTERNS = (
    ".env", ".env.*", "secrets.*", "credentials.json",
    "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks",
    "id_rsa*", "id_ed25519*", "id_ecdsa*",
    ".npmrc", ".pypirc", ".htpasswd", ".netrc",
)

# Noise skipped for focus and speed. A project may un-ignore entries from this list, never the denylist.
DEFAULT_IGNORES = (
    ".venv", "venv", "env", "site-packages", "bower_components",
    "dist", "build", "public/build", "public/vendor",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".tox", "bootstrap/cache", "storage/framework", "storage/logs",
    "*.min.js", "*.min.css", "*.map", "package-lock.json", "composer.lock", "poetry.lock",
    ".idea", ".vscode",
)
MAX_IGNORE_PATTERNS = 50
MAX_IGNORE_PATTERN_LENGTH = 200

SKIP_REASONS = ("gitignored", "default_ignore", "project_ignore", "denylisted")
REFUSAL_MESSAGES = {
    "denylisted": "Blocked sensitive or excluded path in checkout.",
    "gitignored": "This file is ignored by the repository's .gitignore rules, so it cannot be read.",
    "default_ignore": "This path is in the default ignore list ({pattern}), so it cannot be read.",
    "project_ignore": "This path matches a project ignore rule ({pattern}), so it cannot be read.",
    "not_indexed": "This file is beyond the indexed file limit for this checkout, so it cannot be read.",
}

ABS_PATH_RE = re.compile(r"^(/|[a-zA-Z]:/)")
LINE_SPLIT_RE = re.compile(r"\r\n|\n|\r")
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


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
        if part in BLOCKED_DIRS or lower in SECRET_DIRS:
            return True
        if any(fnmatchcase(lower, pattern) for pattern in SECRET_NAME_PATTERNS):
            return True
    return False


def git_env() -> dict[str, str]:
    """Environment additions for every git process iscan starts, including Semgrep's own git calls.

    A checkout's .git/config can set core.fsmonitor to a command that git runs while listing files."""
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }


def git_process_env(root: Path) -> dict[str, str]:
    """Full child environment: inherited variables minus any GIT_* that could redirect or reconfigure git,
    plus git_env(), and a ceiling so git never looks above the checkout for a repository."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(git_env())
    env["GIT_CEILING_DIRECTORIES"] = str(root.parent)
    return env


def _split_pattern(pattern: str) -> tuple[str, ...]:
    return tuple(part for part in pattern.split("/") if part)


def _match_segments(parts: tuple[str, ...], pattern_parts: tuple[str, ...]) -> int | None:
    """Index just past the first run of path segments matching the pattern, matched anywhere in the path."""
    width = len(pattern_parts)
    for start in range(len(parts) - width + 1):
        if all(fnmatchcase(parts[start + offset], pattern_parts[offset]) for offset in range(width)):
            return start + width
    return None


def validate_ignore_overrides(data: dict[str, Any] | None) -> dict[str, list[str]]:
    """Normalize per-project overrides. 'extra' adds ignore patterns; 'unignore' may only name DEFAULT_IGNORES."""
    data = data or {}
    cleaned: dict[str, list[str]] = {}
    for key in ("extra", "unignore"):
        raw = data.get(key) or []
        if not isinstance(raw, list):
            raise ValueError(f"Ignore rules '{key}' must be a list of patterns.")
        if len(raw) > MAX_IGNORE_PATTERNS:
            raise ValueError(f"Use at most {MAX_IGNORE_PATTERNS} ignore patterns in each list.")
        items: list[str] = []
        for entry in raw:
            if not isinstance(entry, str):
                raise ValueError("Each ignore pattern must be text.")
            value = _normalize(entry.strip()).strip("/") if entry.strip() else ""
            if not value:
                continue
            if len(value) > MAX_IGNORE_PATTERN_LENGTH:
                raise ValueError(f"Ignore patterns must be at most {MAX_IGNORE_PATTERN_LENGTH} characters.")
            if CONTROL_CHARS_RE.search(value):
                raise ValueError("Ignore patterns cannot contain control characters.")
            if entry.strip().startswith(("/", "\\")) or ABS_PATH_RE.match(value):
                raise ValueError(f"Use a path relative to the checkout, not an absolute path: {value}")
            segments = value.split("/")
            if any(seg in ("", ".", "..") for seg in segments):
                raise ValueError(f"Ignore patterns cannot contain empty, '.' or '..' segments: {value}")
            if key == "unignore" and value not in DEFAULT_IGNORES:
                raise ValueError(f"Only default ignore entries can be un-ignored: {value}")
            if value not in items:
                items.append(value)
        cleaned[key] = items
    return cleaned


def effective_ignores(overrides: dict[str, Any] | None) -> dict[str, list[str]]:
    rules = validate_ignore_overrides(overrides)
    return {
        "default": [p for p in DEFAULT_IGNORES if p not in rules["unignore"]],
        "project": list(rules["extra"]),
    }


def semgrep_exclude_args(overrides: dict[str, Any] | None) -> list[str]:
    """Semgrep --exclude arguments for the default ignore list minus un-ignored entries, plus project extras.

    The secret denylist is enforced by iscan's own reader and report import, not by these arguments."""
    rules = effective_ignores(overrides)
    args: list[str] = []
    for pattern in rules["default"] + rules["project"]:
        # Semgrep uses gitignore syntax, where a slash inside a pattern anchors it to the scan root.
        # iscan's reader matches path segments at any depth, so prefix "**/" to keep both in agreement.
        if "/" in pattern.strip("/") and not pattern.startswith("**/"):
            pattern = "**/" + pattern
        args.append(f"--exclude={pattern}")
    return args


def _ignore_reason(parts: tuple[str, ...], ignores: dict[str, list[str]]) -> tuple[str, str, int] | None:
    """(reason, pattern, depth) for the first default or project ignore rule matching the path."""
    for reason, key in (("default_ignore", "default"), ("project_ignore", "project")):
        for pattern in ignores[key]:
            depth = _match_segments(parts, _split_pattern(pattern))
            if depth is not None:
                return reason, pattern, depth
    return None


@dataclass
class FileSet:
    """The allowed file set shared by list_files, search_code, read_lines and the coverage summary."""

    root: Path
    source: str
    source_note: str | None
    ignores: dict[str, list[str]]
    files: list[str]
    skipped_by_reason: dict[str, int | None]
    skipped_dirs: list[str]
    outside_root: int
    truncated: bool
    _members: frozenset[str] = field(default_factory=frozenset, repr=False)

    def __post_init__(self):
        self._members = frozenset(self.files)

    def __contains__(self, rel: str) -> bool:
        return rel in self._members

    def refusal(self, rel: str) -> str:
        parts = tuple(p for p in rel.split("/") if p)
        if _is_blocked_parts(parts):
            return REFUSAL_MESSAGES["denylisted"]
        matched = _ignore_reason(parts, self.ignores)
        if matched is not None:
            return REFUSAL_MESSAGES[matched[0]].format(pattern=matched[1])
        if self.source == "git":
            return REFUSAL_MESSAGES["gitignored"]
        return REFUSAL_MESSAGES["not_indexed"]


def _git_run(root: Path, args: list[str]) -> tuple[bytes | None, str | None]:
    try:
        completed = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=root,
            env=git_process_env(root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return None, "git was not found on this machine"
    except subprocess.TimeoutExpired:
        return None, f"git did not finish within {int(GIT_TIMEOUT_SECONDS)} seconds"
    except OSError as exc:
        return None, f"git could not start ({exc.strerror or type(exc).__name__})"
    if completed.returncode != 0:
        first = completed.stderr.decode("utf-8", errors="replace").strip().splitlines()
        detail = first[0][:200] if first else f"exit code {completed.returncode}"
        return None, f"git could not list files ({detail})"
    return completed.stdout, None


def _decode_git_paths(output: bytes) -> list[str]:
    return [os.fsdecode(item) for item in output.split(b"\0") if item]


def _git_candidates(root: Path) -> tuple[list[str] | None, list[str] | None, str | None]:
    """(tracked and untracked non-ignored paths, gitignored paths, note) or (None, None, why git failed)."""
    if not (root / ".git").exists():
        return None, None, "this folder is not a git repository"
    listed, error = _git_run(root, ["ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    if listed is None:
        return None, None, error
    # Ignored folders are reported once each (--directory), so the count stays cheap for large ignored trees.
    ignored, ignored_error = _git_run(
        root, ["ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory", "--no-empty-directory"],
    )
    note = None if ignored is not None else f"gitignored paths could not be counted: {ignored_error}"
    ignored_paths = _decode_git_paths(ignored) if ignored is not None else None
    return sorted(set(_decode_git_paths(listed))), ignored_paths, note


def _new_counts() -> dict[str, int | None]:
    return {reason: 0 for reason in SKIP_REASONS}


def _from_git(root: Path, paths: list[str], ignores: dict[str, list[str]], counts: dict, skipped: set[str]):
    files: list[str] = []
    outside = 0
    truncated = False
    real_dirs: dict[str, bool] = {}
    root_text = str(root)
    for rel in paths:
        if len(files) >= MAX_INDEXED_FILES:
            truncated = True
            break
        rel = _normalize(rel)
        parts = tuple(p for p in rel.split("/") if p)
        if not parts or ".." in parts:
            continue
        if _is_blocked_parts(parts):
            counts["denylisted"] += 1
            for depth in range(1, len(parts)):
                if _is_blocked_parts(parts[:depth]):
                    skipped.add("/".join(parts[:depth]))
                    break
            continue
        matched = _ignore_reason(parts, ignores)
        if matched is not None:
            counts[matched[0]] += 1
            if matched[2] < len(parts):
                skipped.add("/".join(parts[:matched[2]]))
            continue
        parent = "/".join(parts[:-1])
        if parent not in real_dirs:
            # A parent replaced by a symlink after indexing could point outside the checkout.
            expected = os.path.join(root_text, parent) if parent else root_text
            real_dirs[parent] = os.path.realpath(expected) == expected
        if not real_dirs[parent]:
            outside += 1
            continue
        try:
            info = os.lstat(os.path.join(root_text, *parts))
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode):
            # Symlinked files are aliases: the target is listed under its own path when it is allowed.
            target = Path(os.path.realpath(os.path.join(root_text, *parts)))
            if not target.is_relative_to(root):
                outside += 1
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        files.append("/".join(parts))
    return files, outside, truncated


def _from_walk(root: Path, ignores: dict[str, list[str]], counts: dict, skipped: set[str]):
    files: list[str] = []
    outside = 0
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames.sort()
        filenames.sort()
        kept: list[str] = []
        for name in dirnames:
            candidate = current / name
            parts = candidate.relative_to(root).parts
            if _is_blocked_parts(parts):
                counts["denylisted"] += 1
                skipped.add("/".join(parts))
                continue
            matched = _ignore_reason(parts, ignores)
            if matched is not None and matched[2] == len(parts):
                counts[matched[0]] += 1
                skipped.add("/".join(parts))
                continue
            if candidate.is_symlink():
                # Never descend into symlinked directories; their targets are walked under their own paths.
                try:
                    if not candidate.resolve(strict=False).is_relative_to(root):
                        outside += 1
                except OSError:
                    outside += 1
                continue
            kept.append(name)
        dirnames[:] = kept

        for name in filenames:
            if len(files) >= MAX_INDEXED_FILES:
                return files, outside, True
            candidate = current / name
            parts = candidate.relative_to(root).parts
            if _is_blocked_parts(parts):
                counts["denylisted"] += 1
                continue
            matched = _ignore_reason(parts, ignores)
            if matched is not None:
                counts[matched[0]] += 1
                continue
            if candidate.is_symlink():
                try:
                    if not candidate.resolve(strict=False).is_relative_to(root):
                        outside += 1
                except OSError:
                    outside += 1
                continue
            if candidate.is_file():
                files.append("/".join(parts))
    return files, outside, truncated


def allowed_files(root: Path, overrides: dict[str, Any] | None = None, cache: dict | None = None) -> FileSet:
    """Build the allowed file set: git's file list (or a guarded walk), then the denylist, then ignore rules.

    Pass the same cache dict to reuse one set across several calls in one request or review run."""
    ignores = effective_ignores(overrides)
    key = (str(root), json.dumps(ignores, sort_keys=True))
    if cache is not None and key in cache:
        return cache[key]
    counts = _new_counts()
    skipped: set[str] = set()
    paths, gitignored, note = _git_candidates(root)
    if paths is not None:
        source = "git"
        counts["gitignored"] = len(gitignored) if gitignored is not None else None
        # Ignored folders end with '/'. Only their names are kept, for the skipped areas summary.
        skipped.update(entry.rstrip("/") for entry in gitignored or [] if entry.endswith("/"))
        files, outside, truncated = _from_git(root, paths, ignores, counts, skipped)
    else:
        source = "walk"
        counts["gitignored"] = None
        files, outside, truncated = _from_walk(root, ignores, counts, skipped)
    file_set = FileSet(
        root=root,
        source=source,
        source_note=note if source == "git" else f"Listed files with a folder walk because {note}.",
        ignores=ignores,
        files=sorted(files),
        skipped_by_reason=counts,
        skipped_dirs=sorted(skipped),
        outside_root=outside,
        truncated=truncated,
    )
    if cache is not None:
        cache[key] = file_set
    return file_set


def _as_file_set(target: "Path | FileSet") -> FileSet:
    return target if isinstance(target, FileSet) else allowed_files(target)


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


def _under(rel: str, subdir: str) -> bool:
    return not subdir or rel.startswith(subdir + "/")


def _glob_ok(rel: str, pattern: str) -> bool:
    return not pattern or fnmatch(rel, pattern) or fnmatch(rel.rsplit("/", 1)[-1], pattern)


def _subdir_error(file_set: FileSet, subdir: str) -> tuple[str, str | None]:
    target_dir, clean_subdir, error = resolve_repo_dir(file_set.root, subdir)
    if error or target_dir is None:
        return "", error or "Directory not found in the selected checkout."
    if clean_subdir:
        matched = _ignore_reason(tuple(clean_subdir.split("/")), file_set.ignores)
        if matched is not None:
            return "", REFUSAL_MESSAGES[matched[0]].format(pattern=matched[1])
    return clean_subdir, None


def _skipped_summary(file_set: FileSet) -> dict[str, Any]:
    blocked = [d for d in file_set.skipped_dirs if _is_blocked_parts(tuple(d.split("/")))]
    ignored = [d for d in file_set.skipped_dirs if d not in blocked]
    return {
        "blocked_dirs": blocked[:20],
        "ignored_dirs": ignored[:20],
        "blocked_files": file_set.skipped_by_reason["denylisted"],
        "outside_root": file_set.outside_root,
    }


def list_files(target: "Path | FileSet", subdir: str = "", glob: str = "", limit: int = 100) -> dict:
    file_set = _as_file_set(target)
    clean_subdir, error = _subdir_error(file_set, subdir)
    if error:
        return {"error": error}
    pattern = glob.strip()[:128]
    max_items = max(1, min(int(limit), MAX_LIST_LIMIT))
    matched = [rel for rel in file_set.files if _under(rel, clean_subdir) and _glob_ok(rel, pattern)]
    files = matched[:max_items]
    return {
        "subdir": clean_subdir,
        "files": files,
        "total_matched": len(matched),
        "truncated": len(matched) > len(files) or file_set.truncated,
        "skipped": _skipped_summary(file_set),
    }


def _redacted_lines(lines: list[str]) -> tuple[list[str], list[tuple[str, int, int]]]:
    text, spans = redaction.redact_with_spans("\n".join(lines))
    redacted = text.split("\n")
    if len(redacted) != len(lines):
        raise ValueError("Redaction changed the line count.")
    return redacted, spans


def search_code(
    target: "Path | FileSet",
    query: str,
    subdir: str = "",
    glob: str = "",
    case_sensitive: bool = False,
    limit: int = 30,
) -> dict:
    """Literal substring search over the allowed file set. Matched lines are redacted before they are returned,
    and a line only counts as a match if the query still appears after redaction."""
    if not isinstance(query, str) or not query.strip() or "\x00" in query or len(query) > 256:
        return {"error": "Provide a non-empty search query up to 256 characters."}
    file_set = _as_file_set(target)
    clean_subdir, error = _subdir_error(file_set, subdir)
    if error:
        return {"error": error}
    pattern_glob = glob.strip()[:128]
    max_matches = max(1, min(int(limit), MAX_SEARCH_LIMIT))
    needle = query if case_sensitive else query.lower()

    def hit(line: str) -> bool:
        return needle in (line if case_sensitive else line.lower())

    matches: list[dict] = []
    redactions: dict[str, int] = {}
    files_scanned = 0
    files_skipped = 0
    truncated_reason: str | None = "index_limit" if file_set.truncated else None
    started = monotonic()

    for rel in file_set.files:
        if not _under(rel, clean_subdir) or not _glob_ok(rel, pattern_glob):
            continue
        if monotonic() - started > SEARCH_TIME_LIMIT_SECONDS:
            truncated_reason = "time_limit"
            break
        if files_scanned >= MAX_SEARCH_FILES:
            truncated_reason = "file_limit"
            break
        lines = read_repo_lines(file_set.root / rel)
        if isinstance(lines, str):
            files_skipped += 1
            continue
        files_scanned += 1
        raw_hits = [idx for idx, line in enumerate(lines) if hit(line)]
        if not raw_hits:
            continue
        redacted, spans = _redacted_lines(lines)
        file_hits = 0
        for idx in raw_hits:
            if not hit(redacted[idx]):
                continue
            matches.append({"path": rel, "line": idx + 1, "text": redacted[idx][:MAX_SEARCH_LINE_CHARS]})
            redactions = redaction.merge_counts(redactions, redaction.count_spans(spans, idx + 1, idx + 1))
            file_hits += 1
            if len(matches) >= max_matches or file_hits >= MAX_SEARCH_PER_FILE:
                break
        if len(matches) >= max_matches:
            truncated_reason = "match_limit"
            break

    result = {
        "query": query,
        "subdir": clean_subdir,
        "matches": matches,
        "truncated": truncated_reason is not None,
        "files_scanned": files_scanned,
        "files_skipped": files_skipped,
        "redactions": redactions,
    }
    if truncated_reason is not None:
        result["truncated_reason"] = truncated_reason
    return result


def read_lines(
    target: "Path | FileSet",
    reported_path: str,
    start_line: int,
    end_line: int,
    max_lines: int = 200,
    prefix: str = "",
) -> dict:
    """Read a bounded range of an allowed file. Text is redacted with whole-file context (private key blocks),
    and the content hash covers the redacted text, which is exactly what the model receives."""
    if type(start_line) is not int or type(end_line) is not int or start_line < 1 or end_line < start_line:
        return {"error": "Invalid line range. Provide positive integers with end_line >= start_line."}
    file_set = _as_file_set(target)
    root = file_set.root
    resolved, reason = resolve_repo_file(root, reported_path, prefix)
    if reason or resolved is None:
        return {"error": reason or "File missing from the selected checkout."}
    rel_posix = resolved.relative_to(root).as_posix()
    if rel_posix not in file_set:
        return {"error": file_set.refusal(rel_posix)}
    lines = read_repo_lines(resolved)
    if isinstance(lines, str):
        return {"error": lines}
    if not lines:
        return {"error": "Source file is empty."}
    if start_line > len(lines):
        return {"error": f"start_line {start_line} exceeds file length ({len(lines)} lines)."}
    lines, spans = _redacted_lines(lines)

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

    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "path": rel_posix,
        "start_line": start_line,
        "end_line": actual_end,
        "total_lines": len(lines),
        "truncated": truncated,
        "content_hash": content_hash,
        "text": text,
        "redactions": redaction.count_spans(spans, start_line, actual_end),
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


def scan_coverage_summary(target: "Path | FileSet") -> dict:
    file_set = _as_file_set(target)
    return {
        "checkout": file_set.root.name,
        "source": file_set.source,
        "source_note": file_set.source_note,
        "readable_files": len(file_set.files),
        "walk_truncated": file_set.truncated,
        "skipped_dirs": file_set.skipped_dirs[:20],
        "skipped_by_reason": dict(file_set.skipped_by_reason),
        "blocked_files": file_set.skipped_by_reason["denylisted"],
        "outside_root": file_set.outside_root,
    }


def read_scope(file_set: FileSet, overrides: dict[str, Any] | None) -> dict[str, Any]:
    """What the outbound preview shows about which files the model's tools can reach."""
    rules = validate_ignore_overrides(overrides)
    return {
        "file_source": file_set.source,
        "file_source_note": file_set.source_note,
        "readable_files": len(file_set.files),
        "default_ignores": list(DEFAULT_IGNORES),
        "project_overrides": rules,
        "effective_ignores": file_set.ignores,
        "skipped_by_reason": dict(file_set.skipped_by_reason),
        "blocked_dirs": sorted({*BLOCKED_DIRS, *SECRET_DIRS}),
        "blocked_patterns": list(SECRET_NAME_PATTERNS),
    }
