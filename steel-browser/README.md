# Steel Browser

This system runs a self-hosted Steel Browser container (`~/steel-browser/docker-compose.yml`), wires `STEEL_API_URL` through Mise, and syncs the `steel-browser` skill globally into `~/.junie/skills/steel-browser/` so any project can use it without per-repo Compose overrides.

The `steel` CLI itself is installed through Mise (`github:steel-dev/cli` in `mise/tools.toml`) rather than `setup.steel.dev`, and the skill invokes `mise exec -- steel` so every command picks up the Mise-managed binary and `STEEL_API_URL` even in non-interactive agent shells.

## Why CLI + Skill Instead of `steel-mcp-server`

`steel-mcp-server` is archived on GitHub, and Steel now recommends their CLI + skill workflow (`steel-dev/cli` and `steel-dev/skills`) for terminal-capable coding agents like Junie. Instead of loading MCP tool schemas into every session, Junie drives the browser with `mise exec -- steel browser ...` commands guided by `SKILL.md`.

The container runs with `network_mode: host`, `HOST=127.0.0.1`, `PORT=3000`, and `ENABLE_COMMANDS_API=true`, so agents can open local dev servers on literal `http://localhost:5173` directly from the browser container without rewriting URLs to `host.docker.internal`. `mise-env.toml` sets `STEEL_API_URL=http://localhost:3000/v1`, so the CLI talks to the local container automatically without `--local` or a Steel cloud login.

## Prerequisites

- **Docker:** Docker Desktop running locally with **Settings -> Resources -> Network -> Enable host networking** turned on (required on macOS for `network_mode: host` to reach `127.0.0.1:3000` and host `localhost` dev servers).
- **Mise:** Run `bin/install mise` first on a fresh machine so `steel` (`github:steel-dev/cli`) is installed and `~/.config/mise/conf.d/steel-browser.toml` is picked up.
- **Safehouse:** `bin/install safehouse` applies `safehouse/policies/steel-browser.sb` (for `~/.config/steel`) and passes `STEEL_API_URL` through `junie-safehouse` so sandboxed Junie runs can talk to the local container.

## Usage

```bash
# Preview manifest changes and hooks
bin/install --dry-run steel-browser

# Sync Compose/Mise/skill files and start the container
bin/install steel-browser

# Verify Mise-managed Steel CLI, Mise env, and container health
bin/doctor steel-browser
```

## What `bin/doctor steel-browser` Checks

- **Manifest files:** `docker-compose.yml`, `mise-env.toml`, and `skills/steel-browser/` match the repo SHA-256 digests and permissions.
- **Steel CLI:** `mise exec -- steel --version` succeeds.
- **Mise environment:** `mise env --json` exports `STEEL_API_URL`.
- **Docker & Compose:** Docker daemon is reachable, the `steel-browser` container is `running` and `healthy`, and `http://127.0.0.1:3000/v1/health` responds.
