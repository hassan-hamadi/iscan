# iscan

iscan is a self-hosted, open-source web app for reviewing Semgrep JSON reports. Import a report, filter and group results, inspect highlighted source, and save a decision and notes for each result. SQLite keeps the reports and review history on your machine.

Semgrep runs separately. Triage is manual. You can [check a quote against pasted text](#attach-and-check-manual-evidence) without a model. The app sends a fixed message only when you [test a model connection](#test-a-model-connection). The [documentation benchmark](evaluation/README.md) runs separately on fictional examples.

## Run it

Use Node.js 22.12+ with npm, Python 3.11+, and uv. Run these commands from the project directory.

```sh
npm ci
npm run build
npm start
```

Open [the local dashboard](http://127.0.0.1:8000). The first start uses uv to set up the Python environment. For later sessions, run `npm start`. Rebuild after changes to the browser app.

## Projects

Start with **Local** or choose **+ New project** in the top bar. Each project has its own Review, Manual reports, History, triage decisions and model selection. Importing the same snapshot twice in one project reopens it. Importing it in another project creates an independent copy. Existing archives open under Local after the upgrade.

In **Settings**, give the project a name and optionally connect a local checkout. Each folder can belong to one project. Manual reports prefill that path. Clear the field for a JSON-only import, or change the connected folder in Settings. Changing the folder leaves saved snapshots intact. Projects organize data for one local user. Keep the server on loopback.

## Test a model connection

1. Open **Settings** and choose a shared connection profile or **+ New connection profile**. Select the provider and enter the exact model ID. For a custom endpoint, enter the OpenAI-compatible base URL including any version prefix, without `/chat/completions`. Use HTTPS or loopback HTTP. Keep credentials out of the URL.
2. Choose **OS keyring** to save an API key in the operating system credential store. On Linux this requires an unlocked Secret Service collection. If the keyring is unavailable, choose **Environment variable** and set the appropriate variable in the server environment before starting iscan. Use **No credentials** for a local endpoint that accepts unauthenticated requests. SQLite stores the profile configuration and key reference. It never stores the API key.
3. Save the profile and model. Check the displayed destination, then choose **Test connection**. This sends a single request with the message “Reply with OK.” Provider charges may apply. A successful response confirms connectivity for this test only. Saving a profile and importing reports make no model requests.

| Preset | Interface | Environment variable |
| --- | --- | --- |
| OpenAI | [Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) | `OPENAI_API_KEY` |
| Gemini | [OpenAI compatibility](https://ai.google.dev/gemini-api/docs/openai) | `GEMINI_API_KEY` |
| Ollama | [Local Chat Completions](https://docs.ollama.com/api/openai-compatibility) on port 11434 | No key required by default |
| Anthropic | [Messages](https://platform.claude.com/docs/en/api/messages/create) | `ANTHROPIC_API_KEY` |
| Custom | Chat Completions | `ISCAN_CUSTOM_API_KEY` with `ISCAN_CUSTOM_BASE_URL` set to the same base URL |

Profiles are shared across the installation. Pick a different model in each project as needed. To change a destination or replace a stored key, create a new profile. **Disconnect** clears the project's selection. Once all projects have disconnected, **Delete profile** removes the shared profile and its keyring entry. Environment variables remain under your control.

### Connection test usage

Open **History** to see this project's connection tests, newest first. **Older tests** loads the next 20. Each entry records the completion time, provider, model, elapsed time, success or failure, and available input and output token counts. The history excludes the API key and provider reply. A failed test may have no reported usage. Missing counts do not imply zero spend.

For an estimate, expand **Estimate test cost** in Settings and enter both USD rates per million tokens before testing. The app multiplies each reported count by its rate, adds the amounts and divides by one million. History keeps the supplied rates for each test. Changing a model or leaving Settings clears the form rates. The estimate excludes provider-specific adjustments and enforces no spending limit. Connection history stays with the project when you disconnect a profile or delete a report.

## Import and review a report

1. **Review** opens with the latest saved import or a link to get started. Choose **Manual reports** and select an existing [Semgrep JSON report](https://docs.semgrep.dev/semgrep-appsec-platform/json-and-sarif).
2. Optionally enter a **Local checkout path** on the machine running iscan. You can also expand **Or choose a folder in browser**. If the report uses absolute paths from another machine, enter the original checkout root under **Report uses different absolute paths?** The optional **Revision** field stores a label you supply.
3. Choose **Import report**. The app returns to **Review** with one workflow per result. A green check marks a successful import. Use **View report** to browse the list, or open a **Semgrep result** to inspect source lines and record a decision under **Manual triage**.
4. Use **History** or **Manual reports** to reopen or delete a saved report. Reloading a result keeps it selected.

### Selection, notes, and bookmarks

Search by file, rule, message, stack, surface, or note. Filter by surface, severity, source availability, or triage status. Group by file or rule.

Choose **Matches policy**, **Conflicts with policy**, or **Open question**, add an optional note, then select **Save triage**. To clear a saved decision and note, select **Untriaged**, empty the note, and save again.

When a filter hides the selected result, the detail pane shows the first visible match. When the list is empty, clear or change the filters to resume editing. The viewer keeps unsaved notes and status changes in memory for each result while you navigate in the same tab. Choose **Save triage** before reloading or closing the tab.

Result links use `#reports/<report_id>/result/<result_id>` in the original project and `#projects/<project_id>/reports/<report_id>/result/<result_id>` in additional projects. Append `/evidence` to either result link to open its Evidence panel. Earlier links used the same format for a list position and a result ID. When both point to different results, choose the intended result and bookmark its new link.

**Policy question** and **Assessment** are locked previews. Hover, focus, or tap one for an explanation. **Knowledge graph** and **Questions** also preview planned features. Automated repository analysis and AI triage remain unimplemented.

### Attach and check manual evidence

1. In **Review**, choose **Evidence** on a result, or open the result and scroll to **Evidence**. Choose **Add evidence**.
2. Name the source and paste text you can store locally, such as a handbook passage. Leave out credentials and secrets. Select a passage and click **Use selection or full text**, or enter an exact quote yourself. Source text is limited to 65,536 characters and a quote to 4,096.
3. Choose **Save and check quote**. A local worker checks the first exact, case-sensitive match in the pasted text. Line endings are normalized. Spaces and punctuation matter. **View saved source** shows the original snapshot with the latest match highlighted. Line numbers start at 1 in the pasted text.
4. Use **Check again** to retry or correct a quote. **Check history** keeps earlier attempts. **History** links the ten most recent checks across this project's reports. Review shows the latest check for each source and flags results that need attention.

A match establishes that the words occur in the supplied text. You decide whether they support the review. Saving evidence never changes **Manual triage**, reads a checkout, fetches a URL or calls a model. Save your triage decision separately.

SQLite keeps the source, its SHA-256 digest and the quotes for each attempt. To replace a source, add the corrected text and remove the old source. Confirming **Remove** deletes that source and its attempts. Deleting a report also removes all attached evidence. Unsaved evidence forms do not persist across navigation.

Run one server process with `npm start`. It resumes queued checks at startup and marks interrupted checks as failed so you can retry. Open tabs receive project-specific updates through server-sent events. While disconnected, the browser refreshes evidence every five seconds.

### Candidate rule packs

iscan includes versioned Semgrep candidate rule packs under [rules/idor-candidates](rules/idor-candidates) for **Django** (`django.yaml`) and **Laravel** (`laravel.yaml`). Rather than trying to prove missing authorization statically, each pack flags object-access entry points (single-object ORM lookups, parameterized or resource routes, DRF object views, controller route model binding, and raw query builder lookups) as `INFO` candidates with structured metadata (`iscan_role`, `stack`, `surface`, and `check_hints`) for review.

Run Semgrep against a local checkout to generate a JSON report for import (use `uvx semgrep` if `semgrep` is not on your `PATH`):

```sh
semgrep --config rules/idor-candidates/django.yaml --json --output report.json /path/to/django-app
semgrep --config rules/idor-candidates/laravel.yaml --json --output report.json /path/to/laravel-app
```

You can still import any other Semgrep JSON report in **Manual reports**.

### Source and storage

For narrow browser windows, the **Local checkout path** field avoids a folder-picker timeout observed in automated Chromium tests.

iscan first tries the referenced lines in the selected checkout (including up to 10 surrounding context lines before and after the match when space allows, falling back to the exact range if an excerpt hits size limits), then the excerpt in the report. When surrounding context is shown, the viewer highlights the exact matched lines and labels the displayed window. If you see **Source unavailable** after a JSON-only import, try importing again with the matching checkout. Some reports contain only a file location or the text `requires login` in place of an excerpt.

The browser sends result details (including available column spans and bounded rule metadata such as `iscan_role`, `stack`, `surface`, `check_hints`, `category`, `cwe`, and `owasp`) and available excerpts (or a local checkout path) to the local server. When importing with **Local checkout path**, the server enforces a root path jail and blocks `.git`, `node_modules`, `vendor`, `.env`, `.env.*`, `*.pem`, and `*.key` before and after symlink resolution. Result details display metadata tags, any `check_hints` checklist, syntax-highlighted code with matched line and inline column highlights, and a **Manual triage** panel. SQLite stores normalized snapshots and triage decisions in `iscan.sqlite3` in the project root by default (deleting a report cascades to its findings and triage records). Set `ISCAN_DB` before starting the server to use a different database file. On first startup after the upgrade, SQLite migrates existing reports, results, and notes together. New imports use increasing IDs so deleted links and stale edits cannot target later imports. Changes to local files after import leave the stored snapshot intact. Reimporting identical data with the same filename, checkout name, and revision reopens the existing record.

Reports can be up to 20 MiB. Local source files must be UTF-8 and at most 8 MiB. Each excerpt can contain up to 500 lines and 65,536 UTF-16 code units, with a total limit of 16,777,216 code units across the report. Results with unavailable excerpts remain in the list.

## Development

From the project root, run the application and evaluation tests and check the frontend. The Python tests use temporary databases and simulated provider responses. No API keys or running server are needed.

```sh
uv run --locked pytest -q -W error
npm run build
./node_modules/.bin/tsc --noEmit --noUnusedLocals --noUnusedParameters -p frontend
```

### Isolated browser testing

To try imports, edits or deletions without changing your saved reports, build the frontend and run the following in a separate terminal on Linux or macOS.

```sh
test_dir=$(mktemp -d) &&
ISCAN_DB="$test_dir/iscan.sqlite3" uv run --locked uvicorn backend.app:app --host 127.0.0.1 --port 0
```

Open the exact address printed by Uvicorn after startup. Port 0 lets the operating system choose a free port. Use the built UI at that address, since the Vite development proxy targets port 8000. Confirm that the new Local project has no reports before using synthetic test data. Stop the temporary server with Ctrl+C. The temporary database does not isolate your OS keyring or provider environment variables. Manual testing needs neither.

### Documentation summary evaluation

The [evaluation guide](evaluation/README.md) explains how to reproduce and improve a standalone experiment on 30 synthetic documentation examples. The [results log](evaluation/RESULTS.md) records measurements, failures and decisions after each evaluation. This experiment uses no project data and leaves manual triage unchanged. For a quick start, inspect one request and check the first recorded run without starting a model.

```sh
uv run --locked python -m evaluation preview 11 --version v1
review_dir=$(mktemp -d) &&
uv run --locked python -m evaluation report evaluation/baseline/v1-dev.jsonl --html "$review_dir/review.html" &&
printf 'Open %s/review.html in a browser\n' "$review_dir"
```

Open the printed file in a browser. Each example shows the source records, reference answer, validation results and any valid model response. Download your grades before reloading. The [scope notes](evaluation/README.md#scope-remaining) distinguish the experiment from the planned review features.

### Application development

Validate and test the Semgrep candidate rule packs with `semgrep --test rules/idor-candidates` (or `uvx semgrep` if `semgrep` is not on your `PATH`). For frontend development, start the API with `npm start` and run `npm run dev` in a second terminal.

- [App.tsx](frontend/src/App.tsx) handles navigation. [api.ts](frontend/src/api.ts) handles shared JSON requests. [Workflow.tsx](frontend/src/Workflow.tsx) renders each result’s workflow and the temporary previews.
- [Settings.tsx](frontend/src/Settings.tsx) manages projects and connection profiles. [projects.py](backend/projects.py) stores project settings. [connections.py](backend/connections.py) handles credentials and connection tests.
- [Evidence.tsx](frontend/src/Evidence.tsx) renders manual sources, check history and live updates. [evidence.py](backend/evidence.py) stores snapshots and compares quotations. [quote_worker.py](backend/quote_worker.py) runs local quote checks and notifies connected tabs.
- [ConnectionHistory.tsx](frontend/src/ConnectionHistory.tsx) and [usage.py](backend/usage.py) display and store connection-test usage. These records are independent of reports and the standalone benchmark.
- [Reports.tsx](frontend/src/Reports.tsx) contains the library, triage, and result views. [reports.ts](frontend/src/reports.ts) reads the JSON, filters/groups results, and calls the report API. [highlight.ts](frontend/src/highlight.ts) provides safe syntax highlighting and inline column-span marking.
- [app.py](backend/app.py) serves the API and built UI. [reports.py](backend/reports.py) validates and stores normalized snapshots. [checkout.py](backend/checkout.py) reads local checkout files within a strict root jail and sensitive-path denylist. API tests live in [backend/tests](backend/tests).
- [rules/idor-candidates](rules/idor-candidates) holds versioned Semgrep candidate rule packs and their Semgrep test fixtures (`django.yaml`, `django.py`, `laravel.yaml`, `laravel.php`).

## License

[MIT](LICENSE)
