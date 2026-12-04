"""Shared helpers for `docmancer` install and doctor hooks."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

DEFAULT_PROBE_TIMEOUT = 30.0

CHROMIUM_CHECK_SCRIPT = (
    "from pathlib import Path; "
    "from playwright.sync_api import sync_playwright; "
    "p = sync_playwright().start(); "
    "exe = Path(p.chromium.executable_path); "
    "p.stop(); "
    "raise SystemExit(0 if exe.is_file() else 1)"
)


def read_shebang_interpreter(script_path: Path) -> str | None:
    """Extract the Python interpreter from `script_path`'s shebang.

    Probes that exact interpreter instead of relying on global PATH, since
    `pipx:docmancer` runs inside its own Mise-managed virtualenv.
    """
    if not script_path.is_file():
        return None
    try:
        with script_path.open("rb") as fh:
            first_line = fh.readline(4096).decode("utf-8", errors="replace").strip()
    except OSError:
        return None
    if not first_line.startswith("#!"):
        return None
    try:
        tokens = shlex.split(first_line[2:].strip())
    except ValueError:
        return None
    if not tokens:
        return None
    interp = tokens[0]
    if interp == "/usr/bin/env" or Path(interp).name == "env":
        for tok in tokens[1:]:
            if tok == "--":
                continue
            if tok.startswith("-") or "=" in tok:
                continue
            return tok
        return None
    return interp


def resolve_docmancer_interpreter(mise_bin: Path, home: Path) -> tuple[str | None, str | None]:
    """Return `(interpreter_path, error_message)` for the Mise-managed `docmancer` binary."""
    try:
        which_res = subprocess.run(
            [str(mise_bin), "which", "docmancer"],
            cwd=str(home),
            capture_output=True,
            text=True,
            timeout=DEFAULT_PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return None, f"mise which docmancer timed out after {int(DEFAULT_PROBE_TIMEOUT)}s"
    except OSError as exc:
        return None, f"could not execute mise which docmancer: {exc}"

    if which_res.returncode != 0 or not which_res.stdout.strip():
        err = which_res.stderr.strip() or f"exit {which_res.returncode}"
        return None, f"mise which docmancer failed: {err}"

    doc_bin = Path(which_res.stdout.strip().splitlines()[0])
    interp = read_shebang_interpreter(doc_bin)
    if interp is None:
        return None, f"could not determine Python interpreter for {doc_bin}"
    return interp, None


def probe_module(interp: str, module_name: str, home: Path) -> bool:
    """Return True if `module_name` can be imported by `interp`."""
    try:
        res = subprocess.run(
            [interp, "-c", f"import {module_name}"],
            cwd=str(home),
            capture_output=True,
            text=True,
            timeout=DEFAULT_PROBE_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return res.returncode == 0


def probe_playwright_chromium(interp: str, home: Path) -> bool:
    """Return True if Playwright's Chromium binary is installed for `interp`."""
    try:
        res = subprocess.run(
            [interp, "-c", CHROMIUM_CHECK_SCRIPT],
            cwd=str(home),
            capture_output=True,
            text=True,
            timeout=DEFAULT_PROBE_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return res.returncode == 0
