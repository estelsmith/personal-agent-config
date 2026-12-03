---
name: mcporter-add
description: Add a new MCP server to .junie/mcporter.json via mcporter config add and generate its per-server project-local skill and bundled CLI under .junie/skills/<server>/. Use when onboarding a new MCP server to a repository.
---

# Mcporter Add

Add a new MCP server to `.junie/mcporter.json` and immediately generate its bundled CLI and project-local skill.

## Workflow

### 1. Gather Server Details

Determine from the user's request (or ask if missing):

- **Server name:** Short slug (for example, `linear`, `sentry`, `context7`).
- **Transport & target:**
  - HTTP / SSE: endpoint URL and any required `--header KEY=value` (supports `${VAR}` placeholders).
  - Stdio: command and arguments, plus any required `--env KEY=value`.
- **Keep-alive (optional):** For slow-starting stdio servers, plan to add `"lifecycle": "keep-alive"` to the server entry in `.junie/mcporter.json`.

### 2. Persist the Server into `.junie/mcporter.json`

Ensure `.junie/` exists, then run `mcporter config add` with `--persist .junie/mcporter.json`:

```bash
mkdir -p .junie

# HTTP / SSE server example
mise exec -- mcporter config add <server> https://example.com/mcp \
  --persist .junie/mcporter.json

# HTTP server with header placeholder
mise exec -- mcporter config add <server> \
  --transport http \
  --url https://example.com/mcp \
  --header 'Authorization=Bearer ${MY_TOKEN}' \
  --persist .junie/mcporter.json

# Stdio server example
mise exec -- mcporter config add <server> \
  --command npx \
  --args "-y,@example/mcp-server" \
  --env API_KEY='${API_KEY}' \
  --persist .junie/mcporter.json
```

(Pass `--dry-run` first if you want to preview the JSON diff without writing.)

If the user wants `"lifecycle": "keep-alive"` or `allowedTools`/`blockedTools`, add those fields to the new `<server>` object in `.junie/mcporter.json`.

### 3. Validate and Authenticate

Verify the updated config and check connectivity:

```bash
mise exec -- mcporter --config .junie/mcporter.json config doctor
mise exec -- mcporter --config .junie/mcporter.json list <server> --brief
```

If the server requires OAuth, ask the user to authenticate once in an interactive terminal:

```bash
mise exec -- mcporter --config .junie/mcporter.json auth <server>
```

### 4. Generate the Per-Server Skill

Follow the `mcporter-sync` skill workflow for `<server>` so `.junie/skills/<server>/scripts/<server>.js` (via `generate-cli --runtime node --bundle`) and `.junie/skills/<server>/SKILL.md` are created and ready for on-demand use.
