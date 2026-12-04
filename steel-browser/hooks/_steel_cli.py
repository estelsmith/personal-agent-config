#!/usr/bin/env python3
"""Helpers to verify Mise-managed `steel` CLI and `STEEL_API_URL` env wiring."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

_BIN_DIR = str(Path(__file__).resolve().parents[2] / "bin")
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from _lib import find_mise_bin

DEFAULT_CMD_TIMEOUT = 15.0


def check_steel_cli(home: Path) -> tuple[bool, str]:
    """Verify `mise exec -- steel --version` succeeds."""
    mise_bin = find_mise_bin(home)
    if mise_bin is None:
        return False, "[FAIL] mise not found at ~/bin/mise or on PATH (run bin/install mise)"

    try:
        proc = subprocess.run(
            [str(mise_bin), "exec", "--", "steel", "--version"],
            cwd=str(home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=DEFAULT_CMD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return (
            False,
            f"[FAIL] mise exec -- steel --version timed out after {int(DEFAULT_CMD_TIMEOUT)}s",
        )
    except OSError as exc:
        return False, f"[FAIL] could not execute mise: {exc}"

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        return False, f"[FAIL] mise exec -- steel --version failed: {detail} (run bin/install mise)"

    version = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else "ok"
    return True, f"[OK] mise exec -- steel ({version})"


def check_mise_env(home: Path) -> tuple[bool, str]:
    """Verify Mise exports `STEEL_API_URL` from `~/.config/mise/conf.d/steel-browser.toml`."""
    mise_bin = find_mise_bin(home)
    if mise_bin is None:
        return False, "[FAIL] mise not found at ~/bin/mise or on PATH (run bin/install mise)"

    try:
        proc = subprocess.run(
            [str(mise_bin), "env", "--json"],
            cwd=str(home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=DEFAULT_CMD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return (
            False,
            f"[FAIL] mise env --json timed out after {int(DEFAULT_CMD_TIMEOUT)}s",
        )
    except OSError as exc:
        return False, f"[FAIL] could not execute mise: {exc}"

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        return False, f"[FAIL] mise env --json failed: {detail}"

    try:
        env_data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return False, f"[FAIL] could not parse mise env --json output: {exc}"

    if not isinstance(env_data, dict):
        return False, "[FAIL] mise env --json returned non-object JSON"

    api_url = str(env_data.get("STEEL_API_URL", "")).strip()
    if not api_url:
        return False, "[FAIL] Mise environment missing STEEL_API_URL (check ~/.config/mise/conf.d/steel-browser.toml)"

    return True, f"[OK] Mise environment sets STEEL_API_URL={api_url}"
