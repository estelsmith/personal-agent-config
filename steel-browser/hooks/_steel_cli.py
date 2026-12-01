#!/usr/bin/env python3
"""Helpers to verify Mise-managed `steel` CLI and `STEEL_API_URL` env wiring."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path


def _is_executable_file(path: Path) -> bool:
    """Return True when `path` is a regular file (or symlink to one) with `+x`."""
    return path.is_file() and os.access(path, os.X_OK)


def find_mise_bin(home: Path) -> Path | None:
    """Locate `~/bin/mise` or a `mise` binary on PATH."""
    mise_bin = home / "bin" / "mise"
    if _is_executable_file(mise_bin):
        return mise_bin
    found = shutil.which("mise")
    if found:
        candidate = Path(found)
        if _is_executable_file(candidate):
            return candidate
    return None


def check_steel_cli(home: Path) -> tuple[bool, str]:
    """Verify `mise exec -- steel --version` succeeds."""
    mise_bin = find_mise_bin(home)
    if mise_bin is None:
        return False, "[FAIL] mise not found at ~/bin/mise or on PATH (run bin/install mise)"

    proc = subprocess.run(
        [str(mise_bin), "exec", "--", "steel", "--version"],
        cwd=str(home),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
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

    proc = subprocess.run(
        [str(mise_bin), "env", "--json"],
        cwd=str(home),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        return False, f"[FAIL] mise env --json failed: {detail}"

    try:
        env_data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return False, f"[FAIL] could not parse mise env --json output: {exc}"

    api_url = str(env_data.get("STEEL_API_URL", "")).strip()
    if not api_url:
        return False, "[FAIL] Mise environment missing STEEL_API_URL (check ~/.config/mise/conf.d/steel-browser.toml)"

    return True, f"[OK] Mise environment sets STEEL_API_URL={api_url}"
