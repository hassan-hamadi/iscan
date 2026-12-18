"""Shared connection profiles and a fixed, report-free connectivity check."""

from contextlib import closing
import json
import os
import sqlite3
import sys
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException
import httpx2
from pydantic import BaseModel, Field, SecretStr

from . import projects, reports

PRESETS = {
    "OpenAI": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "Gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "Ollama": ("http://127.0.0.1:11434/v1", None),
    "Anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    "Custom": ("", "ISCAN_CUSTOM_API_KEY"),
}
TEST_MESSAGE = "Reply with OK."
SERVICE = "iscan"


class NewProfile(BaseModel, extra="forbid"):
    name: reports.Label
    provider: str
    base_url: str = Field(default="", max_length=2048)
    source: Literal["keyring", "environment", "none"]
    api_key: SecretStr | None = None
    model: reports.Reference


def os_keyring():
    # Select only native credential stores. A third-party fallback may write plain text.
    try:
        if sys.platform == "linux":
            from keyring.backends.SecretService import Keyring
            import secretstorage

            with closing(secretstorage.dbus_init()) as bus:
                if secretstorage.Collection(bus).is_locked():
                    return None
        elif sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        elif sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring as Keyring
        else:
            return None
        backend = Keyring()
        if backend.priority > 0:
            return backend
    except Exception:
        # A missing desktop session, locked collection or unavailable OS API is normal.
        return None


def custom_url(value):
    value = value.strip().rstrip("/")
    try:
        url = urlsplit(value)
        local = url.hostname in {"localhost", "127.0.0.1", "::1"}
        if (url.hostname and url.username is None and url.port != 0
                and (url.scheme == "https" or (local and url.scheme == "http"))
                and value.isascii() and value.isprintable()
                and not any(char in value for char in " ?#\\")
                and not value.endswith("/chat/completions")):
            return value
    except ValueError:
        pass
    raise HTTPException(400, "Enter an HTTPS base URL without credentials, query or fragment. Localhost also allows HTTP.")


def environment_key(provider, base_url):
    variable = PRESETS[provider][1]
    if provider == "Custom" and os.getenv("ISCAN_CUSTOM_BASE_URL", "").rstrip("/") != base_url:
        return None
    return os.getenv(variable, "").strip() if variable else None


def endpoint(provider, base_url):
    return base_url + ("/messages" if provider == "Anthropic" else "/chat/completions")


def settings(db):
    available = os_keyring() is not None
    profiles = []
    for row in db.execute("SELECT id, name, provider, base_url, source FROM profiles ORDER BY name"):
        provider, base, source = row["provider"], row["base_url"], row["source"]
        ready = source == "none" or (source == "keyring" and available)
        if source == "environment":
            ready = bool(environment_key(provider, base))
        profiles.append({**row, "endpoint": endpoint(provider, base), "available": ready})
    return {
        "keyring": available,
        "profiles": profiles,
        "message": TEST_MESSAGE,
        "presets": [
            {"name": name, "url": endpoint(name, base), "variable": variable}
            for name, (base, variable) in PRESETS.items()
        ],
    }


def create(db, project_id, data: NewProfile):
    projects.get(db, project_id)
    if data.provider not in PRESETS:
        raise HTTPException(400, "Choose a provider.")
    base, variable = PRESETS[data.provider]
    if data.provider == "Custom":
        base = custom_url(data.base_url)
    elif data.base_url and data.base_url != base:
        raise HTTPException(400, "Choose Custom to use a different base URL.")
    if data.source == "none" and data.provider not in ("Ollama", "Custom"):
        raise HTTPException(400, "This provider requires a credential source.")
    if data.source == "environment" and not variable:
        raise HTTPException(400, "This preset does not use an environment variable.")
    if data.source != "keyring" and data.api_key is not None:
        raise HTTPException(400, "API keys can only be saved to the OS keyring.")

    key_id = uuid4().hex
    try:
        profile_id = db.execute("""
            INSERT INTO profiles(name, provider, base_url, source, key_id) VALUES (?, ?, ?, ?, ?)
        """, (data.name, data.provider, base, data.source, key_id)).lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(409, "That connection name is already in use.") from None
    selection = projects.Selection(profile_id=profile_id, model=data.model)
    project = projects.select_model(db, project_id, selection)
    if data.source == "keyring":
        key = data.api_key.get_secret_value().strip() if data.api_key else ""
        if not key or not key.isascii() or not key.isprintable() or len(key) > 4096:
            raise HTTPException(400, "Enter a valid API key.")
        backend = os_keyring()
        if backend is None:
            raise HTTPException(409, "OS keyring unavailable. Unlock it or choose a different credential source.")
        try:
            backend.set_password(SERVICE, key_id, key)
        except Exception:
            raise HTTPException(409, "Could not save the key to the OS keyring.") from None
    return project


def profile(db, profile_id):
    row = db.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Connection profile unavailable.")
    return row


def remove(db, profile_id):
    db.execute("BEGIN IMMEDIATE")
    row = profile(db, profile_id)
    if db.execute("SELECT 1 FROM projects WHERE profile_id = ?", (profile_id,)).fetchone():
        raise HTTPException(409, "Disconnect this profile from all projects before deleting it.")
    if row["source"] == "keyring":
        backend = os_keyring()
        if backend is None:
            raise HTTPException(409, "Unlock the OS keyring before removing the profile.")
        try:
            if backend.get_password(SERVICE, row["key_id"]) is not None:
                backend.delete_password(SERVICE, row["key_id"])
        except Exception:
            raise HTTPException(409, "Could not remove the key from the OS keyring.") from None
    db.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))


def credential(row):
    if row["source"] == "none":
        return None
    if row["source"] == "environment":
        key = environment_key(row["provider"], row["base_url"])
        if not key:
            raise HTTPException(409, "The environment credential is unavailable for this destination.")
        return key
    try:
        backend = os_keyring()
        if backend is not None:
            key = backend.get_password(SERVICE, row["key_id"])
            if key:
                return key
    except Exception:
        pass
    raise HTTPException(409, "OS key unavailable. Check the profile and unlock the keyring.")


_UNSET = object()


def check(row, model, *, api_key=_UNSET):
    provider = row["provider"]
    url = endpoint(provider, row["base_url"])
    key = credential(row) if api_key is _UNSET else api_key
    headers = {"Accept-Encoding": "identity"}
    body = {"model": model, "messages": [{"role": "user", "content": TEST_MESSAGE}]}
    if provider == "Anthropic":
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    elif key:
        headers["Authorization"] = "Bearer " + key
    body["max_completion_tokens" if provider == "OpenAI" else "max_tokens"] = 32
    try:
        with httpx2.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
            with client.stream("POST", url, headers=headers, json=body) as response:
                if not response.is_success:
                    raise HTTPException(502, f"Provider returned HTTP {response.status_code}. Check the endpoint, key and model.")
                raw = bytearray()
                for chunk in response.iter_raw():
                    raw.extend(chunk)
                    if len(raw) > 262144:
                        raise HTTPException(502, "Provider response exceeded the connection test limit.")
        result = json.loads(raw)
        if provider == "Anthropic":
            valid = result["type"] == "message" and isinstance(result["content"], list)
        else:
            valid = result["choices"][0]["message"]["role"] == "assistant"
        if not valid:
            raise ValueError
    except httpx2.TimeoutException:
        raise HTTPException(504, "Connection timed out. Check the endpoint and try again.") from None
    except (httpx2.HTTPError, httpx2.InvalidURL, UnicodeError):
        raise HTTPException(502, "Could not connect. Check the endpoint and credentials.") from None
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        raise HTTPException(502, "The provider returned an unexpected response format.") from None
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None, None

    def count(field):
        value = usage.get(field)
        return value if type(value) is int and 0 <= value < 2**63 else None

    if provider == "Anthropic":
        return count("input_tokens"), count("output_tokens")
    return count("prompt_tokens"), count("completion_tokens")
