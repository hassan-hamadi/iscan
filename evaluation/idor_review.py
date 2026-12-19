"""Repeatable evaluation runner and scorer for IDOR reviewer prompts."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

from backend import connections, llm, review_prompts, reviews

ROOT = Path(__file__).parent
CORPUS_PATH = ROOT / "idor_cases.json"


def load_cases() -> list[dict[str, Any]]:
    return json.loads(CORPUS_PATH.read_text(encoding="utf-8"))


def corpus_digest(cases: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(cases, sort_keys=True).encode("utf-8")).hexdigest()


def _materialize_repo(base_dir: Path, files: dict[str, str]) -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return repo


def _initial_excerpt(files: dict[str, str], finding: dict[str, Any]) -> tuple[str | None, int | None, int | None]:
    raw = files.get(finding["path"])
    if raw is None:
        return None, None, None
    lines = raw.splitlines()
    start = int(finding["start"])
    end = int(finding["end"])
    ctx_start = max(1, start - 10)
    ctx_end = min(len(lines), end + 10)
    return "\n".join(lines[ctx_start - 1 : ctx_end]), ctx_start, ctx_end


def grade_case(case: dict[str, Any], row: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if row.get("error"):
        return ["execution_failed"]
    expected = case["expected"]
    if row.get("final_outcome") != expected["outcome"]:
        errors.append(f"outcome (expected {expected['outcome']}, got {row.get('final_outcome')})")

    layers = row.get("layers") or {}
    for layer_name in expected.get("required_checked_layers", []):
        layer = layers.get(layer_name) or {}
        if layer.get("status") != "checked":
            errors.append(f"layer_not_checked:{layer_name}")

    cited_paths = {ref["path"] for ref in row.get("evidence_refs") or []}
    for req_path in expected.get("required_paths", []):
        if req_path not in cited_paths:
            errors.append(f"missing_citation_path:{req_path}")

    if expected.get("requires_policy_question") and not row.get("policy_question"):
        errors.append("missing_policy_question")

    if expected.get("expects_unread_or_budget_block"):
        has_unread = any(
            isinstance(item, dict) and item.get("status") == "unread"
            for item in layers.values()
        )
        if not (has_unread or row.get("budget_exhausted")):
            errors.append("expected_unread_or_budget_block")

    return errors


def _failure_row(case: dict[str, Any], partial: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        "case_id": case["id"],
        "stack": case["stack"],
        "raw_outcome": None,
        "final_outcome": None,
        "summary": None,
        "layers": None,
        "policy_question": None,
        "assumptions": [],
        "gatekeeper_notes": [],
        "evidence_refs": [],
        "read_calls_used": partial["read_calls_used"],
        "steps_used": partial["steps_used"],
        "input_tokens": partial["input_tokens"],
        "output_tokens": partial["output_tokens"],
        "elapsed_ms": partial["elapsed_ms"],
        "budget_exhausted": partial["budget_exhausted"],
        "budget_reason": partial["budget_reason"],
        "stop_reason": partial["stop_reason"],
        "stop_reasons": partial["stop_reasons"],
        "error": message,
    }


def evaluate_case(
    case: dict[str, Any],
    *,
    provider: str,
    base_url: str,
    api_key: str | None,
    model: str,
    version: str = review_prompts.DEFAULT_VERSION,
    temperature: float | None = None,
    call_model=llm.chat_with_tools,
    sleep=time.sleep,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        repo = _materialize_repo(Path(tmp), case["files"])
        source, src_start, src_end = _initial_excerpt(case["files"], case["finding"])
        finding = {
            **case["finding"],
            "source": source,
            "source_start": src_start,
            "source_end": src_end,
        }
        checkpoint = None
        try:
            # Rate limits and server errors wait and resume from the checkpoint taken before the failed
            # turn, with the app's retry caps. Once the retries are used up the review pauses instead.
            while True:
                try:
                    output = reviews.execute_review(
                        root=repo,
                        finding=finding,
                        report_revision="eval",
                        confirmed_policy=case.get("confirmed_policy", ""),
                        budget=case["budget"],
                        provider=provider,
                        base_url=base_url,
                        api_key=api_key,
                        model=model,
                        prompt_version=version,
                        temperature=temperature,
                        checkpoint=checkpoint,
                        call_model=call_model,
                    )
                    break
                except reviews.ReviewRetryScheduled as retry:
                    sleep(retry.delay_seconds)
                    checkpoint = retry.checkpoint
            gk = output.gatekeeper
            row = {
                "case_id": case["id"],
                "stack": case["stack"],
                "raw_outcome": gk.raw_outcome,
                "final_outcome": gk.final_outcome,
                "summary": gk.summary,
                "layers": gk.layers,
                "policy_question": gk.policy_question,
                "assumptions": gk.assumptions,
                "gatekeeper_notes": gk.gatekeeper_notes,
                "evidence_refs": gk.evidence_refs,
                "read_calls_used": output.read_calls_used,
                "steps_used": output.steps_used,
                "input_tokens": output.input_tokens,
                "output_tokens": output.output_tokens,
                "elapsed_ms": output.elapsed_ms,
                "budget_exhausted": output.budget_exhausted,
                "budget_reason": output.budget_reason,
                "stop_reason": output.stop_reason,
                "stop_reasons": output.stop_reasons,
                "error": None,
            }
        except reviews.ReviewExecutionFailure as exc:
            row = _failure_row(case, exc.partial, exc.message)
        except reviews.ReviewPaused as exc:
            row = _failure_row(case, exc.partial, exc.reason)
    row["errors"] = grade_case(case, row)
    return row


def summarize_run(header: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    valid = sum(1 for r in rows if not r.get("error"))
    passed = sum(1 for r in rows if not r.get("errors"))
    downgraded = sum(
        1 for r in rows
        if r.get("raw_outcome") and r.get("final_outcome") and r["raw_outcome"] != r["final_outcome"]
    )
    in_tokens = [r["input_tokens"] for r in rows if r.get("input_tokens") is not None]
    out_tokens = [r["output_tokens"] for r in rows if r.get("output_tokens") is not None]
    times = [r["elapsed_ms"] for r in rows if r.get("elapsed_ms") is not None]
    return {
        "prompt_version": header["prompt_version"],
        "prompt_digest": header["prompt_digest"],
        "corpus_digest": header["corpus_digest"],
        "provider": header["provider"],
        "model": header["model"],
        # Runs saved before this field existed sent temperature 0.0.
        "temperature": header.get("temperature", 0.0),
        "total_cases": total,
        "valid_cases": valid,
        "passed_cases": passed,
        "gatekeeper_downgrades": downgraded,
        "input_tokens": sum(in_tokens) if len(in_tokens) == total else None,
        "output_tokens": sum(out_tokens) if len(out_tokens) == total else None,
        "mean_elapsed_ms": round(sum(times) / len(times), 1) if times else None,
        "failures": [{"case_id": r["case_id"], "errors": r["errors"], "error": r.get("error")} for r in rows if r["errors"]],
    }


def run_suite(
    *,
    provider: str,
    base_url: str,
    api_key: str | None,
    model: str,
    version: str,
    out_path: Path,
    temperature: float | None = None,
    call_model=llm.chat_with_tools,
) -> dict[str, Any]:
    cases = load_cases()
    prompt = review_prompts.load_prompt(version)
    header = {
        "started_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "provider": provider,
        "model": model,
        "temperature": temperature,
        "prompt_version": prompt.version,
        "prompt_digest": prompt.digest,
        "corpus_digest": corpus_digest(cases),
        "case_count": len(cases),
    }
    rows: list[dict[str, Any]] = []
    with out_path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(header, ensure_ascii=False) + "\n")
        for case in cases:
            row = evaluate_case(
                case,
                provider=provider,
                base_url=base_url,
                api_key=api_key,
                model=model,
                version=version,
                temperature=temperature,
                call_model=call_model,
            )
            rows.append(row)
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
    return summarize_run(header, rows)


def read_report(path: Path) -> dict[str, Any]:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValueError("Evaluation file is empty or incomplete.")
    header = json.loads(lines[0])
    rows = [json.loads(line) for line in lines[1:]]
    cases_by_id = {case["id"]: case for case in load_cases()}
    for row in rows:
        case = cases_by_id.get(row["case_id"])
        if case is None:
            raise ValueError(f"Unknown case_id in run file: {row['case_id']}")
        row["errors"] = grade_case(case, row)
    return summarize_run(header, rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate IDOR reviewer prompts on labeled Django/Laravel cases.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Run the labeled IDOR reviewer evaluation against a model endpoint.")
    p_run.add_argument("--provider", choices=list(connections.PRESETS), default="Ollama")
    p_run.add_argument("--base-url", default="")
    p_run.add_argument("--model", required=True)
    p_run.add_argument("--version", choices=list(review_prompts.VERSIONS), default=review_prompts.DEFAULT_VERSION)
    p_run.add_argument("--out", required=True, type=Path)
    p_run.add_argument(
        "--temperature", type=float, default=None,
        help="Sampling temperature to send. Omitted by default, like the app, because some models reject it.",
    )

    p_rep = sub.add_parser("report", help="Score and summarize a saved JSONL evaluation file.")
    p_rep.add_argument("file", type=Path)

    args = parser.parse_args(argv)
    if args.cmd == "report":
        summary = read_report(args.file)
        print(json.dumps(summary, indent=2))
        return 0

    base_url = args.base_url.strip() or connections.PRESETS[args.provider][0]
    if not base_url:
        raise SystemExit("Provide --base-url for Custom provider.")
    api_key = connections.environment_key(args.provider, base_url.rstrip("/"))
    summary = run_suite(
        provider=args.provider,
        base_url=base_url.rstrip("/"),
        api_key=api_key,
        model=args.model,
        version=args.version,
        out_path=args.out,
        temperature=args.temperature,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
