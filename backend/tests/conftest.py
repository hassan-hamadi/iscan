from fastapi.testclient import TestClient
import pytest

from backend import app, connections


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DATABASE", tmp_path / "test.sqlite3")
    monkeypatch.setattr(connections, "os_keyring", lambda: None)
    with TestClient(app.app) as client:
        yield client
