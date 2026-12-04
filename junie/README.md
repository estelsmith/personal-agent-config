# Junie Global Rules & Skills

This system compiles my rule files under `junie/rules/` into Junie's global instructions (`~/.junie/AGENTS.md`) and syncs Junie-owned skills (like `personal-voice`) and LiteLLM custom model profiles.

## Why I Use It

Rather than editing one large `~/.junie/AGENTS.md` file by hand, I keep unrelated conventions in small, focused files under `junie/rules/` (like terminal command intent, checking Docmancer first, and skipping emdashes). Those rules apply across every Junie session and repo, and `bin/doctor junie` catches accidental local edits or stray symlinks right away.

## How It Fits In

- **Always-on rules:** `~/.junie/AGENTS.md` sets my baseline conventions across projects.
- **Global config:** `~/.junie/config.json` turns off project-local MCP auto-discovery (`mcp-default-locations: false`) while keeping `~/.junie/mcp/` available for global MCPs, so team repos with `mcp.json` don't pull extra schemas into context when I'm using `mcporter` skills instead.
- **On-demand skills:** Skills like `personal-voice` (here) and `docmancer` (from [`docmancer`](../docmancer/README.md)) only load into context when a task asks for them.
- **Sandboxed access:** Inside [`safehouse`](../safehouse/README.md), `~/.junie` stays read/write so Junie can read `AGENTS.md`, skills, and session state normally.

## How It Works

Static files and skills sync through `junie/manifest`, while `junie/hooks/post-install` builds `~/.junie/AGENTS.md` (stitching every non-empty `*.md` file in `junie/rules/` in alphabetical order), renders `~/.junie/config.json` from `junie/config.json` with `${HOME}` expanded to an absolute path, and generates `~/.junie/models/*.json` from [`litellm-proxy/config.yaml`](../litellm-proxy/config.yaml). Simple is better.

### Custom LiteLLM & Gemini Models (`~/.junie/models/`)

LiteLLM custom model profiles in `~/.junie/models/` are generated from [`litellm-proxy/config.yaml`](../litellm-proxy/config.yaml) during `junie/hooks/post-install` (skipping internal classifier entries like `mode: decisions` and leaving non-LiteLLM profiles like `ollama-*` alone). When I add a new model to `litellm-proxy/config.yaml`, `bin/install junie` automatically creates its Junie profile and prunes any removed LiteLLM profiles. Two details are baked into the generator:

- **Gemini `apiType`:** `gemini/*` models (and ladders targeting them, like `gemini-ladder`) get `apiType: "Google"` and the `/v1beta/models/<name>:generateContent` endpoint instead of `OpenAICompletion`. LiteLLM's OpenAI chat endpoint tacks thought signatures onto tool call IDs, which breaks Junie's subagent spawning (`/task-dispatcher`). Keeping `apiType: "Google"` avoids that, and [`litellm-proxy`](../litellm-proxy/README.md) patches both complexity routing and `reasoning_effort` (`thinkingConfig`) propagation for native Google payloads.
- **Session ID header:** Every generated profile includes `"extraHeaders": { "x-litellm-session-id": "${JUNIE_LITELLM_SESSION_ID}" }` so [`safehouse`](../safehouse/README.md) launches group all turns and subagents under one `session_id` in `LiteLLM_SpendLogs`. Keep `JUNIE_LITELLM_SESSION_ID=""` in `~/.bash_profile` (synced by `bin/install litellm-proxy`) so unsandboxed Junie runs don't fail profile loading when the variable would otherwise be unset.

## Quick Start

```bash
# Sync skills and compile junie/rules/*.md into ~/.junie/AGENTS.md
bin/install junie

# Verify installed skills and compiled AGENTS.md match the repo
bin/doctor junie
```

## Files

| Path | What It Is For |
| --- | --- |
| `junie/config.json` | Global Junie config template (`${HOME}` expanded into `~/.junie/config.json` on install). |
| `junie/rules/*.md` | Modular rule files stitched alphabetically into `~/.junie/AGENTS.md`. |
| `junie/skills/mcporter-add/SKILL.md` | On-demand skill for adding a new MCP server to `.junie/mcporter.json` and generating its skill. |
| `junie/skills/mcporter-migrate/SKILL.md` | On-demand skill for migrating `.junie/mcp/mcp.json` into `.junie/mcporter.json` and generating skills. |
| `junie/skills/mcporter-sync/SKILL.md` | On-demand skill for generating/updating per-server bundled CLIs and skills from `.junie/mcporter.json`. |
| `junie/skills/personal-voice/SKILL.md` | On-demand skill for writing docs in my voice when requested. |
| `junie/manifest` | Maps static files and skills into `~/.junie/`. |
| `llm-task-dispatcher.env` | Optional gitignored env file at the repo root, synced to `~/.junie/llm-task-dispatcher/.env` (`0600`) before `bin/junie install` and checked by `bin/doctor junie`. |
| `junie/hooks/post-install` | Compiles `junie/rules/*.md` into `~/.junie/AGENTS.md`, renders `~/.junie/config.json`, generates `~/.junie/models/*.json` from `litellm-proxy/config.yaml`, and updates/installs `~/.junie/llm-task-dispatcher`. |
| `junie/hooks/doctor` | Checks that `~/.junie/AGENTS.md`, `~/.junie/config.json`, generated `~/.junie/models/*.json`, and `~/.junie/llm-task-dispatcher` (including `.env` if configured) match the repo sources. |
