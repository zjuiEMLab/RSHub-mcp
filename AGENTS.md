# AGENTS.md — RSHub-mcp Instructions for Coding Agents

When a user asks you to install or register `RSHub-mcp` in an MCP client (Antigravity, Codex, Claude Desktop, Cursor):

1. **Minimal install:** Install only the base package (`pip install git+https://github.com/zjuiEMLab/RSHub-mcp.git` into a dedicated virtual environment, or `uvx --from git+https://github.com/zjuiEMLab/RSHub-mcp.git rshub-mcp`). Do not install `dev` or `export` extras unless requested.
2. **Zero env vars required:** `RSHUB_PUBLIC_URL` (`https://rshub.zju.edu.cn`) and the compiled `bundle_version: 1` contracts (`src/rshub_mcp/bundle/`) are built into the package. Register `rshub` with just `"command"` (using the absolute path to the installed `rshub-mcp` binary, or `uvx`).
3. **Safe config merge:** Locate the active client's MCP config file, merge the `rshub` entry into `mcpServers` without overwriting other servers, validate the JSON/TOML, and tell the user if a reload/restart is needed.
4. **Auth security:** Never ask for or accept RSHub passwords or API tokens in chat. Authentication must go through `rshub_login` or `rshub-mcp login` (local `127.0.0.1` browser form).
5. **Full technical reference:** See [docs/technical-reference.md](docs/technical-reference.md) for architecture, environment variables, CLI commands, MCP tools, and test commands.
