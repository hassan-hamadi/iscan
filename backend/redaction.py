"""Outbound secret redaction. Replaces common credential formats with [REDACTED:<kind>] and keeps line count.

Every pattern is a literal prefix followed by bounded or single character-class runs, so matching stays linear
in the input length. Private key blocks are found with a line scan instead of a regex spanning lines.
"""

from bisect import bisect_right
import re
from typing import Any

MARKER_PREFIX = "[REDACTED:"

KINDS = (
    "private_key",
    "aws_access_key",
    "api_key",
    "github_token",
    "slack_token",
    "google_api_key",
    "stripe_key",
    "secret_assignment",
)

TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{10,}")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
)

# A name containing a secret-like word, an assignment operator, then a quoted literal of 8+ characters.
# Name parts are bounded so a long identifier cannot cause quadratic backtracking.
ASSIGNMENT_RE = re.compile(
    r"(?i)\b(?P<name>[A-Za-z0-9_]{0,64}?(?:secret|password|passwd|api_?key|token)[A-Za-z0-9_]{0,64})"
    r"(?P<sep>['\"]?[ \t]{0,8}(?:=>|:=|=|:)[ \t]{0,8})"
    r"(?P<quote>['\"])(?P<value>[^'\"\r\n]{8,})(?P=quote)"
)

KEY_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
KEY_END_RE = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")


def _marker(kind: str) -> str:
    return f"{MARKER_PREFIX}{kind}]"


def _redact_key_blocks(lines: list[str], spans: list[tuple[str, int, int]]) -> list[str]:
    """Replace private key blocks line by line, keeping the text around the markers on the first and last line.

    An unterminated block runs to the end of the text. An END marker with no open block covers the lines back to
    the previous block (or the first line), so an excerpt that starts inside a key stays covered."""
    out = list(lines)
    marker = _marker("private_key")
    open_since: int | None = None
    covered_until = -1
    for idx, line in enumerate(lines):
        rest_from = 0
        if open_since is not None:
            end = KEY_END_RE.search(line)
            if end is None:
                out[idx] = marker
                continue
            out[idx] = marker
            rest_from = end.end()
            spans.append(("private_key", open_since + 1, idx + 1))
            open_since, covered_until = None, idx
        else:
            end = KEY_END_RE.search(line)
            begin = KEY_BEGIN_RE.search(line)
            if end is not None and (begin is None or end.start() < begin.start()):
                for prior in range(covered_until + 1, idx):
                    out[prior] = marker
                out[idx] = marker
                rest_from = end.end()
                spans.append(("private_key", covered_until + 2, idx + 1))
                covered_until = idx
            else:
                out[idx] = ""
        # Handle the remainder of the line after any closing marker: more blocks may start or end there.
        remainder = line[rest_from:]
        while True:
            begin = KEY_BEGIN_RE.search(remainder)
            if begin is None:
                out[idx] += remainder
                break
            out[idx] += remainder[:begin.start()] + marker
            end = KEY_END_RE.search(remainder, begin.end())
            if end is None:
                open_since = idx
                break
            spans.append(("private_key", idx + 1, idx + 1))
            covered_until = idx
            remainder = remainder[end.end():]
    if open_since is not None:
        spans.append(("private_key", open_since + 1, len(lines)))
    return out


def _line_starts(text: str) -> list[int]:
    starts = [0]
    pos = text.find("\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = text.find("\n", pos + 1)
    return starts


def redact_with_spans(text: str) -> tuple[str, list[tuple[str, int, int]]]:
    """Return the redacted text and one (kind, first_line, last_line) span per redaction, 1-based."""
    spans: list[tuple[str, int, int]] = []
    if not text:
        return text, spans
    if "PRIVATE KEY" in text:
        text = "\n".join(_redact_key_blocks(text.split("\n"), spans))

    for kind, pattern in TOKEN_PATTERNS:
        if pattern.search(text) is None:
            continue
        starts = _line_starts(text)
        found: list[int] = []

        def replace(match: re.Match[str], kind: str = kind, found: list[int] = found) -> str:
            found.append(match.start())
            return _marker(kind)

        text = pattern.sub(replace, text)
        # Line numbers are taken from the text before this pass; replacements never add or remove newlines.
        for offset in found:
            line = bisect_right(starts, offset)
            spans.append((kind, line, line))

    if ASSIGNMENT_RE.search(text) is not None:
        starts = _line_starts(text)
        found_assign: list[int] = []

        def replace_assignment(match: re.Match[str]) -> str:
            if MARKER_PREFIX in match.group("value"):
                return match.group(0)
            found_assign.append(match.start())
            quote = match.group("quote")
            return f"{match.group('name')}{match.group('sep')}{quote}{_marker('secret_assignment')}{quote}"

        text = ASSIGNMENT_RE.sub(replace_assignment, text)
        for offset in found_assign:
            line = bisect_right(starts, offset)
            spans.append(("secret_assignment", line, line))
    return text, spans


def count_spans(spans: list[tuple[str, int, int]], first_line: int | None = None, last_line: int | None = None) -> dict[str, int]:
    """Count redactions by kind, optionally only those overlapping a 1-based line window."""
    counts: dict[str, int] = {}
    for kind, start, end in spans:
        if first_line is not None and end < first_line:
            continue
        if last_line is not None and start > last_line:
            continue
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def redact(text: str) -> tuple[str, dict[str, int]]:
    redacted, spans = redact_with_spans(text)
    return redacted, count_spans(spans)


def merge_counts(*parts: dict[str, int] | None) -> dict[str, int]:
    total: dict[str, int] = {}
    for part in parts:
        for kind, count in (part or {}).items():
            total[kind] = total.get(kind, 0) + int(count)
    return dict(sorted(total.items()))


def redact_strings(value: Any, counts: dict[str, int], skip_keys: frozenset[str] = frozenset()) -> Any:
    """Redact every string value inside a JSON-like structure, adding to counts. Keys are left unchanged."""
    if isinstance(value, str):
        redacted, found = redact(value)
        for kind, count in found.items():
            counts[kind] = counts.get(kind, 0) + count
        return redacted
    if isinstance(value, dict):
        return {
            key: (item if key in skip_keys else redact_strings(item, counts, skip_keys))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_strings(item, counts, skip_keys) for item in value]
    return value
