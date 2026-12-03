---
name: mcporter-migrate
description: Migrate a repository's .junie/mcp/mcp.json into .junie/mcporter.json, remove .junie/mcp/mcp.json, and generate per-server project-local skills under .junie/skills/<server>/. Use when transitioning a project from raw Junie MCP config to mcporter.
---

# Mcporter Migrate

Transition a project's `.junie/mcp/mcp.json` into `.junie/mcporter.json` and generate bundled per-server skills in one pass.

## Workflow

### 1. Inspect Existing Configs

Read `.junie/mcp/mcp.json` to see all configured `mcpServers`. Also check whether `.junie/mcporter.json` already exists so existing entries are preserved rather than overwritten.

If `.junie/mcp/mcp.json` does not exist, stop and tell the user (or check if `.junie/mcporter.json` is already set up and just needs `mcporter-sync`).

### 2. Write or Merge `.junie/mcporter.json`

Convert the `mcpServers` object from `.junie/mcp/mcp.json` into `.junie/mcporter.json`:

- Preserve each server's transport fields (`command`, `args`, `env`, `url` / `baseUrl`, `headers`, etc.).
- If `.junie/mcporter.json` already exists, merge the migrated entries into its `mcpServers` object instead of clobbering existing servers (ask before overwriting if a server name collides).
- For slow-starting stdio servers (like `npx` or heavy Python servers), consider adding `"lifecycle": "keep-alive"` so `mcporter`'s daemon keeps them warm across calls.

### 3. Validate and Authenticate

Verify the new config parses cleanly and check server connectivity:

```bash
mise exec -- mcporter --config .junie/mcporter.json config doctor
mise exec -- mcporter --config .junie/mcporter.json list --brief
```

If any server requires OAuth (`401`/`403` or auth prompt), ask the user to authenticate once:

```bash
mise exec -- mcporter --config .junie/mcporter.json auth <server>
```

### 4. Remove `.junie/mcp/mcp.json`

Once `.junie/mcporter.json` is validated, delete `.junie/mcp/mcp.json` (and remove `.junie/mcp/` if it is now empty) so Junie stops loading all MCP tool schemas into context on startup.

### 5. Generate Per-Server Skills

Follow the `mcporter-sync` skill workflow for every server in `.junie/mcporter.json` so each server gets `.junie/skills/<server>/scripts/<server>.js` (via `generate-cli --runtime node --bundle`) and `.junie/skills/<server>/SKILL.md`.
