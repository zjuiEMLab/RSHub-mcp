"""CLI entry point for `rshub-mcp`."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from .auth import AuthError, LocalBrowserLoginServer, TokenStore, UserManagementClient
from .config import Settings
from .contracts import ContractError
from .server import RSHubMCPApp, create_mcp_server


def _cmd_serve() -> int:
    mcp = create_mcp_server()
    mcp.run(transport="stdio")
    return 0


def _cmd_login(settings: Settings, no_browser: bool, timeout: float) -> int:
    store = TokenStore(settings.token_path, settings.token_env)
    um = UserManagementClient(settings)
    server = LocalBrowserLoginServer(settings, store, um)
    url = server.start()
    print(f"Open this URL in your browser to connect RSHub MCP:\n  {url}", file=sys.stderr)
    if not no_browser:
        import webbrowser

        webbrowser.open(url)
    result = server.wait(timeout=timeout)
    print(json.dumps(result.__dict__, indent=2), file=sys.stderr)
    return 0 if result.success else 1


def _cmd_status(settings: Settings, offline: bool) -> int:
    app = RSHubMCPApp(settings)
    payload: dict[str, object] = {
        "public_url": settings.public_url,
        "auth": app.auth_status(verify_remote=not offline),
        "bundle_source": str(settings.contract_dir) if settings.contract_dir else (settings.bundle_url or "unconfigured"),
    }
    try:
        payload["models"] = app.list_models(max_privilege_level=None, ready_only=False)["count"]
    except Exception as exc:
        payload["models_error"] = str(exc)
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_logout(settings: Settings) -> int:
    store = TokenStore(settings.token_path, settings.token_env)
    store.clear()
    print(f"Removed local token file at {store.path}")
    return 0


def _cmd_confirm(settings: Settings, draft_id: str, revision: Optional[str], yes: bool, force_update: str) -> int:
    app = RSHubMCPApp(settings)
    draft = app.drafts.get(draft_id)
    effective_rev = revision or draft["revision"]
    if effective_rev != draft["revision"]:
        print(f"Error: revision mismatch (draft has {draft['revision']})", file=sys.stderr)
        return 1

    preview = {
        "draft_id": draft["draft_id"],
        "project_name": draft["project_name"],
        "task_name": draft["task_name"],
        "model_id": draft["model_id"],
        "state": draft["state"],
        "model_credits": draft.get("model_credits", draft.get("required_credits", 0)),
        "effective_charge": draft.get("effective_charge", 0),
        "task_data": draft.get("task_data"),
        "changes": draft.get("changes") or [],
        "warnings": draft.get("warnings") or [],
    }
    print(json.dumps(preview, indent=2))

    approved = yes
    if not approved:
        answer = input("Submit this simulation job to RSHub? [y/N]: ").strip().lower()
        approved = answer in {"y", "yes"}

    result = app.confirm_and_submit_task(
        draft_id=draft_id,
        revision=effective_rev,
        user_confirmed=approved,
        confirmation_decision="cli_approved" if approved else "cli_cancelled",
        force_update_flag=force_update,
    )
    print(json.dumps(result, indent=2))
    return 0 if result.get("submitted") else 1


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="rshub-mcp", description="RSHub MCP server and CLI")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="Run the stdio MCP server (default)")

    login_p = sub.add_parser("login", help="Open local browser login and save permanent RSHub token")
    login_p.add_argument("--no-browser", action="store_true", help="Print URL without opening browser")
    login_p.add_argument("--timeout", type=float, default=300.0, help="Login timeout in seconds")

    status_p = sub.add_parser("status", help="Inspect token, credits, and contract bundle status")
    status_p.add_argument("--offline", action="store_true", help="Skip remote credit verification")

    confirm_p = sub.add_parser("confirm", help="Review and confirm a pending simulation draft in terminal")
    confirm_p.add_argument("draft_id", help="Pending draft UUID from prepare_task_draft")
    confirm_p.add_argument("--revision", default=None, help="Expected draft revision digest")
    confirm_p.add_argument("--yes", action="store_true", help="Skip interactive [y/N] prompt")
    confirm_p.add_argument("--force-update", default="0", choices=["0", "1"], help="Overwrite existing task name")

    sub.add_parser("logout", help="Delete the locally stored ~/.rshub/token file")

    args = parser.parse_args(argv)
    settings = Settings.from_env()

    try:
        if args.command in (None, "serve"):
            return _cmd_serve()
        if args.command == "login":
            return _cmd_login(settings, no_browser=args.no_browser, timeout=args.timeout)
        if args.command == "status":
            return _cmd_status(settings, offline=args.offline)
        if args.command == "confirm":
            return _cmd_confirm(
                settings,
                draft_id=args.draft_id,
                revision=args.revision,
                yes=args.yes,
                force_update=args.force_update,
            )
        if args.command == "logout":
            return _cmd_logout(settings)
    except (AuthError, ContractError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
