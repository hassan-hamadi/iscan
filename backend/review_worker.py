"""Concurrent local worker pool for durable AI authorization reviews with spending reservation and privacy logging."""

import asyncio
from contextlib import closing
import json
import logging
import sqlite3

from fastapi import HTTPException

from . import checkout, connections, knowledge, llm, privacy, reviews, spending

logger = logging.getLogger(__name__)


def claim(connect):
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT a.*, r.project_id, r.revision AS report_revision,
                   rr.rule, rr.message, rr.severity, rr.path, rr.start_line AS start, rr.end_line AS end,
                   rr.source, rr.source_start, rr.source_end, rr.metadata
            FROM review_attempts a
            JOIN report_results rr ON rr.id = a.result_id
            JOIN reports r ON r.id = rr.report_id
            WHERE a.state = 'queued'
            ORDER BY a.id ASC
            LIMIT 1
        """).fetchone()
        if row is not None:
            db.execute("""
                UPDATE review_attempts
                SET state = 'running', started = COALESCE(started, strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                WHERE id = ?
            """, (row["id"],))
            return dict(row)
        return None


def _current_concurrency(connect) -> int:
    with closing(connect()) as db:
        return spending.get_limits(db)["max_concurrency"]


def run_claimed(connect, claimed: dict):
    attempt_id = claimed["id"]
    project_id = claimed["project_id"]
    try:
        root = checkout.resolve_root(claimed["checkout_path"])
        with closing(connect()) as db:
            if not claimed["profile_id"]:
                raise HTTPException(409, "Model connection disconnected before review started.")
            profile_row = connections.profile(db, claimed["profile_id"])
            if profile_row["provider"] != claimed["provider"]:
                raise HTTPException(409, "Model connection changed before review started. Retry with the current model.")
            base_url = profile_row["base_url"]
            endpoint_url = connections.endpoint(profile_row["provider"], base_url)
            api_key = connections.credential(profile_row)

        finding = {
            "rule": claimed["rule"],
            "message": claimed["message"],
            "severity": claimed["severity"],
            "path": claimed["path"],
            "start": claimed["start"],
            "end": claimed["end"],
            "source": claimed["source"],
            "source_start": claimed["source_start"],
            "source_end": claimed["source_end"],
            "metadata": json.loads(claimed["metadata"]) if claimed["metadata"] else None,
        }
        saved_checkpoint = json.loads(claimed["checkpoint_json"]) if claimed.get("checkpoint_json") else None
        if isinstance(saved_checkpoint, dict) and isinstance(saved_checkpoint.get("knowledge_context"), dict):
            # Reuse the exact knowledge snapshot captured before pause so version provenance stays accurate.
            knowledge_context = saved_checkpoint["knowledge_context"]
        else:
            pinned_rev, _ = reviews.resolve_pinned_revision(root, claimed["report_revision"])
            with closing(connect()) as db, db:
                knowledge_context = knowledge.assemble_context(
                    db, project_id, claimed["result_id"], finding, pinned_rev,
                )

        input_rate = claimed["input_rate"]
        output_rate = claimed["output_rate"]
        budget = {
            "max_read_calls": claimed["max_read_calls"],
            "max_steps": claimed["max_steps"],
            "max_input_tokens": claimed["max_input_tokens"],
            "max_lines_per_read": claimed["max_lines_per_read"],
        }

        def before_model_call(est_input_tokens: int, est_output_tokens: int) -> int:
            with closing(connect()) as db, db:
                return spending.reserve_turn(
                    db,
                    project_id=project_id,
                    attempt_id=attempt_id,
                    provider=claimed["provider"],
                    model=claimed["model"],
                    estimated_input_tokens=est_input_tokens,
                    estimated_output_tokens=est_output_tokens,
                    input_rate=input_rate,
                    output_rate=output_rate,
                )

        def after_model_call(
            ledger_id: int | None,
            response: llm.LLMResponse | None,
            turn_kind: str,
            turn_categories: list[str],
            turn_files: list[str],
            sent_outbound: bool = True,
        ) -> None:
            with closing(connect()) as db, db:
                if ledger_id is not None:
                    if response is None:
                        spending.release_turn(db, ledger_id)
                    else:
                        spending.reconcile_turn(
                            db,
                            ledger_id,
                            input_tokens=response.input_tokens,
                            output_tokens=response.output_tokens,
                            input_rate=input_rate,
                            output_rate=output_rate,
                        )
                if sent_outbound:
                    privacy.record_transmission(
                        db,
                        project_id=project_id,
                        attempt_id=attempt_id,
                        provider=claimed["provider"],
                        endpoint=endpoint_url,
                        model=claimed["model"],
                        kind=turn_kind,
                        categories=turn_categories,
                        files=turn_files,
                        input_tokens=response.input_tokens if response else None,
                        output_tokens=response.output_tokens if response else None,
                    )

        output = reviews.execute_review(
            root=root,
            finding=finding,
            report_revision=claimed["report_revision"],
            confirmed_policy=claimed["confirmed_policy"],
            budget=budget,
            provider=claimed["provider"],
            base_url=base_url,
            api_key=api_key,
            model=claimed["model"],
            prompt_version=claimed["prompt_version"],
            knowledge_context=knowledge_context,
            checkpoint=saved_checkpoint,
            before_model_call=before_model_call,
            after_model_call=after_model_call,
        )
        with closing(connect()) as db, db:
            reviews.save_success(
                db,
                attempt_id,
                output,
                project_id=project_id,
                result_id=claimed["result_id"],
                finding=finding,
                knowledge_context=output.knowledge_context,
            )
    except reviews.ReviewPaused as exc:
        with closing(connect()) as db, db:
            reviews.save_paused(db, attempt_id, exc.reason, exc.checkpoint, exc.partial, exc.ledger)
    except reviews.ReviewExecutionFailure as exc:
        with closing(connect()) as db, db:
            reviews.save_failure(db, attempt_id, exc.message, ledger=exc.ledger, partial=exc.partial)
    except HTTPException as exc:
        with closing(connect()) as db, db:
            reviews.save_failure(db, attempt_id, str(exc.detail))
    except (llm.LLMError, reviews.ReviewValidationError) as exc:
        with closing(connect()) as db, db:
            reviews.save_failure(db, attempt_id, str(exc))
    except Exception:
        logger.exception("Unexpected error during AI review attempt %s", attempt_id)
        with closing(connect()) as db, db:
            reviews.save_failure(db, attempt_id, "AI review failed unexpectedly. Retry to try again.")


class ReviewWorker:
    def __init__(self, connect):
        self.connect = connect
        self.loop = asyncio.get_running_loop()
        self.listeners: dict[int, set[asyncio.Event]] = {}
        self.wake = asyncio.Event()
        self.stopping = False
        self.in_flight: set[asyncio.Task] = set()
        with closing(connect()) as db, db:
            db.execute("""
                UPDATE review_attempts
                SET state = 'failed',
                    checkpoint_json = NULL,
                    error = 'Interrupted by restart. Retry to run again.',
                    finished = strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE state = 'running'
            """)
            spending.release_orphaned_reservations(db)
        self.task = asyncio.create_task(self.run())

    def changed(self, project_id: int | None = None):
        if project_id is None:
            for pid in list(self.listeners):
                self.loop.call_soon_threadsafe(self.publish, pid)
        else:
            self.loop.call_soon_threadsafe(self.publish, project_id)
        self.loop.call_soon_threadsafe(self.wake.set)

    def publish(self, project_id: int):
        for event in self.listeners.get(project_id, ()):
            event.set()

    async def events(self, project_id: int):
        event = asyncio.Event()
        subscribers = self.listeners.setdefault(project_id, set())
        subscribers.add(event)
        try:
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

    async def _run_one(self, claimed: dict):
        try:
            self.publish(claimed["project_id"])
            await asyncio.to_thread(run_claimed, self.connect, claimed)
        finally:
            self.publish(claimed["project_id"])
            self.wake.set()

    async def run(self):
        while not self.stopping:
            try:
                self.wake.clear()
                max_workers = await asyncio.to_thread(_current_concurrency, self.connect)
                claimed_any = False
                while not self.stopping and len(self.in_flight) < max_workers:
                    claimed = await asyncio.to_thread(claim, self.connect)
                    if claimed is None:
                        break
                    claimed_any = True
                    t = asyncio.create_task(self._run_one(claimed))
                    self.in_flight.add(t)
                    t.add_done_callback(self.in_flight.discard)

                if not claimed_any:
                    await self.wake.wait()
            except sqlite3.OperationalError:
                await asyncio.sleep(0.5)

        if self.in_flight:
            await asyncio.gather(*list(self.in_flight), return_exceptions=True)

    async def stop(self):
        self.stopping = True
        self.wake.set()
        await self.task
