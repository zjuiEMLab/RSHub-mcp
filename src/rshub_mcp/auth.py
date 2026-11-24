"""Authentication, local token storage, browser login, and credit checks."""

from __future__ import annotations

import html
import json
import os
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from .config import Settings


class AuthError(RuntimeError):
    """Raised when authentication fails or credentials are missing."""


@dataclass(frozen=True)
class AuthInfo:
    authenticated: bool
    source: str
    token_path: str
    token_preview: Optional[str] = None
    username: Optional[str] = None
    remaining_credits: Optional[int] = None


@dataclass(frozen=True)
class LoginResult:
    success: bool
    method: str
    token_path: str
    username: Optional[str] = None
    remaining_credits: Optional[int] = None
    message: str = ""


@dataclass(frozen=True)
class CreditCheckResult:
    ok: bool
    remaining_credits: Optional[int]
    required_credits: int
    message: str
    charged: bool = False


def mask_token(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    if len(token) <= 8:
        return "***"
    return f"{token[:4]}...{token[-4:]}"


class TokenStore:
    """Stores the permanent RSHub API token in ~/.rshub/token with 0600 permissions."""

    def __init__(self, path: Path, env_token: Optional[str] = None):
        self.path = path.expanduser()
        self.env_token = env_token.strip() if env_token and env_token.strip() else None

    def load(self) -> tuple[Optional[str], str]:
        if self.env_token:
            return self.env_token, "env:RSHUB_TOKEN"
        if self.path.exists():
            raw = self.path.read_text(encoding="utf-8").strip()
            if raw:
                return raw, f"file:{self.path}"
        return None, "none"

    def require(self) -> str:
        token, _ = self.load()
        if not token:
            raise AuthError(
                "Not logged in to RSHub. Call `rshub_login` to open the browser login page "
                "or set `RSHUB_TOKEN` outside chat. Never paste a permanent token into chat."
            )
        return token

    def save(self, token: str) -> Path:
        cleaned = token.strip()
        if not cleaned:
            raise AuthError("Token must be a non-empty string.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(self.path, flags, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(cleaned + "\n")
        finally:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        return self.path

    def clear(self) -> None:
        if self.path.exists():
            self.path.unlink()


class UserManagementClient:
    """Client for existing User-management endpoints (/users/login, /profile, /api/*-credits)."""

    def __init__(self, settings: Settings):
        self.settings = settings

    def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.settings.user_api_base}/{path.lstrip('/')}"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": self.settings.http_user_agent,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.settings.request_timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise AuthError(f"User-management HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            raise AuthError(f"Could not reach RSHub User-management: {exc.reason}") from None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            raise AuthError("User-management returned invalid JSON.") from None
        if not isinstance(parsed, dict):
            raise AuthError("User-management returned an unexpected response shape.")
        return parsed

    def login_and_fetch_token(self, username: str, password: str) -> tuple[str, str, Optional[int]]:
        """Authenticate via existing POST /users/login -> POST /users/profile."""
        login_resp = self._post_json("login", {"username": username, "password": password})
        if not login_resp.get("result") or not login_resp.get("tokenTmp"):
            raise AuthError(str(login_resp.get("error") or "Login failed."))

        profile_resp = self._post_json("profile", {"tokenTmp": login_resp["tokenTmp"]})
        if not profile_resp.get("result"):
            raise AuthError(str(profile_resp.get("error") or "Failed to load user profile."))

        token = str(profile_resp.get("token") or "").strip()
        if not token or token == "No token":
            raise AuthError("Account does not have an active API token yet.")

        credits_raw = profile_resp.get("credits")
        credits = credits_raw if isinstance(credits_raw, int) else None
        resolved_username = str(profile_resp.get("username") or username)
        return token, resolved_username, credits

    def check_credits(self, token: str, required_credits: int = 0) -> CreditCheckResult:
        """Call existing POST /users/api/Check-credits to verify token & balance."""
        resp = self._post_json(
            "api/Check-credits",
            {"token": token, "credits": max(0, int(required_credits))},
        )
        remaining = resp.get("credits")
        remaining_int = int(remaining) if isinstance(remaining, (int, float)) else None
        logic = bool(resp.get("logic"))
        message = str(resp.get("message") or ("OK" if logic else "Insufficient credits or invalid token"))
        return CreditCheckResult(
            ok=logic,
            remaining_credits=remaining_int,
            required_credits=max(0, int(required_credits)),
            message=message,
            charged=False,
        )

    def deduct_credits(self, token: str, amount: int) -> CreditCheckResult:
        """Deduct credits via existing POST /users/api/Update-credits (production mode)."""
        if amount <= 0:
            return CreditCheckResult(
                ok=True,
                remaining_credits=None,
                required_credits=0,
                message="Zero credits charged.",
                charged=False,
            )
        resp = self._post_json("api/Update-credits", {"token": token, "credits": -abs(int(amount))})
        remaining = resp.get("credits")
        remaining_int = int(remaining) if isinstance(remaining, (int, float)) else None
        ok = bool(resp.get("logic", resp.get("result", True))) and "error" not in resp
        message = str(resp.get("message") or resp.get("error") or ("Charged" if ok else "Charge failed"))
        return CreditCheckResult(
            ok=ok,
            remaining_credits=remaining_int,
            required_credits=amount,
            message=message,
            charged=ok,
        )


def _render_login_html(public_url: str, nonce: str, error_message: Optional[str] = None) -> str:
    err_block = (
        f'<div class="error">{html.escape(error_message)}</div>' if error_message else ""
    )
    login_url = html.escape(f"{public_url}/Login")
    user_page_url = html.escape(f"{public_url}/UserPage")
    nonce_escaped = html.escape(nonce)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Connect RSHub MCP</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f5f7fb; color: #162033; margin: 0; padding: 32px 16px; }}
    .card {{ max-width: 480px; margin: 0 auto; background: #fff; border-radius: 12px; padding: 28px; box-shadow: 0 8px 28px rgba(15,23,42,.08); }}
    h1 {{ margin: 0 0 8px; font-size: 22px; }}
    p.sub {{ margin: 0 0 20px; color: #51607a; font-size: 14px; line-height: 1.5; }}
    label {{ display: block; font-size: 13px; font-weight: 600; margin: 12px 0 6px; }}
    input {{ width: 100%; box-sizing: border-box; padding: 10px 12px; border: 1px solid #cbd5e1; border-radius: 8px; font-size: 14px; }}
    button {{ width: 100%; margin-top: 14px; padding: 11px; border: 0; border-radius: 8px; background: #1d4ed8; color: #fff; font-weight: 600; font-size: 14px; cursor: pointer; }}
    button.secondary {{ background: #334155; }}
    .divider {{ border-top: 1px solid #e2e8f0; margin: 24px 0 18px; }}
    .error {{ background: #fef2f2; color: #991b1b; border: 1px solid #fecaca; border-radius: 8px; padding: 10px 12px; margin-bottom: 14px; font-size: 13px; }}
    a {{ color: #1d4ed8; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Connect RSHub MCP</h1>
    <p class="sub">Sign in with your registered RSHub account. Your password is sent directly to <code>{html.escape(public_url)}</code> and never shared with the AI assistant.</p>
    {err_block}
    <form method="post" action="/login">
      <input type="hidden" name="nonce" value="{nonce_escaped}" />
      <input type="hidden" name="mode" value="password" />
      <label for="username">RSHub Username</label>
      <input id="username" name="username" autocomplete="username" required />
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required />
      <button type="submit">Sign in &amp; Save API Token</button>
    </form>
    <div class="divider"></div>
    <p class="sub">Signed up with <strong>GitHub or Google</strong>? Sign in at <a href="{login_url}" target="_blank" rel="noreferrer">RSHub Login</a>, copy your permanent token from <a href="{user_page_url}" target="_blank" rel="noreferrer">UserPage &rarr; Projects</a>, and paste it below:</p>
    <form method="post" action="/login">
      <input type="hidden" name="nonce" value="{nonce_escaped}" />
      <input type="hidden" name="mode" value="token" />
      <label for="token">RSHub API Token</label>
      <input id="token" name="token" type="password" autocomplete="off" spellcheck="false" placeholder="Paste your permanent token" required />
      <button class="secondary" type="submit">Verify &amp; Save Token</button>
    </form>
  </div>
</body>
</html>"""


def _render_success_html(username: Optional[str], token_path: Path) -> str:
    who = html.escape(username) if username else "your RSHub account"
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8" /><title>RSHub MCP Connected</title>
<style>body{{font-family:-apple-system,sans-serif;background:#f5f7fb;padding:48px 16px;color:#162033;}}
.card{{max-width:460px;margin:0 auto;background:#fff;border-radius:12px;padding:28px;box-shadow:0 8px 28px rgba(15,23,42,.08);text-align:center;}}
h1{{color:#15803d;font-size:22px;margin:0 0 10px;}}code{{background:#f1f5f9;padding:2px 6px;border-radius:4px;}}</style>
</head><body><div class="card">
  <h1>RSHub MCP Connected</h1>
  <p>Authenticated as <strong>{who}</strong>.</p>
  <p>Token saved locally to <code>{html.escape(str(token_path))}</code>. You may close this tab and return to your AI client.</p>
</div></body></html>"""


class LocalBrowserLoginServer:
    """Ephemeral 127.0.0.1 HTTP server that fetches & saves the user's permanent RSHub token."""

    def __init__(
        self,
        settings: Settings,
        token_store: TokenStore,
        um_client: UserManagementClient,
    ):
        self.settings = settings
        self.token_store = token_store
        self.um_client = um_client
        self._nonce = secrets.token_urlsafe(24)
        self._done = threading.Event()
        self._result: Optional[LoginResult] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def nonce(self) -> str:
        return self._nonce

    @property
    def login_url(self) -> str:
        if self._server is None:
            raise RuntimeError("Login server has not been started.")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/login?nonce={self._nonce}"

    def handle_get(self, path: str, query_string: str = "") -> tuple[int, str]:
        if path not in {"/", "/login"}:
            return 404, "Not found"
        query = urllib.parse.parse_qs(query_string)
        if path == "/login" and query.get("nonce", [""])[0] != self._nonce:
            return 403, "Invalid login session nonce."
        return 200, _render_login_html(self.settings.public_url, self._nonce)

    def handle_post(self, path: str, form_body: str) -> tuple[int, str]:
        if path != "/login":
            return 404, "Not found"
        form = {k: v[0] for k, v in urllib.parse.parse_qs(form_body).items()}
        if form.get("nonce") != self._nonce:
            return 403, "Invalid CSRF nonce."

        mode = form.get("mode", "password")
        try:
            if mode == "password":
                username = form.get("username", "").strip()
                password = form.get("password", "")
                if not username or not password:
                    raise AuthError("Username and password are required.")
                token, resolved_user, credits = self.um_client.login_and_fetch_token(username, password)
                saved_path = self.token_store.save(token)
                self._result = LoginResult(
                    success=True,
                    method="browser_password",
                    token_path=str(saved_path),
                    username=resolved_user,
                    remaining_credits=credits,
                    message="Authenticated via RSHub login and saved permanent token.",
                )
            elif mode == "token":
                token = form.get("token", "").strip()
                check = self.um_client.check_credits(token, required_credits=0)
                if not check.ok:
                    raise AuthError(f"Token verification failed: {check.message}")
                saved_path = self.token_store.save(token)
                self._result = LoginResult(
                    success=True,
                    method="browser_token_paste",
                    token_path=str(saved_path),
                    username=None,
                    remaining_credits=check.remaining_credits,
                    message="Verified and saved permanent token.",
                )
            else:
                raise AuthError(f"Unsupported login mode: {mode}")
        except AuthError as exc:
            return 400, _render_login_html(self.settings.public_url, self._nonce, str(exc))

        self._done.set()
        return 200, _render_success_html(self._result.username, self.token_store.path)

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                # Never write HTTP logs to stdout/stderr during MCP stdio sessions.
                return

            def _send_html(self, status: int, body: str) -> None:
                encoded = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                status, body = parent.handle_get(parsed.path, parsed.query)
                self._send_html(status, body)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(length, 65536)).decode("utf-8", errors="replace")
                status, body = parent.handle_post(parsed.path, raw)
                self._send_html(status, body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.login_url

    def wait(self, timeout: Optional[float] = None) -> LoginResult:
        wait_for = self.settings.login_timeout_seconds if timeout is None else timeout
        try:
            completed = self._done.wait(timeout=wait_for)
            if completed and self._result is not None:
                return self._result
            return LoginResult(
                success=False,
                method="timeout",
                token_path=str(self.token_store.path),
                message=f"Login timed out after {int(wait_for)} seconds.",
            )
        finally:
            self.close()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def run_interactive(self, open_browser: bool = True, timeout: Optional[float] = None) -> LoginResult:
        url = self.start()
        if open_browser:
            webbrowser.open(url)
        return self.wait(timeout=timeout)


@dataclass(frozen=True)
class ConfirmResult:
    approved: bool
    decision: str
    message: str


def _render_confirm_html(draft: dict[str, Any], nonce: str) -> str:
    param_summary = draft.get("parameter_summary") or []
    labels = draft.get("parameter_labels") or {}
    units = draft.get("units") or {}
    defaults_set = set(draft.get("defaults_applied") or [])
    if not param_summary:
        task_data = draft.get("task_data") or {}
        param_summary = [
            {
                "name": k,
                "label": labels.get(k, k),
                "value": task_data[k],
                "unit": units.get(k, ""),
                "source": "contract_default" if k in defaults_set else "user",
            }
            for k in sorted(task_data.keys())
        ]

    rows_html = []
    for row in param_summary:
        name = html.escape(str(row.get("name", "")))
        label = html.escape(str(row.get("label", name)))
        val = html.escape(json.dumps(row.get("value")))
        unit = html.escape(str(row.get("unit") or "—"))
        source = str(row.get("source") or "user")
        badge_label = {
            "user": "User",
            "contract_default": "Contract default",
            "model_derived": "Model-derived",
        }.get(source, "Model-derived")
        badge_class = {"user": "user", "contract_default": "default", "model_derived": "derived"}.get(source, "derived")
        badge = f'<span class="badge {badge_class}">{html.escape(badge_label)}</span>'
        rows_html.append(
            f"<tr><td><strong>{label}</strong> <code class=\"var\">({name})</code></td>"
            f"<td><code>{val}</code></td><td>{unit}</td><td>{badge}</td></tr>"
        )
    params_table = "\n".join(rows_html)
    changes = draft.get("changes") or []
    warnings = draft.get("warnings") or []
    changes_block = (
        f"<h3>Normalizations / Unit Conversions</h3><pre>{html.escape(json.dumps(changes, indent=2))}</pre>"
        if changes
        else ""
    )
    warnings_block = (
        "<h3>Warnings</h3><ul>"
        + "".join(f"<li>{html.escape(str(w))}</li>" for w in warnings)
        + "</ul>"
        if warnings
        else ""
    )
    nonce_escaped = html.escape(nonce)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Confirm RSHub Simulation</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f5f7fb; color: #162033; margin: 0; padding: 32px 16px; }}
    .card {{ max-width: 760px; margin: 0 auto; background: #fff; border-radius: 12px; padding: 28px; box-shadow: 0 8px 28px rgba(15,23,42,.08); }}
    h1 {{ margin: 0 0 8px; font-size: 22px; }}
    .meta {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px; margin: 16px 0; font-size: 13px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #e2e8f0; }}
    th {{ background: #f8fafc; color: #475569; font-weight: 600; }}
    code.var {{ color: #64748b; font-size: 12px; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }}
    .badge.user {{ background: #dbeafe; color: #1e40af; }}
    .badge.default {{ background: #f1f5f9; color: #475569; }}
    .badge.derived {{ background: #dcfce7; color: #166534; }}
    pre {{ background: #0f172a; color: #e2e8f0; padding: 14px; border-radius: 8px; overflow-x: auto; font-size: 12px; }}
    .actions {{ display: flex; gap: 12px; margin-top: 20px; }}
    button {{ flex: 1; padding: 12px; border: 0; border-radius: 8px; font-weight: 600; font-size: 14px; cursor: pointer; }}
    button.approve {{ background: #15803d; color: #fff; }}
    button.cancel {{ background: #dc2626; color: #fff; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Confirm RSHub Simulation Submission</h1>
    <p>Review all parameters below (user-provided and auto-filled defaults) before submitting to RSHub.</p>
    <div class="meta">
      <div><strong>Project:</strong> {html.escape(str(draft.get("project_name", "")))}</div>
      <div><strong>Task:</strong> {html.escape(str(draft.get("task_name", "")))}</div>
      <div><strong>Model:</strong> {html.escape(str(draft.get("model_id", "")))}</div>
      <div><strong>Model credit cost:</strong> {html.escape(str(draft.get("model_credits", draft.get("required_credits", 0))))}</div>
      <div><strong>Effective charge:</strong> {html.escape(str(draft.get("effective_charge", 0)))}</div>
      <div><strong>Draft ID:</strong> <code>{html.escape(str(draft.get("draft_id", "")))}</code></div>
      <div><strong>Revision:</strong> <code>{html.escape(str(draft.get("revision", ""))[:12])}</code></div>
    </div>
    <h3>Parameters</h3>
    <table>
      <thead><tr><th>Parameter</th><th>Value</th><th>Unit</th><th>Source</th></tr></thead>
      <tbody>{params_table}</tbody>
    </table>
    {changes_block}
    {warnings_block}
    <form method="post" action="/confirm" class="actions">
      <input type="hidden" name="nonce" value="{nonce_escaped}" />
      <button type="submit" name="decision" value="approve" class="approve">Approve &amp; Submit Job</button>
      <button type="submit" name="decision" value="cancel" class="cancel">Cancel Draft</button>
    </form>
  </div>
</body>
</html>"""


def _render_confirm_done_html(approved: bool, draft: dict[str, Any]) -> str:
    title = "Submission Approved" if approved else "Draft Cancelled"
    color = "#15803d" if approved else "#b91c1c"
    msg = (
        f"Approved submission for <strong>{html.escape(str(draft.get('project_name')))}/{html.escape(str(draft.get('task_name')))}</strong>."
        if approved
        else "Draft cancelled. No Slurm job was submitted."
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><title>{title}</title>
<style>body{{font-family:-apple-system,sans-serif;background:#f5f7fb;padding:48px 16px;color:#162033;}}
.card{{max-width:460px;margin:0 auto;background:#fff;border-radius:12px;padding:28px;box-shadow:0 8px 28px rgba(15,23,42,.08);text-align:center;}}
h1{{color:{color};font-size:22px;margin:0 0 10px;}}</style></head>
<body><div class="card"><h1>{title}</h1><p>{msg}</p><p>You may close this tab and return to your AI client.</p></div></body></html>"""


class LocalBrowserConfirmServer:
    """Ephemeral 127.0.0.1 human-confirmation review page for non-elicitation MCP clients."""

    def __init__(self, settings: Settings, draft: dict[str, Any]):
        self.settings = settings
        self.draft = draft
        self._nonce = secrets.token_urlsafe(24)
        self._done = threading.Event()
        self._result: Optional[ConfirmResult] = None
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def nonce(self) -> str:
        return self._nonce

    @property
    def confirm_url(self) -> str:
        if self._server is None:
            raise RuntimeError("Confirm server has not been started.")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/confirm?nonce={self._nonce}"

    def handle_get(self, path: str, query_string: str = "") -> tuple[int, str]:
        if path not in {"/", "/confirm"}:
            return 404, "Not found"
        query = urllib.parse.parse_qs(query_string)
        if path == "/confirm" and query.get("nonce", [""])[0] != self._nonce:
            return 403, "Invalid confirmation session nonce."
        return 200, _render_confirm_html(self.draft, self._nonce)

    def handle_post(self, path: str, form_body: str) -> tuple[int, str]:
        if path != "/confirm":
            return 404, "Not found"
        form = {k: v[0] for k, v in urllib.parse.parse_qs(form_body).items()}
        if form.get("nonce") != self._nonce:
            return 403, "Invalid CSRF nonce."
        decision = form.get("decision", "").strip().lower()
        if decision == "approve":
            self._result = ConfirmResult(
                approved=True,
                decision="browser_approved",
                message="User explicitly approved submission in local browser.",
            )
            self._done.set()
            return 200, _render_confirm_done_html(True, self.draft)
        if decision == "cancel":
            self._result = ConfirmResult(
                approved=False,
                decision="browser_cancelled",
                message="User cancelled submission in local browser.",
            )
            self._done.set()
            return 200, _render_confirm_done_html(False, self.draft)
        return 400, "Invalid decision; expected 'approve' or 'cancel'."

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_html(self, status: int, body: str) -> None:
                encoded = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                status, body = parent.handle_get(parsed.path, parsed.query)
                self._send_html(status, body)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(length, 65536)).decode("utf-8", errors="replace")
                status, body = parent.handle_post(parsed.path, raw)
                self._send_html(status, body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.confirm_url

    def wait(self, timeout: Optional[float] = None) -> ConfirmResult:
        wait_for = self.settings.confirm_timeout_seconds if timeout is None else timeout
        try:
            completed = self._done.wait(timeout=wait_for)
            if completed and self._result is not None:
                return self._result
            return ConfirmResult(
                approved=False,
                decision="browser_timeout",
                message=f"Confirmation timed out after {int(wait_for)} seconds (failed closed).",
            )
        finally:
            self.close()

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def run_interactive(self, open_browser: bool = True, timeout: Optional[float] = None) -> ConfirmResult:
        url = self.start()
        if open_browser:
            webbrowser.open(url)
        return self.wait(timeout=timeout)
