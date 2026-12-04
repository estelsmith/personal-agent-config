"""Helpers for stitching `junie/rules/*.md` into `~/.junie/AGENTS.md` and rendering `junie/config.json`.

Keeping rules split by topic under `junie/rules/` is much easier to maintain
than one giant `~/.junie/AGENTS.md`, and `config.json` needs `${HOME}` expanded
at install time so Junie gets concrete paths in `mcp-locations`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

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
