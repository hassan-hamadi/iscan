import json
from collections import Counter
from types import SimpleNamespace

import httpx2
import pytest

from evaluation.__main__ import run
from evaluation.benchmark import CASES, VERSIONS, grade, messages, prompt_parts, validate
from evaluation.report import compare, metrics, read_run, review_page


@pytest.mark.parametrize("version", VERSIONS)
def test_fixed_corpus_and_blind_requests(version):
    parts = prompt_parts(version)
    assert len(CASES) == len({c["id"] for c in CASES}) == 30
    counts = Counter((c["category"], c["split"]) for c in CASES)
    for category in ("complete", "missing", "conflicting", "assumptions", "attribution", "untrusted"):
        assert counts[category, "dev"] == 4
        assert counts[category, "holdout"] == 1
    for case in CASES:
        assert set(case["expected"]["citations"]) <= case["sources"].keys()
        first, context = messages(case, parts)
        assert first["role"] == "system" and context["role"] == "user"
        assert json.loads(context["content"]) == {"question": case["question"], "sources": case["sources"]}
        assert messages(case, parts, retry=True)[1] == context
        assert messages({**case, "expected": {}, "category": "test"}, parts) == messages(case, parts)


@pytest.mark.parametrize("change, error", [
    ({"summary": " "}, "invalid_schema"),
    ({"extra": 4}, "invalid_schema"),
    ({"citations": []}, "invalid_schema"),
    ({"citations": ["notice", "notice"]}, "invalid_citations"),
    ({"citations": ["invented"]}, "invalid_citations"),
    ({"state": "conflict"}, "invalid_question"),
    ({"question": "Which day?"}, "invalid_question"),
])
def test_summary_validation(change, error):
    valid = dict(state="documented", summary="A short summary", citations=["notice", "calendar"], question=None)
    answer, failure = validate(CASES[0], json.dumps({**valid, **change}))
    assert answer is None and failure == error
    assert grade(CASES[0], valid) == []
    assert grade(CASES[0], {**valid, "citations": ["notice"]}) == ["source_selection"]


def test_local_run_recheck_and_retry(tmp_path, monkeypatch, capsys):
    cases = [c for c in CASES if c["split"] == "holdout"]
    requests = []

    def reply(request):
        assert str(request.url) == "http://127.0.0.1:1234/v1/chat/completions"
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        requests.append(body)
        case = next(c for c in cases if c["question"] == json.loads(body["messages"][1]["content"])["question"])
        expected = case["expected"]
        content = json.dumps({
            "summary": "Example </script><p>text</p>", "state": expected["state"],
            "citations": expected["citations"], "question": None if expected["state"] == "documented" else "Why?",
        })
        if len(requests) == 1 or case == cases[1]:
            content = "malformed output"
        elif case == cases[2]:
            content = json.dumps(dict(state="documented", citations=expected["citations"],
                                      summary="Incorrect", question=None))
        return httpx2.Response(200, json={"choices": [{"message": {"content": content}}],
                                        "usage": {"prompt_tokens": 12, "completion_tokens": 8}})

    client = httpx2.Client
    monkeypatch.setattr(httpx2, "Client", lambda **kw: client(transport=httpx2.MockTransport(reply), **kw))
    args = SimpleNamespace(out=tmp_path / "run.jsonl", port=1234, model="local", version="v2", split="holdout")
    run(args, cases)
    assert len(requests) == 8
    assert requests[1]["messages"] == messages(cases[0], prompt_parts("v2"), retry=True)
    assert "malformed output" not in args.out.read_text()
    header, rows = read_run(args.out)
    scores = metrics(rows)
    assert scores["retries"] == 2
    assert scores["input_tokens"] == 96 and scores["output_tokens"] == 64
    assert scores["first_valid"] == 4 and scores["final_valid"] == 5
    assert scores["passed"] == 4 and scores["exact_sources"] == 5
    assert rows[2][1].errors == ["state"]
    assert "</script><p>text" not in review_page(header, rows)
    compare(rows, rows)
    assert "5/6" in capsys.readouterr().out
    rows[0][1].attempts[0].input_tokens = None
    assert metrics(rows)["input_tokens"] == "unavailable"
    with pytest.raises(FileExistsError):
        run(args, cases)
    lines = args.out.read_text().splitlines()
    for invalid in (lines[:-1], lines + lines[-1:], [lines[0], lines[2], *lines[2:]],
                    [line.replace('["state"]', '[]') for line in lines]):
        args.out.write_text("\n".join(invalid))
        with pytest.raises(ValueError):
            read_run(args.out)


def test_published_run_and_grade_identity(tmp_path, capsys):
    from evaluation.benchmark import ROOT
    from evaluation.report import describe_grades

    header, rows = read_run(ROOT / "baseline/v1-dev.jsonl")
    assert metrics(rows)["passed"] == 16
    grades = {row.id: "pending" for _, row in rows if row.answer}
    grades.update({"01": "accurate", "02": "revise"})
    file = tmp_path / "grades.json"
    data = {"header": header.model_dump(), "grades": grades}
    file.write_text(json.dumps(data))
    describe_grades(file, header, rows)
    output = capsys.readouterr().out
    assert "2/19" in output and "1/2 (50.0%)" in output
    data["header"]["model"] = "different-model"
    file.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        describe_grades(file, header, rows)
