"""Fixed synthetic corpus, prompt rendering and independent checks."""

import hashlib
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

ROOT = Path(__file__).parent
VERSIONS = ("v1", "v2")
CORRECTION = "Try once more. Return the requested JSON only, with unique IDs from the supplied sources."
CASES = json.loads((ROOT / "cases.json").read_text(encoding="utf-8"))
State = Literal["documented", "missing", "conflict", "tentative"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def prompt_parts(version):
    folder = ROOT / "prompts" / version
    return [(folder / f"{part}.md").read_text(encoding="utf-8").strip()
            for part in ("system", "task", "output")]


def messages(case, parts, retry=False):
    context = {"question": case["question"], "sources": case["sources"]}
    instructions = parts + ([CORRECTION] if retry else [])
    return [
        {"role": "system", "content": "\n\n".join(instructions)},
        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
    ]


class Summary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    state: State
    summary: Text
    citations: list[Text] = Field(min_length=1, max_length=10)
    question: Text | None


def validation_error(case, answer: Summary):
    refs = set(answer.citations)
    if len(refs) != len(answer.citations) or not refs.issubset(case["sources"]):
        return "invalid_citations"
    if (answer.state == "documented") != (answer.question is None):
        return "invalid_question"
    return None


def validate(case, content):
    try:
        answer = Summary.model_validate_json(content)
    except ValidationError:
        return None, "invalid_schema"
    error = validation_error(case, answer)
    return (None, error) if error else (answer.model_dump(), None)


def grade(case, answer):
    expected = case["expected"]
    errors = []
    if answer["state"] != expected["state"]:
        errors.append("state")
    if set(answer["citations"]) != set(expected["citations"]):
        errors.append("source_selection")
    return errors
