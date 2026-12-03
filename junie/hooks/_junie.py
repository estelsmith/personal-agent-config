"""Helpers for stitching `junie/rules/*.md` into `~/.junie/AGENTS.md` and rendering `junie/config.json`.

Keeping rules split by topic under `junie/rules/` is much easier to maintain
than one giant `~/.junie/AGENTS.md`, and `config.json` needs `${HOME}` expanded
at install time so Junie gets concrete paths in `mcp-locations`.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path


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


def sha256_bytes(data: bytes) -> str:
    """Compute the hex SHA-256 digest for raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Compute the hex SHA-256 digest for a file."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_text(dst: Path, content: str, mode: int = AGENTS_MODE) -> None:
    """Write UTF-8 text to `dst` through a temp file and `os.replace`."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content.encode("utf-8"))
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def sync_agents_md(system_dir: Path, target: Path) -> tuple[bool, str]:
    """Render `junie/rules/*.md` and sync `~/.junie/AGENTS.md` if missing or stale."""
    rules_dir = system_dir / "rules"
    try:
        rendered, rule_files = render_agents_md(rules_dir)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    if target.is_dir() and not target.is_symlink():
        return False, f"[FAIL] target is a directory: ~/.junie/AGENTS.md ({target})"

    expected_sha = sha256_bytes(rendered.encode("utf-8"))
    exists = target.exists() or target.is_symlink()

    if not exists:
        try:
            atomic_write_text(target, rendered, AGENTS_MODE)
        except OSError as exc:
            return False, f"[FAIL] could not install ~/.junie/AGENTS.md: {exc}"
        return (
            True,
            f"[INSTALLED] ~/.junie/AGENTS.md (mode {AGENTS_MODE:04o}, from {len(rule_files)} rule(s))",
        )

    if target.is_symlink():
        reason = "broken symlink replaced" if not target.exists() else "symlink replaced"
        try:
            atomic_write_text(target, rendered, AGENTS_MODE)
        except OSError as exc:
            return False, f"[FAIL] could not update ~/.junie/AGENTS.md: {exc}"
        return (
            True,
            f"[UPDATED] ~/.junie/AGENTS.md ({reason}, from {len(rule_files)} rule(s))",
        )

    try:
        actual_sha = sha256_file(target)
        actual_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError as exc:
        return False, f"[FAIL] cannot inspect ~/.junie/AGENTS.md: {exc}"

    if actual_sha != expected_sha:
        try:
            atomic_write_text(target, rendered, AGENTS_MODE)
        except OSError as exc:
            return False, f"[FAIL] could not update ~/.junie/AGENTS.md: {exc}"
        return (
            True,
            f"[UPDATED] ~/.junie/AGENTS.md (sha256 {actual_sha[:12]} -> {expected_sha[:12]}, "
            f"from {len(rule_files)} rule(s))",
        )

    if actual_mode != AGENTS_MODE:
        try:
            os.chmod(target, AGENTS_MODE)
        except OSError as exc:
            return False, f"[FAIL] could not chmod ~/.junie/AGENTS.md: {exc}"
        return (
            True,
            f"[UPDATED] ~/.junie/AGENTS.md (mode {actual_mode:04o} -> {AGENTS_MODE:04o})",
        )

    return (
        True,
        f"[OK] ~/.junie/AGENTS.md (unchanged, {len(rule_files)} rule(s))",
    )


def check_agents_md(system_dir: Path, target: Path) -> tuple[bool, str]:
    """Verify `~/.junie/AGENTS.md` is a regular file matching the rendered rules."""
    rules_dir = system_dir / "rules"
    try:
        rendered, rule_files = render_agents_md(rules_dir)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    if not target.exists() and not target.is_symlink():
        return False, f"[FAIL] missing: ~/.junie/AGENTS.md ({target})"

    if target.is_symlink():
        link_target = os.readlink(target)
        if not target.exists():
            return False, f"[FAIL] broken symlink: ~/.junie/AGENTS.md -> {link_target}"
        return (
            False,
            f"[FAIL] symlink (expected regular file): ~/.junie/AGENTS.md -> {link_target}",
        )

    if target.is_dir():
        return (
            False,
            f"[FAIL] expected file, found directory: ~/.junie/AGENTS.md ({target})",
        )

    expected_sha = sha256_bytes(rendered.encode("utf-8"))
    try:
        actual_sha = sha256_file(target)
        actual_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError as exc:
        return False, f"[FAIL] cannot inspect ~/.junie/AGENTS.md: {exc}"

    if actual_sha != expected_sha:
        return (
            False,
            f"[FAIL] sha256 mismatch: ~/.junie/AGENTS.md "
            f"(expected {expected_sha[:12]} != local {actual_sha[:12]})",
        )

    if actual_mode != AGENTS_MODE:
        return (
            False,
            f"[FAIL] mode mismatch: ~/.junie/AGENTS.md "
            f"(expected {AGENTS_MODE:04o}, got {actual_mode:04o})",
        )

    return (
        True,
        f"[OK] ~/.junie/AGENTS.md (sha256 {expected_sha[:12]}, mode {AGENTS_MODE:04o}, "
        f"{len(rule_files)} rule(s))",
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
    system_dir: Path, target: Path, home: Path | None = None
) -> tuple[bool, str]:
    """Render `junie/config.json` and sync `~/.junie/config.json` if missing or stale."""
    try:
        rendered = render_config_json(system_dir, home=home)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    if target.is_dir() and not target.is_symlink():
        return False, f"[FAIL] target is a directory: ~/.junie/config.json ({target})"

    expected_sha = sha256_bytes(rendered.encode("utf-8"))
    exists = target.exists() or target.is_symlink()

    if not exists:
        try:
            atomic_write_text(target, rendered, CONFIG_MODE)
        except OSError as exc:
            return False, f"[FAIL] could not install ~/.junie/config.json: {exc}"
        return True, f"[INSTALLED] ~/.junie/config.json (mode {CONFIG_MODE:04o})"

    if target.is_symlink():
        reason = "broken symlink replaced" if not target.exists() else "symlink replaced"
        try:
            atomic_write_text(target, rendered, CONFIG_MODE)
        except OSError as exc:
            return False, f"[FAIL] could not update ~/.junie/config.json: {exc}"
        return True, f"[UPDATED] ~/.junie/config.json ({reason})"

    try:
        actual_sha = sha256_file(target)
        actual_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError as exc:
        return False, f"[FAIL] cannot inspect ~/.junie/config.json: {exc}"

    if actual_sha != expected_sha:
        try:
            atomic_write_text(target, rendered, CONFIG_MODE)
        except OSError as exc:
            return False, f"[FAIL] could not update ~/.junie/config.json: {exc}"
        return (
            True,
            f"[UPDATED] ~/.junie/config.json (sha256 {actual_sha[:12]} -> {expected_sha[:12]})",
        )

    if actual_mode != CONFIG_MODE:
        try:
            os.chmod(target, CONFIG_MODE)
        except OSError as exc:
            return False, f"[FAIL] could not chmod ~/.junie/config.json: {exc}"
        return (
            True,
            f"[UPDATED] ~/.junie/config.json (mode {actual_mode:04o} -> {CONFIG_MODE:04o})",
        )

    return True, "[OK] ~/.junie/config.json (unchanged)"


def check_config_json(
    system_dir: Path, target: Path, home: Path | None = None
) -> tuple[bool, str]:
    """Verify `~/.junie/config.json` is a regular file matching rendered `config.json`."""
    try:
        rendered = render_config_json(system_dir, home=home)
    except (OSError, ValueError) as exc:
        return False, f"[FAIL] {exc}"

    if not target.exists() and not target.is_symlink():
        return False, f"[FAIL] missing: ~/.junie/config.json ({target})"

    if target.is_symlink():
        link_target = os.readlink(target)
        if not target.exists():
            return False, f"[FAIL] broken symlink: ~/.junie/config.json -> {link_target}"
        return (
            False,
            f"[FAIL] symlink (expected regular file): ~/.junie/config.json -> {link_target}",
        )

    if target.is_dir():
        return (
            False,
            f"[FAIL] expected file, found directory: ~/.junie/config.json ({target})",
        )

    expected_sha = sha256_bytes(rendered.encode("utf-8"))
    try:
        actual_sha = sha256_file(target)
        actual_mode = stat.S_IMODE(target.stat().st_mode)
    except OSError as exc:
        return False, f"[FAIL] cannot inspect ~/.junie/config.json: {exc}"

    if actual_sha != expected_sha:
        return (
            False,
            f"[FAIL] sha256 mismatch: ~/.junie/config.json "
            f"(expected {expected_sha[:12]} != local {actual_sha[:12]})",
        )

    if actual_mode != CONFIG_MODE:
        return (
            False,
            f"[FAIL] mode mismatch: ~/.junie/config.json "
            f"(expected {CONFIG_MODE:04o}, got {actual_mode:04o})",
        )

    return (
        True,
        f"[OK] ~/.junie/config.json (sha256 {expected_sha[:12]}, mode {CONFIG_MODE:04o})",
    )
