"""Run the documentation benchmark against a local Chat Completions server."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import httpx2

from .benchmark import CASES, CORRECTION, VERSIONS, digest, grade, messages, prompt_parts, validate
from .report import compare, describe, describe_grades, read_run, review_page


def generate(client, url, model, case, parts, retry):
    started = time.monotonic()
    response = client.post(url, json={
        "model": model, "messages": messages(case, parts, retry), "temperature": 0, "max_tokens": 256,
    })
    elapsed = round((time.monotonic() - started) * 1000)
    response.raise_for_status()
    data = response.json()
    content = data["choices"][0]["message"]["content"]
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        raise ValueError("Invalid token counts.")
    counts = [usage.get(name) for name in ("prompt_tokens", "completion_tokens")]
    if any(n is not None and (type(n) is not int or n < 0) for n in counts):
        raise ValueError("Invalid token counts.")
    answer, error = validate(case, content if isinstance(content, str) else "")
    return {
        "elapsed_ms": elapsed, "input_tokens": counts[0], "output_tokens": counts[1],
        "error": error, "answer": answer,
    }


def run(args, cases):
    url = f"http://127.0.0.1:{args.port}/v1/chat/completions"
    parts = prompt_parts(args.version)
    metadata = {
        "started": datetime.now(timezone.utc).isoformat(), "model": args.model, "endpoint": url,
        "prompt_version": args.version, "prompt_sha256": digest(parts + [CORRECTION]),
        "corpus_sha256": digest(CASES), "split": args.split,
    }
    with args.out.open("x", encoding="utf-8") as file, httpx2.Client(
        trust_env=False, follow_redirects=False, timeout=120,
    ) as client:
        print(json.dumps(metadata), file=file, flush=True)
        for case in cases:
            attempts = [generate(client, url, args.model, case, parts, False)]
            if attempts[0]["error"]:
                attempts.append(generate(client, url, args.model, case, parts, True))
            last = attempts[-1]
            errors = [last["error"]] if last["error"] else grade(case, last["answer"])
            row = {"id": case["id"], "attempts": attempts, "errors": errors}
            print(json.dumps(row), file=file, flush=True)
            print(case["id"], ", ".join(errors) or "checks passed", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    preview = actions.add_parser("preview", help="Print one synthetic request offline")
    preview.add_argument("id", choices=[c["id"] for c in CASES])
    local = actions.add_parser("run", help="Send synthetic examples to a local model")
    local.add_argument("--model", required=True)
    local.add_argument("--port", type=int, required=True)
    local.add_argument("--split", choices=["dev", "holdout"], default="dev")
    local.add_argument("--out", type=Path, required=True)
    for command in (preview, local):
        command.add_argument("--version", choices=VERSIONS, default="v2")
    report = actions.add_parser("report", help="Check a complete saved run offline")
    report.add_argument("file", type=Path)
    report.add_argument("--html", type=Path, help="Write an offline human review page")
    report.add_argument("--grades", type=Path, help="Summarize downloaded grades for this run")
    report.add_argument("--compare", type=Path, help="Previous run on the same split")
    args = parser.parse_args()
    if args.action == "preview":
        case = next(c for c in CASES if c["id"] == args.id)
        print(json.dumps(messages(case, prompt_parts(args.version)), indent=2))
        return
    try:
        if args.action == "run":
            if not 1 <= args.port <= 65535:
                parser.error("Choose a valid local port.")
            run(args, [case for case in CASES if case["split"] == args.split])
        header, rows = read_run(args.out if args.action == "run" else args.file)
        describe(header, rows)
        if args.action == "run":
            return
        if args.compare:
            baseline, previous = read_run(args.compare)
            print("Compared with", baseline.model, baseline.prompt_version, baseline.prompt_sha256[:12])
            compare(rows, previous)
        if args.grades:
            describe_grades(args.grades, header, rows)
        if args.html:
            with args.html.open("x", encoding="utf-8") as file:
                file.write(review_page(header, rows))
    except FileExistsError:
        parser.error("Output file already exists. Choose a new path.")
    except (OSError, httpx2.HTTPError, ValueError, KeyError, IndexError, TypeError):
        if args.action == "report":
            parser.error("Check file paths, complete runs, matching grades, prompt hashes and corpus splits.")
        parser.error("Run interrupted. Check the output path, local server and response format.")


if __name__ == "__main__":
    main()
