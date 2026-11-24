"""Tests for atomic two-step SQLite DraftStore."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rshub_mcp.contracts import ContractError
from rshub_mcp.drafts import DraftStore


class DraftStoreTests(unittest.TestCase):
    def test_prepare_claim_finish_and_identity_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DraftStore(Path(tmp) / "drafts.sqlite3", ttl_seconds=3600)
            draft = store.create(
                project_name="snow_proj",
                task_name="run_01",
                model_id="dmrt_tri/python",
                body={"task_data": {"fGHz": 37}, "contract_revision": "rev1", "required_credits": 0},
            )
            self.assertEqual(draft["state"], "pending")

            # Stale revision rejected
            with self.assertRaises(ContractError) as ctx:
                store.claim(draft["draft_id"], "wrong-rev")
            self.assertEqual(ctx.exception.code, "STALE_DRAFT")

            # Valid claim transitions to submitting
            claimed, active = store.claim(draft["draft_id"], draft["revision"])
            self.assertTrue(claimed)
            self.assertEqual(active["state"], "submitting")

            # Second claim is idempotent non-claim
            claimed2, _ = store.claim(draft["draft_id"], draft["revision"])
            self.assertFalse(claimed2)

            # Finish marks submitted
            done = store.finish(draft["draft_id"], "submitted", {"success": True})
            self.assertEqual(done["state"], "submitted")

            # Duplicate project/task identity blocked
            with self.assertRaises(ContractError) as dup_ctx:
                store.create(
                    project_name="snow_proj",
                    task_name="run_01",
                    model_id="dmrt_tri/python",
                    body={"task_data": {"fGHz": 37}, "contract_revision": "rev1", "required_credits": 0},
                )
            self.assertEqual(dup_ctx.exception.code, "TASK_IDENTITY_USED")

    def test_expired_draft_cannot_be_claimed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DraftStore(Path(tmp) / "drafts.sqlite3", ttl_seconds=-1)
            draft = store.create(
                project_name="p",
                task_name="t",
                model_id="dmrt_tri/python",
                body={"task_data": {"fGHz": 37}, "contract_revision": "rev1", "required_credits": 0},
            )
            self.assertEqual(draft["state"], "expired")
            with self.assertRaises(ContractError) as ctx:
                store.claim(draft["draft_id"], draft["revision"])
            self.assertEqual(ctx.exception.code, "STALE_DRAFT")


if __name__ == "__main__":
    unittest.main()
