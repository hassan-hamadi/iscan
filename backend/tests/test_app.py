import hashlib
import json
import sqlite3
from contextlib import closing

from fastapi.testclient import TestClient
import pytest

from backend import app, reports


def strip_ids(items):
    out = []
    for item in items:
        assert isinstance(item["id"], int) and item["id"] > 0
        out.append({k: v for k, v in item.items() if k != "id"})
    return out


def test_report_snapshots_survive_restart(client):
    item = dict(rule="style.example", path="src/hello.py", start=2, end=3,
                severity="INFO", message="Example", source="a\nb", unavailable=None)
    data = dict(name="report.json", checkout="example", revision="v1", errors=0,
                results=[item, {**item, "source": None, "unavailable": "File missing"}])
    report_id = client.post("/api/reports", json=data).json()["id"]
    assert client.post("/api/reports", json=data).json()["id"] == report_id
    app.initialize()
    saved = client.get("/api/reports").json()
    assert len(saved) == 1 and saved[0]["count"] == 2
    assert strip_ids(client.get(f"/api/reports/{report_id}").json()["results"]) == data["results"]
    item["end"] = 1
    assert client.post("/api/reports", json=data).status_code == 422
    assert len(client.get("/api/reports").json()) == 1


def test_empty_report(client):
    assert client.get("/api/reports/42").status_code == 404
    payload = dict(name="empty.json", checkout="example", revision="", errors=1, results=[])
    saved = client.post("/api/reports", json=payload).json()
    assert client.get(f"/api/reports/{saved['id']}").json()["results"] == []


def test_report_only_import(client):
    result = dict(rule="example", path="demo.txt", start=3, end=3,
                  severity="INFO", message="Example", source="line", unavailable=None,
                  origin="report")
    payload = dict(name="report.json", checkout="", revision="", errors=0, results=[result])
    saved = client.post("/api/reports", json=payload).json()
    restored = client.get(f"/api/reports/{saved['id']}").json()
    assert strip_ids(restored["results"]) == [result]
    assert restored["checkout"] == ""
    result["source"] = None
    assert client.post("/api/reports", json=payload).status_code == 422


def test_excerpt_context_bounds(client):
    item = dict(
        rule="iscan.django.object-lookup.get-object-or-404",
        path="app/views.py",
        start=10,
        end=10,
        severity="INFO",
        message="Lookup",
        source="line8\nline9\nline10\nline11\nline12",
        source_start=8,
        source_end=12,
        unavailable=None,
    )
    payload = dict(name="report.json", checkout="demo", revision="abc123", errors=0, results=[item])
    report_id = client.post("/api/reports", json=payload).json()["id"]
    assert client.post("/api/reports", json=payload).json()["id"] == report_id
    restored = client.get(f"/api/reports/{report_id}").json()
    assert strip_ids(restored["results"]) == [item]

    # Redundant exact bounds normalize to omitted fields and reuse the exact-range digest.
    exact = dict(
        rule="example",
        path="a.py",
        start=2,
        end=3,
        severity="INFO",
        message="Exact",
        source="a\nb",
        unavailable=None,
    )
    exact_id = client.post("/api/reports", json={**payload, "results": [exact]}).json()["id"]
    redundant = {**exact, "source_start": 2, "source_end": 3}
    assert client.post("/api/reports", json={**payload, "results": [redundant]}).json()["id"] == exact_id
    assert strip_ids(client.get(f"/api/reports/{exact_id}").json()["results"]) == [exact]

    # Invalid context bounds are rejected.
    invalid_cases = [
        {**item, "source_end": None},
        {**item, "source_start": 11, "source": "a\nb"},
        {**item, "source_end": 9, "source": "a\nb"},
        {**item, "source": "too\nfew"},
        {**item, "source": None, "unavailable": "Missing"},
    ]
    for bad in invalid_cases:
        assert client.post("/api/reports", json={**payload, "results": [bad]}).status_code == 422


def test_rule_metadata_and_columns(client):
    item = dict(
        rule="iscan.laravel.controller.route-model-binding",
        path="app/Http/Controllers/ProjectController.php",
        start=10,
        end=10,
        start_col=21,
        end_col=25,
        severity="INFO",
        message="Controller action accepts a typed model parameter.",
        source="public function show(Project $project)",
        unavailable=None,
        metadata=dict(
            iscan_role="idor-candidate",
            stack="laravel",
            surface="controller-binding",
            check_hints=["Check $this->authorize or route can middleware."],
            cwe=["CWE-639: Authorization Bypass Through User-Controlled Key"],
        ),
    )
    payload = dict(name="laravel.json", checkout="shop", revision="r1", errors=0, results=[item])
    report_id = client.post("/api/reports", json=payload).json()["id"]
    restored = client.get(f"/api/reports/{report_id}").json()
    assert strip_ids(restored["results"]) == [item]

    # Empty metadata normalizes to omitted metadata and keeps the same digest.
    plain = dict(
        rule="example",
        path="a.py",
        start=1,
        end=1,
        severity="INFO",
        message="Plain",
        source="x = 1",
        unavailable=None,
    )
    plain_id = client.post("/api/reports", json={**payload, "results": [plain]}).json()["id"]
    empty_meta = {**plain, "metadata": {"check_hints": [], "cwe": []}}
    assert client.post("/api/reports", json={**payload, "results": [empty_meta]}).json()["id"] == plain_id
    assert strip_ids(client.get(f"/api/reports/{plain_id}").json()["results"]) == [plain]

    # Invalid column spans and oversized metadata lists are rejected.
    invalid_cases = [
        {**item, "end_col": None},
        {**item, "start_col": 30, "end_col": 10},
        {**item, "metadata": {"check_hints": ["hint"] * 21}},
        {**item, "metadata": {"stack": "x" * 129}},
    ]
    for bad in invalid_cases:
        assert client.post("/api/reports", json={**payload, "results": [bad]}).status_code == 422


def test_delete_report(client):
    assert client.delete("/api/reports/999").status_code == 404
    item = dict(
        rule="example",
        path="app.py",
        start=1,
        end=1,
        severity="INFO",
        message="Example",
        source="x = 1",
        unavailable=None,
    )
    payload = dict(name="delete-me.json", checkout="demo", revision="v1", errors=0, results=[item])
    report_id = client.post("/api/reports", json=payload).json()["id"]
    assert client.delete(f"/api/reports/{report_id}").status_code == 204
    assert client.delete(f"/api/reports/{report_id}").status_code == 404
    assert client.get(f"/api/reports/{report_id}").status_code == 404
    assert client.get("/api/reports").json() == []
    # Reimporting after deletion succeeds and creates a fresh record.
    reimported_id = client.post("/api/reports", json=payload).json()["id"]
    assert client.get(f"/api/reports/{reimported_id}").json()["count"] == 1


def test_state_changing_requests_require_app_header(client):
    """A cross-site form post cannot set a custom header, so API writes without it are refused."""
    def without_header(method, url, **kwargs):
        request = client.build_request(method, url, **kwargs)
        del request.headers["X-Iscan-Request"]
        return client.send(request)

    form = {
        "headers": {"Origin": "https://evil.example", "Content-Type": "application/x-www-form-urlencoded"},
        "content": "x=1",
    }
    for path in (
        "/api/projects/1/privacy/clear-interactions",
        "/api/projects/1/questions/1/recheck",
        "/api/projects/1/results/1/reviews/1/resume",
        "/api/projects/1/results/1/reviews/1/finish-unresolved",
    ):
        assert without_header("POST", path, **form).status_code == 403
    assert without_header("DELETE", "/api/reports/999").status_code == 403
    assert without_header("GET", "/api/reports").status_code == 200
    assert client.post("/api/projects/1/privacy/clear-interactions").status_code == 200


def test_normalized_results_and_cascade(client):
    assert client.get("/api/results/999").status_code == 404
    items = [
        dict(rule="r.one", path="a.py", start=1, end=1, severity="INFO", message="One", source="a", unavailable=None),
        dict(rule="r.two", path="b.py", start=2, end=2, severity="INFO", message="Two", source="b", unavailable=None),
    ]
    payload = dict(name="norm.json", checkout="demo", revision="v1", errors=0, results=items)
    report_id = client.post("/api/reports", json=payload).json()["id"]
    saved_results = client.get(f"/api/reports/{report_id}").json()["results"]
    assert len(saved_results) == 2
    first_id, second_id = saved_results[0]["id"], saved_results[1]["id"]
    assert first_id != second_id

    single = client.get(f"/api/results/{second_id}").json()
    assert single["id"] == second_id
    assert single["report_id"] == report_id
    assert single["rule"] == "r.two"

    # Deleting the parent report cascades to report_results.
    assert client.delete(f"/api/reports/{report_id}").status_code == 204
    assert client.get(f"/api/results/{first_id}").status_code == 404
    with closing(app.connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM report_results").fetchone()[0] == 0


def test_legacy_json_migration(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.sqlite3"
    monkeypatch.setattr(app, "DATABASE", db_path)

    # Seed an old-schema database storing findings only in reports.results.
    item = dict(rule="legacy.rule", path="app.py", start=4, end=5,
                severity="WARNING", message="Old row", source="x\ny", unavailable=None)
    report = reports.Report(name="old.json", checkout="legacy", revision="r0", errors=0,
                            results=[reports.Result(**item)])
    digest = hashlib.sha256(report.model_dump_json(exclude_defaults=True).encode()).hexdigest()
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""
            CREATE TABLE reports (
                id INTEGER PRIMARY KEY,
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                digest TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                checkout TEXT NOT NULL,
                revision TEXT NOT NULL,
                errors INTEGER NOT NULL,
                count INTEGER NOT NULL,
                results TEXT NOT NULL
            )
        """)
        db.execute("""
            INSERT INTO reports(digest, name, checkout, revision, errors, count, results)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (digest, report.name, report.checkout, report.revision, report.errors, 1, json.dumps([item])))

    with TestClient(app.app, headers={"X-Iscan-Request": "1"}) as client:
        summaries = client.get("/api/reports").json()
        assert len(summaries) == 1
        legacy_id = summaries[0]["id"]
        restored = client.get(f"/api/reports/{legacy_id}").json()
        assert strip_ids(restored["results"]) == [item]
        result_id = restored["results"][0]["id"]
        assert client.get(f"/api/results/{result_id}").json()["rule"] == "legacy.rule"
        # Reimporting identical data still reuses the migrated report ID.
        assert client.post("/api/reports", json=report.model_dump()).json()["id"] == legacy_id

    with closing(app.connect()) as db:
        assert db.execute("SELECT results FROM reports WHERE id = ?", (legacy_id,)).fetchone()[0] == "[]"
        assert db.execute("SELECT COUNT(*) FROM report_results WHERE report_id = ?", (legacy_id,)).fetchone()[0] == 1


def test_local_checkout_path_import_and_guardrails(client, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("TOP SECRET OUTSIDE\n", encoding="utf-8")

    repo = tmp_path / "shop-app"
    (repo / "app").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "vendor" / "lib").mkdir(parents=True)
    (repo / "certs").mkdir()

    views = repo / "app" / "views.py"
    views.write_text("\n".join(f"line_{i}" for i in range(1, 31)) + "\n", encoding="utf-8")
    (repo / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
    (repo / ".env.local").write_text("DB_PASS=secret\n", encoding="utf-8")
    (repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (repo / "certs" / "tls.key").write_text("PRIVATE KEY\n", encoding="utf-8")
    (repo / "certs" / "ca.pem").write_text("CERT\n", encoding="utf-8")
    (repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1\n", encoding="utf-8")
    (repo / "vendor" / "lib" / "a.php").write_text("<?php\n", encoding="utf-8")
    (repo / "app" / "bin.dat").write_bytes(b"abc\x00def")
    (repo / "app" / "badutf8.py").write_bytes(b"\xff\xfe\xfd")
    (repo / "app" / "escape_link.py").symlink_to(outside)
    (repo / "app" / "env_link.py").symlink_to(repo / ".env")

    def stub(path, start=1, end=1, source=None, origin=None):
        return dict(
            rule="r.test",
            message="msg",
            severity="INFO",
            path=path,
            start=start,
            end=end,
            source=source,
            origin=origin,
            unavailable=None if source is not None else "Pending",
        )

    # Nonexistent checkout path fails with 400.
    bad_resp = client.post("/api/reports", json=dict(
        name="r.json", checkout="", revision="", errors=0,
        checkout_path=str(tmp_path / "does-not-exist"),
        results=[stub("app/views.py")],
    ))
    assert bad_resp.status_code == 400
    assert "not found" in bad_resp.json()["detail"].lower()

    payload = dict(
        name="scan.json",
        checkout="",
        revision="rev1",
        errors=0,
        checkout_path=str(repo),
        path_prefix="/other/machine/shop-app",
        results=[
            stub("app/views.py", 15, 15),
            stub(str(views), 15, 15),
            stub("/other/machine/shop-app/app/views.py", 2, 2),
            stub("../outside.txt"),
            stub("app/escape_link.py"),
            stub("app/env_link.py"),
            stub(".env"),
            stub(".env.local"),
            stub(".git/config"),
            stub("certs/tls.key"),
            stub("certs/ca.pem"),
            stub("node_modules/pkg/index.js"),
            stub("vendor/lib/a.php"),
            stub("app/bin.dat"),
            stub("app/badutf8.py"),
            stub("app/missing.py", 1, 1, source="embedded_line", origin="report"),
        ],
    )
    report_id = client.post("/api/reports", json=payload).json()["id"]
    saved = client.get(f"/api/reports/{report_id}").json()
    assert saved["checkout"] == "shop-app"
    res = saved["results"]

    # Relative, auto-matched absolute, and custom-prefix paths all load with +/- 10 lines context.
    assert res[0]["source_start"] == 5 and res[0]["source_end"] == 25
    assert res[0]["source"].splitlines()[10] == "line_15"
    assert res[1]["source"] == res[0]["source"]
    assert res[2]["source_start"] == 1 and res[2]["source_end"] == 12

    # All traversal, symlink escape, secret, excluded, binary, and invalid-UTF-8 files are blocked/rejected.
    for blocked in res[3:15]:
        assert blocked["source"] is None
        assert blocked["unavailable"]

    # Missing file falls back cleanly to embedded Semgrep excerpt.
    assert res[15]["source"] == "embedded_line"
    assert res[15]["origin"] == "report"

    # Digest parity: importing the same file via checkout_path matches browser-supplied excerpts.
    single_via_path = client.post("/api/reports", json=dict(
        name="parity.json", checkout="", revision="p1", errors=0,
        checkout_path=str(repo),
        results=[stub("app/views.py", 15, 15)],
    )).json()["id"]
    expected_source = "\n".join(f"line_{i}" for i in range(5, 26))
    single_via_browser = client.post("/api/reports", json=dict(
        name="parity.json", checkout="shop-app", revision="p1", errors=0,
        results=[dict(
            rule="r.test", message="msg", severity="INFO", path="app/views.py",
            start=15, end=15, source=expected_source, source_start=5, source_end=25, unavailable=None,
        )],
    )).json()["id"]
    assert single_via_path == single_via_browser


def test_result_triage(client):
    assert client.put("/api/results/999/triage", json=dict(status="matches_policy", note="ok")).status_code == 404
    item = dict(
        rule="iscan.laravel.controller.route-model-binding",
        path="app/Http/Controllers/ProjectController.php",
        start=10,
        end=10,
        severity="INFO",
        message="Bound model",
        source="public function show(Project $project)",
        unavailable=None,
    )
    report_id = client.post("/api/reports", json=dict(
        name="triage.json", checkout="shop", revision="r1", errors=0, results=[item],
    )).json()["id"]
    result_id = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]

    # Invalid status and oversized notes are rejected.
    assert client.put(f"/api/results/{result_id}/triage", json=dict(status="bogus", note="")).status_code == 422
    assert client.put(f"/api/results/{result_id}/triage", json=dict(status="open_question", note="x" * 4097)).status_code == 422

    # Save and read back via both report detail and single-result endpoints.
    saved = client.put(
        f"/api/results/{result_id}/triage",
        json=dict(status="conflicts_with_policy", note="  Missing authorize() check  "),
    ).json()["triage"]
    assert saved["status"] == "conflicts_with_policy"
    assert saved["note"] == "Missing authorize() check"
    assert saved["updated"]
    assert client.get(f"/api/reports/{report_id}").json()["results"][0]["triage"] == saved
    assert client.get(f"/api/results/{result_id}").json()["triage"] == saved

    # Update triage decision.
    updated = client.put(
        f"/api/results/{result_id}/triage",
        json=dict(status="matches_policy", note="Checked in route can middleware."),
    ).json()["triage"]
    assert updated["status"] == "matches_policy"
    assert updated["note"] == "Checked in route can middleware."

    # Resetting to untriaged with an empty note clears the row cleanly.
    cleared = client.put(
        f"/api/results/{result_id}/triage",
        json=dict(status="untriaged", note="   "),
    ).json()
    assert cleared == {"triage": None}
    assert "triage" not in client.get(f"/api/results/{result_id}").json()

    # Deleting the parent report cascades to result_triage.
    assert client.put(f"/api/results/{result_id}/triage", json=dict(status="open_question", note="Ask owner")).status_code == 200
    assert client.delete(f"/api/reports/{report_id}").status_code == 204
    with closing(app.connect()) as db:
        assert db.execute("SELECT COUNT(*) FROM result_triage").fetchone()[0] == 0


def test_deleted_ids_never_point_to_replacement_data(client):
    item = dict(rule="test", path="one.txt", start=1, end=1, message="Test",
                severity="INFO", source="example", unavailable=None)
    payload = dict(name="one", checkout="", revision="", errors=0, results=[item])
    first = client.post("/api/reports", json=payload).json()["id"]
    original = client.get(f"/api/reports/{first}").json()["results"][0]["id"]
    assert client.delete(f"/api/reports/{first}").status_code == 204
    app.initialize()
    second = client.post("/api/reports", json={**payload, "name": "two"}).json()["id"]
    assert second != first
    stale = client.put(f"/api/results/{original}/triage", json={"status": "open_question"})
    assert stale.status_code == 404
    assert client.delete(f"/api/reports/{first}").status_code == 404
    replacement = client.get(f"/api/reports/{second}").json()["results"][0]
    assert replacement["id"] != original and "triage" not in replacement


def test_project_archive_isolation(client, tmp_path):
    project = {"name": "Two", "checkout_path": str(tmp_path)}
    second = client.post("/api/projects", json=project).json()
    scope = {"project_id": second["id"]}
    assert client.post("/api/projects", json={**project, "name": "Other"}).status_code == 409
    assert client.post("/api/projects", json={"name": "two"}).status_code == 409
    assert client.post("/api/projects", json={"name": "Bad", "checkout_path": str(tmp_path / "bad")}).status_code == 400
    assert client.put(f"/api/projects/{second['id']}", json={**project, "name": "Renamed"}).status_code == 200

    item = dict(rule="test", path="one.txt", start=1, end=1, message="Test",
                severity="INFO", source="example", unavailable=None)
    data = dict(name="one", checkout="", revision="", errors=0, results=[item])
    report_id = client.post("/api/reports", json=data).json()["id"]
    assert client.get("/api/reports", params=scope).json() == []
    assert client.post("/api/reports", params=scope, json={**data, "checkout_path": str(tmp_path.parent)}).status_code == 400
    other = client.post("/api/reports", params=scope, json=data).json()["id"]
    assert report_id != other
    assert client.post("/api/reports", params=scope, json=data).json()["id"] == other
    report_url = f"/api/reports/{report_id}"
    result_id = client.get(report_url).json()["results"][0]["id"]
    result_url = f"/api/results/{result_id}"
    note = {"status": "open_question", "note": "First only"}
    assert client.put(result_url + "/triage", json=note).status_code == 200
    assert client.get(report_url, params=scope).status_code == 404
    assert client.delete(report_url, params=scope).status_code == 404
    assert client.get(result_url, params=scope).status_code == 404
    assert client.put(result_url + "/triage", params=scope, json=note).status_code == 404
    app.initialize()
    assert client.get("/api/projects").json()[1]["name"] == "Renamed"
    assert [row["id"] for row in client.get("/api/reports", params=scope).json()] == [other]
    assert "triage" not in client.get(f"/api/reports/{other}", params=scope).json()["results"][0]
    assert client.delete(f"/api/reports/{other}", params=scope).status_code == 204
    assert client.get(result_url).json()["triage"]["note"] == note["note"]


@pytest.mark.parametrize("keep_report", [True, False])
def test_project_upgrade_preserves_notes_and_retired_ids(client, keep_report):
    item = dict(rule="test", path="one.txt", start=1, end=1, message="Test",
                severity="INFO", source="example", unavailable=None)
    data = dict(name="one", checkout="", revision="", errors=0, results=[item])
    first = client.post("/api/reports", json=data).json()["id"]
    result_id = client.get(f"/api/reports/{first}").json()["results"][0]["id"]
    client.put(f"/api/results/{result_id}/triage", json={"status": "open_question", "note": "Keep"})
    deleted = client.post("/api/reports", json={**data, "name": "deleted"}).json()["id"]
    retired = client.get(f"/api/reports/{deleted}").json()["results"][0]["id"]
    client.delete(f"/api/reports/{deleted}")
    if not keep_report:
        client.delete(f"/api/reports/{first}")

    # Restore the pre-project parent schema, keeping the normalized children and sequences.
    with closing(app.connect()) as db, db:
        db.execute("PRAGMA foreign_keys = OFF")
        db.executescript("""
            CREATE TABLE prior (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT NOT NULL,
                digest TEXT UNIQUE NOT NULL, name TEXT NOT NULL, checkout TEXT NOT NULL,
                revision TEXT NOT NULL, errors INTEGER NOT NULL, count INTEGER NOT NULL, results TEXT NOT NULL
            );
            INSERT INTO prior SELECT id, created, digest, name, checkout, revision, errors, count, results FROM reports;
            UPDATE sqlite_sequence SET seq = (SELECT seq FROM sqlite_sequence WHERE name='reports') WHERE name='prior';
            DROP TABLE reports;
            ALTER TABLE prior RENAME TO reports;
            DROP TABLE projects;
            DROP TABLE profiles;
        """)
    app.initialize()
    if keep_report:
        assert client.get(f"/api/results/{result_id}").json()["triage"]["note"] == "Keep"
        assert client.post("/api/reports", json=data).json()["id"] == first
    new = client.post("/api/reports", json={**data, "name": "new"}).json()["id"]
    assert new > deleted
    assert client.get(f"/api/reports/{new}").json()["results"][0]["id"] > retired
    with closing(app.connect()) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
