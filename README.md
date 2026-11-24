# RSHub-mcp

Local `stdio` Model Context Protocol (MCP) server for [RSHub](https://rshub.zju.edu.cn). Connect your AI client (**Antigravity, Codex, Claude Desktop, or Cursor**) to RSHub and run validated microwave scattering simulations in ~5 minutes.

---

## Quickstart (First-Time Users & Testers)

### 1. Install & Add RSHub-MCP (One Prompt for Your Code Agent)

Paste this prompt into **Antigravity, Codex, Claude Desktop, or Cursor**—your agent will install the package from GitHub and register the MCP server automatically:

```text
Install RSHub-MCP from https://github.com/zjuiEMLab/RSHub-mcp (minimal package requirements only) and register `rshub` as an MCP server in this client (merge into the existing config without overwriting other servers).
Reload or tell me if I need to restart so the `rshub` MCP tools are available. Do not log in yet.
```

> **Zero env vars needed:** The RSHub URL (`https://rshub.zju.edu.cn`) and compiled model contract bundle are built into `rshub-mcp` by default.

<details>
<summary>Manual MCP JSON config (optional)</summary>

```json
{
  "mcpServers": {
    "rshub": {
      "command": "rshub-mcp"
    }
  }
}
```

</details>

### 2. Register or Log In Safely (One-Time Auth)

No RSHub account yet? You can register for free during login (or at [rshub.zju.edu.cn](https://rshub.zju.edu.cn)). Send this prompt to your AI client (calls `rshub_login`):

```text
Log in to RSHub.
```

- A local `http://127.0.0.1:<port>/login` form opens in your browser (or run `rshub-mcp login` directly in your terminal).
- Register a new account or sign in with your RSHub username/password (if using GitHub/Google login, copy your personal token from RSHub and paste it into the masked token field on the local form).
- Your permanent token is saved locally at `~/.rshub/token` (`0600` permissions).

> **Security Rule:** Never paste your password or RSHub API token into chat. Always use the local `127.0.0.1` login form.

### 3. Verify Connection & Available Models

Send this prompt to your AI client:

```text
Check my RSHub auth status and list available models.
```

**Expected result:** Calls `rshub_auth_status` and `list_models`, confirming `authenticated: true`, your remaining credits, and 5 ready models (`dmrt_bic-v1`, `dmrt_qms`, `dmrt_tri/python`, `nmm3d-vie-dda/v1`, `vprt/python`).

### 4. Run a Sample Simulation (Guarded Two-Step Flow)

Paste this real 4-layer wet snowpack test prompt into chat:

```text
Submit the following job: The simulations assumed a four-layer snowpack, and brightness temperatures were simulated using DMRT-TRI. For the four layers, respectively, the snow densities were 0.30, 0.40, 0.22, and 0.20 g/cm³; water contents were 2%, 15%, 0%, and 0%; snow temperatures were 274, 273.15, 273.15, and 273.15 K; layer thicknesses were 0.04, 0.01, 0.10, and 0.10 m; the wetness represented by water droplets were 0%, 100%, 0%, and 0%; the kc parameters were 16,000, 10,000, 10,000, and 5,000; and the corresponding particle parameters b were 0.6, 2.0, 1.2, and 1.2. The simulations were conducted at 37 GHz over incidence angles ranging from 10° to 70°. The ground boundary conditions were a surface temperature of 273.15 K, soil moisture of 0.2, and clay content of 0.3. The QH model was used with roughness parameters Q=1 and H=10.
```

- **Inspect the Formal Draft first** (no job is submitted yet!): verify `depth` was converted from m to cm (`[4, 1, 10, 10]`), droplet share was mapped to `film = [100, 0, 0, 0]`, and credit cost is shown clearly.
- Request any edits if needed (e.g., angle step size or task name), then reply `submit` to approve.

### 5. Check Status & Retrieve / Plot Results

After submission, use two short follow-up prompts:

```text
check status
```

```text
Retrieve the brightness temperature results and plot them against incidence angle.
```

Outputs (`TB_fGHz37.h5` and `summary.json`) are saved locally under `~/.rshub/outputs/<project>/<task>/`.

### Verification Checklist

- [ ] RSHub-MCP installs from GitHub with minimal packages and registers without overwriting other MCP servers.
- [ ] Login opens the local browser form (supports new registration or existing sign-in) and saves the token without exposing credentials in chat.
- [ ] `rshub_auth_status` and `list_models` return valid credits and 5 ready models.
- [ ] `prepare_task_draft` pauses for explicit chat approval and flags unit/parameter conversions.
- [ ] `confirm_and_submit_task` submits only after approval and reports billing status.
- [ ] `check_task_status` reaches `completed` and `get_task_result` downloads local `.h5` + `summary.json`.

### Quick Troubleshooting

| Issue | Fix |
| --- | --- |
| Browser didn't open during login | Copy the printed `http://127.0.0.1:<port>/login?nonce=...` URL into your browser manually. |
| Using GitHub / Google OAuth | Copy your personal token from [rshub.zju.edu.cn](https://rshub.zju.edu.cn) and paste it into the local `127.0.0.1` form's token field (never in chat). |
| `TB_fGHz37.0.h5` not found | Ask the agent to run `list_task_files` first and pass the exact filename (e.g., `TB_fGHz37.h5`). |
| Local plotting says no `matplotlib` | Install `matplotlib` in your Python environment, or ask the agent to render a standalone SVG/HTML chart. |

---

*For architecture, MCP client configuration overrides, environment variables, CLI commands, and local development, see [docs/technical-reference.md](docs/technical-reference.md) (and [AGENTS.md](AGENTS.md) for coding-agent setup instructions).*
