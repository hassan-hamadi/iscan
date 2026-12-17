"""Recheck complete runs offline, with comparisons based on the same cases."""

from collections import Counter
import json
from math import ceil
from pathlib import Path
from statistics import mean
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt

from .benchmark import CASES, CORRECTION, VERSIONS, Summary, digest, grade, prompt_parts, validation_error


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Header(Record):
    started: str
    model: str
    endpoint: str
    prompt_version: str
    prompt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    corpus_sha256: str
    split: Literal["dev", "holdout"]


class Attempt(Record):
    elapsed_ms: NonNegativeInt
    input_tokens: NonNegativeInt | None
    output_tokens: NonNegativeInt | None
    error: Literal["invalid_schema", "invalid_citations", "invalid_question"] | None
    answer: Summary | None


class Result(Record):
    id: str
    attempts: list[Attempt] = Field(min_length=1, max_length=2)
    errors: list[str]

    @property
    def answer(self):
        return self.attempts[-1].answer


class Grades(Record):
    header: Header
    grades: dict[str, Literal["pending", "accurate", "revise"]]


def describe_grades(path, header, rows):
    review = Grades.model_validate_json(path.read_text(encoding="utf-8"))
    if review.header != header or set(review.grades) != {row.id for _, row in rows if row.answer}:
        raise ValueError("Grades do not match this run.")
    counts = Counter(review.grades.values())
    reviewed = counts["accurate"] + counts["revise"]
    print(f"Human review covered {reviewed}/{len(review.grades)} valid summaries.")
    if reviewed:
        print(f"Accurate among reviewed summaries {counts['accurate']}/{reviewed} "
              f"({counts['accurate'] / reviewed:.1%})")


def read_run(path):
    with path.open(encoding="utf-8") as stream:
        header = Header.model_validate_json(stream.readline())
        if header.corpus_sha256 != digest(CASES):
            raise ValueError("The run uses a different corpus.")
        if (header.prompt_version not in VERSIONS
                or digest(prompt_parts(header.prompt_version) + [CORRECTION]) != header.prompt_sha256):
            raise ValueError("Prompt version or content differs from the saved run.")
        cases = [c for c in CASES if c["split"] == header.split]
        rows = []
        for case, line in zip(cases, stream, strict=True):
            row = Result.model_validate_json(line)
            if row.id != case["id"]:
                raise ValueError("Case missing, repeated or out of order.")
            for attempt in row.attempts:
                if (attempt.error is None) == (attempt.answer is None):
                    raise ValueError("Each attempt needs either an answer or a validation error.")
                if attempt.answer and (validation_error(case, attempt.answer) or attempt is not row.attempts[-1]):
                    raise ValueError("Unexpected answer or retry.")
            if row.answer is None and len(row.attempts) != 2:
                raise ValueError("Missing corrective attempt.")
            errors = grade(case, row.answer.model_dump()) if row.answer else [row.attempts[-1].error]
            if row.errors != errors:
                raise ValueError("Saved score disagrees with the current checks.")
            rows.append((case, row))
    return header, rows


def total(values):
    return sum(values) if None not in values else "unavailable"


def metrics(rows):
    attempts = [a for _, row in rows for a in row.attempts]
    durations = sorted(sum(a.elapsed_ms for a in row.attempts) for _, row in rows)
    missing = [r for c, r in rows if c["expected"]["state"] == "missing"]
    return {
        "cases": len(rows),
        "first_valid": sum(r.attempts[0].answer is not None for _, r in rows),
        "final_valid": sum(r.answer is not None for _, r in rows),
        "state_correct": sum(r.answer is not None and "state" not in r.errors for _, r in rows),
        "exact_sources": sum(r.answer is not None and "source_selection" not in r.errors for _, r in rows),
        "missing_correct": sum(r.answer is not None and r.answer.state == "missing" for r in missing),
        "missing_cases": len(missing),
        "passed": sum(not r.errors for _, r in rows),
        "retries": len(attempts) - len(rows),
        "input_tokens": total([a.input_tokens for a in attempts]),
        "output_tokens": total([a.output_tokens for a in attempts]),
        "mean_ms": round(mean(durations)),
        "p95_ms": durations[ceil(.95 * len(rows)) - 1],
    }


def describe(header, rows):
    m = metrics(rows)
    count = m["cases"]
    print(f"{header.split} | {header.model} | {header.prompt_version} ({header.prompt_sha256[:12]})")
    print(f"Automatic checks passed {m['passed']}/{count}. Factual accuracy requires human review.")
    print(f"Valid on first try {m['first_valid']}/{count}, final {m['final_valid']}/{count}, retries {m['retries']}")
    print(f"State {m['state_correct']}/{count}, exact sources {m['exact_sources']}/{count}, "
          f"missing detail recognized {m['missing_correct']}/{m['missing_cases']}")
    print(f"Tokens in {m['input_tokens']}, out {m['output_tokens']}. "
          f"Time per case averaged {m['mean_ms']} ms, p95 {m['p95_ms']} ms.")
    categories = Counter(c["category"] for c, _ in rows)
    passed = Counter(c["category"] for c, row in rows if not row.errors)
    print("   ".join(f"{name} {passed[name]}/{n}" for name, n in categories.items()))
    for _, row in rows:
        if row.errors:
            print(f"Case {row.id} failed {', '.join(row.errors)}")


def compare(rows, previous):
    same = 0
    for (_, row), (_, old) in zip(rows, previous, strict=True):
        if row.id != old.id:
            raise ValueError("Cannot compare different case sets.")
        if (row.answer and old.answer and row.answer.state == old.answer.state
                and set(row.answer.citations) == set(old.answer.citations)):
            same += 1
        if bool(row.errors) != bool(old.errors):
            print(f"Case {row.id} " + ("regressed" if row.errors else "improved"))
    print(f"Agreement on state and sources {same}/{len(rows)}")
    before, after = metrics(previous), metrics(rows)
    for key in ("passed", "retries", "input_tokens", "output_tokens", "mean_ms"):
        print(f"{key.replace('_', ' ')}  {before[key]} -> {after[key]}")


def review_page(header, rows):
    template = Path(__file__).with_name("review.html").read_text(encoding="utf-8")
    data = {
        "header": header.model_dump(),
        "metrics": metrics(rows),
        "cases": [{"example": case, "result": row.model_dump()} for case, row in rows],
    }
    # Prevent model text from closing the JSON script element.
    return template.replace("__EVALUATION_DATA__", json.dumps(data).replace("<", r"\u003c"))
