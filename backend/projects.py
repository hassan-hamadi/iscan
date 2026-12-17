"""Local projects and their selected model connections."""

import sqlite3

from fastapi import HTTPException
from pydantic import BaseModel, Field, PositiveInt

from . import checkout, reports


class ProjectInput(BaseModel):
    name: reports.Label
    checkout_path: str = Field(default="", max_length=4096)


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
    if not db.execute("SELECT 1 FROM projects").fetchone():
        db.execute("INSERT INTO projects(name) VALUES ('Local')")


def get(db, project_id):
    row = db.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Project unavailable.")
    return dict(row)


def save(db, project: ProjectInput, project_id=None):
    path = project.checkout_path.strip()
    root = str(checkout.resolve_root(path)) if path else None
    try:
        if project_id is None:
            project_id = db.execute(
                "INSERT INTO projects(name, checkout_path) VALUES (?, ?)", (project.name, root),
            ).lastrowid
        else:
            db.execute("UPDATE projects SET name = ?, checkout_path = ? WHERE id = ?",
                       (project.name, root, project_id))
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
