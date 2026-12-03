---
name: mcporter-sync
description: Generate or refresh per-server project-local skills and bundled Node.js CLIs under .junie/skills/<server>/ from .junie/mcporter.json. Use when syncing, updating, or pruning project MCP server skills after editing .junie/mcporter.json or when a server's tools change.
---

# Mcporter Sync

Generate or update one focused project-local skill per MCP server defined in `.junie/mcporter.json`, using `mcporter generate-cli` to bundle a fast standalone Node.js CLI for each server.

## Workflow

### 1. Validate `.junie/mcporter.json`

Confirm the project config exists and inspect configured servers:

```bash
mise exec -- mcporter --config .junie/mcporter.json config doctor
mise exec -- mcporter --config .junie/mcporter.json list --brief
```

If the user asked to sync a single server, target only that server; otherwise sync every server in `.junie/mcporter.json`.

### 2. Ensure OAuth Authentication (If Needed)

If `list` reports an authentication error or `401`/`403` for a server, ask the user to run OAuth once in an interactive terminal:

```bash
mise exec -- mcporter --config .junie/mcporter.json auth <server>
```

Tokens are saved under `~/.mcporter/credentials.json` and reused by the bundled CLI.

### 3. Inspect the Server's Tool Surface

Fetch the tool schemas so you can write accurate examples and decide whether any noisy tools should be excluded:

```bash
mise exec -- mcporter --config .junie/mcporter.json list <server> --schema
```

If a server exposes tools the agent shouldn't use, recommend `allowedTools` or `blockedTools` in `.junie/mcporter.json` (or pass `--include-tools` / `--exclude-tools` to `generate-cli`).

### 4. Bundle the Standalone Node.js CLI

Generate the bundled CLI into `.junie/skills/<server>/scripts/<server>.js`:

```bash
mkdir -p .junie/skills/<server>/scripts
mise exec -- mcporter --config .junie/mcporter.json generate-cli \
  --server <server> \
  --runtime node \
  --bundle .junie/skills/<server>/scripts/<server>.js
```

Quickly verify the bundle runs:

```bash
mise exec -- node .junie/skills/<server>/scripts/<server>.js --help
```

### 5. Write or Update `.junie/skills/<server>/SKILL.md`

Create `.junie/skills/<server>/SKILL.md` with:

1. **YAML frontmatter:** `name: <server>` and a concise `description` explaining when to load this skill (mention the server's domain and key capabilities, without pasting full schemas).
2. **Ownership marker:** Place `<!-- managed-by: mcporter-sync server:<server> -->` right below the frontmatter so future syncs know this skill is managed by `mcporter-sync`.
3. **Executable & invocation pattern:** Instruct the agent to run:
   ```bash
   mise exec -- node .junie/skills/<server>/scripts/<server>.js <subcommand> [flags]
   ```
   Mention `--help` on subcommands, `--output json` (or `markdown`/`text`/`raw`), and `--timeout <ms>` if needed.
4. **Key subcommands:** List the most useful subcommands and their primary flags/positional arguments from step 3, plus a short note that updating `.junie/mcporter.json` or server tools requires re-running `mcporter-sync` because `generate-cli` snapshots the server config at build time.

### 6. Prune Removed Servers Safely

When syncing all servers, check every directory under `.junie/skills/*/`:

- **Only** remove `.junie/skills/<dir>/` if its `SKILL.md` contains `<!-- managed-by: mcporter-sync server:<dir> -->` and `<dir>` is no longer present in `.junie/mcporter.json`.
- Never delete or overwrite hand-written skills that lack the `managed-by: mcporter-sync` marker.
