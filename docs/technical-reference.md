# RSHub-mcp Technical Reference

This document contains architecture, MCP client configuration, environment variables, CLI commands, and local development details for developers and coding agents. For first-time user onboarding, see [README.md](../README.md).

## Architecture & Design

- **Execution via `rshub` PyPI:** Wraps `rshub>=0.4.0` with an isolated transport (stdout-safe for MCP `stdio`, never prints tokens, no direct coupling to `RSHub-core` internals).
- **Contract-agnostic (`bundle_version: 1`):** Ships a compiled default bundle inside `src/rshub_mcp/bundle/`, with optional overrides via `RSHUB_CONTRACT_DIR` (local directory) or `RSHUB_BUNDLE_URL` (remote static bundle with local disk cache). When `RSHub-agent`'s internal contract structure changes, update only `scripts/export_from_rshub_agent.py` and re-export.
- **Simple Auth:** Uses a permanent RSHub API token saved in `~/.rshub/token` (`0600`) or `RSHUB_TOKEN`. Login opens a local `127.0.0.1` browser form; password and token fields are masked. GitHub/Google currently use a manual token handoff because the RSHub website does not yet return an OAuth code to the local MCP callback. Never paste a token into chat.
- **Guarded Submission:** `prepare_task_draft` stores an internal record and returns one formal draft for the user. The host must show that draft, allow revisions, and wait for a separate chat approval of the latest revision. After approval, `confirm_and_submit_task` checks the model-required balance in every billing mode and blocks on a shortfall, then submits without another prompt. Model credit cost and effective charge are reported separately.
- **Credits:** Debit is off by default (`RSHUB_MCP_CHARGE_CREDITS=0`), but the required balance is still checked before every approved submission. Set `RSHUB_MCP_CHARGE_CREDITS=1` to deduct the per-model cost after successful submission. Cost comes from `manifest.json`.
- **Parameter Provenance:** Formal drafts mark values as `user`, `contract_default`, or `model_derived`; normalized values retain their original input and normalization details.
- **Outputs:** Returns 16-significant-digit structured summaries and saves `.h5`/`.mat`/`.json` files locally (no `plot_results` tool — your AI client/Python plots locally).

## MCP Client Configuration

### Default (Zero Environment Variables)

Because `RSHUB_PUBLIC_URL` (`https://rshub.zju.edu.cn`) and the compiled contract bundle (`src/rshub_mcp/bundle/`) are built in, standard MCP registration needs no `env` block:

```json
{
  "mcpServers": {
    "rshub": {
      "command": "/absolute/path/to/.venv/bin/rshub-mcp"
    }
  }
}
```

*(If installed globally or via `uvx`, `"command": "rshub-mcp"` or `"command": "uvx", "args": ["rshub-mcp"]` works as well.)*

### Custom / Local Development Override

```json
{
  "mcpServers": {
    "rshub": {
      "command": "/absolute/path/to/RSHub-mcp/.venv/bin/rshub-mcp",
      "env": {
        "RSHUB_PUBLIC_URL": "https://rshub.zju.edu.cn",
        "RSHUB_CONTRACT_DIR": "/absolute/path/to/bundle-out",
        "RSHUB_MCP_CHARGE_CREDITS": "0"
      }
    }
  }
}
```

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `RSHUB_PUBLIC_URL` | `https://rshub.zju.edu.cn` | Base URL for RSHub & `/users/*` APIs |
| `RSHUB_TOKEN` | *(unset)* | Optional direct token override (otherwise reads `~/.rshub/token`) |
| `RSHUB_TOKEN_PATH` | `~/.rshub/token` | Local file storing the permanent token (`0600`) |
| `RSHUB_CONTRACT_DIR` | *(unset)* | Local `bundle_version: 1` directory override (takes precedence over URL and built-in bundle) |
| `RSHUB_BUNDLE_URL` | *(unset)* | Remote base URL hosting `manifest.json`, `contracts/*.json`, `docs/*` |
| `RSHUB_CACHE_DIR` | `~/.rshub/cache/bundle-v1` | Disk cache for downloaded remote static bundles |
| `RSHUB_BUNDLE_TTL_SECONDS` | `3600` | Cache refresh interval for remote static bundle |
| `RSHUB_DRAFT_DB` | `~/.rshub/drafts.sqlite3` | Local SQLite store for two-step task drafts |
| `RSHUB_OUTPUT_DIR` | `~/.rshub/outputs` | Default directory for saving downloaded `.h5`/`.mat` files |
| `RSHUB_ALLOWED_OUTPUT_DIRS` | *(unset)* | Extra `:`-separated directories where `get_task_result` may write (in addition to `RSHUB_OUTPUT_DIR` and current workspace `cwd`) |
| `RSHUB_CONFIRM_TIMEOUT_SECONDS` | `300` | Timeout for the optional local browser confirmation utility |
| `RSHUB_MCP_CHARGE_CREDITS` | `0` | `0` during development; set `1` in prod to check & charge credits |
| `RSHUB_MCP_DEFAULT_CREDITS` | `1` | Fallback credit cost if a model entry omits `credits` |

## CLI Commands

- `rshub-mcp` / `rshub-mcp serve` — run the stdio MCP server
- `rshub-mcp login` — open the local `127.0.0.1` login form and save `~/.rshub/token`
- `rshub-mcp status` — check token, credits, and static bundle status
- `rshub-mcp confirm <draft_id>` — review and confirm a pending draft interactively in terminal
- `rshub-mcp logout` — delete `~/.rshub/token`

## MCP Tools

- **Auth:** `rshub_auth_status`, `rshub_login` (raw tokens are not accepted as MCP tool arguments)
- **Discovery & Docs:** `list_models`, `get_model_contract`, `search_model_docs`
- **Guarded Submission:** `prepare_task_draft`, `confirm_and_submit_task`
- **Jobs & Outputs:** `check_task_status`, `read_task_parameters`, `list_task_files`, `get_task_result`, `get_task_error`

## Local Development & Tests

```bash
# Install in development mode
pip install -e ".[dev]"

# Re-export the compiled bundle from RSHub-agent + rshub docs
python scripts/export_from_rshub_agent.py \
  --agent-dir ../RSHub-agent \
  --docs-dir ../rshub/docs \
  --output ./src/rshub_mcp/bundle

# Run unit tests
python3 -m unittest discover -s tests -v
# or with pytest installed:
pytest
```
