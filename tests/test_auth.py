"""Tests for TokenStore, UserManagementClient, and LocalBrowserLoginServer."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
import urllib.parse
import urllib.request
from pathlib import Path

from rshub_mcp.auth import (
    AuthError,
    CreditCheckResult,
    LocalBrowserConfirmServer,
    LocalBrowserLoginServer,
    TokenStore,
    UserManagementClient,
    mask_token,
)
from rshub_mcp.config import Settings


class _FakeUMClient(UserManagementClient):
    def __init__(self, settings: Settings):
        super().__init__(settings)
        self.login_calls: list[tuple[str, str]] = []
        self.credit_calls: list[tuple[str, int]] = []

    def login_and_fetch_token(self, username: str, password: str):
        self.login_calls.append((username, password))
        if username == "alice" and password == "secret":
            return "tok_permanent_1234567890", "alice", 95
        raise AuthError("wrong password")

    def check_credits(self, token: str, required_credits: int = 0) -> CreditCheckResult:
        self.credit_calls.append((token, required_credits))
        if token == "tok_permanent_1234567890":
            ok = 95 >= required_credits
            return CreditCheckResult(ok=ok, remaining_credits=95, required_credits=required_credits, message="OK")
        return CreditCheckResult(ok=False, remaining_credits=None, required_credits=required_credits, message="Invalid token")


class AuthTests(unittest.TestCase):
    def test_token_store_permissions_and_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token"
            store = TokenStore(token_path)
            self.assertEqual(store.load(), (None, "none"))

            store.save("abc123456789xyz")
            mode = stat.S_IMODE(os.stat(token_path).st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(store.load(), ("abc123456789xyz", f"file:{token_path}"))

            env_store = TokenStore(token_path, env_token="env_override_999")
            self.assertEqual(env_store.load(), ("env_override_999", "env:RSHUB_TOKEN"))
            self.assertEqual(mask_token("abc123456789xyz"), "abc1...9xyz")

    def test_local_browser_login_password_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token"
            settings = Settings(token_path=token_path, login_timeout_seconds=5.0)
            store = TokenStore(token_path)
            um = _FakeUMClient(settings)
            server = LocalBrowserLoginServer(settings, store, um)

            # Invalid nonce rejected
            status_bad, _ = server.handle_get("/login", "nonce=wrong")
            self.assertEqual(status_bad, 403)

            # Valid GET renders form
            status, body = server.handle_get("/login", f"nonce={server.nonce}")
            self.assertEqual(status, 200)
            self.assertIn("Connect RSHub MCP", body)

            # Wrong password returns 400 with error message
            bad_form = urllib.parse.urlencode(
                {"nonce": server.nonce, "mode": "password", "username": "alice", "password": "wrong"}
            )
            bad_status, bad_html = server.handle_post("/login", bad_form)
            self.assertEqual(bad_status, 400)
            self.assertIn("wrong password", bad_html)

            # Valid username & password auto-fetches and saves permanent token
            ok_form = urllib.parse.urlencode(
                {"nonce": server.nonce, "mode": "password", "username": "alice", "password": "secret"}
            )
            ok_status, ok_html = server.handle_post("/login", ok_form)
            self.assertEqual(ok_status, 200)
            self.assertIn("RSHub MCP Connected", ok_html)

            result = server.wait(timeout=1.0)
            self.assertTrue(result.success)
            self.assertEqual(result.username, "alice")
            self.assertEqual(result.remaining_credits, 95)
            self.assertEqual(store.load()[0], "tok_permanent_1234567890")

    def test_local_browser_login_token_paste_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token"
            settings = Settings(token_path=token_path, login_timeout_seconds=5.0)
            store = TokenStore(token_path)
            um = _FakeUMClient(settings)
            server = LocalBrowserLoginServer(settings, store, um)

            status, form_html = server.handle_get("/", "")
            self.assertEqual(status, 200)
            self.assertIn('id="token" name="token" type="password"', form_html)

            form_data = urllib.parse.urlencode(
                {"nonce": server.nonce, "mode": "token", "token": "tok_permanent_1234567890"}
            )
            status, body = server.handle_post("/login", form_data)
            self.assertEqual(status, 200)
            self.assertIn("RSHub MCP Connected", body)

            result = server.wait(timeout=1.0)
            self.assertTrue(result.success)
            self.assertEqual(result.method, "browser_token_paste")
            self.assertEqual(store.load()[0], "tok_permanent_1234567890")

    def test_local_browser_confirm_approve_cancel_and_timeout(self) -> None:
        draft = {
            "draft_id": "d-123",
            "revision": "rev-abcdef123456",
            "project_name": "snow_demo",
            "task_name": "run_01",
            "model_id": "dmrt_tri/python",
            "required_credits": 1,
            "task_data": {"fGHz": 37, "angle": 40},
            "changes": [],
            "warnings": [],
        }
        settings = Settings(confirm_timeout_seconds=0.05)

        # Approve path
        server = LocalBrowserConfirmServer(settings, draft)
        self.assertEqual(server.handle_get("/confirm", "nonce=bad")[0], 403)
        status, html_body = server.handle_get("/confirm", f"nonce={server.nonce}")
        self.assertEqual(status, 200)
        self.assertIn("snow_demo", html_body)

        post_status, done_html = server.handle_post(
            "/confirm",
            urllib.parse.urlencode({"nonce": server.nonce, "decision": "approve"}),
        )
        self.assertEqual(post_status, 200)
        self.assertIn("Submission Approved", done_html)
        res = server.wait(timeout=0.5)
        self.assertTrue(res.approved)
        self.assertEqual(res.decision, "browser_approved")

        # Cancel path
        cancel_server = LocalBrowserConfirmServer(settings, draft)
        cancel_status, _ = cancel_server.handle_post(
            "/confirm",
            urllib.parse.urlencode({"nonce": cancel_server.nonce, "decision": "cancel"}),
        )
        self.assertEqual(cancel_status, 200)
        cancel_res = cancel_server.wait(timeout=0.5)
        self.assertFalse(cancel_res.approved)
        self.assertEqual(cancel_res.decision, "browser_cancelled")

        # Timeout fails closed
        timeout_server = LocalBrowserConfirmServer(settings, draft)
        timeout_res = timeout_server.wait(timeout=0.02)
        self.assertFalse(timeout_res.approved)
        self.assertEqual(timeout_res.decision, "browser_timeout")


if __name__ == "__main__":
    unittest.main()
