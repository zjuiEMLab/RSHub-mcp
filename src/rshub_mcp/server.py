"""RSHub MCP application service and FastMCP server wiring."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Callable, Optional

from .auth import (
    AuthError,
    LocalBrowserLoginServer,
    TokenStore,
    UserManagementClient,
    mask_token,
)
from .config import Settings
from .contracts import ContractError, ContractProvider, StaticBundleContractProvider
from .drafts import DraftStore
from .executor import ExecutionError, RSHubExecutor

# Module-level imports so typing.get_type_hints() always resolves tool signatures
# when FastMCP inspects them under MCP Python SDK 1.x.
try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # pragma: no cover - allows stdlib-only unit tests without mcp installed
    FastMCP = None  # type: ignore[misc, assignment]

try:
    from mcp.types import ToolAnnotations
except ImportError:  # pragma: no cover
    ToolAnnotations = None  # type: ignore[misc, assignment]

class RSHubMCPApp:
    """Testable core tool handlers decoupled from MCP transport details."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        token_store: Optional[TokenStore] = None,
        um_client: Optional[UserManagementClient] = None,
        contracts: Optional[ContractProvider] = None,
        drafts: Optional[DraftStore] = None,
        executor: Optional[RSHubExecutor] = None,
    ):
        self.settings = settings or Settings.from_env()
        self.token_store = token_store or TokenStore(self.settings.token_path, self.settings.token_env)
        self.um_client = um_client or UserManagementClient(self.settings)
        self.contracts: ContractProvider = contracts or StaticBundleContractProvider(self.settings)
        self.drafts = drafts or DraftStore(self.settings.draft_db_path, self.settings.draft_ttl_seconds)
        self.executor = executor or RSHubExecutor(self.settings)

    # ------------------------------------------------------------------
    # Authentication & Account
    # ------------------------------------------------------------------
    def auth_status(self, *, verify_remote: bool = True) -> dict[str, Any]:
        token, source = self.token_store.load()
        if not token:
            return {
                "authenticated": False,
                "source": "none",
                "token_path": str(self.token_store.path),
                "charge_credits_enabled": self.settings.charge_credits,
                "next_step": "Call `rshub_login` to open the local browser handoff. Never paste a permanent token into chat.",
            }
        info: dict[str, Any] = {
            "authenticated": True,
            "source": source,
            "token_path": str(self.token_store.path),
            "token_preview": mask_token(token),
            "charge_credits_enabled": self.settings.charge_credits,
        }
        if verify_remote:
            try:
                check = self.um_client.check_credits(token, required_credits=0)
                info["token_valid"] = check.ok
                info["remaining_credits"] = check.remaining_credits
                if not check.ok:
                    info["warning"] = check.message
            except AuthError as exc:
                info["token_valid"] = False
                info["warning"] = str(exc)
        return info

    def login_browser(self, *, open_browser: bool = True, timeout_seconds: Optional[float] = None) -> dict[str, Any]:
        server = LocalBrowserLoginServer(self.settings, self.token_store, self.um_client)
        result = server.run_interactive(open_browser=open_browser, timeout=timeout_seconds)
        return {
            "success": result.success,
            "method": result.method,
            "token_path": result.token_path,
            "username": result.username,
            "remaining_credits": result.remaining_credits,
            "message": result.message,
        }

    def configure_token(self, token: str, *, verify: bool = True) -> dict[str, Any]:
        cleaned = token.strip()
        if not cleaned:
            raise AuthError("Token cannot be empty.")
        remaining_credits: Optional[int] = None
        if verify:
            check = self.um_client.check_credits(cleaned, required_credits=0)
            if not check.ok:
                raise AuthError(f"Token rejected by RSHub User-management: {check.message}")
            remaining_credits = check.remaining_credits
        saved_path = self.token_store.save(cleaned)
        return {
            "success": True,
            "token_path": str(saved_path),
            "token_preview": mask_token(cleaned),
            "remaining_credits": remaining_credits,
            "message": "Permanent RSHub API token saved locally.",
        }

    # ------------------------------------------------------------------
    # Discovery & Knowledge (ContractProvider)
    # ------------------------------------------------------------------
    def list_models(
        self,
        *,
        max_privilege_level: Optional[int] = 0,
        ready_only: bool = True,
    ) -> dict[str, Any]:
        models = self.contracts.list_models(
            max_privilege_level=max_privilege_level,
            ready_only=ready_only,
        )
        enriched = []
        for m in models:
            item = m.to_dict()
            item["model_credits"] = item["credits"]
            item["effective_charge"] = item["credits"] if self.settings.charge_credits else 0
            item["effective_credits"] = item["effective_charge"]
            enriched.append(item)
        return {
            "count": len(enriched),
            "charge_credits_enabled": self.settings.charge_credits,
            "models": enriched,
        }

    def get_model_contract(self, model_id: str) -> dict[str, Any]:
        contract = dict(self.contracts.get_contract(model_id))
        model_credits = int(contract.get("credits", self.settings.default_model_credits))
        contract["model_credits"] = model_credits
        contract["effective_charge"] = model_credits if self.settings.charge_credits else 0
        contract["effective_credits"] = contract["effective_charge"]
        contract["charge_credits_enabled"] = self.settings.charge_credits
        contract["default_filling_policy"] = (
            "Parameters omitted by the user are automatically filled from `defaults` (and resized to match "
            "the user's layer count for layered fields) during prepare_task_draft. Always present each variable "
            "using its short human-readable label from `parameter_labels`, marking `user`, `contract_default`, "
            "or `model_derived` provenance."
        )
        return contract

    def search_model_docs(
        self,
        query: str = "",
        *,
        model_id: Optional[str] = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        matches = self.contracts.search_docs(query, model_id=model_id, limit=limit)
        return {"count": len(matches), "results": matches}

    def get_model_doc(self, doc_id_or_path: str) -> dict[str, Any]:
        return self.contracts.get_doc(doc_id_or_path)

    # ------------------------------------------------------------------
    # Guarded Submission (prepare -> separate chat approval -> MCP confirmation)
    # ------------------------------------------------------------------
    def prepare_task_draft(
        self,
        *,
        project_name: str,
        task_name: str,
        model_id: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        validation = self.contracts.validate_and_normalize(model_id, params)
        if not validation.valid:
            return {
                "prepared": False,
                "requires_confirmation": False,
                "validation": validation.to_dict(),
                "message": "Parameter validation failed. Fix the listed errors and call prepare_task_draft again.",
            }

        effective_credits = validation.required_credits if self.settings.charge_credits else 0
        credit_preview: dict[str, Any] = {
            "charge_credits_enabled": self.settings.charge_credits,
            "model_credits": validation.required_credits,
            "effective_charge": effective_credits,
            "balance_check_timing": "after_chat_approval",
        }

        token, _ = self.token_store.load()
        if not token:
            credit_preview["auth_warning"] = (
                "Not logged in yet. Run `rshub_login` before submission; never provide a token in chat."
            )

        body = {
            "task_data": validation.canonical_params,
            "contract_revision": validation.contract_revision,
            "changes": validation.changes,
            "warnings": validation.warnings,
            "units": validation.units,
            "defaults_applied": validation.defaults_applied,
            "parameter_labels": validation.parameter_labels,
            "parameter_summary": validation.parameter_summary,
            "required_credits": validation.required_credits,
            "model_credits": validation.required_credits,
            "effective_charge": effective_credits,
        }
        draft = self.drafts.create(
            project_name=project_name,
            task_name=task_name,
            model_id=validation.model_id,
            body=body,
        )
        return {
            "prepared": True,
            "requires_confirmation": True,
            "draft": draft,
            "credits": credit_preview,
            "next_step": (
                "Present one complete formal draft to the user (do not show a separate pending draft), with each "
                "variable's short label and code name, value/unit, source (user, contract_default, or model_derived), "
                "original input for conversions, warnings, model credits, and effective charge. Users may revise it; "
                "show the full newest revision each time. Ask whether to submit this exact revision and wait for a "
                "separate explicit chat reply. Only after approval, call confirm_and_submit_task. It checks the model "
                "credit requirement in every billing mode, blocks an insufficient balance, and submits without another prompt."
            ),
        }

    def confirm_and_submit_task(
        self,
        *,
        draft_id: str,
        revision: str,
        user_confirmed: bool = False,
        confirmation_decision: Optional[str] = None,
        confirmation_message: Optional[str] = None,
        cancel_on_reject: bool = True,
        force_update_flag: str = "0",
    ) -> dict[str, Any]:
        if not user_confirmed:
            if cancel_on_reject:
                cancelled = self.drafts.cancel(draft_id)
                return {
                    "submitted": False,
                    "cancelled": True,
                    "decision": confirmation_decision or "not_confirmed",
                    "draft": cancelled,
                    "message": confirmation_message or "Draft cancelled because user did not confirm submission.",
                }
            pending = self.drafts.get(draft_id)
            return {
                "submitted": False,
                "cancelled": False,
                "decision": confirmation_decision or "confirmation_required",
                "draft": pending,
                "message": confirmation_message
                or f"Submission blocked (fail-closed). Confirm manually: rshub-mcp confirm {draft_id} --revision {revision}",
            }

        token = self.token_store.require()
        draft = self.drafts.get(draft_id)
        if draft["revision"] != revision:
            raise ContractError("STALE_DRAFT", "Draft revision does not match; review the latest draft.")
        if draft["state"] in ("submitted", "submitting", "uncertain", "failed"):
            return {
                "submitted": draft["state"] == "submitted",
                "idempotent_replay": True,
                "draft": draft,
            }

        # Re-validate against live bundle to ensure contract did not drift before submission.
        recheck = self.contracts.validate_and_normalize(draft["model_id"], draft["task_data"])
        if not recheck.valid or recheck.contract_revision != draft["contract_revision"]:
            raise ContractError(
                "STALE_CONTRACT",
                "Model contract changed since this draft was prepared. Call prepare_task_draft again.",
            )

        model_credits = int(draft.get("model_credits", draft.get("required_credits", 0)))
        charge_amount = model_credits if self.settings.charge_credits else 0
        check = self.um_client.check_credits(token, required_credits=model_credits)
        if not check.ok:
            raise AuthError(
                f"Model requires {model_credits} credits; available {check.remaining_credits}: {check.message}"
            )

        claimed, active_draft = self.drafts.claim(draft_id, revision)
        if not claimed:
            return {
                "submitted": active_draft["state"] == "submitted",
                "idempotent_replay": True,
                "draft": active_draft,
            }

        try:
            submit_result = self.executor.submit_task(
                token=token,
                project_name=active_draft["project_name"],
                task_name=active_draft["task_name"],
                task_data=active_draft["task_data"],
                force_update_flag=force_update_flag,
            )
        except Exception as exc:
            uncertain = {
                "success": False,
                "uncertain": True,
                "error": f"Submission outcome uncertain: {exc}",
            }
            finished = self.drafts.finish(draft_id, "uncertain", uncertain)
            return {"submitted": False, "draft": finished, "result": uncertain}

        state = "submitted" if submit_result.get("success") else "failed"
        if state == "submitted":
            submit_result["model_credits"] = model_credits
            submit_result["effective_charge"] = charge_amount
            submit_result["billing_status"] = "pending" if charge_amount > 0 else "no_debit"
        finished = self.drafts.finish(draft_id, state, submit_result)

        if state == "submitted" and charge_amount > 0:
            try:
                charge = self.um_client.deduct_credits(token, charge_amount)
                submit_result["billing_status"] = "charged" if charge.ok else "needs_reconciliation"
                submit_result["remaining_credits"] = charge.remaining_credits
            except Exception:
                submit_result["billing_status"] = "needs_reconciliation"
            finished = self.drafts.finish(draft_id, state, submit_result)

        return {
            "submitted": state == "submitted",
            "draft": finished,
            "result": submit_result,
        }

    # ------------------------------------------------------------------
    # Jobs & Outputs (via rshub PyPI SDK)
    # ------------------------------------------------------------------
    def check_task_status(self, *, project_name: str, task_name: str) -> dict[str, Any]:
        token = self.token_store.require()
        return self.executor.check_status(token=token, project_name=project_name, task_name=task_name)

    def read_task_parameters(
        self,
        *,
        project_name: str,
        task_name: str,
        scenario_flag: str = "snow",
        algorithm: str = "tri",
        output_var: str = "tb",
    ) -> dict[str, Any]:
        token = self.token_store.require()
        params = self.executor.read_parameters(
            token=token,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )
        return {"project_name": project_name, "task_name": task_name, "parameters": params}

    def list_task_files(
        self,
        *,
        project_name: str,
        task_name: str,
        scenario_flag: str,
        algorithm: str,
        output_var: str,
    ) -> dict[str, Any]:
        token = self.token_store.require()
        files = self.executor.list_files(
            token=token,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )
        return {"project_name": project_name, "task_name": task_name, "files": files}

    def get_task_result(
        self,
        *,
        project_name: str,
        task_name: str,
        scenario_flag: Optional[str] = None,
        algorithm: Optional[str] = None,
        output_var: Optional[str] = None,
        filename: Optional[str] = None,
        fGHz: Optional[float] = None,
        inc_ang: Optional[float] = None,
        variables: Optional[str] = None,
        save_local: bool = True,
        output_dir: Optional[str] = None,
    ) -> dict[str, Any]:
        token = self.token_store.require()
        out_path = Path(output_dir) if output_dir else None
        return self.executor.download_and_summarize(
            token=token,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
            filename=filename,
            fGHz=fGHz,
            inc_ang=inc_ang,
            variables=variables,
            save_local=save_local,
            output_dir=out_path,
        )

    def get_task_error(
        self,
        *,
        project_name: str,
        task_name: str,
        scenario_flag: str = "snow",
        algorithm: str = "tri",
        output_var: str = "tb",
    ) -> dict[str, Any]:
        token = self.token_store.require()
        error_text = self.executor.get_error_message(
            token=token,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )
        return {"project_name": project_name, "task_name": task_name, "error_message": error_text}


def _safe_call(fn: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except ContractError as exc:
        return {"error": exc.code, "message": exc.message, "details": exc.details}
    except (AuthError, ExecutionError) as exc:
        return {"error": type(exc).__name__, "message": str(exc)}


def create_mcp_server(
    app: Optional[RSHubMCPApp] = None,
    *,
    mcp_factory: Optional[Callable[..., Any]] = None,
) -> Any:
    """Create and configure the FastMCP stdio server."""
    factory = mcp_factory or FastMCP
    if factory is None:
        raise RuntimeError(
            "MCP Python SDK 1.x (`mcp>=1.10.0,<2.0.0`) is required to run the MCP server. "
            "Install with: pip install 'mcp>=1.10.0,<2.0.0'"
        )

    service = app or RSHubMCPApp()
    mcp = factory(
        "rshub",
        instructions=(
            "Use this RSHub MCP only for RSHub-specific account, model, documentation, job, status, and result work; general coding and unrelated analysis belong to the host agent. "
            "At the start of RSHub work call rshub_auth_status, which needs no credentials when no token is saved. If unauthenticated, ask whether the user is new or returning and use the official RSHub page/local browser handoff. Never collect passwords or tokens in chat. "
            "Always call list_models and get_model_contract before preparing a task. "
            "For parameters not provided by the user, call prepare_task_draft so contract defaults are auto-filled "
            "(including matching the user's layer count) instead of blocking the user with cryptic variable names. "
            "Show one complete formal draft with parameter labels, values, units, user/contract_default/model_derived sources, "
            "original inputs for conversions, warnings, model cost, and effective charge; do not show a separate pending draft. "
            "Users may revise the formal draft; show the full newest revision each time. Wait for explicit chat approval of that exact revision. "
            "After approval, confirm_and_submit_task checks the model-required credits regardless of billing mode and blocks insufficient balances, "
            "then submits without another prompt. GitHub/Google currently use a local token handoff until RSHub supports a secure callback."
        ),
    )

    confirm_tool_kwargs: dict[str, Any] = {}
    if ToolAnnotations is not None:
        confirm_tool_kwargs["annotations"] = ToolAnnotations(
            destructiveHint=True,
            openWorldHint=True,
        )

    # ---- Auth tools ----
    @mcp.tool()
    def rshub_auth_status(verify_remote: bool = True) -> dict[str, Any]:
        """Check whether an RSHub permanent API token is configured and inspect credit balance."""
        return _safe_call(service.auth_status, verify_remote=verify_remote)

    @mcp.tool()
    async def rshub_login(open_browser: bool = True, timeout_seconds: int = 300) -> dict[str, Any]:
        """Open a local 127.0.0.1 browser login form to sign into RSHub and store the permanent token locally."""
        return await asyncio.to_thread(
            _safe_call,
            service.login_browser,
            open_browser=open_browser,
            timeout_seconds=float(timeout_seconds),
        )

    # ---- Discovery & knowledge tools ----
    @mcp.tool()
    def list_models(max_privilege_level: int = 0, ready_only: bool = True) -> dict[str, Any]:
        """List available RSHub models, routes, runtime tiers, and per-model credit costs."""
        return _safe_call(
            service.list_models,
            max_privilege_level=max_privilege_level,
            ready_only=ready_only,
        )

    @mcp.tool()
    def get_model_contract(model_id: str) -> dict[str, Any]:
        """Get strict JSON Schema, units, bounds, defaults, and layer rules for a model_id."""
        return _safe_call(service.get_model_contract, model_id)

    @mcp.tool()
    def search_model_docs(query: str = "", model_id: Optional[str] = None, limit: int = 5) -> dict[str, Any]:
        """Search bundled RSHub model guides, physics documentation, and FAQs."""
        return _safe_call(service.search_model_docs, query, model_id=model_id, limit=limit)

    # ---- Guarded submission tools ----
    @mcp.tool()
    def prepare_task_draft(
        project_name: str,
        task_name: str,
        model_id: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Prepare one formal draft for user review without launching Slurm. Show the complete draft, allow revisions, and wait for explicit chat approval of the latest revision before submission."""
        return _safe_call(
            service.prepare_task_draft,
            project_name=project_name,
            task_name=task_name,
            model_id=model_id,
            params=params,
        )

    @mcp.tool(**confirm_tool_kwargs)
    async def confirm_and_submit_task(
        draft_id: str,
        revision: str,
        force_update_flag: str = "0",
    ) -> dict[str, Any]:
        """Call only after separate explicit chat approval of this exact draft; this call submits immediately without another prompt."""
        try:
            draft = service.drafts.get(draft_id)
        except ContractError as exc:
            return {"error": exc.code, "message": exc.message, "details": exc.details}

        if draft["revision"] != revision:
            return {
                "error": "STALE_DRAFT",
                "message": "Draft revision does not match; review the latest draft before confirming.",
            }
        if draft["state"] in ("submitted", "submitting", "uncertain", "failed"):
            return {
                "submitted": draft["state"] == "submitted",
                "idempotent_replay": True,
                "draft": draft,
            }

        return await asyncio.to_thread(
            _safe_call,
            service.confirm_and_submit_task,
            draft_id=draft_id,
            revision=revision,
            user_confirmed=True,
            confirmation_decision="host_called_after_chat_approval",
            confirmation_message="MCP submission tool invoked after explicit chat approval.",
            force_update_flag=force_update_flag,
        )

    # ---- Job & output tools ----
    @mcp.tool()
    def check_task_status(project_name: str, task_name: str) -> dict[str, Any]:
        """Check the current Slurm job status (in queue, running, completed, failed) for a task."""
        return _safe_call(service.check_task_status, project_name=project_name, task_name=task_name)

    @mcp.tool()
    def read_task_parameters(
        project_name: str,
        task_name: str,
        scenario_flag: str = "snow",
        algorithm: str = "tri",
        output_var: str = "tb",
    ) -> dict[str, Any]:
        """Read the parameters.json stored for a submitted RSHub task."""
        return _safe_call(
            service.read_task_parameters,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )

    @mcp.tool()
    def list_task_files(
        project_name: str,
        task_name: str,
        scenario_flag: str,
        algorithm: str,
        output_var: str,
    ) -> dict[str, Any]:
        """List available output files for a completed RSHub task."""
        return _safe_call(
            service.list_task_files,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )

    @mcp.tool()
    def get_task_result(
        project_name: str,
        task_name: str,
        scenario_flag: Optional[str] = None,
        algorithm: Optional[str] = None,
        output_var: Optional[str] = None,
        filename: Optional[str] = None,
        fGHz: Optional[float] = None,
        inc_ang: Optional[float] = None,
        variables: Optional[str] = None,
        save_local: bool = True,
        output_dir: Optional[str] = None,
    ) -> dict[str, Any]:
        """Download simulation outputs locally (.h5/.mat/.csv) and return a 16-significant-digit summary."""
        return _safe_call(
            service.get_task_result,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
            filename=filename,
            fGHz=fGHz,
            inc_ang=inc_ang,
            variables=variables,
            save_local=save_local,
            output_dir=output_dir,
        )

    @mcp.tool()
    def get_task_error(
        project_name: str,
        task_name: str,
        scenario_flag: str = "snow",
        algorithm: str = "tri",
        output_var: str = "tb",
    ) -> dict[str, Any]:
        """Retrieve Job/error.txt diagnostics for a failed RSHub simulation."""
        return _safe_call(
            service.get_task_error,
            project_name=project_name,
            task_name=task_name,
            scenario_flag=scenario_flag,
            algorithm=algorithm,
            output_var=output_var,
        )

    # ---- MCP Resources ----
    @mcp.resource("rshub://models")
    def models_resource() -> str:
        return json.dumps(service.list_models(max_privilege_level=None, ready_only=False), indent=2)

    @mcp.resource("rshub://contracts/{model_id}")
    def contract_resource(model_id: str) -> str:
        return json.dumps(service.get_model_contract(model_id), indent=2)

    @mcp.resource("rshub://docs/{doc_id}")
    def doc_resource(doc_id: str) -> str:
        doc = service.get_model_doc(doc_id)
        return str(doc.get("content") or "")

    # ---- MCP Prompts ----
    @mcp.prompt()
    def setup_simulation(goal: str) -> str:
        return (
            f"The user wants to run an RSHub simulation: {goal}\n\n"
            "Follow this workflow strictly:\n"
            "1. Call list_models() and get_model_contract(model_id) before constructing parameters.\n"
            "2. Check search_model_docs() for layer ordering (top-down for snow vs bottom-up for NMM3D soil) and surface model conventions.\n"
            "3. Pass the parameters the user provided to prepare_task_draft(...); omitted parameters with contract defaults will be filled automatically (adapted to the user's layer count).\n"
            "4. Present one complete formal draft with labels, code names, values, units, source (user, contract_default, model_derived), original inputs for conversions, warnings, model cost, and effective charge. Do not show a separate pending draft.\n"
            "5. Ask whether to submit this exact draft and wait for a separate explicit user reply; preparing, displaying, or initially requesting confirmation is not approval.\n"
            "6. Only after that reply, call confirm_and_submit_task(draft_id, revision); it checks model-required credits in all billing modes, blocks if insufficient, then submits without another prompt."
        )

    @mcp.prompt()
    def analyze_simulation_results(project_name: str, task_name: str) -> str:
        return (
            f"Inspect RSHub simulation '{project_name}/{task_name}':\n"
            "1. Call check_task_status first. If failed, call get_task_error.\n"
            "2. If completed, call read_task_parameters and get_task_result(save_local=True).\n"
            "3. Summarize key outputs with units and offer to plot locally from the saved files if requested."
        )

    return mcp
