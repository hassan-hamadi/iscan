"""Local projects, their selected model connections and their checkout ignore overrides."""

import json
import sqlite3
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field, PositiveInt

from . import checkout, reports


class IgnoreOverrides(BaseModel):
    extra: list[str] = Field(default_factory=list, max_length=checkout.MAX_IGNORE_PATTERNS)
    unignore: list[str] = Field(default_factory=list, max_length=checkout.MAX_IGNORE_PATTERNS)


class ProjectInput(BaseModel):
    name: reports.Label
    checkout_path: str = Field(default="", max_length=4096)
    # Omitted means keep the saved overrides.
    ignore_overrides: IgnoreOverrides | None = None


class Selection(BaseModel):
    profile_id: PositiveInt
    model: reports.Reference


def initialize(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE COLLATE NOCASE NOT NULL,
            provider TEXT NOT NULL,
            base_url TEXT NOT NULL,
            source TEXT NOT NULL,
            key_id TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE COLLATE NOCASE NOT NULL,
            checkout_path TEXT UNIQUE,
            profile_id INTEGER REFERENCES profiles(id),
            model TEXT
        )
    """)
    if "ignore_overrides_json" not in {row[1] for row in db.execute("PRAGMA table_info(projects)")}:
        db.execute("ALTER TABLE projects ADD COLUMN ignore_overrides_json TEXT")
    if not db.execute("SELECT 1 FROM projects").fetchone():
        db.execute("INSERT INTO projects(name) VALUES ('Local')")


def serialize(row) -> dict[str, Any]:
    item = dict(row)
    raw = item.pop("ignore_overrides_json", None)
    item["ignore_overrides"] = json.loads(raw) if raw else {"extra": [], "unignore": []}
    return item


def get(db, project_id):
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Project unavailable.")
    return serialize(row)


def list_all(db) -> list[dict[str, Any]]:
    return [serialize(row) for row in db.execute("SELECT * FROM projects ORDER BY id")]


def save(db, project: ProjectInput, project_id=None):
    path = project.checkout_path.strip()
    root = str(checkout.resolve_root(path)) if path else None
    overrides_json = None
    if project.ignore_overrides is not None:
        try:
            cleaned = checkout.validate_ignore_overrides(project.ignore_overrides.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        overrides_json = json.dumps(cleaned) if cleaned["extra"] or cleaned["unignore"] else None
    try:
        if project_id is None:
            project_id = db.execute(
                "INSERT INTO projects(name, checkout_path, ignore_overrides_json) VALUES (?, ?, ?)",
                (project.name, root, overrides_json),
            ).lastrowid
        else:
            db.execute("UPDATE projects SET name = ?, checkout_path = ? WHERE id = ?",
                       (project.name, root, project_id))
            if project.ignore_overrides is not None:
                db.execute("UPDATE projects SET ignore_overrides_json = ? WHERE id = ?", (overrides_json, project_id))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Another project uses that name or checkout path.") from None
    return get(db, project_id)


def select_model(db, project_id, selection: Selection):
    try:
        db.execute("UPDATE projects SET profile_id = ?, model = ? WHERE id = ?",
                   (selection.profile_id, selection.model, project_id))
    except sqlite3.IntegrityError:
        raise HTTPException(404, "Connection profile unavailable.") from None
    return get(db, project_id)
