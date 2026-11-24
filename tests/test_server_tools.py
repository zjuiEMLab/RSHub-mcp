"""End-to-end tool workflow tests for RSHubMCPApp."""

from __future__ import annotations

import asyncio
import tempfile
import typing
import unittest
from pathlib import Path

from rshub_mcp.auth import AuthError, CreditCheckResult, TokenStore, UserManagementClient
from rshub_mcp.config import Settings
from rshub_mcp.contracts import StaticBundleContractProvider
from rshub_mcp.drafts import DraftStore
from rshub_mcp.executor import RSHubExecutor
from rshub_mcp.server import RSHubMCPApp, create_mcp_server

from tests.test_contracts import write_sample_bundle
from tests.test_executor import _FakeSDK


class _StubUM(UserManagementClient):
    def __init__(self, settings: Settings, balance: int = 10):
        super().__init__(settings)
        self.balance = balance
        self.deducted: list[int] = []
        self.credit_checks: list[int] = []

    def check_credits(self, token: str, required_credits: int = 0) -> CreditCheckResult:
        self.credit_checks.append(required_credits)
        ok = self.balance >= required_credits
        return CreditCheckResult(
            ok=ok,
            remaining_credits=self.balance,
            required_credits=required_credits,
            message="OK" if ok else "Insufficient credits",
        )

    def deduct_credits(self, token: str, amount: int) -> CreditCheckResult:
        self.deducted.append(amount)
        self.balance -= amount
        return CreditCheckResult(
            ok=True,
            remaining_credits=self.balance,
            required_credits=amount,
            message="Charged",
            charged=True,
        )


VALID_DMRT_PARAMS = {
    "output_var": "tb",
    "fGHz": 37,
    "angle": 40,
    "depth": [10, 20],
    "rho": [0.25, 0.35],
    "Tsnow": [268, 270],
    "Tg": 270,
    "surf_model_setting": ["QH", 0.1, 7],
}


class ServerToolsTests(unittest.TestCase):
    def _make_app(self, tmp: Path, *, charge_credits: bool, balance: int = 10) -> tuple[RSHubMCPApp, _StubUM]:
        bundle = write_sample_bundle(tmp / "bundle")
        settings = Settings(
            token_path=tmp / "token",
            contract_dir=bundle,
            draft_db_path=tmp / "drafts.sqlite3",
            output_dir=tmp / "outputs",
            charge_credits=charge_credits,
        )
        token_store = TokenStore(settings.token_path)
        token_store.save("tok_permanent_1234567890")
        um = _StubUM(settings, balance=balance)
        app = RSHubMCPApp(
            settings,
            token_store=token_store,
            um_client=um,
            contracts=StaticBundleContractProvider(settings),
            drafts=DraftStore(settings.draft_db_path),
            executor=RSHubExecutor(settings, sdk_module=_FakeSDK()),
        )
        return app, um

    def test_no_debit_mode_checks_required_model_credits_after_chat_approval(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, um = self._make_app(Path(tmp), charge_credits=False, balance=10)

            prep = app.prepare_task_draft(
                project_name="snow_demo",
                task_name="case_01",
                model_id="dmrt_tri/python",
                params=VALID_DMRT_PARAMS,
            )
            self.assertTrue(prep["prepared"])
            self.assertTrue(prep["requires_confirmation"])
            self.assertEqual(prep["credits"]["model_credits"], 2)
            self.assertEqual(prep["credits"]["effective_charge"], 0)
            self.assertEqual(prep["credits"]["balance_check_timing"], "after_chat_approval")
            self.assertEqual(um.credit_checks, [])

            confirmed = app.confirm_and_submit_task(
                draft_id=prep["draft"]["draft_id"],
                revision=prep["draft"]["revision"],
                user_confirmed=True,
            )
            self.assertTrue(confirmed["submitted"])
            self.assertEqual(confirmed["result"]["billing_status"], "no_debit")
            self.assertEqual(confirmed["result"]["model_credits"], 2)
            self.assertEqual(confirmed["result"]["effective_charge"], 0)
            self.assertEqual(um.credit_checks, [2])
            self.assertEqual(um.deducted, [])

    def test_no_debit_mode_blocks_when_model_balance_is_insufficient(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, um = self._make_app(Path(tmp), charge_credits=False, balance=1)
            prep = app.prepare_task_draft(
                project_name="snow_demo",
                task_name="case_no_debit_shortfall",
                model_id="dmrt_tri/python",
                params=VALID_DMRT_PARAMS,
            )
            self.assertTrue(prep["prepared"])
            self.assertEqual(um.credit_checks, [])

            with self.assertRaisesRegex(AuthError, "Model requires 2 credits; available 1"):
                app.confirm_and_submit_task(
                    draft_id=prep["draft"]["draft_id"],
                    revision=prep["draft"]["revision"],
                    user_confirmed=True,
                )
            self.assertEqual(um.credit_checks, [2])
            self.assertEqual(um.deducted, [])

    def test_confirm_defaults_to_fail_closed_without_explicit_true(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self._make_app(Path(tmp), charge_credits=False)
            prep = app.prepare_task_draft(
                project_name="snow_demo",
                task_name="case_default_closed",
                model_id="dmrt_tri/python",
                params=VALID_DMRT_PARAMS,
            )
            res = app.confirm_and_submit_task(
                draft_id=prep["draft"]["draft_id"],
                revision=prep["draft"]["revision"],
            )
            self.assertFalse(res["submitted"])

    def test_prod_mode_checks_and_charges_per_model_credits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, um = self._make_app(Path(tmp), charge_credits=True, balance=5)

            prep = app.prepare_task_draft(
                project_name="snow_demo",
                task_name="case_prod",
                model_id="dmrt_tri/python",
                params=VALID_DMRT_PARAMS,
            )
            self.assertTrue(prep["prepared"])
            self.assertEqual(prep["credits"]["effective_charge"], 2)  # per-model cost from manifest

            confirmed = app.confirm_and_submit_task(
                draft_id=prep["draft"]["draft_id"],
                revision=prep["draft"]["revision"],
                user_confirmed=True,
            )
            self.assertTrue(confirmed["submitted"])
            self.assertEqual(confirmed["result"]["billing_status"], "charged")
            self.assertEqual(um.credit_checks, [2])
            self.assertEqual(um.deducted, [2])
            self.assertEqual(um.balance, 3)

    def test_prod_mode_blocks_when_insufficient_credits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, um = self._make_app(Path(tmp), charge_credits=True, balance=1)
            prep = app.prepare_task_draft(
                project_name="snow_demo",
                task_name="case_poor",
                model_id="dmrt_tri/python",
                params=VALID_DMRT_PARAMS,
            )
            self.assertTrue(prep["prepared"])
            self.assertEqual(um.credit_checks, [])
            with self.assertRaisesRegex(AuthError, "Model requires 2 credits; available 1"):
                app.confirm_and_submit_task(
                    draft_id=prep["draft"]["draft_id"],
                    revision=prep["draft"]["revision"],
                    user_confirmed=True,
                )
            self.assertEqual(um.credit_checks, [2])

    def test_cancelled_confirmation_does_not_submit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self._make_app(Path(tmp), charge_credits=False)
            prep = app.prepare_task_draft(
                project_name="snow_demo",
                task_name="case_cancel",
                model_id="dmrt_tri/python",
                params=VALID_DMRT_PARAMS,
            )
            res = app.confirm_and_submit_task(
                draft_id=prep["draft"]["draft_id"],
                revision=prep["draft"]["revision"],
                user_confirmed=False,
            )
            self.assertFalse(res["submitted"])
            self.assertTrue(res["cancelled"])
            self.assertEqual(res["draft"]["state"], "cancelled")

    def test_mcp_confirm_submits_immediately_and_instructions_require_chat_approval(self) -> None:
        class _StubFastMCP:
            def __init__(self, name: str, instructions: str = ""):
                self.name = name
                self.instructions = instructions
                self.tools: dict[str, object] = {}

            def tool(self, **kwargs):
                def decorator(fn):
                    # Mirrors FastMCP startup inspecting tool signatures.
                    typing.get_type_hints(fn)
                    self.tools[fn.__name__] = fn
                    return fn
                return decorator

            def resource(self, uri: str):
                return lambda fn: fn

            def prompt(self):
                return lambda fn: fn

        with tempfile.TemporaryDirectory() as tmp:
            app, _ = self._make_app(Path(tmp), charge_credits=False)
            mcp = create_mcp_server(app, mcp_factory=_StubFastMCP)
            self.assertIn("explicit chat approval", mcp.instructions)
            self.assertIn("without another prompt", mcp.instructions)
            self.assertIn("contract_default", mcp.instructions)
            self.assertNotIn("rshub_configure_token", mcp.tools)

            prep = app.prepare_task_draft(
                project_name="snow_demo",
                task_name="case_chat_approval",
                model_id="dmrt_tri/python",
                params=VALID_DMRT_PARAMS,
            )
            self.assertTrue(prep["prepared"])
            self.assertIn("separate explicit chat reply", prep["next_step"])
            self.assertIn("submits without another prompt", prep["next_step"])
            self.assertIn("one complete formal draft", prep["next_step"])

            result = asyncio.run(
                mcp.tools["confirm_and_submit_task"](
                    draft_id=prep["draft"]["draft_id"],
                    revision=prep["draft"]["revision"],
                )
            )
            self.assertTrue(result["submitted"])
            self.assertEqual(result["draft"]["state"], "submitted")


if __name__ == "__main__":
    unittest.main()
