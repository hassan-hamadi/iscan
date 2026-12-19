"""Server-side read ledger, 4-layer authorization trace schema, and deterministic gatekeeper."""

from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StringConstraints, ValidationError, model_validator

Outcome = Literal["matches_policy", "conflicts_with_policy", "open_question"]
LayerStatus = Literal["checked", "not_applicable", "unread"]
LAYER_NAMES = ("route_middleware", "controller_view", "policy_permission", "model_scope")
# Every object access has a handler and a data access, so these layers can never be not applicable.
REQUIRED_CHECKED_LAYERS = ("controller_view", "model_scope")
# Two layers may share one range legitimately (a view whose query filters inline). Three or more is suspicious.
SHARED_RANGE_NOTE_THRESHOLD = 3

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
MediumText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]
PathText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]

FENCE_RE = re.compile(r"^```(?:json)?\s*\n(.*?)\n```\s*$", re.DOTALL)


def normalize_citation_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


class CitationRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: PathText
    start_line: PositiveInt
    end_line: PositiveInt

    @model_validator(mode="after")
    def validate_bounds(self):
        if type(self.start_line) is bool or type(self.end_line) is bool:
            raise ValueError("Line numbers must be positive integers.")
        if self.end_line < self.start_line:
            raise ValueError("end_line must be greater than or equal to start_line.")
        self.path = normalize_citation_path(self.path)
        if not self.path or "\x00" in self.path or ".." in self.path.split("/"):
            raise ValueError("Invalid citation path.")
        return self


class LayerTrace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: LayerStatus
    summary: MediumText
    evidence: list[CitationRef] = Field(default_factory=list, max_length=20)
    missing_target: ShortText | None = None
    reason: ShortText | None = None

    @model_validator(mode="after")
    def validate_layer_rules(self):
        if self.status == "checked":
            if not self.evidence:
                raise ValueError("A checked layer must include at least one cited evidence range.")
            self.missing_target = None
            self.reason = None
        elif self.status == "unread":
            if not self.missing_target or not self.reason:
                raise ValueError("An unread layer must include both missing_target and reason.")
        else:
            self.missing_target = None
            self.reason = None
        return self


class LayersChecklist(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route_middleware: LayerTrace
    controller_view: LayerTrace
    policy_permission: LayerTrace
    model_scope: LayerTrace

    def items(self) -> list[tuple[str, LayerTrace]]:
        return [(name, getattr(self, name)) for name in LAYER_NAMES]


class AssumptionEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    statement: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    scope: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    basis: ShortText


class AssessmentSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Outcome
    summary: LongText
    layers: LayersChecklist
    policy_question: MediumText | None = None
    assumptions: list[AssumptionEntry] = Field(default_factory=list, max_length=10)


@dataclass
class LedgerEntry:
    seq: int
    tool: str
    path: str | None
    start_line: int | None
    end_line: int | None
    content_hash: str | None
    detail: str = ""


class ReadLedger:
    """Authoritative record of every repository line returned to the model during one attempt."""

    def __init__(self):
        self.entries: list[LedgerEntry] = []
        self._lines_by_path: dict[str, dict[int, str]] = {}

    def record_action(self, tool: str, detail: str, path: str | None = None) -> None:
        norm = normalize_citation_path(path) if path else None
        self.entries.append(LedgerEntry(
            seq=len(self.entries) + 1,
            tool=tool,
            path=norm,
            start_line=None,
            end_line=None,
            content_hash=None,
            detail=detail[:500],
        ))

    def record_read(
        self,
        path: str,
        start_line: int,
        end_line: int,
        text: str,
        content_hash: str | None = None,
        tool: str = "read_lines",
        detail: str = "",
    ) -> None:
        norm = normalize_citation_path(path)
        lines = text.split("\n")
        expected = end_line - start_line + 1
        if len(lines) != expected:
            raise ValueError(f"Line count mismatch for {norm}:{start_line}-{end_line}")
        digest = content_hash or hashlib.sha256(text.encode("utf-8")).hexdigest()
        bucket = self._lines_by_path.setdefault(norm, {})
        for offset, line in enumerate(lines):
            bucket[start_line + offset] = line
        self.entries.append(LedgerEntry(
            seq=len(self.entries) + 1,
            tool=tool,
            path=norm,
            start_line=start_line,
            end_line=end_line,
            content_hash=digest,
            detail=detail[:500],
        ))

    def covers(self, path: str, start_line: int, end_line: int) -> bool:
        norm = normalize_citation_path(path)
        bucket = self._lines_by_path.get(norm)
        if not bucket or start_line < 1 or end_line < start_line:
            return False
        return all(line_no in bucket for line_no in range(start_line, end_line + 1))

    def extract_evidence(self, path: str, start_line: int, end_line: int) -> dict[str, Any] | None:
        norm = normalize_citation_path(path)
        if not self.covers(norm, start_line, end_line):
            return None
        bucket = self._lines_by_path[norm]
        text = "\n".join(bucket[line_no] for line_no in range(start_line, end_line + 1))
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return {
            "path": norm,
            "start_line": start_line,
            "end_line": end_line,
            "content_hash": digest,
            "text": text,
        }

    def serialized_entries(self) -> list[dict[str, Any]]:
        return [
            {
                "seq": item.seq,
                "tool": item.tool,
                "path": item.path,
                "start_line": item.start_line,
                "end_line": item.end_line,
                "content_hash": item.content_hash,
                "detail": item.detail,
            }
            for item in self.entries
        ]


@dataclass
class GatekeeperResult:
    accepted: bool
    rejection_reason: str | None = None
    invalid_citations: list[str] = field(default_factory=list)
    raw_outcome: Outcome | None = None
    final_outcome: Outcome | None = None
    summary: str | None = None
    layers: dict[str, Any] | None = None
    policy_question: str | None = None
    assumptions: list[dict[str, Any]] = field(default_factory=list)
    gatekeeper_notes: list[str] = field(default_factory=list)
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)


def parse_submission(payload: dict[str, Any] | str) -> tuple[AssessmentSubmission | None, str | None]:
    if isinstance(payload, str):
        raw = payload.strip()
        fenced = FENCE_RE.match(raw)
        if fenced:
            raw = fenced.group(1).strip()
        try:
            decoded = json.loads(raw)
        except ValueError:
            return None, "invalid_json"
        if not isinstance(decoded, dict):
            return None, "invalid_schema"
        data = decoded
    elif isinstance(payload, dict):
        data = payload
    else:
        return None, "invalid_schema"

    try:
        return AssessmentSubmission.model_validate(data), None
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(part) for part in first.get("loc", ()))
        msg = first.get("msg", "schema validation failed")
        return None, f"invalid_schema ({loc}: {msg})" if loc else f"invalid_schema ({msg})"


def apply_gatekeeper(
    submission: AssessmentSubmission,
    ledger: ReadLedger,
    *,
    budget_exhausted: bool = False,
    budget_reason: str | None = None,
    confirmed_policy: str = "",
    confirmed_policies: list[dict[str, Any]] | None = None,
    finding_rule: str = "",
    finding_path: str = "",
) -> GatekeeperResult:
    # Invariant 1: Every cited range across all four layers must be backed by the server-side read ledger.
    invalid: list[str] = []
    seen_refs: list[tuple[str, int, int]] = []
    layers_by_ref: dict[tuple[str, int, int], list[str]] = {}
    for layer_name, layer in submission.layers.items():
        for ref in layer.evidence:
            key = (ref.path, ref.start_line, ref.end_line)
            if not ledger.covers(*key):
                invalid.append(f"{layer_name}: {ref.path}:{ref.start_line}-{ref.end_line}")
                continue
            if key not in layers_by_ref:
                layers_by_ref[key] = []
                seen_refs.append(key)
            if layer_name not in layers_by_ref[key]:
                layers_by_ref[key].append(layer_name)

    if invalid:
        return GatekeeperResult(
            accepted=False,
            rejection_reason="invalid_citations: " + ", ".join(invalid[:5]),
            invalid_citations=invalid,
        )

    raw_outcome: Outcome = submission.outcome
    final_outcome: Outcome = raw_outcome
    notes: list[str] = []

    # Invariant 2: Unread layers or exhausted context budget block matches_policy and conflicts_with_policy.
    unread_layers = [(name, layer) for name, layer in submission.layers.items() if layer.status == "unread"]
    if unread_layers or budget_exhausted:
        if final_outcome != "open_question":
            final_outcome = "open_question"
        for name, layer in unread_layers:
            if raw_outcome != "open_question":
                notes.append(
                    f"Downgraded from {raw_outcome} to open_question because layer '{name}' is unread "
                    f"(missing {layer.missing_target}: {layer.reason})."
                )
            else:
                notes.append(
                    f"Layer '{name}' remained unread (missing {layer.missing_target}: {layer.reason})."
                )
        if budget_exhausted:
            reason_text = budget_reason or "context budget reached"
            if raw_outcome != "open_question":
                notes.append(
                    f"Downgraded from {raw_outcome} to open_question because tracing stopped at the context budget ({reason_text})."
                )
            elif not unread_layers:
                notes.append(
                    f"Tracing reached the context budget ({reason_text}). Extend the allowance to inspect additional files."
                )

    # Invariant 2b: A policy verdict needs the handler and the data access actually checked.
    # Unread layers already downgraded above with their own note, so only not_applicable is named here.
    not_applicable_required = [
        name for name in REQUIRED_CHECKED_LAYERS
        if getattr(submission.layers, name).status == "not_applicable"
    ]
    if not_applicable_required and raw_outcome != "open_question":
        final_outcome = "open_question"
        named = " and ".join(f"'{name}'" for name in not_applicable_required)
        notes.append(
            f"Downgraded from {raw_outcome} to open_question because {named} "
            f"{'is' if len(not_applicable_required) == 1 else 'are'} marked not_applicable. "
            "Every object access has a handler and a data access, so controller_view and model_scope "
            "must be checked for a policy verdict."
        )

    for key in seen_refs:
        sharing = layers_by_ref[key]
        if len(sharing) >= SHARED_RANGE_NOTE_THRESHOLD:
            notes.append(
                f"The same cited range {key[0]}:{key[1]}-{key[2]} is the evidence for {len(sharing)} layers "
                f"({', '.join(sharing)}). Check that each layer was traced separately."
            )

    # Invariant 3: Missing confirmed access policy keeps the verdict as open_question.
    has_policy = bool(confirmed_policies) or bool(confirmed_policy and confirmed_policy.strip())
    policy_question = submission.policy_question
    if not has_policy:
        if final_outcome != "open_question":
            final_outcome = "open_question"
            notes.append(
                f"Downgraded from {raw_outcome} to open_question because no confirmed access policy was supplied for this item."
            )
        else:
            notes.append(
                "No confirmed access policy was supplied; outcome remains open_question until intended access rules are confirmed."
            )
        if not policy_question:
            target_desc = f"{finding_rule} in {finding_path}".strip() if finding_rule or finding_path else "this object access"
            policy_question = (
                f"Who is intended to access or modify this resource for {target_desc}, "
                "and under which role, ownership, or tenant conditions?"
            )

    evidence_refs: list[dict[str, Any]] = []
    for key in seen_refs:
        extracted = ledger.extract_evidence(*key)
        if extracted is not None:
            evidence_refs.append(extracted)

    return GatekeeperResult(
        accepted=True,
        raw_outcome=raw_outcome,
        final_outcome=final_outcome,
        summary=submission.summary,
        layers=submission.layers.model_dump(),
        policy_question=policy_question,
        assumptions=[item.model_dump() for item in submission.assumptions],
        gatekeeper_notes=notes,
        evidence_refs=evidence_refs,
    )


def submit_assessment_tool_schema() -> dict[str, Any]:
    """Portable JSON Schema for the submit_assessment tool across OpenAI-compatible and Anthropic APIs."""
    citation_schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Repository-relative file path returned by read_lines."},
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
        },
        "required": ["path", "start_line", "end_line"],
        "additionalProperties": False,
    }
    layer_schema = {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["checked", "not_applicable", "unread"]},
            "summary": {"type": "string"},
            "evidence": {"type": "array", "items": citation_schema},
            "missing_target": {"type": ["string", "null"]},
            "reason": {"type": ["string", "null"]},
        },
        "required": ["status", "summary", "evidence"],
        "additionalProperties": False,
    }
    assumption_schema = {
        "type": "object",
        "properties": {
            "statement": {"type": "string"},
            "scope": {"type": "string"},
            "basis": {"type": "string"},
        },
        "required": ["statement", "scope", "basis"],
        "additionalProperties": False,
    }
    return {
        "name": "submit_assessment",
        "description": "Submit the final grounded 4-layer authorization assessment for this finding.",
        "parameters": {
            "type": "object",
            "properties": {
                "outcome": {"type": "string", "enum": ["matches_policy", "conflicts_with_policy", "open_question"]},
                "summary": {"type": "string"},
                "layers": {
                    "type": "object",
                    "properties": {name: layer_schema for name in LAYER_NAMES},
                    "required": list(LAYER_NAMES),
                    "additionalProperties": False,
                },
                "policy_question": {"type": ["string", "null"]},
                "assumptions": {"type": "array", "items": assumption_schema},
            },
            "required": ["outcome", "summary", "layers"],
            "additionalProperties": False,
        },
    }
