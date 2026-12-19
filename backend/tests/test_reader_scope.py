"""Phase 2: literal search with a time limit (I13), one ignore rule set (I14), secret denylist and outbound
redaction (I15), and the repository map (I4)."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess

import httpx2
import pytest

from backend import app, checkout, llm, privacy, projects, redaction, repo_map, review_gatekeeper, reviews

OLLAMA_URL = "http://127.0.0.1:11434/v1"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
PROJ_KEY = "sk-proj-" + "A1b2C3d4" * 4
DJANGO_SECRET = "django-insecure-0123456789abcdef"


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, env=checkout.git_process_env(repo), check=True, capture_output=True)


def _git_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _write(root, ".gitignore", "local_settings.py\nlogs/\n")
    _write(root, "logs/today.log", "UNIQUE_MARKER\n")
    _write(root, "app/views.py", "def detail(request):\n    return UNIQUE_MARKER\n")
    _write(root, "app/legacy/old.py", "UNIQUE_MARKER = 1\n")
    _write(root, "local_settings.py", f'DB_PASSWORD = "hunter2hunter2"\nUNIQUE_MARKER = "{AWS_KEY}"\n')
    _write(root, ".venv/lib/site.py", "UNIQUE_MARKER = 'vendored'\n")
    _write(root, ".env", "UNIQUE_MARKER=secret\n")
    _git(root, "add", "app/views.py", ".gitignore")
    return root


# --- I13: literal search with a wall-clock limit ---

def test_search_is_literal_and_tool_schema_has_no_regex(tmp_path):
    _write(tmp_path, "app/a.py", "x = a.b\ny = axb\nz = (.*)+$\n")
    found = checkout.search_code(tmp_path, "a.b")
    assert [(m["path"], m["line"]) for m in found["matches"]] == [("app/a.py", 1)]
    pathological = checkout.search_code(tmp_path, "(.*)+$")
    assert [m["line"] for m in pathological["matches"]] == [3]
    search_tool = next(tool for tool in reviews.REPO_TOOLS if tool["name"] == "search_code")
    assert "regex" not in search_tool["parameters"]["properties"]
    assert "case_sensitive" in search_tool["parameters"]["properties"]
    assert checkout.search_code(tmp_path, "A.B", case_sensitive=True)["matches"] == []
    assert "not a regular expression" in (Path(reviews.__file__).parent / "review_prompts/v2/task.md").read_text()


def test_search_stops_at_the_time_limit_with_partial_results(tmp_path, monkeypatch):
    for idx in range(5):
        _write(tmp_path, f"app/f{idx}.py", "needle = 1\n")
    ticks = iter(range(0, 1000, 6))
    monkeypatch.setattr(checkout, "monotonic", lambda: next(ticks))
    found = checkout.search_code(tmp_path, "needle")
    # Start at 0, the first file at 6 seconds, the second check at 12 seconds is past the 10 second limit.
    assert [m["path"] for m in found["matches"]] == ["app/f0.py"]
    assert found["truncated"] is True and found["truncated_reason"] == "time_limit"


# --- I14: one ignore rule set ---

def test_git_listing_hides_gitignored_default_ignored_and_denylisted_files(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    file_set = checkout.allowed_files(repo)
    assert file_set.source == "git"
    assert file_set.files == [".gitignore", "app/legacy/old.py", "app/views.py"]

    listed = checkout.list_files(file_set)["files"]
    assert "local_settings.py" not in listed and not any(f.startswith(".venv") for f in listed)
    hits = {m["path"] for m in checkout.search_code(file_set, "UNIQUE_MARKER")["matches"]}
    assert hits == {"app/views.py", "app/legacy/old.py"}

    gitignored = checkout.read_lines(file_set, "local_settings.py", 1, 2)
    assert ".gitignore" in gitignored["error"] and "hunter2" not in json.dumps(gitignored)
    assert "default ignore list (.venv)" in checkout.read_lines(file_set, ".venv/lib/site.py", 1, 1)["error"]
    assert checkout.read_lines(file_set, ".env", 1, 1)["error"] == checkout.REFUSAL_MESSAGES["denylisted"]
    assert "default ignore list" in checkout.list_files(file_set, subdir=".venv")["error"]

    coverage = checkout.scan_coverage_summary(file_set)
    assert coverage["source"] == "git" and coverage["readable_files"] == 3
    # Gitignored folders count once each: local_settings.py and logs/.
    assert coverage["skipped_by_reason"]["gitignored"] == 2
    assert coverage["skipped_by_reason"]["default_ignore"] == 1
    assert coverage["skipped_by_reason"]["denylisted"] == 1
    assert ".venv" in coverage["skipped_dirs"] and "logs" in coverage["skipped_dirs"]


def test_unignore_only_removes_default_entries(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    file_set = checkout.allowed_files(repo, {"unignore": [".venv"], "extra": ["app/legacy"]})
    assert ".venv/lib/site.py" in checkout.list_files(file_set)["files"]
    assert checkout.read_lines(file_set, ".venv/lib/site.py", 1, 1)["text"] == "UNIQUE_MARKER = 'vendored'"
    # Un-ignoring a default entry never exposes gitignored or denylisted files.
    assert ".gitignore" in checkout.read_lines(file_set, "local_settings.py", 1, 1)["error"]
    assert checkout.read_lines(file_set, ".env", 1, 1)["error"] == checkout.REFUSAL_MESSAGES["denylisted"]
    assert "project ignore rule (app/legacy)" in checkout.read_lines(file_set, "app/legacy/old.py", 1, 1)["error"]
    assert file_set.skipped_by_reason["project_ignore"] == 1

    for bad in ({"unignore": ["local_settings.py"]}, {"unignore": [".env"]}, {"unignore": ["node_modules"]},
                {"extra": ["/etc/passwd"]}, {"extra": ["C:/x"]}, {"extra": ["a/../b"]}, {"extra": ["a" * 201]},
                {"extra": [f"p{i}" for i in range(51)]}, {"extra": ["a\x01b"]}):
        with pytest.raises(ValueError):
            checkout.validate_ignore_overrides(bad)
    assert checkout.validate_ignore_overrides({"extra": [" ./docs/ ", "docs", ""], "unignore": ["dist"]}) == {
        "extra": ["docs"], "unignore": ["dist"],
    }


def test_semgrep_exclude_args_follow_defaults_and_overrides():
    args = checkout.semgrep_exclude_args({"unignore": [".venv"], "extra": ["docs"]})
    assert "--exclude=.venv" not in args
    assert "--exclude=dist" in args and "--exclude=*.min.js" in args and args[-1] == "--exclude=docs"
    assert len(args) == len(checkout.DEFAULT_IGNORES)


def test_fallback_walk_without_git(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(checkout.subprocess, "run", no_git)
    file_set = checkout.allowed_files(repo)
    assert file_set.source == "walk" and "git was not found" in file_set.source_note
    coverage = checkout.scan_coverage_summary(file_set)
    assert coverage["source"] == "walk" and coverage["skipped_by_reason"]["gitignored"] is None
    assert "git was not found" in coverage["source_note"]
    assert ".venv" in coverage["skipped_dirs"]
    assert not any(f.startswith((".venv", ".git/")) or f == ".env" for f in file_set.files)
    assert "default ignore list (.venv)" in checkout.read_lines(file_set, ".venv/lib/site.py", 1, 1)["error"]
    # A folder that is not a git repository uses the walk without starting git at all.
    plain = tmp_path / "plain"
    _write(plain, "app/x.py", "x = 1\n")
    assert checkout.allowed_files(plain).source_note.endswith("this folder is not a git repository.")


def test_repository_fsmonitor_command_never_runs(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    marker = tmp_path / "fsmonitor-ran"
    _git(repo, "config", "core.fsmonitor", f"touch {marker}; false")
    file_set = checkout.allowed_files(repo)
    assert file_set.source == "git" and "app/views.py" in file_set.files
    assert not marker.exists()
    # The environment alone is enough, which is what Semgrep's own git calls rely on.
    subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=repo, env=checkout.git_process_env(repo), check=True, capture_output=True,
    )
    assert not marker.exists()
    assert checkout.git_env() == {
        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
        "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
    }


def test_review_tools_use_the_snapshot_ignore_rules(tmp_path):
    repo = tmp_path / "repo"
    _write(repo, "app/views.py", "def detail(request):\n    return 1\n")
    _write(repo, ".venv/app.py", "vendored = True\n")
    finding = {"rule": "r", "path": "app/views.py", "start": 1, "end": 1, "source": None}
    budget = {"max_read_calls": 5, "max_steps": 5, "max_input_tokens": 64_000, "max_lines_per_read": 50}

    def run(**kwargs):
        sent = []

        def model(*, messages, **kw):
            sent.append(list(messages))
            if len(sent) == 1:
                return llm.LLMResponse("", [llm.ToolCall("r1", "read_lines", {"path": ".venv/app.py", "start_line": 1, "end_line": 1})], 1, 1, 1)
            return llm.LLMResponse("", [llm.ToolCall("s", "submit_assessment", {
                "outcome": "open_question", "summary": "s",
                "layers": {name: {"status": "unread", "summary": "s", "evidence": [], "missing_target": "x", "reason": "y"}
                           for name in review_gatekeeper.LAYER_NAMES},
            })], 1, 1, 1)

        reviews.execute_review(
            root=repo, finding=finding, report_revision="", confirmed_policy="", budget=budget, provider="Ollama",
            base_url=OLLAMA_URL, api_key=None, model="m", call_model=model, **kwargs,
        )
        return json.loads(sent[1][-1]["content"])

    assert "default ignore list" in run()["error"]
    assert run(ignore_overrides={"unignore": [".venv"]})["path"] == ".venv/app.py"
    # The approved payload's rules win over the project's current rules.
    approved = reviews.build_initial_review_payload(
        root=repo, finding=finding, report_revision="", confirmed_policy="", budget=budget,
        ignore_overrides={"unignore": [".venv"]},
    )
    approved["knowledge_context"] = {}
    assert run(approved_payload=approved, ignore_overrides={})["path"] == ".venv/app.py"

    # A retry checkpoint keeps the run's ignore rules, so the resumed turn uses them too.
    def rate_limited(**kw):
        raise llm.LLMError("x", status=429)

    with pytest.raises(reviews.ReviewRetryScheduled) as retry:
        reviews.execute_review(
            root=repo, finding=finding, report_revision="", confirmed_policy="", budget=budget, provider="Ollama",
            base_url=OLLAMA_URL, api_key=None, model="m", call_model=rate_limited,
            ignore_overrides={"unignore": [".venv"]},
        )
    assert retry.value.checkpoint["ignore_overrides"] == {"extra": [], "unignore": [".venv"]}
    assert run(checkpoint=retry.value.checkpoint, ignore_overrides={})["path"] == ".venv/app.py"


def test_project_ignore_overrides_api_preview_and_migration(client, tmp_path):
    repo = tmp_path / "repo"
    _write(repo, "billing/views.py", "def detail(request, pk):\n    return Invoice.objects.get(pk=pk)\n")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local", "provider": "Ollama", "source": "none", "model": "demo",
    }).raise_for_status()
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{"rule": "demo", "message": "check", "severity": "INFO", "path": "billing/views.py",
                     "start": 2, "end": 2, "source": None, "unavailable": "JSON only"}],
    }).json()["id"]
    result_id = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]

    assert client.get("/api/projects").json()[0]["ignore_overrides"] == {"extra": [], "unignore": []}
    rules = client.get("/api/settings/ignore-rules").json()
    assert rules["default_ignores"] == list(checkout.DEFAULT_IGNORES)
    bad = client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo),
                                              "ignore_overrides": {"unignore": [".env"]}})
    assert bad.status_code == 400 and "Only default ignore entries" in bad.json()["detail"]

    base = f"/api/projects/1/results/{result_id}/reviews"
    preview = client.post(base + "/preview", json={}).json()
    scope = preview["allowed_read_scope"]
    assert scope["file_source"] == "walk" and scope["default_ignores"] == list(checkout.DEFAULT_IGNORES)
    assert scope["project_overrides"] == {"extra": [], "unignore": []}
    assert scope["blocked_patterns"] == list(checkout.SECRET_NAME_PATTERNS) and "secrets.*" in scope["blocked_patterns"]
    assert ".ssh" in scope["blocked_dirs"] and ".git" in scope["blocked_dirs"]

    saved = client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo),
                                                "ignore_overrides": {"extra": ["docs"], "unignore": ["build"]}})
    assert saved.json()["ignore_overrides"] == {"extra": ["docs"], "unignore": ["build"]}
    # Changing ignore rules after the preview requires a new preview.
    stale = client.post(base, json={"preview_digest": preview["preview_digest"]})
    assert stale.status_code == 409 and stale.json()["detail"] == reviews.PREVIEW_MISMATCH
    # Saving without ignore_overrides keeps the saved rules.
    kept = client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).json()
    assert kept["ignore_overrides"] == {"extra": ["docs"], "unignore": ["build"]}
    fresh = client.post(base + "/preview", json={}).json()
    assert fresh["allowed_read_scope"]["project_overrides"] == {"extra": ["docs"], "unignore": ["build"]}
    queued = client.post(base, json={"preview_digest": fresh["preview_digest"]})
    assert queued.status_code == 202
    with closing(app.connect()) as db:
        approved = json.loads(db.execute(
            "SELECT approved_payload_json FROM review_attempts WHERE id = ?", (queued.json()["id"],),
        ).fetchone()[0])
    assert approved["ignore_overrides"] == {"extra": ["docs"], "unignore": ["build"]}

    # The guarded migrations keep existing rows and can run again.
    db = sqlite3.connect(tmp_path / "old.sqlite3")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, checkout_path TEXT, profile_id INTEGER, model TEXT)")
    db.execute("INSERT INTO projects(name) VALUES ('Old')")
    db.execute("""CREATE TABLE outbound_transmissions (id INTEGER PRIMARY KEY, project_id INTEGER, attempt_id INTEGER,
        created TEXT, provider TEXT, endpoint TEXT, model TEXT, kind TEXT, categories_json TEXT, files_json TEXT,
        input_tokens INTEGER, output_tokens INTEGER, note TEXT)""")
    db.execute("INSERT INTO outbound_transmissions(project_id, provider, endpoint, model, kind, categories_json, files_json) "
               "VALUES (1, 'Ollama', 'http://127.0.0.1', 'm', 'initial_review', '[]', '[]')")
    for _ in range(2):
        projects.initialize(db)
        privacy.initialize(db)
    assert projects.get(db, 1)["name"] == "Old" and projects.get(db, 1)["ignore_overrides"] == {"extra": [], "unignore": []}
    assert privacy.audit_log(db, 1)["entries"][0]["redactions"] == {}
    db.close()


# --- I15: denylist and redaction ---

NEW_DENYLIST = [
    "config/secrets.yaml", "credentials.json", "certs/client.p12", "certs/client.pfx", "id_rsa", "keys/id_rsa.pub",
    "id_ed25519", "id_ecdsa", ".npmrc", ".pypirc", ".htpasswd", ".netrc", ".aws/credentials", "home/.ssh/config",
    "android/release.keystore", "java/store.jks",
]


@pytest.mark.parametrize("rel", NEW_DENYLIST)
def test_new_denylist_entries_are_blocked_directly_and_through_symlinks(tmp_path, rel):
    _write(tmp_path, rel, "very secret\n")
    _write(tmp_path, "app/ok.py", "ok = 1\n")
    link = tmp_path / "app" / "innocent.txt"
    link.symlink_to(tmp_path / rel)
    file_set = checkout.allowed_files(tmp_path)
    assert file_set.files == ["app/ok.py"]
    assert checkout.read_lines(file_set, rel, 1, 1)["error"] == checkout.REFUSAL_MESSAGES["denylisted"]
    assert checkout.read_lines(file_set, "app/innocent.txt", 1, 1)["error"] == checkout.REFUSAL_MESSAGES["denylisted"]
    assert checkout.search_code(file_set, "very secret")["matches"] == []
    # Report import keeps its denylist-only rule, which also covers the new entries.
    assert checkout.resolve_repo_file(tmp_path, rel)[0] is None
    assert checkout.resolve_repo_file(tmp_path, "app/innocent.txt")[0] is None


def test_report_import_rule_is_still_denylist_only(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    resolved, reason = checkout.resolve_repo_file(repo, "local_settings.py")
    assert reason is None and resolved == repo / "local_settings.py"


REDACTION_SAMPLES = [
    ("aws_access_key", f'key = "{AWS_KEY}"', AWS_KEY),
    ("aws_access_key", "temp = ASIAIOSFODNN7EXAMPLE", "ASIAIOSFODNN7EXAMPLE"),
    ("api_key", "openai = 'sk-" + "x" * 40 + "'", "sk-" + "x" * 40),
    ("api_key", "claude = 'sk-ant-api03-" + "y" * 40 + "'", "sk-ant-api03-" + "y" * 40),
    ("api_key", f"proj = '{PROJ_KEY}'", PROJ_KEY),
    ("github_token", "gh = 'ghp_" + "a" * 36 + "'", "ghp_" + "a" * 36),
    ("github_token", "gh = 'ghs_" + "b" * 36 + "'", "ghs_" + "b" * 36),
    ("github_token", "pat = 'github_pat_" + "C" * 30 + "'", "github_pat_" + "C" * 30),
    ("slack_token", "slack = 'xoxb-123456789012-abcdef'", "xoxb-123456789012-abcdef"),
    ("google_api_key", "maps = 'AIza" + "D" * 35 + "'", "AIza" + "D" * 35),
    ("stripe_key", "stripe = 'sk_live_" + "e" * 24 + "'", "sk_live_" + "e" * 24),
    ("stripe_key", "stripe = 'rk_live_" + "f" * 24 + "'", "rk_live_" + "f" * 24),
    ("secret_assignment", f"SECRET_KEY = '{DJANGO_SECRET}'", DJANGO_SECRET),
    ("secret_assignment", '$db_password = "correct horse"', "correct horse"),
    ("secret_assignment", '"api_key": "abcdefgh1234"', "abcdefgh1234"),
    ("secret_assignment", "GITHUB_TOKEN: 'token-value-123'", "token-value-123"),
]


@pytest.mark.parametrize(("kind", "line", "secret"), REDACTION_SAMPLES)
def test_redaction_kinds(kind, line, secret):
    text = f"before = 1\n{line}\nafter = 2"
    redacted, counts = redaction.redact(text)
    assert secret not in redacted and f"[REDACTED:{kind}]" in redacted
    assert counts == {kind: 1}
    assert redacted.split("\n")[0] == "before = 1" and redacted.split("\n")[2] == "after = 2"


def test_redaction_keeps_names_short_values_and_line_count():
    redacted, counts = redaction.redact("PASSWORD = 'short'\nSECRET_KEY = 'long-enough-value'\nname = 'not secret value'")
    assert redacted == "PASSWORD = 'short'\nSECRET_KEY = '[REDACTED:secret_assignment]'\nname = 'not secret value'"
    assert counts == {"secret_assignment": 1}

    key = "key = '''-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nAAAA\n-----END RSA PRIVATE KEY-----'''\nnext = 1"
    redacted, counts = redaction.redact(key)
    assert redacted.split("\n") == [
        "key = '''[REDACTED:private_key]", "[REDACTED:private_key]", "[REDACTED:private_key]",
        "[REDACTED:private_key]'''", "next = 1",
    ]
    assert counts == {"private_key": 1}
    # An excerpt that starts or ends inside a key block stays covered.
    assert redaction.redact("MIIEow\n-----END PRIVATE KEY-----\nx = 1")[0] == (
        "[REDACTED:private_key]\n[REDACTED:private_key]\nx = 1"
    )
    assert redaction.redact("x = 1\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3Blbn")[0] == (
        "x = 1\n[REDACTED:private_key]\n[REDACTED:private_key]"
    )
    # Redaction is idempotent, so redacted text never gains new markers.
    again, again_counts = redaction.redact(redacted)
    assert again == redacted and again_counts == {}


def test_read_and_search_return_redacted_text_and_hash(tmp_path):
    _write(tmp_path, "app/settings.py", "\n".join([
        "-----BEGIN PRIVATE KEY-----", "MIIEvQ", "-----END PRIVATE KEY-----",
        f"AWS_ACCESS_KEY_ID = '{AWS_KEY}'", "DEBUG = False",
    ]) + "\n")
    read = checkout.read_lines(tmp_path, "app/settings.py", 2, 4)
    # Whole-file context: line 2 is inside the key block even though the window starts there.
    assert read["text"] == "[REDACTED:private_key]\n[REDACTED:private_key]\nAWS_ACCESS_KEY_ID = '[REDACTED:aws_access_key]'"
    assert read["content_hash"] == hashlib.sha256(read["text"].encode("utf-8")).hexdigest()
    assert read["redactions"] == {"private_key": 1, "aws_access_key": 1}
    found = checkout.search_code(tmp_path, "AWS_ACCESS_KEY_ID")
    assert found["matches"][0]["text"] == "AWS_ACCESS_KEY_ID = '[REDACTED:aws_access_key]'"
    assert found["redactions"] == {"aws_access_key": 1}
    # Searching for the secret itself finds nothing, so search cannot confirm a guessed secret.
    assert checkout.search_code(tmp_path, AWS_KEY[:12])["matches"] == []
    assert checkout.search_code(tmp_path, "MIIEvQ")["matches"] == []


def _secret_repo(root: Path) -> Path:
    _write(root, "billing/views.py", "\n".join([
        "from django.shortcuts import get_object_or_404",
        f'API_KEY = "{PROJ_KEY}"',
        "def detail(request, pk):",
        "    return get_object_or_404(Invoice, pk=pk)",
    ]) + "\n")
    _write(root, "config/settings.py", f"SECRET_KEY = '{DJANGO_SECRET}'\nAWS = '{AWS_KEY}'\n")
    return root


def _openai(tool_calls):
    payload = {
        "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": tool_calls}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20},
    }
    return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(payload).encode()))


def _call(name, args, call_id="c1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_redaction_counts_reach_preview_audit_and_citations_validate(client, tmp_path, mock_http, wait_attempt, start_review):
    repo = _secret_repo(tmp_path / "repo")
    client.put("/api/projects/1", json={"name": "Local", "checkout_path": str(repo)}).raise_for_status()
    client.post("/api/projects/1/profiles", json={
        "name": "Local", "provider": "Ollama", "source": "none", "model": "demo",
    }).raise_for_status()
    report_id = client.post("/api/reports", json={
        "name": "scan.json", "checkout": repo.name, "revision": "", "errors": 0,
        "results": [{"rule": "demo", "message": f"lookup near {AWS_KEY}", "severity": "INFO", "path": "billing/views.py",
                     "start": 4, "end": 4, "source": None, "unavailable": "JSON only", "metadata": {"stack": "django"}}],
    }).json()["id"]
    result_id = client.get(f"/api/reports/{report_id}").json()["results"][0]["id"]

    preview = client.post(f"/api/projects/1/results/{result_id}/reviews/preview", json={})
    assert PROJ_KEY not in preview.text and AWS_KEY not in preview.text
    assert preview.json()["redactions"] == {"api_key": 1, "aws_access_key": 1}

    sent: list[str] = []

    def respond(request):
        body = json.loads(request.content)
        sent.append(request.content.decode())
        if not any(m["role"] == "tool" for m in body["messages"]):
            return _openai([_call("read_lines", {"path": "config/settings.py", "start_line": 1, "end_line": 2})])
        layer = {"status": "checked", "summary": "s", "evidence": [{"path": "billing/views.py", "start_line": 2, "end_line": 4}]}
        return _openai([_call("submit_assessment", {
            "outcome": "open_question", "summary": "Needs policy.",
            "layers": {
                "route_middleware": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "controller_view": layer,
                "policy_permission": {"status": "not_applicable", "summary": "n/a", "evidence": []},
                "model_scope": {"status": "checked", "summary": "s",
                                "evidence": [{"path": "config/settings.py", "start_line": 1, "end_line": 2}]},
            },
            "policy_question": "Who may view invoices?", "assumptions": [],
        }, "s1")])

    mock_http(respond)
    assert start_review(client, 1, result_id).status_code == 202
    attempt = wait_attempt(client, 1, result_id)
    assert attempt["state"] == "completed", attempt["error"]
    # The citation of a redacted line validated against the redacted ledger text.
    refs = {ref["path"]: ref for ref in attempt["evidence_refs"]}
    assert '[REDACTED:api_key]' in refs["billing/views.py"]["text"]
    assert refs["config/settings.py"]["text"] == (
        "SECRET_KEY = '[REDACTED:secret_assignment]'\nAWS = '[REDACTED:aws_access_key]'"
    )
    everything = json.dumps(attempt) + "".join(sent)
    everything += client.get(f"/api/projects/1/reviews/{attempt['id']}/transcript").text
    for secret in (PROJ_KEY, AWS_KEY, DJANGO_SECRET):
        assert secret not in everything

    audit = client.get("/api/projects/1/privacy/audit").json()
    by_kind = {entry["kind"]: entry["redactions"] for entry in audit["entries"]}
    assert by_kind["initial_review"] == {"api_key": 1, "aws_access_key": 1}
    assert by_kind["tool_followup"] == {"aws_access_key": 1, "secret_assignment": 1}
    assert audit["totals"]["redactions"] == {"api_key": 1, "aws_access_key": 2, "secret_assignment": 1}


def test_saved_excerpt_is_redacted_in_ledger_and_withheld_when_unreadable(tmp_path):
    repo = _git_repo(tmp_path / "repo")
    budget = {"max_read_calls": 1, "max_steps": 2, "max_input_tokens": 64_000, "max_lines_per_read": 50}
    finding = {"rule": "r", "path": "app/views.py", "start": 1, "end": 1,
               "source": f"KEY = '{AWS_KEY}'", "source_start": 1, "source_end": 1}
    # The saved excerpt must still match the checkout, or the stale-excerpt check withholds it (I7).
    (repo / "app" / "views.py").write_text(f"KEY = '{AWS_KEY}'\n", encoding="utf-8")
    prepared = reviews.build_initial_review_payload(
        root=repo, finding=finding, report_revision="", confirmed_policy="", budget=budget,
    )
    assert prepared["initial_ledger_read"]["text"] == "KEY = '[REDACTED:aws_access_key]'"
    assert AWS_KEY not in json.dumps(prepared["initial_context"])
    assert prepared["redactions"] == {"aws_access_key": 1}
    # A saved excerpt of a gitignored file is not sent, because the reader would refuse that file.
    hidden = reviews.build_initial_review_payload(
        root=repo, finding={**finding, "path": "local_settings.py"}, report_revision="", confirmed_policy="", budget=budget,
    )
    assert hidden["initial_ledger_read"] is None and hidden["initial_context"]["initial_excerpt"] is None
    assert ".gitignore" in hidden["initial_context"]["initial_excerpt_withheld"]
    assert "source_excerpt" not in hidden["categories"]


# --- I4: repository map ---

def _django_repo(root: Path) -> Path:
    _write(root, "manage.py", "import django\n")
    _write(root, "proj/settings.py", "\n".join([
        "DEBUG = False", "MIDDLEWARE = [", "    'django.middleware.common.CommonMiddleware',", "]",
        "REST_FRAMEWORK = {", "    'DEFAULT_PERMISSION_CLASSES': ['rest_framework.permissions.IsAuthenticated'],", "}",
    ]) + "\n")
    _write(root, "proj/settings_test.py", "from .settings import *\n")
    _write(root, "proj/urls.py", "urlpatterns = []\n")
    _write(root, "billing/urls.py", "urlpatterns = []\n")
    _write(root, ".venv/lib/django/urls.py", "urlpatterns = []\n")
    return root


def test_django_repo_map_lists_anchors_from_allowed_files(tmp_path):
    repo = _django_repo(tmp_path)
    file_set = checkout.allowed_files(repo)
    result = repo_map.build_repo_map(repo, None, file_set.files)
    assert result["stack"] == "django" and result["stack_source"] == "detected"
    lists = result["lists"]
    assert lists["url_files"] == {"paths": ["billing/urls.py", "proj/urls.py"], "total": 2}
    assert lists["settings_modules"]["paths"] == ["proj/settings.py", "proj/settings_test.py"]
    # Matching is case-sensitive, so the 'django.middleware...' entry on line 3 is not a pointer.
    assert lists["middleware_settings"]["paths"] == ["proj/settings.py:2"]
    assert lists["drf_permission_settings"]["paths"] == ["proj/settings.py:5", "proj/settings.py:6"]

    for idx in range(45):
        _write(repo, f"apps/a{idx:02d}/urls.py", "urlpatterns = []\n")
    capped = repo_map.build_repo_map(repo, "django", checkout.allowed_files(repo).files)
    assert capped["stack_source"] == "finding_metadata"
    assert len(capped["lists"]["url_files"]["paths"]) == repo_map.MAX_MAP_PATHS
    assert capped["lists"]["url_files"]["total"] == 47


def test_laravel_repo_map_and_stack_from_metadata(tmp_path):
    for rel in ("routes/web.php", "routes/api.php", "routes/nested/admin.php", "app/Policies/InvoicePolicy.php",
                "app/Http/Middleware/Authenticate.php", "app/Providers/AuthServiceProvider.php",
                "app/Http/Kernel.php", "bootstrap/app.php", "app/Http/Controllers/InvoiceController.php"):
        _write(tmp_path, rel, "<?php\n")
    _write(tmp_path, "composer.json", json.dumps({"require": {"php": "^8.2", "laravel/framework": "^11.0"}}))
    files = checkout.allowed_files(tmp_path).files
    result = repo_map.build_repo_map(tmp_path, None, files)
    assert result["stack"] == "laravel" and result["stack_source"] == "detected"
    assert result["lists"] == {
        "route_files": {"paths": ["routes/api.php", "routes/web.php"], "total": 2},
        "policies": {"paths": ["app/Policies/InvoicePolicy.php"], "total": 1},
        "middleware": {"paths": ["app/Http/Middleware/Authenticate.php"], "total": 1},
        "auth_setup": {"paths": ["app/Http/Kernel.php", "app/Providers/AuthServiceProvider.php", "bootstrap/app.php"], "total": 3},
    }
    django_files = files + ["manage.py"]
    assert repo_map.build_repo_map(tmp_path, "laravel", django_files)["stack"] == "laravel"
    assert repo_map.build_repo_map(tmp_path, None, ["README.md"]) == {
        "stack": None, "stack_source": None, "note": repo_map.MAP_NOTE, "lists": {},
    }


def test_repository_map_is_in_the_payload_but_not_citable(tmp_path):
    repo = _django_repo(tmp_path)
    finding = {"rule": "r", "path": "billing/urls.py", "start": 1, "end": 1, "source": None,
               "metadata": {"stack": "django"}}
    budget = {"max_read_calls": 1, "max_steps": 2, "max_input_tokens": 64_000, "max_lines_per_read": 50}
    prepared = reviews.build_initial_review_payload(
        root=repo, finding=finding, report_revision="", confirmed_policy="", budget=budget,
    )
    repo_section = prepared["initial_context"]["repository"]["map"]
    assert repo_section["stack"] == "django"
    assert "proj/settings.py:2" in repo_section["lists"]["middleware_settings"]["paths"]
    assert "repository_map" in prepared["categories"]
    assert prepared["files"] == ["billing/urls.py"]
    ledger = review_gatekeeper.ReadLedger()
    read = prepared["initial_ledger_read"]
    ledger.record_read(read["path"], read["start_line"], read["end_line"], read["text"])
    assert ledger.covers("billing/urls.py", 1, 1)
    assert not ledger.covers("proj/settings.py", 2, 2)
    assert "repository.map" in (Path(reviews.__file__).parent / "review_prompts/v2/task.md").read_text()
