"""Phase 3: Semgrep scans and batch review (I1), grouping per handler (I6), stale excerpts (I7)."""

import json
import shutil
import textwrap
import time

import httpx2
import pytest

from backend import checkout, grouping, reviews, semgrep

VIEWS = textwrap.dedent('''\
    from rest_framework.generics import RetrieveAPIView
    from .models import Invoice


    class InvoiceDetail(RetrieveAPIView):
        def get_object(self):
            return Invoice.objects.get(pk=self.kwargs["pk"])


    def export(request, pk):
        return Invoice.objects.get(pk=pk)
''')
URLS = textwrap.dedent('''\
    from django.urls import path
    from .views import InvoiceDetail

    urlpatterns = [
        path("invoices/<int:pk>/", InvoiceDetail.as_view()),
    ]
''')
CONTROLLER = textwrap.dedent('''\
    <?php
    namespace App\\Http\\Controllers;

    class DocumentController extends Controller
    {
        public function show(Document $document)
        {
            return Document::find($document->id);
        }

        public function index()
        {
            return Document::find(1);
        }
    }
''')
ROUTES = "<?php\nuse App\\Http\\Controllers\\DocumentController;\n\nRoute::get('/documents/{document}', [DocumentController::class, 'show']);\n"

# (rule, path, line, surface)
DJANGO_FINDINGS = [
    ("iscan.django.route.parameterized-path", "billing/urls.py", 5, "route"),
    ("iscan.django.drf.object-view", "billing/views.py", 5, "drf-view"),
    ("iscan.django.object-lookup.orm-single-fetch", "billing/views.py", 7, "object-lookup"),
    ("iscan.django.object-lookup.orm-single-fetch", "billing/views.py", 11, "object-lookup"),
]


def _django_repo(root):
    (root / "billing").mkdir(parents=True)
    (root / "billing" / "views.py").write_text(VIEWS, encoding="utf-8")
    (root / "billing" / "urls.py").write_text(URLS, encoding="utf-8")
    (root / "manage.py").write_text("", encoding="utf-8")
    return root


def _semgrep_rows(findings, with_lines=False):
    rows = []
    for rule, path, line, surface in findings:
        extra = {"message": "candidate", "severity": "INFO", "metadata": {"stack": "django", "surface": surface}}
        if with_lines:
            extra["lines"] = "requires login"
        rows.append({"check_id": rule, "path": path, "start": {"line": line, "col": 1},
                     "end": {"line": line, "col": 5}, "extra": extra})
    return {"results": rows, "errors": []}


def _import(client, repo, findings):
    data = semgrep.parse_report(_semgrep_rows(findings), name="scan", revision="", checkout_path=str(repo))
    report_id = client.post("/api/reports", json=data.model_dump()).json()["id"]
    return client.get(f"/api/reports/{report_id}").json()


# --- I1: parser, excludes, stack detection, scan job ---

def test_parse_report_mirrors_browser_parser():
    data = {
        "results": [
            {"check_id": "r1", "path": "a.py", "start": {"line": 2, "col": 3}, "end": {"line": 2, "col": 9},
             "extra": {"message": "m", "severity": "INFO", "lines": "line two\n",
                       "metadata": {"stack": "django", "surface": "route", "check_hints": ["x" * 600, " ", "h2"],
                                    "cwe": "CWE-639", "ignored": 1}}},
            {"check_id": "r2", "path": "b.py", "start": {"line": 1}, "end": {"line": 2},
             "extra": {"lines": "requires login"}},
            {"check_id": "r3", "path": "c.py", "start": {"line": 1}, "end": {"line": 2}, "extra": {"lines": "a\nb\nc"}},
        ],
        "errors": [{"message": "x"}],
    }
    report = semgrep.parse_report(data, name="n", revision="abc", checkout_path="/tmp/x")
    first, second, third = report.results
    assert (first.source, first.origin, first.start_col, first.end_col) == ("line two", "report", 3, 9)
    assert first.metadata.check_hints == ["x" * 512, "h2"] and first.metadata.cwe == ["CWE-639"]
    assert second.source is None and second.unavailable == semgrep.MISSING_FILE
    assert third.source is None and "does not match the reported line range" in third.unavailable
    assert report.errors == 1 and report.revision == "abc"
    with pytest.raises(semgrep.ScanError, match="result 1"):
        semgrep.parse_report({"results": [{"check_id": "r", "path": "a"}]}, name="n", revision="", checkout_path="/x")


def test_semgrep_excludes_anchor_like_the_reader():
    args = checkout.semgrep_exclude_args(None)
    assert "--exclude=**/public/build" in args and "--exclude=**/storage/logs" in args
    assert "--exclude=dist" in args and "--exclude=public/build" not in args


def test_detect_stack(tmp_path):
    assert semgrep.detect_stack(_django_repo(tmp_path / "d")) == ("django", ["django"])
    lara = tmp_path / "l"
    lara.mkdir()
    (lara / "composer.json").write_text('{"require": {"laravel/framework": "^11"}}', encoding="utf-8")
    assert semgrep.detect_stack(lara) == ("laravel", ["laravel"])
    (lara / "manage.py").write_text("", encoding="utf-8")
    assert semgrep.detect_stack(lara) == (None, ["django", "laravel"])


def _wait_scan(client, project_id=1):
    for _ in range(400):
        scan = client.get(f"/api/projects/{project_id}/scans").json()["scans"][0]
        if scan["state"] in ("completed", "failed"):
            return scan
        time.sleep(0.01)
    pytest.fail("Scan did not finish in time")


def test_scan_job_imports_groups_and_records_commit(client, tmp_path, monkeypatch):
    repo = _django_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()

    missing = {"available": False, "path": None, "version": None, "message": semgrep.NOT_FOUND}
    monkeypatch.setattr(semgrep, "status", lambda refresh=False: missing)
    overview = client.get("/api/projects/1/scans").json()
    assert overview["semgrep"]["message"].startswith("Semgrep not found") and overview["detected_stack"] == "django"
    refused = client.post("/api/projects/1/scans", json={"stack": "django"})
    assert refused.status_code == 409 and refused.json()["detail"].startswith("Semgrep not found")

    monkeypatch.setattr(semgrep, "status", lambda refresh=False: {
        "available": True, "path": "/usr/bin/semgrep", "version": "1.0", "message": None,
    })
    seen = {}

    def fake_run(root, stack, overrides):
        seen.update(root=root, stack=stack)
        return _semgrep_rows(DJANGO_FINDINGS, with_lines=True)

    monkeypatch.setattr(semgrep, "run", fake_run)
    monkeypatch.setattr(checkout, "inspect_revision", lambda root: {"commit": "a" * 40, "ref": None, "source": "git"})
    assert client.post("/api/projects/1/scans", json={"stack": "django"}).status_code == 202
    scan = _wait_scan(client)
    assert scan["state"] == "completed" and scan["results_count"] == 4 and scan["git_commit"] == "a" * 40
    assert seen == {"root": repo.resolve(), "stack": "django"}
    report = client.get(f"/api/reports/{scan['report_id']}").json()
    assert report["scanned_commit"] == "a" * 40 and report["revision"] == "a" * 12
    # Excerpts come from the checkout, not Semgrep's "requires login" placeholder.
    assert all(item["source"] for item in report["results"])
    grouped = [item for item in report["results"] if "group" in item]
    assert len(grouped) == 3 and {item["group"]["label"] for item in grouped} == {"InvoiceDetail"}
    assert client.post("/api/projects/1/scans", json={"stack": "rails"}).status_code == 422


def test_scan_failure_is_recorded(client, tmp_path, monkeypatch):
    repo = _django_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    monkeypatch.setattr(semgrep, "status", lambda refresh=False: {
        "available": True, "path": "/x", "version": "1", "message": None,
    })

    def broken(root, stack, overrides):
        raise semgrep.ScanError("Semgrep exited with code 2 and wrote no report.")

    monkeypatch.setattr(semgrep, "run", broken)
    client.post("/api/projects/1/scans", json={"stack": "django"}).raise_for_status()
    scan = _wait_scan(client)
    assert scan["state"] == "failed" and "code 2" in scan["error"]


@pytest.mark.skipif(shutil.which("semgrep") is None, reason="Semgrep is not installed")
def test_real_semgrep_scan_with_bundled_pack(tmp_path):
    repo = _django_repo(tmp_path / "repo")
    data = semgrep.run(repo, "django", None)
    report = semgrep.parse_report(data, name="n", revision="", checkout_path=str(repo))
    found = {(item.rule, item.path, item.start) for item in report.results}
    # Semgrep prefixes rule IDs with the config file's dotted path; run() strips it so no local path leaks.
    assert all(item.rule.startswith("iscan.django.") for item in report.results)
    assert ("iscan.django.drf.object-view", "billing/views.py", 5) in found
    assert ("iscan.django.object-lookup.orm-single-fetch", "billing/views.py", 7) in found


# --- I6: grouping ---

def test_grouping_django_and_laravel(tmp_path):
    django = _django_repo(tmp_path / "d")
    findings = [
        {"id": i + 1, "rule": rule, "path": path, "start": line, "metadata": {"surface": surface}}
        for i, (rule, path, line, surface) in enumerate(DJANGO_FINDINGS)
    ]
    assert grouping.compute_groups(django, findings) == [
        {"label": "InvoiceDetail", "primary_id": 2, "member_ids": [1, 2, 3]},
    ]

    lara = tmp_path / "l"
    (lara / "app" / "Http" / "Controllers").mkdir(parents=True)
    (lara / "routes").mkdir()
    (lara / "app" / "Http" / "Controllers" / "DocumentController.php").write_text(CONTROLLER, encoding="utf-8")
    (lara / "routes" / "api.php").write_text(ROUTES, encoding="utf-8")
    ctrl = "app/Http/Controllers/DocumentController.php"
    findings = [
        {"id": 1, "rule": "iscan.laravel.route.parameterized-or-resource", "path": "routes/api.php", "start": 4,
         "metadata": {"surface": "route"}},
        {"id": 2, "rule": "iscan.laravel.object-lookup.eloquent-find", "path": ctrl, "start": 8,
         "metadata": {"surface": "object-lookup"}},
        {"id": 3, "rule": "iscan.laravel.controller.route-model-binding", "path": ctrl, "start": 6,
         "metadata": {"surface": "controller-binding"}},
        {"id": 4, "rule": "iscan.laravel.object-lookup.eloquent-find", "path": ctrl, "start": 13,
         "metadata": {"surface": "object-lookup"}},
    ]
    assert grouping.compute_groups(lara, findings) == [
        {"label": "DocumentController@show", "primary_id": 3, "member_ids": [1, 2, 3]},
    ]


SUBMISSION = {
    "outcome": "open_question",
    "summary": "Any authenticated user can fetch any invoice by primary key.",
    "layers": {
        "route_middleware": {"status": "not_applicable", "summary": "No route middleware.", "evidence": []},
        "controller_view": {"status": "checked", "summary": "View fetches by pk.",
                            "evidence": [{"path": "billing/views.py", "start_line": 5, "end_line": 7}]},
        "policy_permission": {"status": "not_applicable", "summary": "No permission class.", "evidence": []},
        "model_scope": {"status": "checked", "summary": "Unscoped get.",
                        "evidence": [{"path": "billing/views.py", "start_line": 7, "end_line": 7}]},
    },
    "policy_question": "Who may read an invoice?",
    "assumptions": [],
}


def test_batch_review_covers_group_members(client, tmp_path, mock_http, wait_attempt):
    repo = _django_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "local", "provider": "Ollama", "source": "none", "model": "m",
    }).raise_for_status()
    report = _import(client, repo, DJANGO_FINDINGS)
    ids = {(item["path"], item["start"]): item["id"] for item in report["results"]}
    route, view, orm, export = (ids[("billing/urls.py", 5)], ids[("billing/views.py", 5)],
                                ids[("billing/views.py", 7)], ids[("billing/views.py", 11)])

    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        payload = {
            "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "submit_assessment", "arguments": json.dumps(SUBMISSION)}},
            ]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(respond)
    preview = client.post("/api/projects/1/reviews/batch/preview", json={"result_ids": [route, view, orm, export]})
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert [item["result_id"] for item in body["items"]] == [view, export]
    assert {item["result_id"] for item in body["skipped"]} == {route, orm}
    assert "related_findings" in body["data_categories"]
    related = body["items"][0]["initial_content"]["related_findings"]
    assert {item["result_id"] for item in related} == {route, orm}

    stale_digest = client.post("/api/projects/1/reviews/batch", json={"items": [
        {"result_id": view, "preview_digest": "0" * 64},
    ]}).json()
    assert stale_digest["queued"] == [] and "changed since the preview" in stale_digest["skipped"][0]["reason"]

    confirm = client.post("/api/projects/1/reviews/batch", json={"items": [
        {"result_id": item["result_id"], "preview_digest": item["preview_digest"]} for item in body["items"]
    ] + [{"result_id": orm, "preview_digest": "0" * 64}]}).json()
    assert {item["result_id"] for item in confirm["queued"]} == {view, export}
    assert confirm["skipped"][0]["result_id"] == orm
    primary = wait_attempt(client, 1, view)
    wait_attempt(client, 1, export)
    assert primary["state"] == "completed", primary["error"]
    assert primary["final_outcome"] == "open_question"

    summary = client.get(f"/api/projects/1/reports/{report['id']}/reviews").json()
    assert summary[str(route)]["covered_by_result_id"] == view and summary[str(orm)]["id"] == primary["id"]
    assert summary[str(view)]["covered_by_result_id"] is None
    # The group's question lists every member, so answering it unblocks all of them.
    question = next(q for q in client.get("/api/projects/1/questions").json() if q["status"] == "open")
    assert {route, view, orm} <= {item["result_id"] for item in question["affected_results"]}


# --- I7: stale excerpts ---

def test_staleness_relocates_flags_and_feeds_the_review(client, tmp_path):
    repo = _django_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    report = _import(client, repo, [DJANGO_FINDINGS[2], DJANGO_FINDINGS[3]])
    orm, export = report["results"]
    base = f"/api/projects/1/reports/{report['id']}"
    assert client.get(base + "/staleness").json()["counts"]["fresh"] == 2

    views = repo / "billing" / "views.py"
    views.write_text("# moved\n# down\n" + VIEWS, encoding="utf-8")
    status = client.get(base + "/staleness").json()
    assert status["counts"]["relocatable"] == 2 and status["results"][str(orm["id"])] == "relocatable"

    # The review never sends the old lines: it reads the finding's lines at their new place.
    finding = client.get(f"/api/results/{orm['id']}").json()
    budget = {"max_read_calls": 1, "max_steps": 2, "max_input_tokens": 64_000, "max_lines_per_read": 50}
    prepared = reviews.build_initial_review_payload(
        root=repo.resolve(), finding=finding, report_revision="", confirmed_policy="", budget=budget,
    )
    assert prepared["initial_context"]["excerpt_status"] == {"status": "relocated", "start_line": 9, "end_line": 9}
    assert "9:         return Invoice.objects.get" in prepared["initial_context"]["initial_excerpt"]["numbered_lines"]

    refreshed = client.post(base + "/refresh", json={"result_ids": [orm["id"]]}).json()
    assert refreshed["refreshed"] == 1
    moved = client.get(f"/api/results/{orm['id']}").json()
    assert (moved["start"], moved["end"]) == (9, 9) and "objects.get" in moved["source"]
    assert client.post(base + "/refresh").json()["counts"]["fresh"] == 2

    views.write_text(VIEWS.replace("pk=pk", "pk=pk, owner=request.user"), encoding="utf-8")
    flagged = client.post(base + "/refresh").json()
    assert flagged["flagged"] == 1 and flagged["counts"]["rescan_recommended"] == 1
    assert client.get(f"/api/results/{export['id']}").json()["stale_state"] == "rescan_recommended"
    stale = reviews.build_initial_review_payload(
        root=repo.resolve(), finding=client.get(f"/api/results/{export['id']}").json(),
        report_revision="", confirmed_policy="", budget=budget,
    )
    assert stale["initial_context"]["excerpt_status"]["status"] == "stale"
    assert stale["initial_context"]["initial_excerpt"] is None and stale["initial_ledger_read"] is None
