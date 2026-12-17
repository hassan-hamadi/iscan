# iscan

iscan is a local web app for reviewing Semgrep JSON reports. Import a report, filter and group results, inspect highlighted source, and save a decision and notes for each result. SQLite keeps the reports and review history on your machine.

Semgrep runs separately. AI-assisted review is planned for the next milestone.

## Run it

Use Node.js 22.12+ with npm, Python 3.11+, and uv. Run these commands from the project directory.

```sh
npm ci
npm run build
npm start
```

Open [the local dashboard](http://127.0.0.1:8000). The first start uses uv to set up the Python environment. For later sessions, run `npm start`. Rebuild after changes to the browser app.

## Import and review a report

1. **Review** opens with the latest saved import or a link to get started. Choose **Manual reports** and select an existing [Semgrep JSON report](https://docs.semgrep.dev/semgrep-appsec-platform/json-and-sarif).
2. Optionally enter a **Local checkout path** on the machine running iscan. You can also expand **Or choose a folder in browser**. If the report uses absolute paths from another machine, enter the original checkout root under **Report uses different absolute paths?** The optional **Revision** field stores a label you supply.
3. Choose **Import report**. The app returns to **Review** with one workflow per result. A green check marks a successful import. Use **View report** to browse the list, or open a **Semgrep result** to inspect source lines and record a decision under **Manual triage**.
4. Use **History** or **Manual reports** to reopen or delete a saved report. Reloading a result keeps it selected.

### Selection, notes, and bookmarks

Search by file, rule, message, stack, surface, or note. Filter by surface, severity, source availability, or triage status. Group by file or rule.

Choose **Matches policy**, **Conflicts with policy**, or **Open question**, add an optional note, then select **Save triage**. To clear a saved decision and note, select **Untriaged**, empty the note, and save again.

When a filter hides the selected result, the detail pane shows the first visible match. When the list is empty, clear or change the filters to resume editing. The viewer keeps unsaved notes and status changes in memory for each result while you navigate in the same tab. Choose **Save triage** before reloading or closing the tab.

New result links use `#reports/<report_id>/result/<result_id>`. Earlier links used the same format for a list position and a result ID. When both point to different results, choose the intended result and bookmark its new link.

**Evidence**, **Policy question**, and **Assessment** are locked previews. Hover, focus, or tap one for an explanation. **Knowledge graph** and **Questions** also preview planned AI features.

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

Run the API tests with `uv run --locked pytest -q -W error`. The development dependencies include `httpx2` for FastAPI’s test client.

Validate and test the Semgrep candidate rule packs with `semgrep --test rules/idor-candidates` (or `uvx semgrep` if `semgrep` is not on your `PATH`). For frontend development, start the API with `npm start` and run `npm run dev` in a second terminal.

- [App.tsx](frontend/src/App.tsx) handles navigation. [Workflow.tsx](frontend/src/Workflow.tsx) renders each result’s workflow and the temporary previews.
- [Reports.tsx](frontend/src/Reports.tsx) contains the library, triage, and result views. [reports.ts](frontend/src/reports.ts) reads the JSON, filters/groups results, and calls the report API. [highlight.ts](frontend/src/highlight.ts) provides safe syntax highlighting and inline column-span marking.
- [app.py](backend/app.py) serves the API and built UI. [reports.py](backend/reports.py) validates and stores normalized snapshots. [checkout.py](backend/checkout.py) reads local checkout files within a strict root jail and sensitive-path denylist. API tests live in [backend/tests](backend/tests).
- [rules/idor-candidates](rules/idor-candidates) holds versioned Semgrep candidate rule packs and their Semgrep test fixtures (`django.yaml`, `django.py`, `laravel.yaml`, `laravel.php`).

## License

[MIT](LICENSE)
