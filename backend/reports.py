"""SQLite archive for user-supplied report snapshots."""

import hashlib
import json
import sqlite3
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, PositiveInt, StringConstraints, TypeAdapter, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]


class Result(BaseModel):
    rule: Name
    message: str
    severity: str
    path: Name
    start: PositiveInt
    end: PositiveInt
    source: str | None = Field(max_length=65536)
    unavailable: str | None
    origin: Literal["report"] | None = None

    @model_validator(mode="after")
    def check_range(self):
        if self.end < self.start:
            raise ValueError("Invalid line range")
        if self.source is None:
            if self.origin or not self.unavailable:
                raise ValueError("Missing source status")
        elif self.unavailable or self.source.count("\n") != self.end - self.start:
            raise ValueError("Excerpt does not match the line range")
        return self


class Report(BaseModel):
    name: Name
    checkout: str = Field(max_length=4096)
    revision: str = Field(max_length=256)
    errors: int = Field(ge=0)
    results: list[Result]


def initialize(db: sqlite3.Connection):
    db.execute("""
        CREATE TABLE IF NOT EXISTS reports (
            id INTEGER PRIMARY KEY,
            created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            digest TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            checkout TEXT NOT NULL,
            revision TEXT NOT NULL,
            errors INTEGER NOT NULL,
            count INTEGER NOT NULL,
            results TEXT NOT NULL
        )
    """)


RESULTS = TypeAdapter(list[Result])
SUMMARY = "id, created, name, checkout, revision, errors, count"


def summaries(db):
    return [dict(row) for row in db.execute(f"SELECT {SUMMARY} FROM reports ORDER BY id DESC")]


def read(db, report_id):
    row = db.execute(f"SELECT {SUMMARY}, results FROM reports WHERE id = ?", (report_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Saved report unavailable.")
    return {**row, "results": json.loads(row["results"])}


def save(db, report: Report):
    # A retry of the same snapshot should reopen the original import.
    digest = hashlib.sha256(report.model_dump_json(exclude_defaults=True).encode()).hexdigest()
    results = RESULTS.dump_json(report.results, exclude_defaults=True).decode()
    db.execute("""
        INSERT INTO reports(digest, name, checkout, revision, errors, count, results)
        VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(digest) DO NOTHING
    """, (digest, report.name, report.checkout, report.revision, report.errors,
          len(report.results), results))
    return db.execute("SELECT id FROM reports WHERE digest = ?", (digest,)).fetchone()["id"]
