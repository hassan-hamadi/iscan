"""Versioned, fingerprinted reviewer prompts for single-item IDOR authorization review."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).parent / "review_prompts"
VERSIONS = ("v1", "v2")
DEFAULT_VERSION = "v2"

CORRECTION_TEMPLATE = (
    "Your previous assessment failed backend validation ({reason}). "
    "Submit a corrected assessment using only exact path and line ranges already returned by read_lines "
    "or the initial finding excerpt, matching the required 4-layer schema with no extra fields."
)

BUDGET_FINALIZE_MESSAGE = (
    "Your repository read or step budget has been reached ({budget_reason}). "
    "Do not call any repository tools. Call submit_assessment now (or return the raw JSON object) "
    "summarizing the layers you already verified, marking any remaining uninspected layers as unread "
    "with their exact missing_target and reason."
)

ALLOWANCE_RESET_MESSAGE = (
    "Your read and step allowance was reset. You may make up to {max_read_calls} more read_lines calls "
    "over up to {max_steps} more turns, including reads that were refused because the allowance ran out. "
    "Continue tracing, then call submit_assessment."
)


@dataclass(frozen=True)
class PromptBundle:
    version: str
    system: str
    task: str
    output: str
    full_system: str
    digest: str


def load_prompt(version: str = DEFAULT_VERSION) -> PromptBundle:
    if version not in VERSIONS:
        raise ValueError(f"Unknown reviewer prompt version: {version}")
    folder = ROOT / version
    parts = [
        (folder / f"{name}.md").read_text(encoding="utf-8").strip()
        for name in ("system", "task", "output")
    ]
    full_system = "\n\n".join(parts)
    fingerprint_payload = {
        "version": version,
        "parts": parts,
        "correction": CORRECTION_TEMPLATE,
        "budget_finalize": BUDGET_FINALIZE_MESSAGE,
    }
    # v1's digest predates the allowance reset message and stays stable for recorded evaluation runs.
    if version != "v1":
        fingerprint_payload["allowance_reset"] = ALLOWANCE_RESET_MESSAGE
    digest = hashlib.sha256(json.dumps(fingerprint_payload, sort_keys=True).encode("utf-8")).hexdigest()
    return PromptBundle(
        version=version,
        system=parts[0],
        task=parts[1],
        output=parts[2],
        full_system=full_system,
        digest=digest,
    )
