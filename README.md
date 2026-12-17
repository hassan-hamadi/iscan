# iscan

iscan is a local viewer for existing Semgrep JSON reports. Each result opens with its rule, message, file location, and available source lines. You can review reports using just the JSON file or include a matching checkout.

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
2. Optionally select **Local checkout**. Choose the folder that the report’s relative file paths start from. For absolute paths, expand **Report uses absolute paths?** and enter the original checkout root. **Revision** is an optional label you provide.
3. Choose **Import report**. The app returns to **Review** with one workflow per result. Open **Semgrep result** to inspect an individual match, or choose **View report** to browse the full list. A green check marks a successful import.
4. Use **History** or **Manual reports** to reopen a saved workflow. Reloading a result keeps it selected.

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

iscan first tries the referenced lines in the selected checkout, then the excerpt in the report. The result view labels the source used. If you see **Source unavailable** after a JSON-only import, try importing again with the matching checkout. Some reports contain only a file location or the text `requires login` in place of an excerpt.

The browser sends result details and available excerpts to the local server. SQLite saves the snapshot in `iscan.sqlite3` in the project root by default. Set `ISCAN_DB` before starting the server to use a different database file. Changes to local files after import leave the stored snapshot intact. Reimporting identical data with the same filename, checkout name, and revision reopens the existing record.

Reports can be up to 20 MiB. Local source files must be UTF-8 and at most 8 MiB. Each excerpt can contain up to 500 lines and 65,536 UTF-16 code units, with a total limit of 16,777,216 code units across the report. Results with unavailable excerpts remain in the list.

## Development

Run API tests with `uv run pytest -q`. Validate and test the Semgrep candidate rule packs with `semgrep --test rules/idor-candidates` (or `uvx semgrep` if `semgrep` is not on your `PATH`). For frontend development, start the API with `npm start` and run `npm run dev` in a second terminal.

- [App.tsx](frontend/src/App.tsx) handles navigation. [Workflow.tsx](frontend/src/Workflow.tsx) renders each result’s workflow and the temporary previews.
- [Reports.tsx](frontend/src/Reports.tsx) contains the library and result views. [reports.ts](frontend/src/reports.ts) reads the JSON and collects the referenced lines.
- [app.py](backend/app.py) serves the API and built UI. [reports.py](backend/reports.py) validates and stores snapshots. API tests live in [backend/tests](backend/tests).
- [rules/idor-candidates](rules/idor-candidates) holds versioned Semgrep candidate rule packs and their Semgrep test fixtures (`django.yaml`, `django.py`, `laravel.yaml`, `laravel.php`).

## License

[MIT](LICENSE)
