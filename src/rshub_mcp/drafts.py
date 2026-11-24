"""Local SQLite store for two-step prepare -> confirm task submission drafts."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .contracts import ContractError, canonical_digest, validate_identifier


class DraftStore:
    """Atomic draft persistence enforcing prepare -> confirm before Slurm submission."""

    def __init__(self, db_path: Path, ttl_seconds: int = 86400):
        self.db_path = db_path.expanduser().resolve()
        self.ttl_seconds = ttl_seconds
        self._initialized = False

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=15)
        try:
            with conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS drafts (
                        id TEXT PRIMARY KEY,
                        project TEXT NOT NULL,
                        task TEXT NOT NULL,
                        model_id TEXT NOT NULL,
                        revision TEXT NOT NULL,
                        body TEXT NOT NULL,
                        state TEXT NOT NULL,
                        expires REAL NOT NULL,
                        response TEXT,
                        created REAL NOT NULL
                    )"""
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_drafts_identity ON drafts(project, task, state)"
                )
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS draft_events (
                        draft_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        occurred REAL NOT NULL,
                        revision TEXT NOT NULL
                    )"""
                )
        finally:
            conn.close()
        self._initialized = True

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        self._ensure_initialized()
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _public(row: sqlite3.Row) -> dict[str, Any]:
        state = row["state"]
        if state == "pending" and row["expires"] <= time.time():
            state = "expired"
        return {
            "draft_id": row["id"],
            "model_id": row["model_id"],
            "project_name": row["project"],
            "task_name": row["task"],
            "revision": row["revision"],
            "state": state,
            "expires_at": row["expires"],
            **json.loads(row["body"]),
            "result": json.loads(row["response"]) if row["response"] else None,
        }

    def create(
        self,
        *,
        project_name: str,
        task_name: str,
        model_id: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        safe_project = validate_identifier("project_name", project_name)
        safe_task = validate_identifier("task_name", task_name)

        now = time.time()
        revision = canonical_digest(
            {
                "project_name": safe_project,
                "task_name": safe_task,
                "model_id": model_id,
                "task_data": body.get("task_data"),
                "contract_revision": body.get("contract_revision"),
                "required_credits": body.get("required_credits"),
            }
        )
        draft_id = str(uuid.uuid4())

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            busy = db.execute(
                "SELECT id FROM drafts WHERE project=? AND task=? AND state IN ('submitting','submitted','uncertain')",
                (safe_project, safe_task),
            ).fetchone()
            if busy is not None:
                raise ContractError(
                    "TASK_IDENTITY_USED",
                    f"Task '{safe_project}/{safe_task}' already has an active or submitted attempt. Choose a new task_name or check status.",
                )
            db.execute(
                "INSERT INTO drafts VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    draft_id,
                    safe_project,
                    safe_task,
                    model_id,
                    revision,
                    json.dumps(body, allow_nan=False),
                    "pending",
                    now + self.ttl_seconds,
                    None,
                    now,
                ),
            )
            db.execute(
                "INSERT INTO draft_events VALUES (?,?,?,?)",
                (draft_id, "prepared", now, revision),
            )
            row = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            return self._public(row)

    def get(self, draft_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if row is None:
                raise ContractError("DRAFT_NOT_FOUND", f"Draft '{draft_id}' not found.")
            return self._public(row)

    def claim(self, draft_id: str, expected_revision: str) -> tuple[bool, dict[str, Any]]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if row is None:
                raise ContractError("DRAFT_NOT_FOUND", f"Draft '{draft_id}' not found.")
            if row["revision"] != expected_revision:
                raise ContractError(
                    "STALE_DRAFT",
                    "Draft revision does not match. Review the latest draft before confirming.",
                )
            if row["state"] in ("submitted", "submitting", "uncertain", "failed"):
                return False, self._public(row)
            if row["state"] != "pending" or row["expires"] <= time.time():
                raise ContractError("STALE_DRAFT", "Draft was cancelled or expired; prepare a new draft.")

            collision = db.execute(
                "SELECT id FROM drafts WHERE project=? AND task=? AND id<>? AND state IN ('submitting','submitted','uncertain')",
                (row["project"], row["task"], draft_id),
            ).fetchone()
            if collision is not None:
                raise ContractError(
                    "TASK_IDENTITY_USED",
                    f"Another submission already uses '{row['project']}/{row['task']}'.",
                )
            db.execute("UPDATE drafts SET state='submitting' WHERE id=?", (draft_id,))
            db.execute(
                "INSERT INTO draft_events VALUES (?,?,?,?)",
                (draft_id, "confirmed", time.time(), expected_revision),
            )
            updated = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            return True, self._public(updated)

    def finish(self, draft_id: str, state: str, result: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as db:
            db.execute(
                "UPDATE drafts SET state=?, response=? WHERE id=?",
                (state, json.dumps(result), draft_id),
            )
            db.execute(
                "INSERT INTO draft_events SELECT id, ?, ?, revision FROM drafts WHERE id=?",
                (state, time.time(), draft_id),
            )
            row = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            return self._public(row)

    def cancel(self, draft_id: str) -> dict[str, Any]:
        with self.connect() as db:
            updated = db.execute(
                "UPDATE drafts SET state='cancelled' WHERE id=? AND state='pending'",
                (draft_id,),
            )
            if not updated.rowcount:
                raise ContractError("STALE_DRAFT", "Only pending drafts can be cancelled.")
            db.execute(
                "INSERT INTO draft_events SELECT id, 'cancelled', ?, revision FROM drafts WHERE id=?",
                (time.time(), draft_id),
            )
            row = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            return self._public(row)
