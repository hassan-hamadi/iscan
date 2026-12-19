import time

from fastapi.testclient import TestClient
import httpx2
import pytest

from backend import app, connections


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "test.sqlite3")
    monkeypatch.setattr(connections, "os_keyring", lambda: None)
    with TestClient(app.app, headers={"X-Iscan-Request": "1"}) as client:
        yield client


@pytest.fixture
def mock_http(monkeypatch):
    client_cls = httpx2.Client

    def install(respond):
        monkeypatch.setattr(httpx2, "Client", lambda **kw: client_cls(transport=httpx2.MockTransport(respond), **kw))

    return install


@pytest.fixture
def wait_attempt():
    def wait(client, project_id, result_id, attempt_id=None):
        for _ in range(400):
            data = client.get(f"/api/projects/{project_id}/results/{result_id}/reviews").json()
            attempts = data["attempts"]
            target = next((a for a in attempts if attempt_id is None or a["id"] == attempt_id), None)
            if target and target["state"] not in ("queued", "running"):
                return target
            time.sleep(0.01)
        pytest.fail("Review attempt did not reach terminal or paused state in time")

    return wait


@pytest.fixture
def start_review():
    """Preview a review, then confirm it with the preview digest, like the UI does."""
    def start(client, project_id, result_id, body=None):
        body = dict(body or {})
        base = f"/api/projects/{project_id}/results/{result_id}/reviews"
        preview = client.post(base + "/preview", json=body)
        assert preview.status_code == 200, preview.text
        return client.post(base, json={**body, "preview_digest": preview.json()["preview_digest"]})

    return start
