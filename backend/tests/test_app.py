from fastapi.testclient import TestClient
import pytest

from backend import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "test.sqlite3")
    with TestClient(app.app) as client:
        yield client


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
    assert client.get(f"/api/reports/{report_id}").json()["results"] == data["results"]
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
    assert restored["results"] == [result]
    assert restored["checkout"] == ""
    result["source"] = None
    assert client.post("/api/reports", json=payload).status_code == 422
