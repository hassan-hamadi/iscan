import asyncio
from contextlib import closing
import hashlib
from threading import Event
import time

from fastapi.testclient import TestClient
import pytest

from backend import app, evidence, quote_worker


@pytest.fixture
def archive(client):
    item = dict(rule="example", path="sample.txt", start=1, end=1, message="Example",
                severity="INFO", source="words", unavailable=None)
    payload = dict(name="sample", checkout="", revision="r1", errors=0, results=[item, item])
    client.post("/api/reports", json=payload).raise_for_status()
    client.post("/api/projects", json={"name": "Second"}).raise_for_status()
    return client


BASE = "/api/projects/1/results/1/evidence"
SUMMARY = "/api/projects/1/reports/1/evidence"
SOURCE = dict(title="Meeting notes", text="Intro\r\nTwo lines\r\nof text.", quote="Two lines\nof text.")


def finished(client):
    for _ in range(200):
        item = client.get(BASE).json()[0]
        if item["checks"][0]["state"] not in ("queued", "running"):
            return item
        time.sleep(.01)
    pytest.fail("Quote check did not finish")


def test_evidence_checks_and_isolation(archive):
    client = archive
    wrong = BASE.replace("projects/1", "projects/2")
    assert client.post(wrong, json=SOURCE).status_code == 404
    assert client.get(wrong).status_code == 404
    assert client.get(SUMMARY.replace("projects/1", "projects/2")).status_code == 404
    for bad in [{"quote": " "}, {"quote": "x" * 4097}, {"title": "  "}, {"text": " "}, {"text": "x" * 65537}]:
        assert client.post(BASE, json={**SOURCE, **bad}).status_code == 422
    assert client.get(BASE).json() == []
    note = {"status": "open_question", "note": "Saved manually"}
    client.put("/api/results/1/triage", json=note).raise_for_status()
    saved = client.post(BASE, json={**SOURCE, "quote": "two lines"})
    assert saved.status_code == 202
    url = BASE + "/" + str(saved.json()["id"])
    for other in [wrong, BASE.replace("results/1", "results/2")]:
        assert client.post(other + "/1/checks", json={"quote": "Intro"}).status_code == 404
        assert client.delete(other + "/1").status_code == 404
    item = finished(client)
    assert item["checks"][0]["state"] == "unmatched"
    assert item["text"] == "Intro\nTwo lines\nof text."
    assert item["digest"] == hashlib.sha256(item["text"].encode()).hexdigest()
    assert client.get(SUMMARY).json()["1"]["attention"] == 1
    assert client.post(url + "/checks", json={"quote": SOURCE["quote"]}).status_code == 202
    second = finished(client)
    first, old = second["checks"]
    assert old == item["checks"][0]
    assert (first["state"], first["start_line"], first["end_line"]) == ("matched", 2, 3)
    assert first["queued"] <= first["started"] <= first["finished"]
    assert client.get(SUMMARY).json()["1"]["attention"] == 0
    recent = client.get("/api/projects/1/history/evidence").json()
    assert [r["state"] for r in recent] == ["matched", "unmatched"]
    assert recent[0]["result_id"] == 1 and "text" not in recent[0] and "quote" not in recent[0]
    assert client.get("/api/projects/2/history/evidence").json() == []
    assert client.get("/api/results/1").json()["triage"]["note"] == note["note"]
    app.initialize()
    assert client.get(BASE).json() == [second]
    assert client.delete(url).status_code == 204
    assert client.delete(url).status_code == 404
    assert client.get(BASE).json() == []
    assert client.get(SUMMARY).json() == {}
    assert client.get("/api/projects/1/history/evidence").json() == []
    with closing(app.connect()) as db:
        assert not db.execute("SELECT 1 FROM quote_checks").fetchall()


def test_inflight_duplicate_and_delete(archive, monkeypatch):
    entered, release = Event(), Event()

    def blocked(text, quote):
        entered.set()
        release.wait(4)
        return "matched", 1, 1

    monkeypatch.setattr(evidence, "match_quote", blocked)
    try:
        archive.post(BASE, json=SOURCE).raise_for_status()
        assert entered.wait(2)
        assert archive.get(SUMMARY).json()["1"]["pending"] == 1
        assert archive.post(BASE + "/1/checks", json={"quote": "Intro"}).status_code == 409
        assert archive.delete("/api/reports/1").status_code == 204
        assert archive.post(BASE, json=SOURCE).status_code == 404
    finally:
        release.set()
    with closing(app.connect()) as db:
        assert not db.execute("SELECT 1 FROM manual_evidence").fetchall()
        assert not db.execute("SELECT 1 FROM quote_checks").fetchall()


def test_worker_failure_and_recovery(archive, monkeypatch):
    def broken(text, quote):
        raise RuntimeError("do not expose details")

    with monkeypatch.context() as patch:
        patch.setattr(evidence, "match_quote", broken)
        archive.post(BASE, json=SOURCE).raise_for_status()
        check = finished(archive)["checks"][0]
        assert check["state"] == "failed" and "expose" not in check["error"]
    archive.post(BASE + "/1/checks", json={"quote": "Intro"}).raise_for_status()
    assert finished(archive)["checks"][0]["state"] == "matched"


def test_restart_resumes_queue_and_marks_interruption(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "restart.sqlite3")
    app.initialize()
    with closing(app.connect()) as db, db:
        db.execute("""INSERT INTO reports(project_id,digest,name,checkout,revision,errors,count)
                      VALUES (1,'abc','sample','','',0,1)""")
        db.execute("""INSERT INTO report_results(report_id,position,rule,message,severity,path,start_line,end_line)
                      VALUES (1,0,'demo','','INFO','sample',1,1)""")
        db.commit()
        for _ in range(2):
            evidence.add(db, 1, 1, evidence.Evidence(**SOURCE))
            db.commit()
    assert quote_worker.claim(app.connect)["id"] == 1
    with TestClient(app.app, headers={"X-Iscan-Request": "1"}) as client:
        assert finished(client)["checks"][0]["state"] == "matched"
        old = client.get(BASE).json()[1]["checks"][0]
        assert old["state"] == "failed" and "restart" in old["error"]


def test_event_stream_scoping_and_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "stream.sqlite3")
    app.initialize()

    async def listen():
        worker = quote_worker.QuoteWorker(app.connect)
        stream = worker.events(1)
        try:
            assert await anext(stream) == "data: refresh\n\n"
            worker.publish(2)
            assert not next(iter(worker.listeners[1])).is_set()
            worker.publish(1)
            assert await asyncio.wait_for(anext(stream), timeout=1) == "data: refresh\n\n"
        finally:
            await stream.aclose()
            await worker.stop()
        assert not worker.listeners

    asyncio.run(listen())
