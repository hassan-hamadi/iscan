# iscan

iscan is a self-hosted, open-source web app for reviewing Semgrep JSON reports. Import a report, filter and group results, inspect highlighted source, attach manual evidence, run opt-in single-item AI authorization assessments against a guarded local checkout, and save human triage decisions and notes. SQLite keeps the reports, evidence, assessments, and review history on your machine.

Semgrep runs separately. Manual triage always stays under your control. The app contacts a configured model only when you explicitly [test a model connection](#test-a-model-connection) or confirm an outbound preview to [run a single-item AI assessment](#run-a-single-item-ai-assessment) or recheck affected items in **Questions**. You can [check a quote against pasted text](#attach-and-check-manual-evidence) without a model. The [documentation benchmark](evaluation/README.md) runs separately on fictional examples.

## Run it

Use Node.js 22.12+ with npm, Python 3.11+, and uv. Run these commands from the project directory.

```sh
npm ci
npm run build
npm start
```

Open [the local dashboard](http://127.0.0.1:8000). The first start uses uv to set up the Python environment. For later sessions, run `npm start`. Rebuild after changes to the browser app.

## Projects

Start with **Local** or choose **+ New project** in the top bar. Each project has its own Review, Manual reports, Knowledge graph, Questions, History, triage decisions, budget overrides, and model selection. Importing the same snapshot twice in one project reopens it. Importing it in another project creates an independent copy. Existing archives open under Local after the upgrade.

In **Settings**, give the project a name and optionally connect a local checkout. Each folder can belong to one project. Manual reports prefill that path. Clear the field for a JSON-only import, or change the connected folder in Settings. Changing the folder leaves saved snapshots intact. Projects organize data for one local user. Keep the server on loopback. The API refuses `POST`, `PUT`, and `DELETE` requests that lack an `X-Iscan-Request: 1` header, so other websites open in your browser cannot trigger actions. Scripts calling the API must send it.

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

Result links use `#reports/<report_id>/result/<result_id>` in the original project and `#projects/<project_id>/reports/<report_id>/result/<result_id>` in additional projects. Append `/evidence` to open the Evidence panel or `/assessment` to open the AI Assessment panel. Earlier links used the same format for a list position and a result ID. When both point to different results, choose the intended result and bookmark its new link.

All six top-bar tabs (**Review**, **Manual reports**, **Knowledge graph**, **Questions**, **History**, **Settings**) and all four workflow steps (**Semgrep result**, **Evidence**, **Policy question**, **Assessment**) are interactive. Single-item **Assessment** requires both a connected local checkout and a configured model connection in **Settings**.

### Run a single-item AI assessment

1. In **Settings**, connect a **Local checkout path** for the project and select a working **Model connection**.
2. Review or adjust per-item context limits under **Global review budgets** (installation-wide defaults: `12` read calls, `16` model steps, `32,000` input tokens, `200` lines per read) or set a **Project budget override** for the active repository.
3. In **Review**, choose **Assessment** on a result, or open the result and scroll to **AI Assessment**. Applicable confirmed **Access policy** entries from the project's **Knowledge graph** load automatically. Select **Preview & run AI review** to inspect the exact destination (provider, endpoint, model), allowed repository read scope, data categories, estimated first-turn cost, and initial JSON payload before choosing **Confirm and send**.
4. A local concurrent worker pool (default concurrency `2`) runs bounded, read-only authorization traces (`list_files`, `search_code`, `read_lines`) over the connected checkout using the same path jail and sensitive-file denylist as report import. Every read line range is recorded in a server-side read ledger with its SHA-256 digest, and every outbound turn is logged in the project's **Outbound privacy audit**.
5. Before saving an assessment, a deterministic Python gatekeeper validates the 4-layer checklist (`route_middleware`, `controller_view`, `policy_permission`, `model_scope`):
   - Every cited `path:start-end` range must appear in that attempt's read ledger (one corrective retry is allowed on malformed JSON or invalid citations).
   - If any layer is `unread` or the attempt hits its read, step, or token budget, Python blocks `Matches policy` and `Conflicts with policy` and downgrades the verdict to **Open question** with the exact unread target recorded.
   - If no confirmed **Access policy** exists in the project's knowledge store for that scope, Python keeps the verdict as **Open question** and opens or links a deduplicated question in **Questions**.
   - A policy applies to a finding when it is linked to that finding (for example, by answering its question), when its scope equals the finding's scope name, or when its scope is a folder or file path containing the finding. A blank scope or `*` applies project-wide. Partial names do not match, so a `user` policy does not cover a `users` finding.
6. Click any citation chip in the **Checked vs. Unchecked layers** checklist to inspect the immutable source excerpt saved in SQLite, or click any **Linked knowledge versions** chip to inspect the exact policy, observation, assumption, or question version used. Use **Preview retry** or **Extend allowance & preview** (`+8` read calls, `+10` steps, `+32,000` input tokens) when tracing stops at a budget limit. Running an AI assessment never changes **Manual triage**.

Open tabs receive project-scoped assessment and knowledge updates over server-sent events (`/api/projects/<id>/review-events`) with a five-second polling fallback. On server restart, queued assessments resume, paused assessments stay preserved, orphaned spend reservations are released, and interrupted running assessments are marked failed so you can retry.

### Privacy and spending controls

- **Outbound previews:** Starting or retrying an AI review displays the provider, endpoint URL, local vs. hosted indicator, allowed repository read scope, blocked exclusions, data categories, estimated first-turn cost, and inspectable initial JSON before any request is sent.
- **Outbound privacy audit:** Open **History** to inspect every recorded outbound model turn for the active project (provider, model, endpoint, data categories, transmitted file paths, and token counts). Credentials never appear in previews, logs, or SQLite.
- **Clear local interactions:** Use **Clear local model interactions** in **Settings** or **History** to delete local copies of AI attempts, outbound audit entries, and connection tests for the active project. Clearing deletes local copies held by iscan only and cannot remove data already received by an external provider. Saved reports, manual triage, manual evidence, knowledge entries, and active spending totals remain intact.
- **Spending limits and pricing:** Open **Settings** to configure USD spending limits (defaults: `$2` per run, `$5` per day, `$25` per month, `80%` warning threshold, `2` concurrent model requests, automatic increases permanently off) and custom USD per 1M input/output token rates per model. Before each model turn, iscan atomically reserves spend in SQLite across concurrent requests and reconciles with provider-reported usage afterward. The reservation covers the turn's estimated input plus its full 4,096-token output allowance, so a turn cannot push spending past a limit. The preview's estimated first-turn cost uses the same allowance. When a limit would be exceeded, the run pauses with its progress preserved so you can raise the limit manually and **Resume review**, resume later, or **Finish with unresolved items**. Local models without saved rates mark cost unavailable and show generation speed in tokens per second.

### Knowledge graph and Questions

- Open **Knowledge graph** (`#graph` or `#projects/<id>/graph`) to search with SQLite FTS5, filter by entry type (`Access policy`, `Code observation`, `Assumption`, `Question`, `Evidence reference`), inspect version history and typed links, add confirmed policies, or promote a model-inferred **Assumption** to a human-confirmed **Access policy**.
- Open **Questions** (`#questions` or `#projects/<id>/questions`) to review open and answered policy questions. Multiple findings in the same scope share one question. Answering a question saves a confirmed **Access policy** (with optional supporting source text), flags dependent earlier assessments as **Needs recheck**, and lets you preview the outbound destination, scope, and cost before rechecking all affected items.
- Editing any knowledge entry creates a new version (`v2`, `v3`, ...) and flags dependent earlier assessments as **Needs recheck**. Deleting an entry removes it from active context and FTS5, scrubs copies of its text from historical run details (leaving a **Source removed** marker), and flags dependent assessments for recheck. Switching models preserves a project's knowledge entries and links.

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

### IDOR reviewer prompt evaluation

A separate labeled evaluation suite tests the versioned IDOR reviewer prompts ([backend/review_prompts/v1](backend/review_prompts/v1)) against six synthetic Django and Laravel authorization cases ([evaluation/idor_cases.json](evaluation/idor_cases.json)) through the real guarded checkout reader and gatekeeper.

```sh
uv run --locked python -m evaluation.idor_review run --provider Ollama --model <model-id> --version v1 --out /tmp/idor-v1.jsonl
uv run --locked python -m evaluation.idor_review report /tmp/idor-v1.jsonl
```

Like the app, the runner sends no temperature unless you pass `--temperature <value>`, because some models reject a non-default value. The run file and summary record the temperature used. Run files saved before this option existed report `0.0`, the value they sent.

### Application development

Validate and test the Semgrep candidate rule packs with `semgrep --test rules/idor-candidates` (or `uvx semgrep` if `semgrep` is not on your `PATH`). For frontend development, start the API with `npm start` and run `npm run dev` in a second terminal.

- [App.tsx](frontend/src/App.tsx) handles navigation. [api.ts](frontend/src/api.ts) handles shared JSON requests and price formatting. [live.ts](frontend/src/live.ts) provides shared SSE and polling live-update hooks. [Workflow.tsx](frontend/src/Workflow.tsx) renders each result's four-step workflow (Semgrep result, Evidence, Policy question, Assessment).
- [Knowledge.tsx](frontend/src/Knowledge.tsx) and [Questions.tsx](frontend/src/Questions.tsx) render the searchable Knowledge graph table/detail view and shared Questions tab. [knowledge.py](backend/knowledge.py) manages project- and revision-scoped knowledge entries, versions, typed links, SQLite FTS5 search, context caching, question deduplication, and deletion scrubbing.
- [Settings.tsx](frontend/src/Settings.tsx) and [SpendingSettings.tsx](frontend/src/SpendingSettings.tsx) manage projects, connection profiles, global/project context budgets, spending limits, custom model pricing, and local interaction clearing. [projects.py](backend/projects.py), [budgets.py](backend/budgets.py), [spending.py](backend/spending.py), [privacy.py](backend/privacy.py), and [connections.py](backend/connections.py) handle storage, limits, in-flight reservations, outbound audit logs, and credentials.
- [PrivacyAudit.tsx](frontend/src/PrivacyAudit.tsx) displays per-project outbound privacy audit logs and local interaction clearing inside **History**.
- [Assessment.tsx](frontend/src/Assessment.tsx) renders run-level outbound previews, AI review controls, paused-limit resume/unresolved actions, applicable project policies, the 4-layer Checked vs. Unchecked checklist, clickable saved citations, linked knowledge versions, Needs recheck banners, read ledger, generation speed, and attempt history. [llm.py](backend/llm.py) implements OpenAI-compatible and Anthropic tool-calling requests. [review_prompts.py](backend/review_prompts.py) loads fingerprinted reviewer prompts. [review_gatekeeper.py](backend/review_gatekeeper.py) enforces the read ledger, 4-layer schema, and gatekeeper invariants. [reviews.py](backend/reviews.py) and [review_worker.py](backend/review_worker.py) persist and execute concurrent durable reviews with pause/resume checkpoints.
- [Evidence.tsx](frontend/src/Evidence.tsx) renders manual sources, check history and live updates. [evidence.py](backend/evidence.py) stores snapshots and compares quotations. [quote_worker.py](backend/quote_worker.py) runs local quote checks and notifies connected tabs.
- [ConnectionHistory.tsx](frontend/src/ConnectionHistory.tsx) and [usage.py](backend/usage.py) display and store connection-test usage. These records are independent of reports and the standalone benchmark.
- [Reports.tsx](frontend/src/Reports.tsx) contains the library, triage, and result views. [reports.ts](frontend/src/reports.ts) reads the JSON, filters/groups results, and calls the report API. [highlight.ts](frontend/src/highlight.ts) provides safe syntax highlighting and inline column-span marking.
- [app.py](backend/app.py) serves the API and built UI. [reports.py](backend/reports.py) validates and stores normalized snapshots. [checkout.py](backend/checkout.py) provides guarded read-only checkout file access (`list_files`, `search_code`, `read_lines`, revision inspection, and coverage summaries) within a strict root jail and sensitive-path denylist. API tests live in [backend/tests](backend/tests).
- [rules/idor-candidates](rules/idor-candidates) holds versioned Semgrep candidate rule packs and their Semgrep test fixtures (`django.yaml`, `django.py`, `laravel.yaml`, `laravel.php`).
- [evaluation/idor_review.py](evaluation/idor_review.py) runs and scores the 6-case Django/Laravel IDOR prompt evaluation.

## License

[MIT](LICENSE)
