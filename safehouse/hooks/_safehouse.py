"""Helpers for rendering `safehouse/policies/*.sb` and `safehouse/acp.json`.

Keeping `.sb` snippets split per tool makes sandbox overrides easy to review,
and `acp.json` needs `${HOME}` expanded at install time because JetBrains ACP
expects concrete paths rather than shell variables.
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


ACP_MODE = 0o644
POLICY_MODE = 0o644
POLICY_BANNER = (
    ";; ---------------------------------------------------------------------------\n"
    ";; Machine-local Agent Safehouse appended profile for junie-safehouse\n"
    ';; Appended via: safehouse --append-profile="$HOME/.config/safehouse/junie-local.sb"\n'
    ";; Generated from safehouse/policies/*.sb by safehouse/hooks/post-install\n"
    ";; ---------------------------------------------------------------------------"
)


def discover_policy_files(policies_dir: Path) -> list[Path]:
    """Return sorted `*.sb` policy files inside `safehouse/policies/`."""
    if not policies_dir.is_dir():
        raise FileNotFoundError(f"missing policies directory: {policies_dir}")
    policy_files = sorted(
        (p for p in policies_dir.iterdir() if p.is_file() and p.suffix == ".sb"),
        key=lambda p: p.name,
    )
    if not policy_files:
        raise ValueError(f"no *.sb policy files found in {policies_dir}")
    return policy_files


def render_local_profile(policies_dir: Path) -> tuple[str, list[Path]]:
    """Concatenate `safehouse/policies/*.sb` under the local-profile banner.

    Fails on empty policy files so a blank `.sb` stub can't slip into the active
    sandbox profile.
    """
    policy_files = discover_policy_files(policies_dir)
    chunks: list[str] = []
    for path in policy_files:
        raw = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        cleaned = raw.strip("\n")
        if not cleaned.strip():
            raise ValueError(f"policy file is empty: {path.name}")
        chunks.append(cleaned)
    return POLICY_BANNER + "\n\n" + "\n\n".join(chunks) + "\n", policy_files


def render_acp_json(system_dir: Path, home: Path | None = None) -> str:
    """Expand `${HOME}` in `safehouse/acp.json` and validate the resulting JSON."""
    src_path = system_dir / "acp.json"
    if not src_path.is_file():
        raise FileNotFoundError(f"missing ACP template: {src_path}")

    resolved_home = str(home if home is not None else Path.home())
    escaped_home = json.dumps(resolved_home)[1:-1]
    raw = src_path.read_text(encoding="utf-8").replace("\r\n", "\n")
    rendered = raw.replace("${HOME}", escaped_home)
    json.loads(rendered)
    return rendered


def sync_acp_json(
    system_dir: Path,
    target: Path,
    home: Path | None = None,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Render `safehouse/acp.json` and sync `~/.jetbrains/acp.json` if missing or stale."""
    try:
        rendered = render_acp_json(system_dir, home=home)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    return sync_rendered_file(
        target,
        rendered,
        mode=ACP_MODE,
        label="~/.jetbrains/acp.json",
        force=force,
    )


def check_acp_json(
    system_dir: Path, target: Path, home: Path | None = None
) -> tuple[bool, str]:
    """Verify `~/.jetbrains/acp.json` is a regular file matching rendered `acp.json`."""
    try:
        rendered = render_acp_json(system_dir, home=home)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    return check_rendered_file(
        target,
        rendered,
        mode=ACP_MODE,
        label="~/.jetbrains/acp.json",
    )


def sync_local_profile(
    system_dir: Path, target: Path, *, force: bool = False
) -> tuple[bool, str]:
    """Render `safehouse/policies/*.sb` and sync `~/.config/safehouse/junie-local.sb`."""
    policies_dir = system_dir / "policies"
    try:
        rendered, policy_files = render_local_profile(policies_dir)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    return sync_rendered_file(
        target,
        rendered,
        mode=POLICY_MODE,
        label="~/.config/safehouse/junie-local.sb",
        ok_suffix=f"{len(policy_files)} policy file(s)",
        force=force,
    )


def check_local_profile(system_dir: Path, target: Path) -> tuple[bool, str]:
    """Verify `~/.config/safehouse/junie-local.sb` is a regular file matching `policies/*.sb`."""
    policies_dir = system_dir / "policies"
    try:
        rendered, policy_files = render_local_profile(policies_dir)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    return check_rendered_file(
        target,
        rendered,
        mode=POLICY_MODE,
        label="~/.config/safehouse/junie-local.sb",
        ok_suffix=f"{len(policy_files)} policy file(s)",
    )
