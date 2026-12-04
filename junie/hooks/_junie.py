"""Helpers for stitching `junie/rules/*.md` into `~/.junie/AGENTS.md`, rendering `junie/config.json`,
and generating `~/.junie/models/*.json` from `litellm-proxy/config.yaml`.

Keeping rules split by topic under `junie/rules/` is much easier to maintain
than one giant `~/.junie/AGENTS.md`, `config.json` needs `${HOME}` expanded at
install time so Junie gets concrete paths in `mcp-locations`, and generating
LiteLLM model profiles from `litellm-proxy/config.yaml` avoids maintaining a
separate JSON file for every model variant.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

_BIN_DIR = str(Path(__file__).resolve().parents[2] / "bin")
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from _lib import (
    atomic_write_text,
    check_rendered_file,
    sha256_bytes,
    sha256_file,
    sync_rendered_file,
)


AGENTS_MODE = 0o644
CONFIG_MODE = 0o644
MODELS_MODE = 0o644
LITELLM_OPENAI_URL = "http://localhost:4000/v1/chat/completions"
LITELLM_BASE_URL_PREFIX = "http://localhost:4000/"
_EFFORT_SUFFIXES = ("low", "medium", "high")


def discover_rule_files(rules_dir: Path) -> list[Path]:
    """Return sorted `*.md` rule files inside `junie/rules/`."""
    if not rules_dir.is_dir():
        raise FileNotFoundError(f"missing rules directory: {rules_dir}")
    rule_files = sorted(
        (p for p in rules_dir.iterdir() if p.is_file() and p.suffix == ".md"),
        key=lambda p: p.name,
    )
    if not rule_files:
        raise ValueError(f"no *.md rule files found in {rules_dir}")
    return rule_files


def render_agents_md(rules_dir: Path) -> tuple[str, list[Path]]:
    """Concatenate `junie/rules/*.md` into one normalized markdown document.

    Fails fast on empty rule files so an accidental blank stub doesn't silently
    slip into `~/.junie/AGENTS.md`.
    """
    rule_files = discover_rule_files(rules_dir)
    chunks: list[str] = []
    for path in rule_files:
        raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        cleaned = raw.strip("\n")
        if not cleaned.strip():
            raise ValueError(f"rule file is empty: {path.name}")
        chunks.append(cleaned)
    return "\n\n".join(chunks) + "\n", rule_files


def sync_agents_md(
    system_dir: Path, target: Path, *, force: bool = False
) -> tuple[bool, str]:
    """Render `junie/rules/*.md` and sync `~/.junie/AGENTS.md` if missing or stale."""
    rules_dir = system_dir / "rules"
    try:
        rendered, rule_files = render_agents_md(rules_dir)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    return sync_rendered_file(
        target,
        rendered,
        mode=AGENTS_MODE,
        label="~/.junie/AGENTS.md",
        ok_suffix=f"{len(rule_files)} rule(s)",
        force=force,
    )


def check_agents_md(system_dir: Path, target: Path) -> tuple[bool, str]:
    """Verify `~/.junie/AGENTS.md` is a regular file matching the rendered rules."""
    rules_dir = system_dir / "rules"
    try:
        rendered, rule_files = render_agents_md(rules_dir)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    return check_rendered_file(
        target,
        rendered,
        mode=AGENTS_MODE,
        label="~/.junie/AGENTS.md",
        ok_suffix=f"{len(rule_files)} rule(s)",
    )


def render_config_json(system_dir: Path, home: Path | None = None) -> str:
    """Expand `${HOME}` in `junie/config.json` and validate the resulting JSON."""
    src_path = system_dir / "config.json"
    if not src_path.is_file():
        raise FileNotFoundError(f"missing config template: {src_path}")

    resolved_home = str(home if home is not None else Path.home())
    escaped_home = json.dumps(resolved_home)[1:-1]
    raw = src_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    rendered = raw.replace("${HOME}", escaped_home)
    json.loads(rendered)
    return rendered


def sync_config_json(
    system_dir: Path,
    target: Path,
    home: Path | None = None,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Render `junie/config.json` and sync `~/.junie/config.json` if missing or stale."""
    try:
        rendered = render_config_json(system_dir, home=home)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    return sync_rendered_file(
        target,
        rendered,
        mode=CONFIG_MODE,
        label="~/.junie/config.json",
        force=force,
    )


def check_config_json(
    system_dir: Path, target: Path, home: Path | None = None
) -> tuple[bool, str]:
    """Verify `~/.junie/config.json` is a regular file matching rendered `config.json`."""
    try:
        rendered = render_config_json(system_dir, home=home)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    return check_rendered_file(
        target,
        rendered,
        mode=CONFIG_MODE,
        label="~/.junie/config.json",
    )


def _strip_yaml_comment(line: str) -> str:
    """Strip trailing `# ...` comments outside single or double quotes."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _parse_yaml_scalar(raw: str) -> Any:
    """Parse a YAML scalar or inline list (`[...]`) using stdlib Python."""
    text = raw.strip()
    if not text:
        return ""
    if (text.startswith('"') and text.endswith('"')) or (
        text.startswith("'") and text.endswith("'")
    ):
        if text.startswith('"'):
            return json.loads(text)
        return text[1:-1]
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        current: list[str] = []
        in_single = False
        in_double = False
        for ch in inner:
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            if ch == "," and not in_single and not in_double:
                items.append(_parse_yaml_scalar("".join(current)))
                current = []
            else:
                current.append(ch)
        if current:
            items.append(_parse_yaml_scalar("".join(current)))
        return items
    lowered = text.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in ("null", "~"):
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


def _split_yaml_key_value(text: str) -> tuple[str, str] | None:
    """Split `key: value` or `key:` outside quotes; return None if not a mapping entry."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(text) or text[idx + 1].isspace():
                key = text[:idx].strip().strip("\"'")
                val = text[idx + 1 :].strip()
                return key, val
    return None


def _parse_yaml_block(
    lines: list[tuple[int, str]], start: int, min_indent: int
) -> tuple[Any, int]:
    """Parse an indentation-structured YAML mapping or sequence."""
    if start >= len(lines):
        return {}, start

    first_indent, first_text = lines[start]
    if first_text == "-" or first_text.startswith("- "):
        seq: list[Any] = []
        idx = start
        seq_indent = first_indent
        while idx < len(lines):
            indent, text = lines[idx]
            if indent < seq_indent or not (text == "-" or text.startswith("- ")):
                break
            rest = text[1:].strip()
            idx += 1
            if not rest:
                if idx < len(lines) and lines[idx][0] > indent:
                    item, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                else:
                    item = None
                seq.append(item)
            else:
                kv = _split_yaml_key_value(rest)
                if kv is not None:
                    key, val = kv
                    item_dict: dict[str, Any] = {}
                    if val:
                        item_dict[key] = _parse_yaml_scalar(val)
                    elif idx < len(lines) and lines[idx][0] > indent:
                        item_dict[key], idx = _parse_yaml_block(
                            lines, idx, lines[idx][0]
                        )
                    else:
                        item_dict[key] = {}
                    if idx < len(lines) and lines[idx][0] > indent:
                        extra, idx = _parse_yaml_block(lines, idx, lines[idx][0])
                        if isinstance(extra, dict):
                            item_dict.update(extra)
                    seq.append(item_dict)
                else:
                    seq.append(_parse_yaml_scalar(rest))
        return seq, idx

    mapping: dict[str, Any] = {}
    idx = start
    map_indent = first_indent
    while idx < len(lines):
        indent, text = lines[idx]
        if indent < min_indent or indent < map_indent:
            break
        if text == "-" or text.startswith("- "):
            break
        kv = _split_yaml_key_value(text)
        if kv is None:
            raise ValueError(f"unexpected YAML line: {text}")
        key, val = kv
        idx += 1
        if val:
            mapping[key] = _parse_yaml_scalar(val)
        elif idx < len(lines) and lines[idx][0] > indent:
            mapping[key], idx = _parse_yaml_block(lines, idx, lines[idx][0])
        else:
            mapping[key] = {}
    return mapping, idx


def parse_litellm_config(config_path: Path) -> dict[str, Any]:
    """Parse `litellm-proxy/config.yaml` using stdlib Python."""
    if not config_path.is_file():
        raise FileNotFoundError(f"missing litellm config: {config_path}")

    raw = config_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    tokens: list[tuple[int, str]] = []
    for raw_line in raw.splitlines():
        stripped_comment = _strip_yaml_comment(raw_line).rstrip()
        if not stripped_comment.strip():
            continue
        indent = len(stripped_comment) - len(stripped_comment.lstrip(" "))
        tokens.append((indent, stripped_comment.lstrip(" ")))

    if not tokens:
        return {}
    parsed, _ = _parse_yaml_block(tokens, 0, tokens[0][0])
    if not isinstance(parsed, dict):
        raise ValueError(f"expected mapping at root of {config_path}")
    return parsed


def _split_effort_suffix(model_name: str) -> tuple[str, str | None]:
    """Split trailing `-low`/`-medium`/`-high` effort suffix from a model name."""
    for effort in _EFFORT_SUFFIXES:
        suffix = f"-{effort}"
        if model_name.endswith(suffix):
            return model_name[: -len(suffix)], effort
    return model_name, None


def _format_base_tokens(base_name: str) -> str:
    """Format a hyphenated model base name for display (e.g. `claude-haiku-5-5` -> `Claude Haiku 5.5`)."""
    parts = [p for p in base_name.split("-") if p]
    formatted: list[str] = []
    idx = 0
    while idx < len(parts):
        if parts[idx].isdigit():
            digits = [parts[idx]]
            while idx + 1 < len(parts) and parts[idx + 1].isdigit():
                idx += 1
                digits.append(parts[idx])
            # Join consecutive version numbers like `5-5` as `5.5`, keep single `4` as `4`.
            formatted.append(".".join(digits))
        else:
            formatted.append(parts[idx].capitalize())
        idx += 1
    return " ".join(formatted)


def _format_model_display_name(model_name: str) -> str:
    """Format a regular LiteLLM model name into Junie's `displayName`."""
    base_name, effort = _split_effort_suffix(model_name)
    base_display = _format_base_tokens(base_name)
    if effort:
        return f"LiteLLM ({base_display} - {effort.capitalize()})"
    return f"LiteLLM ({base_display})"


def _extract_claude_family(target_name: str) -> str:
    """Extract a short family label (e.g. `Haiku`) or formatted base name from a tier target."""
    base_name, _ = _split_effort_suffix(target_name)
    parts = [p for p in base_name.split("-") if p]
    if len(parts) >= 2 and parts[0].lower() == "claude":
        return parts[1].capitalize()
    return _format_base_tokens(base_name)


def _format_ladder_display_name(
    model_name: str, litellm_params: dict[str, Any]
) -> str:
    """Format an `auto_router/complexity_router` entry into Junie's `displayName`."""
    ladder_title = _format_base_tokens(model_name)
    router_cfg = litellm_params.get("complexity_router_config", {})
    tiers = router_cfg.get("tiers", {}) if isinstance(router_cfg, dict) else {}
    tier_targets = [
        str(tiers[tier])
        for tier in ("SIMPLE", "MEDIUM", "COMPLEX", "REASONING")
        if tier in tiers
    ]
    if not tier_targets:
        return f"LiteLLM ({ladder_title})"

    bases = [_split_effort_suffix(t)[0] for t in tier_targets]
    efforts = [_split_effort_suffix(t)[1] for t in tier_targets]
    if len(set(bases)) == 1 and all(e is not None for e in efforts):
        unique_steps: list[str] = []
        for effort in efforts:
            label = effort.capitalize()  # type: ignore[union-attr]
            if label not in unique_steps:
                unique_steps.append(label)
    else:
        unique_steps = []
        for target in tier_targets:
            family = _extract_claude_family(target)
            if family not in unique_steps:
                unique_steps.append(family)

    return f"LiteLLM ({ladder_title}: {' → '.join(unique_steps)})"


def _pick_faster_model_id(
    entries: list[dict[str, Any]], models_by_name: dict[str, dict[str, Any]]
) -> str:
    """Choose the lightweight `fasterModel` ID from `litellm-proxy/config.yaml`."""
    if "claude-haiku-5-5-low" in models_by_name:
        return "claude-haiku-5-5-low"
    for entry in entries:
        name = str(entry.get("model_name", ""))
        params = entry.get("litellm_params", {})
        if (
            isinstance(params, dict)
            and params.get("model") != "auto_router/complexity_router"
            and "haiku" in name.lower()
            and name.endswith("-low")
        ):
            return name
    anthropic_ladder = models_by_name.get("anthropic-ladder", {})
    router_cfg = anthropic_ladder.get("litellm_params", {}).get(
        "complexity_router_config", {}
    )
    tiers = router_cfg.get("tiers", {}) if isinstance(router_cfg, dict) else {}
    if "SIMPLE" in tiers:
        return str(tiers["SIMPLE"])
    return "claude-haiku-5-5-low"


def build_litellm_models(config_path: Path) -> dict[str, str]:
    """Generate `<id>.json` contents for all Junie-facing models in `litellm-proxy/config.yaml`."""
    parsed = parse_litellm_config(config_path)
    raw_entries = parsed.get("model_list")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError(f"no model_list entries found in {config_path}")

    entries = [e for e in raw_entries if isinstance(e, dict) and e.get("model_name")]
    models_by_name = {str(e["model_name"]): e for e in entries}
    faster_model_id = _pick_faster_model_id(entries, models_by_name)

    rendered_models: dict[str, str] = {}
    for entry in entries:
        model_name = str(entry["model_name"])
        params = entry.get("litellm_params", {})
        info = entry.get("model_info", {})
        if not isinstance(params, dict):
            params = {}
        if not isinstance(info, dict):
            info = {}

        provider_model = str(params.get("model", ""))
        if info.get("mode") == "decisions" or provider_model.startswith("hosted_vllm/"):
            continue

        is_router = provider_model == "auto_router/complexity_router"
        if is_router:
            junie_id = model_name
            display_name = _format_ladder_display_name(model_name, params)
            target_name = params.get("complexity_router_default_model")
            if not target_name:
                tiers = params.get("complexity_router_config", {}).get("tiers", {})
                if isinstance(tiers, dict) and tiers:
                    target_name = next(iter(tiers.values()))
            target_entry = models_by_name.get(str(target_name), {})
            target_provider = str(
                target_entry.get("litellm_params", {}).get("model", "")
            )
            is_google = target_provider.startswith("gemini/")
        else:
            junie_id = f"litellm-{model_name}"
            display_name = _format_model_display_name(model_name)
            is_google = provider_model.startswith("gemini/")

        if is_google:
            base_url = f"{LITELLM_BASE_URL_PREFIX}v1beta/models/{model_name}:generateContent"
            api_type = "Google"
            faster_model: dict[str, str] = {
                "id": faster_model_id,
                "baseUrl": LITELLM_OPENAI_URL,
                "apiType": "OpenAICompletion",
            }
        else:
            base_url = LITELLM_OPENAI_URL
            api_type = "OpenAICompletion"
            faster_model = {"id": faster_model_id}

        profile = {
            "id": junie_id,
            "displayName": display_name,
            "baseUrl": base_url,
            "apiType": api_type,
            "apiKey": "${LITELLM_MASTER_KEY}",
            "primaryModel": {"id": model_name},
            "fasterModel": faster_model,
            "extraHeaders": {"x-litellm-session-id": "${JUNIE_LITELLM_SESSION_ID}"},
        }
        filename = f"{junie_id}.json"
        rendered_models[filename] = (
            json.dumps(profile, indent=4, ensure_ascii=False) + "\n"
        )

    if not rendered_models:
        raise ValueError(f"no Junie-facing models generated from {config_path}")
    return rendered_models


def _is_litellm_managed_model_file(path: Path) -> bool:
    """Return True if an existing `~/.junie/models/*.json` file looks LiteLLM-managed."""
    if not path.is_file() or path.is_symlink():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    base_url = data.get("baseUrl")
    return (
        isinstance(base_url, str)
        and base_url.startswith(LITELLM_BASE_URL_PREFIX)
        and data.get("apiKey") == "${LITELLM_MASTER_KEY}"
    )


def sync_litellm_models(
    system_dir: Path, models_dir: Path, *, force: bool = False
) -> tuple[bool, list[str]]:
    """Generate `~/.junie/models/*.json` from `litellm-proxy/config.yaml` and prune stale LiteLLM profiles."""
    config_path = system_dir.parent / "litellm-proxy" / "config.yaml"
    try:
        rendered_models = build_litellm_models(config_path)
    except (OSError, ValueError) as exc:
        return False, [f"[FAIL] {exc}"]

    all_ok = True
    messages: list[str] = []
    for filename in sorted(rendered_models):
        ok, msg = sync_rendered_file(
            models_dir / filename,
            rendered_models[filename],
            mode=MODELS_MODE,
            label=f"~/.junie/models/{filename}",
            force=force,
        )
        all_ok = all_ok and ok
        messages.append(msg)

    if models_dir.is_dir():
        for existing in sorted(models_dir.glob("*.json"), key=lambda p: p.name):
            if existing.name in rendered_models:
                continue
            if _is_litellm_managed_model_file(existing):
                try:
                    existing.unlink()
                    messages.append(
                        f"[REMOVED] ~/.junie/models/{existing.name} (not in litellm-proxy/config.yaml)"
                    )
                except OSError as exc:
                    all_ok = False
                    messages.append(
                        f"[FAIL] could not remove stale ~/.junie/models/{existing.name}: {exc}"
                    )

    return all_ok, messages


def check_litellm_models(
    system_dir: Path, models_dir: Path
) -> tuple[bool, list[str]]:
    """Verify `~/.junie/models/*.json` matches profiles generated from `litellm-proxy/config.yaml`."""
    config_path = system_dir.parent / "litellm-proxy" / "config.yaml"
    try:
        rendered_models = build_litellm_models(config_path)
    except (OSError, ValueError) as exc:
        return False, [f"[FAIL] {exc}"]

    all_ok = True
    messages: list[str] = []
    for filename in sorted(rendered_models):
        ok, msg = check_rendered_file(
            models_dir / filename,
            rendered_models[filename],
            mode=MODELS_MODE,
            label=f"~/.junie/models/{filename}",
        )
        all_ok = all_ok and ok
        messages.append(msg)
    return all_ok, messages
