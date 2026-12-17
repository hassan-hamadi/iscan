"""Single local worker for durable, exact quotation checks."""

import asyncio
from contextlib import closing
import sqlite3

from . import evidence


def claim(connect):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT c.id, c.quote, e.text, r.project_id
            FROM quote_checks c JOIN manual_evidence e ON e.id = c.evidence_id
            JOIN report_results rr ON rr.id = e.result_id JOIN reports r ON r.id = rr.report_id
            WHERE c.state = 'queued' ORDER BY c.id LIMIT 1
        """).fetchone()
        if row:
            db.execute("""
                UPDATE quote_checks SET state = 'running', started = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE id = ?
            """, (row["id"],))
        return row


def finish(connect, row):
    error = None
    try:
        state, first, last = evidence.match_quote(row["text"], row["quote"])
    except Exception:
        state, first, last = "failed", None, None
        error = "Could not check the quotation. Try again."
    with closing(connect()) as db, db:
        db.execute("""
            UPDATE quote_checks SET state = ?, start_line = ?, end_line = ?, error = ?,
                finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE id = ? AND state = 'running'
        """, (state, first, last, error, row["id"]))


class QuoteWorker:
    def __init__(self, connect):
        self.connect = connect
        self.loop = asyncio.get_running_loop()
        self.listeners = {}
        self.wake = asyncio.Event()
        self.stopping = False
        with closing(connect()) as db, db:
            db.execute("""
                UPDATE quote_checks SET state = 'failed', error = 'Interrupted by restart. Try again.',
                    finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE state = 'running'
            """)
        self.task = asyncio.create_task(self.run())

    def changed(self, project_id):
        # Synchronous request handlers run in FastAPI's thread pool.
        self.loop.call_soon_threadsafe(self.publish, project_id)
        self.loop.call_soon_threadsafe(self.wake.set)

    def publish(self, project_id):
        for event in self.listeners.get(project_id, ()):
            event.set()

    async def events(self, project_id):
        event = asyncio.Event()
        subscribers = self.listeners.setdefault(project_id, set())
        subscribers.add(event)
        try:
            # Clients fetch current state on every connection, including reconnects.
            event.set()
            while True:
                try:
                    await asyncio.wait_for(event.wait(), timeout=15)
                    event.clear()
                    yield "data: refresh\n\n"
                except TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            subscribers.remove(event)
            if not subscribers:
                del self.listeners[project_id]

    async def run(self):
        row = None
        while not self.stopping:
            try:
                if row is None:
                    self.wake.clear()
                    row = await asyncio.to_thread(claim, self.connect)
                    if row is None:
                        await self.wake.wait()
                        continue
                    self.publish(row["project_id"])
                await asyncio.to_thread(finish, self.connect, row)
                self.publish(row["project_id"])
                row = None
            except sqlite3.OperationalError:
                # Keep a claimed check until its result can be written.
                await asyncio.sleep(1)

    async def stop(self):
        self.stopping = True
        self.wake.set()
        await self.task
