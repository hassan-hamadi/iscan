import json
from unittest.mock import Mock

import httpx2
import pytest

from backend import app, connections


def mock_http(monkeypatch, respond):
    client = httpx2.Client
    monkeypatch.setattr(httpx2, "Client", lambda **kw: client(transport=httpx2.MockTransport(respond), **kw))


def test_shared_profiles_project_models_and_history(client):
    report = dict(name="report.json", checkout="", revision="v1", errors=0, results=[])
    report_id = client.post("/api/reports", json=report).json()["id"]
    data = dict(name="On device", provider="Ollama", source="none", model="first")
    one = client.post("/api/projects/1/profiles", json=data).json()
    profile_id = one["profile_id"]
    assert client.post("/api/projects/1/profiles", json=data).status_code == 409
    two = client.post("/api/projects", json={"name": "Other"}).json()
    assert two["profile_id"] is None
    choice = dict(profile_id=profile_id, model="second")
    assert client.put("/api/projects/2/model", json=choice).json()["model"] == "second"
    assert client.post("/api/projects/1/test", json=choice).status_code == 409
    assert client.put("/api/projects/1/model", json=dict(profile_id=999, model="x")).status_code == 404
    app.initialize()
    assert [p["model"] for p in client.get("/api/projects").json()] == ["first", "second"]
    assert client.get("/api/reports").json()[0]["id"] == report_id
    assert client.delete(f"/api/profiles/{profile_id}").status_code == 409
    for project_id in (1, 2):
        assert client.delete(f"/api/projects/{project_id}/model?profile_id={profile_id}").json()["model"] is None
    assert client.delete(f"/api/profiles/{profile_id}").status_code == 204
    assert client.get("/api/profiles").json()["profiles"] == []


@pytest.mark.parametrize("provider, url, variable", [
    ("OpenAI", "https://api.openai.com/v1/chat/completions", "OPENAI_API_KEY"),
    ("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "GEMINI_API_KEY"),
    ("Ollama", "http://127.0.0.1:11434/v1/chat/completions", None),
    ("Anthropic", "https://api.anthropic.com/v1/messages", "ANTHROPIC_API_KEY"),
    ("Custom", "https://example.org/v1/chat/completions", "ISCAN_CUSTOM_API_KEY"),
])
def test_fixed_connection_message(client, monkeypatch, provider, url, variable, caplog):
    token = "fake-test-value"
    data = dict(name="Private name", provider=provider, source="environment" if variable else "none", model="demo")
    if variable:
        monkeypatch.setenv(variable, token)
    if provider == "Custom":
        data["base_url"] = "https://example.org/v1/"
        monkeypatch.setenv("ISCAN_CUSTOM_BASE_URL", "https://example.org/v1")
    profile_id = client.post("/api/projects/1/profiles", json=data).json()["profile_id"]
    settings = client.get("/api/profiles")
    assert token not in settings.text
    assert settings.json()["profiles"][0]["endpoint"] == url
    assert settings.json()["profiles"][0]["available"]
    calls = []

    def respond(request):
        calls.append(request)
        assert str(request.url) == url
        limit = "max_completion_tokens" if provider == "OpenAI" else "max_tokens"
        assert json.loads(request.content) == {
            "model": "demo", "messages": [{"role": "user", "content": "Reply with OK."}], limit: 32,
        }
        if provider == "Anthropic":
            assert "authorization" not in request.headers
            assert request.headers["x-api-key"] == token and request.headers["anthropic-version"]
            payload = {"type": "message", "content": [{"type": "text", "text": token}]}
        else:
            assert request.headers.get("authorization") == ("Bearer " + token if variable else None)
            payload = {"choices": [{"message": {"role": "assistant", "content": token}}]}
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(monkeypatch, respond)
    result = client.post("/api/projects/1/test", json={"profile_id": profile_id, "model": "demo"})
    assert result.json() == {"connected": True}
    assert len(calls) == 1
    assert token not in caplog.text and token.encode() not in app.DATABASE.read_bytes()


def test_credential_source_and_keyring_rollback(client, monkeypatch, caplog):
    token = "test-only-secret"
    data = dict(name="Hosted", provider="OpenAI", source="keyring", model="example", api_key=token)
    path = "/api/projects/1/profiles"
    assert not client.get("/api/profiles").json()["keyring"]
    assert client.post(path, json=data).status_code == 409
    invalid = client.post(path, json={**data, "api_key": [token]})
    assert invalid.status_code == 422 and token not in invalid.text
    ring = Mock()
    monkeypatch.setattr(connections, "os_keyring", lambda: ring)
    ring.set_password.side_effect = RuntimeError(token)
    failed = client.post(path, json=data)
    assert failed.status_code == 409 and token not in failed.text
    assert client.get("/api/profiles").json()["profiles"] == []
    assert client.get("/api/projects").json()[0]["profile_id"] is None

    ring.set_password.side_effect = None
    ring.get_password.return_value = token
    monkeypatch.setenv("OPENAI_API_KEY", "different-key")
    environment = Mock(return_value="different-key")
    monkeypatch.setattr(connections, "environment_key", environment)
    result = client.post(path, json=data)
    assert result.status_code == 201 and token not in result.text
    saved = ring.set_password.call_args.args
    assert saved[0] == "iscan" and saved[2] == token
    assert token not in client.get("/api/profiles").text
    assert token.encode() not in app.DATABASE.read_bytes()

    def respond(request):
        assert request.headers["authorization"] == "Bearer " + token
        return httpx2.Response(401, text=token)

    mock_http(monkeypatch, respond)
    choice = dict(profile_id=result.json()["profile_id"], model="example")
    error = client.post("/api/projects/1/test", json=choice)
    assert error.status_code == 502 and token not in error.text
    ring.get_password.assert_called_once_with(*saved[:2])
    ring.get_password.side_effect = RuntimeError(token)
    assert client.post("/api/projects/1/test", json=choice).status_code == 409
    ring.get_password.side_effect = None
    client.delete("/api/projects/1/model", params={"profile_id": choice["profile_id"]})
    assert client.delete(f"/api/profiles/{choice['profile_id']}").status_code == 204
    ring.delete_password.assert_called_once_with(*saved[:2])
    environment.assert_not_called()
    assert token not in caplog.text


def test_custom_destination_and_errors(client, monkeypatch):
    path = "/api/projects/1/profiles"
    data = dict(name="Custom", provider="Custom", model="demo", source="environment")
    for base in ("http://external.test", "https://user:secret@example.org", "https://example.org?key=secret",
                 "file:///tmp", "https://example.org#secret", "https://example.org:99999"):
        response = client.post(path, json={**data, "base_url": base})
        assert response.status_code == 400 and "secret" not in response.text
    url = "https://example.org/v1"
    assert client.post(path, json={**data, "provider": "OpenAI", "base_url": url}).status_code == 400
    saved = client.post(path, json={**data, "base_url": url}).json()
    choice = dict(profile_id=saved["profile_id"], model="demo")
    monkeypatch.setenv("ISCAN_CUSTOM_API_KEY", "test-only")
    monkeypatch.setenv("ISCAN_CUSTOM_BASE_URL", "https://different.example.org")
    assert not client.get("/api/profiles").json()["profiles"][0]["available"]
    assert client.post("/api/projects/1/test", json=choice).status_code == 409
    monkeypatch.setenv("ISCAN_CUSTOM_BASE_URL", url)

    def respond(request):
        assert str(request.url) == url + "/chat/completions"
        if mode == "redirect":
            return httpx2.Response(307, headers={"location": "https://different.example.org"})
        if mode == "timeout":
            raise httpx2.ReadTimeout("test-only")
        return httpx2.Response(200, stream=httpx2.ByteStream(b"{}"))

    mock_http(monkeypatch, respond)
    for mode, status in [("redirect", 502), ("timeout", 504), ("invalid", 502)]:
        response = client.post("/api/projects/1/test", json=choice)
        assert response.status_code == status and "test-only" not in response.text


@pytest.mark.parametrize("provider, fields", [
    ("OpenAI", ("prompt_tokens", "completion_tokens")),
    ("Anthropic", ("input_tokens", "output_tokens")),
])
def test_usage_per_attempt_and_project(client, monkeypatch, provider, fields):
    monkeypatch.setenv(connections.PRESETS[provider][1], "synthetic-only")
    data = dict(name="First", provider=provider, source="environment", model="example")
    project = client.post("/api/projects/1/profiles", json=data).json()
    client.post("/api/projects", json={"name": "Other"}).raise_for_status()
    choice = dict(profile_id=project["profile_id"], model="example")
    test = "/api/projects/1/test"
    history = "/api/projects/1/connection-tests"
    payload = {"choices": [{"message": {"role": "assistant", "content": "private reply"}}],
               "type": "message", "content": [], "usage": dict(zip(fields, [100, 10]))}

    def respond(request):
        if payload is None:
            return httpx2.Response(401, text="private reply")
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))

    mock_http(monkeypatch, respond)
    assert client.post(test, json={**choice, "prices": {"input": -1, "output": 1}}).status_code == 422
    assert client.get(history).json()["tests"] == []
    client.post(test, json={**choice, "prices": {"input": 1, "output": 2}}).raise_for_status()
    payload["usage"] = {fields[0]: True, fields[1]: -1}
    client.post(test, json=choice).raise_for_status()
    payload = None
    assert client.post(test, json=choice).status_code == 502
    app.initialize()
    failed, unknown, ok = client.get(history).json()["tests"]
    assert failed["error"] and failed["input_tokens"] is None
    assert unknown["estimated_usd"] is unknown["input_tokens"] is unknown["output_tokens"] is None
    assert ok["elapsed_ms"] >= 0 and ok["provider"] == provider and ok["model"] == "example"
    assert ok["input_tokens"] == 100 and ok["output_tokens"] == 10
    assert ok["estimated_usd"] == pytest.approx(.00012)
    assert client.get(history, params={"before": unknown["id"]}).json()["tests"] == [ok]
    assert client.get("/api/projects/2/connection-tests").json()["tests"] == []
    assert b"private reply" not in app.DATABASE.read_bytes()
    assert b"synthetic-only" not in app.DATABASE.read_bytes()
