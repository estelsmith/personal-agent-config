"""Helpers for managing `~/bin/mise`, `~/.bash_profile` activation, and global tools.

I run `mise` as a single self-bootstrapping binary under `~/bin/mise` rather
than pulling it through Homebrew. That keeps `bin/install mise` working on a
clean Mac with just `/usr/bin/python3` (hence the minimal fallback TOML parser
when `tomllib` isn't available yet).
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

_BIN_DIR = str(Path(__file__).resolve().parents[2] / "bin")
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from _lib import atomic_write_text, sha256_file

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None  # type: ignore[assignment]


MISE_RELEASES_LATEST_URL = "https://github.com/jdx/mise/releases/latest"
MISE_RELEASES_DOWNLOAD_BASE = "https://github.com/jdx/mise/releases/download"
MISE_ACTIVATE_LINE = 'eval "$(mise activate bash)"'
_MISE_ACTIVATE_RE = re.compile(r"\bmise\s+activate\s+bash\b")
_DIRENV_HOOK_RE = re.compile(r"\bdirenv\s+hook\s+bash\b")
DEFAULT_PROBE_TIMEOUT = 30.0
DEFAULT_DOWNLOAD_TIMEOUT = 75.0
DEFAULT_INSTALL_TIMEOUT = 600.0


@dataclass(frozen=True)
class ToolSpec:
    """Normalized `[tools]` entry parsed from `tools.toml`."""

    version: str
    options: tuple[tuple[str, str], ...] = ()

    def to_cli_spec(self, tool: str) -> str:
        """Format this entry as `tool@version` or `tool[opts]@version` for `mise use`."""
        if self.options:
            opts = ",".join(f"{k}={v}" for k, v in self.options)
            return f"{tool}[{opts}]@{self.version}"
        return f"{tool}@{self.version}"


def _normalize_tool_spec(raw: object) -> ToolSpec:
    """Normalize a raw `[tools]` value (string or inline table) into a `ToolSpec`."""
    if isinstance(raw, dict):
        version = str(raw.get("version", "")).strip()
        opts: dict[str, str] = {}
        for k, v in raw.items():
            if k == "version":
                continue
            key = str(k).strip()
            if not key:
                continue
            if isinstance(v, list):
                val_str = ",".join(str(item).strip() for item in v if str(item).strip())
            elif isinstance(v, bool):
                val_str = "true" if v else "false"
            elif key == "extras":
                val_str = ",".join(part.strip() for part in str(v).split(",") if part.strip())
            else:
                val_str = str(v).strip()
            if val_str:
                opts[key] = val_str
        return ToolSpec(version=version, options=tuple(sorted(opts.items())))
    return ToolSpec(version=str(raw).strip())


def _strip_toml_comment(line: str) -> str:
    """Strip an unquoted `# ...` comment from a single TOML line."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:idx].rstrip()
    return line


def _parse_fallback_toml_value(raw_val: str) -> object:
    """Parse a single TOML value when `tomllib` isn't available.

    Handles plain strings and simple one-line inline tables like
    `{ version = "...", extras = ["a", "b"] }` used by `mise/tools.toml`.
    """
    val = _strip_toml_comment(raw_val).strip()
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        table: dict[str, object] = {}
        # Split on commas outside [...] brackets
        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        for ch in inner:
            if ch == "[":
                depth += 1
            elif ch == "]" and depth > 0:
                depth -= 1
            if ch == "," and depth == 0:
                parts.append("".join(buf))
                buf = []
            else:
                buf.append(ch)
        if buf:
            parts.append("".join(buf))
        for part in parts:
            if "=" not in part:
                continue
            tk, tv = part.split("=", 1)
            tk = tk.strip().strip('"').strip("'")
            tv = tv.strip()
            if tv.startswith("[") and tv.endswith("]"):
                items = [
                    x.strip().strip('"').strip("'")
                    for x in tv[1:-1].split(",")
                    if x.strip().strip('"').strip("'")
                ]
                table[tk] = items
            else:
                table[tk] = tv.strip('"').strip("'")
        return table
    return val.strip('"').strip("'")


def parse_toml_tools(toml_path: Path) -> dict[str, ToolSpec]:
    """Read the `[tools]` table from `toml_path` into `{tool_name: ToolSpec}`."""
    raw = toml_path.read_text(encoding="utf-8")
    if tomllib is not None:
        data = tomllib.loads(raw)
        tools = data.get("tools", {})
        if not isinstance(tools, dict):
            return {}
        return {str(k): _normalize_tool_spec(v) for k, v in tools.items()}

    # Minimal fallback parser for [tools] section if tomllib is unavailable.
    tools_out: dict[str, ToolSpec] = {}
    in_tools = False
    for line in raw.splitlines():
        stripped = _strip_toml_comment(line).strip()
        if not stripped:
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_tools = stripped[1:-1].strip() == "tools"
            continue
        if in_tools and "=" in stripped:
            key, val = stripped.split("=", 1)
            key = key.strip().strip('"').strip("'")
            if key:
                tools_out[key] = _normalize_tool_spec(_parse_fallback_toml_value(val))
    return tools_out


def load_desired_tools(system_dir: Path) -> dict[str, ToolSpec]:
    """Load global tool specs from `mise/tools.toml`."""
    tools_file = system_dir / "tools.toml"
    if not tools_file.is_file():
        raise FileNotFoundError(f"missing {tools_file}")
    tools = parse_toml_tools(tools_file)
    if not tools:
        raise ValueError(f"no tools defined in {tools_file}")
    return tools


def _has_active_mise_activate(content: str) -> bool:
    """Return True if any non-comment line calls `mise activate bash`."""
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Strip trailing comment if unquoted
        code_part = stripped.split("#", 1)[0]
        if _MISE_ACTIVATE_RE.search(code_part):
            return True
    return False


def check_bash_profile(bash_profile: Path) -> tuple[bool, str]:
    """Verify `~/.bash_profile` has an active `mise activate bash` line."""
    if bash_profile.is_symlink() and not bash_profile.exists():
        return False, f"[FAIL] ~/.bash_profile is a broken symlink -> {os.readlink(bash_profile)}"
    if bash_profile.is_dir():
        return False, "[FAIL] ~/.bash_profile is a directory"
    if not bash_profile.is_file():
        return (
            False,
            f'[FAIL] ~/.bash_profile does not exist (expected `{MISE_ACTIVATE_LINE}`)',
        )

    try:
        content = bash_profile.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return False, f"[FAIL] cannot read ~/.bash_profile: {exc}"
    if _has_active_mise_activate(content):
        return True, f"[OK] ~/.bash_profile includes `{MISE_ACTIVATE_LINE}`"
    return (
        False,
        f"[FAIL] ~/.bash_profile is missing `{MISE_ACTIVATE_LINE}` (run bin/install mise to add it)",
    )


def sync_bash_profile(bash_profile: Path) -> tuple[str, str]:
    """Add `eval \"$(mise activate bash)\"` to `~/.bash_profile` if it's missing.

    Inserts Mise activation ahead of `direnv hook bash` when present so direnv
    sees Mise-managed runtimes on startup. Preserves symlink targets in-place.
    Returns `(status, message)` where status is `'ok'`, `'added'`, or `'error'`.
    """
    if bash_profile.is_symlink() and not bash_profile.exists():
        return "error", f"[FAIL] ~/.bash_profile is a broken symlink -> {os.readlink(bash_profile)}"
    if bash_profile.is_dir():
        return "error", "[FAIL] ~/.bash_profile is a directory"

    if not bash_profile.exists():
        try:
            atomic_write_text(bash_profile, f"{MISE_ACTIVATE_LINE}\n", 0o644)
        except OSError as exc:
            return "error", f"[FAIL] cannot write ~/.bash_profile: {exc}"
        return "added", f"[ADDED] ~/.bash_profile: created with `{MISE_ACTIVATE_LINE}`"

    write_target = bash_profile.resolve() if bash_profile.is_symlink() else bash_profile
    try:
        mode = stat.S_IMODE(write_target.stat().st_mode)
        content = write_target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return "error", f"[FAIL] cannot read ~/.bash_profile: {exc}"
    if _has_active_mise_activate(content):
        return "ok", f"[OK] ~/.bash_profile already includes `{MISE_ACTIVATE_LINE}`"

    lines = content.splitlines(keepends=True)
    insert_idx: int | None = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        code_part = stripped.split("#", 1)[0]
        if _DIRENV_HOOK_RE.search(code_part):
            insert_idx = idx
            break

    if insert_idx is not None:
        new_lines = lines[:insert_idx] + [f"{MISE_ACTIVATE_LINE}\n"] + lines[insert_idx:]
        updated = "".join(new_lines)
    else:
        sep = "" if (not content or content.endswith("\n")) else "\n"
        updated = f"{content}{sep}{MISE_ACTIVATE_LINE}\n"

    try:
        atomic_write_text(write_target, updated, mode)
    except OSError as exc:
        return "error", f"[FAIL] cannot write ~/.bash_profile: {exc}"
    return "added", f"[ADDED] ~/.bash_profile: added `{MISE_ACTIVATE_LINE}`"


def detect_platform() -> tuple[str, str]:
    """Map macOS/Linux host OS and CPU arch to `jdx/mise` release asset names."""
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        os_name = "macos"
    elif sys_name == "linux":
        os_name = "linux"
    else:
        raise RuntimeError(f"Unsupported OS for mise download: {platform.system()}")

    machine = platform.machine().lower()
    arch_map = {
        "arm64": "arm64",
        "aarch64": "arm64",
        "x86_64": "x64",
        "amd64": "x64",
    }
    arch_name = arch_map.get(machine)
    if arch_name is None:
        raise RuntimeError(f"Unsupported architecture for mise download: {platform.machine()}")
    return os_name, arch_name


def _resolve_latest_tag() -> str:
    """Resolve the newest `jdx/mise` release tag (honoring `MISE_RELEASE_TAG`)."""
    override = os.environ.get("MISE_RELEASE_TAG", "").strip()
    if override:
        return override

    latest_url = os.environ.get("MISE_RELEASES_LATEST_URL", MISE_RELEASES_LATEST_URL).strip()
    if shutil.which("curl"):
        try:
            res = subprocess.run(
                [
                    "curl",
                    "-fsSLI",
                    "--connect-timeout",
                    "15",
                    "--max-time",
                    "30",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{url_effective}",
                    latest_url,
                ],
                capture_output=True,
                text=True,
                timeout=35,
            )
            if res.returncode == 0 and res.stdout.strip():
                effective = res.stdout.strip().rstrip("/")
                tag = effective.rsplit("/", 1)[-1]
                if tag and tag != "latest":
                    return tag
        except (subprocess.TimeoutExpired, OSError):
            pass

    req = urllib.request.Request(latest_url, method="HEAD")
    with urllib.request.urlopen(req, timeout=30) as resp:
        effective = resp.geturl().rstrip("/")
        tag = effective.rsplit("/", 1)[-1]
        if not tag or tag == "latest":
            raise RuntimeError(f"Could not determine latest mise release tag from {effective}")
        return tag


def _download_file(url: str, dst: Path) -> None:
    """Download `url` to `dst`, preferring `curl` before falling back to `urllib`."""
    if shutil.which("curl"):
        try:
            res = subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--connect-timeout",
                    "15",
                    "--max-time",
                    "60",
                    "-o",
                    str(dst),
                    url,
                ],
                capture_output=True,
                text=True,
                timeout=DEFAULT_DOWNLOAD_TIMEOUT,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"Timed out downloading {url} after {int(DEFAULT_DOWNLOAD_TIMEOUT)}s"
            ) from exc
        except OSError as exc:
            raise RuntimeError(f"Could not execute curl to download {url}: {exc}") from exc
        if res.returncode == 0:
            return
        err = res.stderr.strip() or f"curl exited {res.returncode}"
        raise RuntimeError(f"Failed to download {url}: {err}")

    try:
        with urllib.request.urlopen(url, timeout=60) as resp, dst.open("wb") as out_fh:
            shutil.copyfileobj(resp, out_fh)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"Failed to download {url}: {exc}") from exc


def _parse_shasums(text: str) -> dict[str, str]:
    """Parse GNU `SHASUMS256.txt` lines into `{basename: lowercase_sha256}`."""
    mapping: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, raw_name = parts[0].lower(), parts[1].strip()
        if raw_name.startswith("*"):
            raw_name = raw_name[1:]
        name = Path(raw_name).name
        if (
            len(digest) == 64
            and all(ch in "0123456789abcdef" for ch in digest)
            and name
        ):
            mapping[name] = digest
    return mapping


def _verify_download_sha256(
    downloaded_path: Path,
    asset_name: str,
    *,
    shasums_url: str | None,
    expected_sha256: str | None = None,
) -> None:
    """Verify `downloaded_path` matches the expected SHA-256 digest before executing it."""
    if expected_sha256:
        expected = expected_sha256.strip().lower()
    elif shasums_url:
        fd, sum_tmp_name = tempfile.mkstemp(prefix=".mise-shasums.")
        os.close(fd)
        sum_tmp_path = Path(sum_tmp_name)
        try:
            _download_file(shasums_url, sum_tmp_path)
            sums = _parse_shasums(sum_tmp_path.read_text(encoding="utf-8"))
        finally:
            sum_tmp_path.unlink(missing_ok=True)
        expected = sums.get(asset_name, "")
        if not expected:
            raise RuntimeError(
                f"SHASUMS256.txt from {shasums_url} has no entry for '{asset_name}'"
            )
    else:
        return

    actual = sha256_file(downloaded_path)
    if actual != expected:
        raise RuntimeError(
            f"SHA-256 mismatch for {asset_name}: expected {expected}, got {actual}"
        )


def check_mise_binary(mise_bin: Path) -> tuple[bool, str]:
    """Verify `~/bin/mise` exists, is executable, and responds to `--version`."""
    if mise_bin.is_symlink() and not mise_bin.exists():
        return False, f"[FAIL] ~/bin/mise is a broken symlink -> {os.readlink(mise_bin)}"
    if mise_bin.is_dir():
        return False, "[FAIL] ~/bin/mise is a directory"
    if not mise_bin.is_file():
        return False, "[FAIL] missing ~/bin/mise (run bin/install mise to download from GitHub releases)"
    if not os.access(mise_bin, os.X_OK):
        return False, "[FAIL] ~/bin/mise is not executable"

    try:
        res = subprocess.run(
            [str(mise_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=DEFAULT_PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, f"[FAIL] ~/bin/mise --version timed out after {int(DEFAULT_PROBE_TIMEOUT)}s"
    except OSError as exc:
        return False, f"[FAIL] ~/bin/mise could not be executed: {exc}"

    if res.returncode != 0:
        err = res.stderr.strip() or f"exit {res.returncode}"
        return False, f"[FAIL] ~/bin/mise --version failed: {err}"
    version = res.stdout.strip().splitlines()[0] if res.stdout.strip() else "unknown"
    return True, f"[OK] ~/bin/mise ({version})"


def ensure_mise_binary(mise_bin: Path) -> tuple[str, str]:
    """Download, verify SHA-256, and install `~/bin/mise` from GitHub releases if missing."""
    if mise_bin.is_symlink() and not mise_bin.exists():
        return "error", f"[FAIL] ~/bin/mise is a broken symlink -> {os.readlink(mise_bin)}"
    if mise_bin.is_dir():
        return "error", "[FAIL] ~/bin/mise is a directory"

    if mise_bin.is_file() and os.access(mise_bin, os.X_OK):
        try:
            res = subprocess.run(
                [str(mise_bin), "--version"],
                capture_output=True,
                text=True,
                timeout=DEFAULT_PROBE_TIMEOUT,
            )
            if res.returncode == 0:
                version = res.stdout.strip().splitlines()[0] if res.stdout.strip() else "unknown"
                return "ok", f"[OK] ~/bin/mise already installed ({version})"
        except (subprocess.TimeoutExpired, OSError):
            pass

    tmp_path: Path | None = None
    try:
        download_url = os.environ.get("MISE_DOWNLOAD_URL", "").strip()
        shasums_url = os.environ.get("MISE_SHASUMS_URL", "").strip() or None
        expected_sha256 = os.environ.get("MISE_SHA256", "").strip() or None
        if not download_url:
            os_name, arch_name = detect_platform()
            tag = _resolve_latest_tag()
            base = os.environ.get(
                "MISE_RELEASES_DOWNLOAD_BASE", MISE_RELEASES_DOWNLOAD_BASE
            ).rstrip("/")
            asset_name = f"mise-{tag}-{os_name}-{arch_name}"
            download_url = f"{base}/{tag}/{asset_name}"
            if shasums_url is None and expected_sha256 is None:
                shasums_url = f"{base}/{tag}/SHASUMS256.txt"
        else:
            asset_name = Path(download_url.split("?", 1)[0]).name

        mise_bin.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".mise.", dir=str(mise_bin.parent))
        os.close(fd)
        tmp_path = Path(tmp_name)

        _download_file(download_url, tmp_path)
        _verify_download_sha256(
            tmp_path,
            asset_name,
            shasums_url=shasums_url,
            expected_sha256=expected_sha256,
        )
        os.chmod(tmp_path, 0o755)
        verify = subprocess.run(
            [str(tmp_path), "--version"],
            capture_output=True,
            text=True,
            timeout=DEFAULT_PROBE_TIMEOUT,
        )
        if verify.returncode != 0:
            err = verify.stderr.strip() or f"exit {verify.returncode}"
            raise RuntimeError(f"Downloaded binary failed --version check: {err}")
        version = verify.stdout.strip().splitlines()[0] if verify.stdout.strip() else "unknown"
        os.replace(tmp_path, mise_bin)
        return "installed", f"[INSTALLED] ~/bin/mise from {download_url} ({version})"
    except Exception as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        return "error", f"[FAIL] could not install ~/bin/mise: {exc}"


def _installed_versions_by_tool(mise_bin: Path, home: Path) -> tuple[bool, dict[str, list[dict]], str]:
    """Query `mise ls --global --json` and return `(ok, data, error_message)`."""
    try:
        res = subprocess.run(
            [str(mise_bin), "ls", "--global", "--json"],
            cwd=str(home),
            capture_output=True,
            text=True,
            timeout=DEFAULT_PROBE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return (
            False,
            {},
            f"[FAIL] mise ls --global --json timed out after {int(DEFAULT_PROBE_TIMEOUT)}s",
        )
    except OSError as exc:
        return False, {}, f"[FAIL] could not execute mise ls --global --json: {exc}"

    if res.returncode != 0:
        err = res.stderr.strip() or f"exit {res.returncode}"
        return False, {}, f"[FAIL] mise ls --global --json failed: {err}"
    try:
        parsed = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        return False, {}, f"[FAIL] invalid JSON from mise ls --global --json: {exc}"
    if not isinstance(parsed, dict):
        return False, {}, "[FAIL] unexpected JSON shape from mise ls --global --json"
    return True, parsed, ""


def _is_version_installed(ls_data: dict[str, list[dict]], tool: str, version: str) -> bool:
    """Return True if `ls_data` shows `tool@version` is already installed."""
    entries = ls_data.get(tool, [])
    if not isinstance(entries, list):
        return False
    for item in entries:
        if (
            isinstance(item, dict)
            and str(item.get("requested_version", "")) == version
            and item.get("installed") is True
        ):
            return True
    return False


def check_global_tools(
    mise_bin: Path,
    config_toml: Path,
    desired_tools: dict[str, ToolSpec],
    home: Path,
) -> tuple[bool, list[str]]:
    """Verify `~/.config/mise/config.toml` and installed global tools match `mise/tools.toml`."""
    messages: list[str] = []
    if not config_toml.is_file():
        return False, [
            f"[FAIL] missing {config_toml} (run bin/install mise to configure global tools)"
        ]

    try:
        configured = parse_toml_tools(config_toml)
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        return False, [f"[FAIL] invalid {config_toml}: {exc}"]

    config_ok = True
    for tool, expected_spec in desired_tools.items():
        actual_spec = configured.get(tool)
        if actual_spec is None:
            messages.append(
                f"[FAIL] {config_toml} is missing global tool '{tool}' ({expected_spec.to_cli_spec(tool)})"
            )
            config_ok = False
        elif actual_spec != expected_spec:
            messages.append(
                f"[FAIL] {config_toml} global tool '{tool}' is "
                f"'{actual_spec.to_cli_spec(tool)}', expected '{expected_spec.to_cli_spec(tool)}'"
            )
            config_ok = False

    ls_ok, ls_data, ls_err = _installed_versions_by_tool(mise_bin, home)
    if not ls_ok:
        messages.append(ls_err)
        return False, messages

    install_ok = True
    for tool, expected_spec in desired_tools.items():
        if not _is_version_installed(ls_data, tool, expected_spec.version):
            messages.append(
                f"[FAIL] mise global tool '{expected_spec.to_cli_spec(tool)}' is not installed (run bin/install mise)"
            )
            install_ok = False

    if config_ok and install_ok:
        summary = ", ".join(spec.to_cli_spec(k) for k, spec in desired_tools.items())
        messages.append(f"[OK] Global mise tools configured and installed: {summary}")
        return True, messages

    return False, messages


def sync_global_tools(
    mise_bin: Path,
    config_toml: Path,
    desired_tools: dict[str, ToolSpec],
    home: Path,
) -> tuple[bool, list[str]]:
    """Configure and install global tools via `mise use --global`."""
    already_ok, _ = check_global_tools(mise_bin, config_toml, desired_tools, home)
    if already_ok:
        summary = ", ".join(spec.to_cli_spec(k) for k, spec in desired_tools.items())
        return True, [f"[OK] Global mise tools already configured and installed: {summary}"]

    configured: dict[str, ToolSpec] = {}
    if config_toml.is_file():
        try:
            configured = parse_toml_tools(config_toml)
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            return False, [f"[FAIL] invalid {config_toml}: {exc}"]

    ls_ok, ls_data, _ = _installed_versions_by_tool(mise_bin, home)

    # `mise use --global` skips reinstalling when the target version is already on disk
    # even if tool options (think pipx extras) changed; force-reinstall those tools.
    force_reinstall: list[str] = []
    if ls_ok:
        for tool, expected_spec in desired_tools.items():
            actual_spec = configured.get(tool)
            options_changed = (
                actual_spec is not None and actual_spec.options != expected_spec.options
            ) or (actual_spec is None and bool(expected_spec.options))
            if options_changed and _is_version_installed(ls_data, tool, expected_spec.version):
                force_reinstall.append(f"{tool}@{expected_spec.version}")

    specs = [spec.to_cli_spec(tool) for tool, spec in desired_tools.items()]
    try:
        res = subprocess.run(
            [str(mise_bin), "use", "--global", *specs],
            cwd=str(home),
            capture_output=True,
            text=True,
            timeout=DEFAULT_INSTALL_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return (
            False,
            [f"[FAIL] mise use --global timed out after {int(DEFAULT_INSTALL_TIMEOUT)}s"],
        )
    except OSError as exc:
        return False, [f"[FAIL] could not execute mise use --global: {exc}"]

    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}"
        return False, [f"[FAIL] mise use --global failed: {err}"]

    if force_reinstall:
        try:
            reinstall_res = subprocess.run(
                [str(mise_bin), "install", "--force", *force_reinstall],
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=DEFAULT_INSTALL_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return (
                False,
                [f"[FAIL] mise install --force timed out after {int(DEFAULT_INSTALL_TIMEOUT)}s"],
            )
        except OSError as exc:
            return False, [f"[FAIL] could not execute mise install --force: {exc}"]

        if reinstall_res.returncode != 0:
            err = (
                reinstall_res.stderr.strip()
                or reinstall_res.stdout.strip()
                or f"exit {reinstall_res.returncode}"
            )
            return False, [f"[FAIL] mise install --force failed: {err}"]

    return True, [f"[UPDATED] Configured and installed global mise tools: {', '.join(specs)}"]
