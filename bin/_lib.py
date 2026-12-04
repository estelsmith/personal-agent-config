"""Shared plumbing for bin/doctor and bin/install.

I keep this strictly stdlib-only so the CLI works on a bare macOS
`/usr/bin/python3` before `mise` is even installed.
"""

from __future__ import annotations

import hashlib
import heapq
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


IGNORED_DIRS = {"bin", "tests", "__pycache__"}


@dataclass(frozen=True)
class System:
    """A discovered top-level system directory (one with a `manifest`, `hooks/`, or both)."""

    name: str
    path: Path
    manifest_path: Path | None
    hooks_dir: Path | None
    depends: tuple[str, ...] = ()

    def hook(self, hook_name: str) -> Path | None:
        """Return the path to `hooks/<hook_name>` if it exists (including broken symlinks)."""
        if self.hooks_dir is None:
            return None
        candidate = self.hooks_dir / hook_name
        if candidate.exists() or candidate.is_symlink():
            return candidate
        return None


@dataclass(frozen=True)
class ManifestEntry:
    """Single file mapping parsed from a system's `manifest`."""

    mode: int
    source: Path
    target: Path
    kind: str  # "sync" or "seed"
    rel_source: str
    raw_target: str


class Style:
    """Minimal ANSI color helper that shuts itself off for pipes or `NO_COLOR`."""

    def __init__(self, stream=None) -> None:
        stream = stream or sys.stdout
        self.enabled = (
            hasattr(stream, "isatty")
            and stream.isatty()
            and os.environ.get("NO_COLOR", "") == ""
        )

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled:
            return text
        return f"\033[{code}m{text}\033[0m"

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def green(self, text: str) -> str:
        return self._wrap("32", text)

    def red(self, text: str) -> str:
        return self._wrap("31", text)

    def yellow(self, text: str) -> str:
        return self._wrap("33", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)

    def dim(self, text: str) -> str:
        return self._wrap("2", text)


def find_repo_root() -> Path:
    """Walk up from `bin/` to find the repo root."""
    return Path(__file__).resolve().parent.parent


def _parse_manifest_depends(manifest_path: Path) -> tuple[str, ...]:
    """Read optional `depends <system> ...` directives from a manifest."""
    deps: list[str] = []
    seen: set[str] = set()
    lines = manifest_path.read_text(encoding="utf-8").splitlines()
    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            tokens = shlex.split(stripped, comments=True)
        except ValueError as exc:
            raise ValueError(f"{manifest_path}:{lineno}: {exc}") from exc
        if not tokens or tokens[0] != "depends":
            continue
        if len(tokens) < 2:
            raise ValueError(
                f"{manifest_path}:{lineno}: 'depends' directive requires at least one system name"
            )
        for dep in tokens[1:]:
            if dep not in seen:
                seen.add(dep)
                deps.append(dep)
    return tuple(deps)


def _sort_systems_topologically(systems: list[System]) -> list[System]:
    """Order systems so declared `depends` come first, breaking ties alphabetically."""
    by_name = {s.name: s for s in systems}
    in_degree: dict[str, int] = {s.name: 0 for s in systems}
    dependents: dict[str, list[str]] = {s.name: [] for s in systems}

    for system in systems:
        for dep in system.depends:
            if dep == system.name:
                raise ValueError(
                    f"System '{system.name}' cannot depend on itself"
                )
            if dep not in by_name:
                available = ", ".join(sorted(by_name)) or "(none)"
                raise ValueError(
                    f"System '{system.name}' depends on unknown system '{dep}' "
                    f"(available: {available})"
                )
            dependents[dep].append(system.name)
            in_degree[system.name] += 1

    ready = [name for name, deg in in_degree.items() if deg == 0]
    heapq.heapify(ready)

    ordered: list[System] = []
    while ready:
        current = heapq.heappop(ready)
        ordered.append(by_name[current])
        for child in dependents[current]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                heapq.heappush(ready, child)

    if len(ordered) != len(systems):
        cycle_nodes = sorted(name for name, deg in in_degree.items() if deg > 0)
        raise ValueError(
            f"Cyclic system dependencies involving: {', '.join(cycle_nodes)}"
        )
    return ordered


def discover_systems(repo_root: Path) -> list[System]:
    """Find top-level system directories containing a `manifest` or `hooks/`.

    Orders systems topologically based on `depends` directives in manifests,
    breaking ties alphabetically so fresh-machine bootstraps run prerequisites first.
    """
    systems: list[System] = []
    for entry in sorted(repo_root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        if entry.name.startswith(".") or entry.name in IGNORED_DIRS:
            continue
        manifest = entry / "manifest"
        hooks = entry / "hooks"
        has_manifest = manifest.is_file()
        has_hooks = hooks.is_dir()
        if not has_manifest and not has_hooks:
            continue
        deps = _parse_manifest_depends(manifest) if has_manifest else ()
        systems.append(
            System(
                name=entry.name,
                path=entry,
                manifest_path=manifest if has_manifest else None,
                hooks_dir=hooks if has_hooks else None,
                depends=deps,
            )
        )
    return _sort_systems_topologically(systems)


def select_systems(repo_root: Path, requested: Iterable[str]) -> list[System]:
    """Filter discovered systems by name, keeping request order and deduplicating."""
    all_systems = discover_systems(repo_root)
    names = list(requested)
    if not names:
        return all_systems

    by_name = {s.name: s for s in all_systems}
    unknown = [name for name in names if name not in by_name]
    if unknown:
        available = ", ".join(by_name.keys()) or "(none)"
        raise ValueError(
            f"Unknown system(s): {', '.join(unknown)}. Available systems: {available}"
        )

    seen: set[str] = set()
    selected: list[System] = []
    for name in names:
        if name not in seen:
            seen.add(name)
            selected.append(by_name[name])
    return selected


def parse_manifest(system: System) -> list[ManifestEntry]:
    """Parse a system's `manifest` into validated `ManifestEntry` items.

    Rejects source paths that escape `<system>/`, resolves `sync-or-seed` pairs
    up front, and expands `~` and env vars on target paths.
    """
    if system.manifest_path is None:
        return []

    entries: list[ManifestEntry] = []
    seen_targets: dict[str, int] = {}
    lines = system.manifest_path.read_text(encoding="utf-8").splitlines()
    for lineno, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            tokens = shlex.split(stripped, comments=True)
        except ValueError as exc:
            raise ValueError(f"{system.manifest_path}:{lineno}: {exc}") from exc
        if not tokens:
            continue
        if tokens[0] == "depends":
            if len(tokens) < 2:
                raise ValueError(
                    f"{system.manifest_path}:{lineno}: 'depends' directive requires at least one system name"
                )
            continue
        if len(tokens) not in (3, 4):
            raise ValueError(
                f"{system.manifest_path}:{lineno}: expected '<mode> <source> <target> [sync|seed|sync-or-seed]', got {len(tokens)} fields"
            )

        mode_str, raw_source, raw_target = tokens[0], tokens[1], tokens[2]
        kind = tokens[3] if len(tokens) == 4 else "sync"
        if kind not in ("sync", "seed", "sync-or-seed"):
            raise ValueError(
                f"{system.manifest_path}:{lineno}: invalid kind '{kind}' (expected 'sync', 'seed', or 'sync-or-seed')"
            )

        try:
            mode = int(mode_str, 8)
        except ValueError as exc:
            raise ValueError(
                f"{system.manifest_path}:{lineno}: invalid octal mode '{mode_str}'"
            ) from exc
        if not (0 <= mode <= 0o777):
            raise ValueError(
                f"{system.manifest_path}:{lineno}: mode '{mode_str}' out of range 0000..0777"
            )

        system_root = system.path.resolve()

        def _resolve_source(rel: str) -> Path:
            candidate = (system.path / rel).resolve()
            if candidate != system_root and system_root not in candidate.parents:
                raise ValueError(
                    f"{system.manifest_path}:{lineno}: source '{rel}' escapes system directory"
                )
            return candidate

        if kind == "sync-or-seed":
            parts = raw_source.split("|")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise ValueError(
                    f"{system.manifest_path}:{lineno}: sync-or-seed source '{raw_source}' must be '<primary>|<seed>'"
                )
            primary_rel, seed_rel = parts
            primary_source = _resolve_source(primary_rel)
            seed_source = _resolve_source(seed_rel)
            primary_unexpanded = system.path / primary_rel
            if primary_unexpanded.exists() or primary_unexpanded.is_symlink():
                rel_source = primary_rel
                source = primary_source
                resolved_kind = "sync"
            else:
                rel_source = seed_rel
                source = seed_source
                resolved_kind = "seed"
        else:
            if "|" in raw_source:
                raise ValueError(
                    f"{system.manifest_path}:{lineno}: '|' source syntax requires kind 'sync-or-seed'"
                )
            rel_source = raw_source
            source = _resolve_source(rel_source)
            resolved_kind = kind

        expanded_target = os.path.expanduser(os.path.expandvars(raw_target))
        target = Path(expanded_target)
        if not target.is_absolute():
            raise ValueError(
                f"{system.manifest_path}:{lineno}: target '{raw_target}' must resolve to an absolute path"
            )

        norm_target = os.path.normpath(str(target))
        if norm_target in seen_targets:
            raise ValueError(
                f"{system.manifest_path}:{lineno}: duplicate target '{raw_target}' "
                f"(already declared on line {seen_targets[norm_target]})"
            )
        seen_targets[norm_target] = lineno

        entries.append(
            ManifestEntry(
                mode=mode,
                source=source,
                target=target,
                kind=resolved_kind,
                rel_source=f"{system.name}/{rel_source}",
                raw_target=raw_target,
            )
        )
    return entries


def find_duplicate_targets(systems: Iterable[System]) -> list[str]:
    """Detect destination paths claimed by more than one system manifest."""
    owners: dict[str, tuple[str, str]] = {}
    errors: list[str] = []
    for system in systems:
        if system.manifest_path is None:
            continue
        try:
            entries = parse_manifest(system)
        except ValueError:
            # Per-system manifest errors are reported during check/install.
            continue
        for entry in entries:
            norm = os.path.normpath(str(entry.target))
            if norm in owners:
                prev_sys, _ = owners[norm]
                errors.append(
                    f"Duplicate manifest target '{entry.raw_target}' claimed by both '{prev_sys}' and '{system.name}'"
                )
            else:
                owners[norm] = (system.name, entry.raw_target)
    return errors


def sha256_bytes(data: bytes) -> str:
    """Compute the hex SHA-256 digest for in-memory bytes."""
    return hashlib.sha256(data).hexdigest()


def atomic_write_bytes(path: Path, data: bytes, mode: int) -> None:
    """Atomically write bytes to `path` via a temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            fh = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with fh:
            fh.write(data)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, content: str, mode: int) -> None:
    """Atomically write UTF-8 text to `path` with explicit permissions."""
    atomic_write_bytes(path, content.encode("utf-8"), mode)


def atomic_copy_file(src: Path, dst: Path, mode: int) -> None:
    """Stream `src` to `dst` through a temp file and `os.replace`."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            out_fh = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with out_fh, src.open("rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def find_mise_bin(home: Path) -> Path | None:
    """Locate `~/bin/mise` or a `mise` executable on `PATH`."""
    mise_bin = home / "bin" / "mise"
    if mise_bin.is_file() and os.access(mise_bin, os.X_OK):
        return mise_bin
    found = shutil.which("mise")
    if found:
        candidate = Path(found)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def sync_rendered_file(
    target: Path,
    expected_text: str,
    *,
    mode: int,
    label: str,
    ok_suffix: str = "",
    force: bool = False,
) -> tuple[bool, str]:
    """Atomically install or repair a hook-rendered file, matching manifest sync semantics."""
    expected_bytes = expected_text.encode("utf-8")
    expected_hash = sha256_bytes(expected_bytes)

    if target.is_dir() and not target.is_symlink():
        return False, f"[FAIL] target is a directory: {label}"

    exists = target.exists() or target.is_symlink()
    if not exists:
        try:
            atomic_write_bytes(target, expected_bytes, mode)
        except OSError as exc:
            return False, f"[FAIL] could not install {label}: {exc}"
        suffix = f", from {ok_suffix}" if ok_suffix else ""
        return True, f"[INSTALLED] {label} (mode {format_mode(mode)}{suffix})"

    is_symlink = target.is_symlink()
    broken_symlink = is_symlink and not target.exists()
    if not is_symlink and not target.is_file():
        return False, f"[FAIL] target is not a regular file: {label}"

    if is_symlink:
        reason = "broken symlink replaced" if broken_symlink else "symlink replaced"
        try:
            atomic_write_bytes(target, expected_bytes, mode)
        except OSError as exc:
            return False, f"[FAIL] could not update {label}: {exc}"
        suffix = f", from {ok_suffix}" if ok_suffix else ""
        return True, f"[UPDATED] {label} ({reason}{suffix})"

    try:
        actual_hash = sha256_file(target)
        actual_mode = file_mode(target)
    except OSError as exc:
        return False, f"[FAIL] cannot inspect {label}: {exc}"

    if force or actual_hash != expected_hash:
        reason = (
            "forced"
            if force and actual_hash == expected_hash
            else f"sha256 {actual_hash[:12]} -> {expected_hash[:12]}"
        )
        try:
            atomic_write_bytes(target, expected_bytes, mode)
        except OSError as exc:
            return False, f"[FAIL] could not update {label}: {exc}"
        suffix = f", from {ok_suffix}" if ok_suffix else ""
        return True, f"[UPDATED] {label} ({reason}{suffix})"

    if actual_mode != mode:
        try:
            os.chmod(target, mode)
        except OSError as exc:
            return False, f"[FAIL] could not chmod {label}: {exc}"
        return (
            True,
            f"[UPDATED] {label} (mode {format_mode(actual_mode)} -> {format_mode(mode)})",
        )

    suffix = f", {ok_suffix}" if ok_suffix else ""
    return True, f"[OK] {label} (unchanged{suffix})"


def check_rendered_file(
    target: Path,
    expected_text: str,
    *,
    mode: int,
    label: str,
    ok_suffix: str = "",
) -> tuple[bool, str]:
    """Verify a hook-rendered file exists, is regular, and matches expected SHA-256 and mode."""
    expected_hash = sha256_bytes(expected_text.encode("utf-8"))

    if not target.exists() and not target.is_symlink():
        return False, f"[FAIL] missing: {label} ({target})"

    if target.is_symlink() and not target.exists():
        return False, f"[FAIL] broken symlink: {label} -> {os.readlink(target)}"

    if target.is_symlink():
        return False, f"[FAIL] symlink (expected regular file): {label}"

    if target.is_dir():
        return False, f"[FAIL] expected file, found directory: {label}"

    if not target.is_file():
        return False, f"[FAIL] expected regular file, found special file: {label}"

    try:
        actual_hash = sha256_file(target)
        actual_mode = file_mode(target)
    except OSError as exc:
        return False, f"[FAIL] cannot inspect {label}: {exc}"

    if actual_hash != expected_hash:
        return (
            False,
            f"[FAIL] sha256 mismatch: {label} "
            f"(repo {expected_hash[:12]} != local {actual_hash[:12]})",
        )

    if actual_mode != mode:
        return (
            False,
            f"[FAIL] mode mismatch: {label} "
            f"(expected {format_mode(mode)}, got {format_mode(actual_mode)})",
        )

    suffix = f", {ok_suffix}" if ok_suffix else ""
    return (
        True,
        f"[OK] {label} (sha256 {expected_hash[:12]}, mode {format_mode(actual_mode)}{suffix})",
    )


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


def file_mode(path: Path) -> int:
    """Return permission bits (like `0o644`) for `path`."""
    return stat.S_IMODE(path.stat().st_mode)


def format_mode(mode: int) -> str:
    """Format an integer permission mode as a 4-digit octal string."""
    return f"{mode:04o}"


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def run_hook(
    hook_path: Path,
    env: dict[str, str],
    indent: str = "  ",
    captured_lines: list[str] | None = None,
) -> int:
    """Run a hook script from `<system>/` and stream its output indented.

    Captures raw lines into `captured_lines` so failed hooks can feed the summary,
    and prepends `bin/` to `PYTHONPATH` so Python hooks can import shared helpers.
    """
    if not hook_path.is_file():
        raise OSError(f"Hook is not a regular file: {hook_path}")
    if not os.access(hook_path, os.X_OK):
        raise PermissionError(f"Hook is not executable: {hook_path}")

    hook_env = env.copy()
    bin_dir = str(Path(__file__).resolve().parent)
    existing_py_path = hook_env.get("PYTHONPATH", "")
    if existing_py_path:
        parts = existing_py_path.split(os.pathsep)
        if bin_dir not in parts:
            hook_env["PYTHONPATH"] = f"{bin_dir}{os.pathsep}{existing_py_path}"
    else:
        hook_env["PYTHONPATH"] = bin_dir

    proc = subprocess.Popen(
        [str(hook_path)],
        cwd=str(hook_path.parent.parent),
        env=hook_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        stripped = line.rstrip("\r\n")
        if captured_lines is not None:
            captured_lines.append(stripped)
        print(f"{indent}{stripped}")
    return proc.wait()


def extract_hook_failures(
    hook_name: str, rc: int, output_lines: list[str]
) -> list[str]:
    """Pull `[FAIL]` lines (or a fallback exit line) out of a failed hook's output.

    Surfacing `[FAIL]` lines directly keeps hook errors visible in `Failed Checks:`
    instead of burying them in earlier output.
    """
    cleaned = [_ANSI_RE.sub("", line).strip() for line in output_lines]
    fail_lines: list[str] = []
    for line in cleaned:
        if line.startswith("[FAIL]"):
            detail = line[len("[FAIL]") :].strip()
            fail_lines.append(
                f"hooks/{hook_name}: {detail}"
                if detail
                else f"hooks/{hook_name} failed (exit {rc})"
            )
    if fail_lines:
        return fail_lines

    non_empty = [line for line in cleaned if line]
    if non_empty:
        error_lines = [line for line in non_empty if line.startswith("Error:")]
        detail = error_lines[-1] if error_lines else non_empty[-1]
        return [f"hooks/{hook_name} failed (exit {rc}): {detail}"]

    return [f"hooks/{hook_name} failed (exit {rc})"]


def print_failed_checks(
    failures_by_system: list[tuple[str, list[str]]], style: Style
) -> None:
    """Print the bottom `Failed Checks:` breakdown grouped by system."""
    if not failures_by_system:
        return
    print()
    print(style.bold("Failed Checks:"))
    for system_name, checks in failures_by_system:
        print(style.red(f"  - {system_name}:"))
        for check in checks:
            print(style.red(f"    - {check}"))
