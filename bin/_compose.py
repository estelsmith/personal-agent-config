"""Shared Docker daemon, Compose stack, and loopback HTTP health checks.

Used by Docker-backed systems (`litellm-proxy` and `steel-browser`) so timeouts,
proxy-free loopback probes, and multi-container grouping stay consistent.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


DEFAULT_DOCKER_TIMEOUT = 15.0
DEFAULT_HTTP_TIMEOUT = 3.0
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def parse_compose_ps_json(output: str) -> list[dict]:
    """Parse either a JSON array or NDJSON lines from `docker compose ps --format json`."""
    text = output.strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        if not isinstance(data, list):
            raise json.JSONDecodeError("expected JSON array", text, 0)
        return [item for item in data if isinstance(item, dict)]
    items: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        if isinstance(parsed, dict):
            items.append(parsed)
    return items


def check_docker_daemon(
    *,
    timeout: float = DEFAULT_DOCKER_TIMEOUT,
    fail_prefix: str = "[FAIL]",
) -> tuple[bool, str | None]:
    """Verify `docker` CLI is on `PATH` and the Docker daemon responds to `docker info`."""
    if shutil.which("docker") is None:
        return False, f"{fail_prefix} docker CLI is not installed or not on PATH"

    try:
        daemon_check = subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return (
            False,
            f"{fail_prefix} docker daemon check timed out after {int(timeout)}s",
        )
    except OSError as exc:
        return False, f"{fail_prefix} could not execute docker: {exc}"

    if daemon_check.returncode != 0:
        msg = daemon_check.stderr.strip() or "Docker daemon is not reachable"
        return False, f"{fail_prefix} docker daemon unavailable: {msg}"

    return True, None


def _open_url(url: str, timeout: float):
    """Open `url`, bypassing proxy env vars for loopback targets."""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(url, timeout=timeout)
    return urllib.request.urlopen(url, timeout=timeout)


def check_http_endpoint(
    url: str,
    *,
    label: str,
    fail_prefix: str = "[FAIL]",
    timeout: float = DEFAULT_HTTP_TIMEOUT,
) -> tuple[bool, str]:
    """Probe a service HTTP health endpoint and accept any 2xx-4xx response."""
    try:
        with _open_url(url, timeout=timeout) as resp:
            return True, f"[OK] {label} endpoint {url} responded HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code < 500:
            return True, f"[OK] {label} endpoint {url} reachable (HTTP {exc.code})"
        return False, f"{fail_prefix} {label} endpoint {url} returned HTTP {exc.code}"
    except Exception as exc:
        return False, f"{fail_prefix} {label} endpoint {url} unreachable: {exc}"


def _select_service_container(containers: list[dict]) -> dict:
    """Pick the representative container when a service has multiple rows (e.g. one-off runs).

    Prefers running containers over exited one-off containers, while surfacing any
    unhealthy running container instead of hiding it behind a healthy sibling.
    """
    running = [
        c for c in containers if str(c.get("State", "")).lower() == "running"
    ]
    if not running:
        return containers[-1]
    for c in running:
        health = str(c.get("Health", "")).lower()
        if health and health != "healthy":
            return c
    return running[0]


def check_compose_stack(
    target_dir: Path,
    compose_file: Path,
    *,
    endpoint_service: str,
    endpoint_label: str,
    default_health_url: str,
    health_url_env: str,
    health_url: str | None = None,
    fail_prefix: str = "[FAIL]",
    timeout: float = DEFAULT_DOCKER_TIMEOUT,
) -> tuple[bool, list[str]]:
    """Verify every service in `docker-compose.yml` is running/healthy and answers HTTP."""
    if not compose_file.is_file():
        return False, [f"{fail_prefix} missing {compose_file}"]

    base_cmd = [
        "docker",
        "compose",
        "--project-directory",
        str(target_dir),
        "-f",
        str(compose_file),
    ]

    try:
        svc_proc = subprocess.run(
            [*base_cmd, "config", "--services"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, [
            f"{fail_prefix} docker compose config timed out after {int(timeout)}s"
        ]
    except OSError as exc:
        return False, [f"{fail_prefix} could not execute docker compose config: {exc}"]

    if svc_proc.returncode != 0:
        return False, [
            f"{fail_prefix} docker compose config failed: {svc_proc.stderr.strip()}"
        ]

    expected_services = [
        line.strip() for line in svc_proc.stdout.splitlines() if line.strip()
    ]

    try:
        ps_proc = subprocess.run(
            [*base_cmd, "ps", "--all", "--format", "json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, [
            f"{fail_prefix} docker compose ps timed out after {int(timeout)}s"
        ]
    except OSError as exc:
        return False, [f"{fail_prefix} could not execute docker compose ps: {exc}"]

    if ps_proc.returncode != 0:
        return False, [
            f"{fail_prefix} docker compose ps failed: {ps_proc.stderr.strip()}"
        ]

    try:
        containers = parse_compose_ps_json(ps_proc.stdout)
    except json.JSONDecodeError as exc:
        return False, [
            f"{fail_prefix} could not parse docker compose ps JSON output: {exc}"
        ]

    by_service: dict[str, list[dict]] = {}
    for container in containers:
        svc_name = container.get("Service")
        if svc_name:
            by_service.setdefault(str(svc_name), []).append(container)

    ok = True
    messages: list[str] = []
    endpoint_running = False
    for svc in expected_services:
        svc_containers = by_service.get(svc)
        if not svc_containers:
            messages.append(
                f"{fail_prefix} service '{svc}' has no container (stack not running)"
            )
            ok = False
            continue

        container = _select_service_container(svc_containers)
        state = str(container.get("State", "")).lower()
        health = str(container.get("Health", "")).lower()

        if state != "running":
            messages.append(
                f"{fail_prefix} service '{svc}' is not running (state={state or 'unknown'})"
            )
            ok = False
            continue

        if health and health != "healthy":
            messages.append(
                f"{fail_prefix} service '{svc}' is unhealthy (state={state}, health={health})"
            )
            ok = False
            continue

        health_label = health if health else "no healthcheck"
        messages.append(f"[OK] service '{svc}' running ({health_label})")
        if svc == endpoint_service:
            endpoint_running = True

    if endpoint_running:
        url = health_url or os.environ.get(health_url_env, default_health_url)
        http_ok, http_msg = check_http_endpoint(
            url, label=endpoint_label, fail_prefix=fail_prefix
        )
        messages.append(http_msg)
        if not http_ok:
            ok = False

    return ok, messages


_BUILDKIT_STAGE_RE = re.compile(r"^#(\d+)\s+\[(?!internal\b)([^\]]+)\]")
_BUILDKIT_DONE_RE = re.compile(r"^#(\d+)\s+DONE\b")
_BUILDKIT_CACHED_RE = re.compile(r"^#(\d+)\s+CACHED\b")


def get_compose_services_info(
    base_cmd: list[str],
    *,
    timeout: float = DEFAULT_DOCKER_TIMEOUT,
) -> tuple[str, dict[str, dict]]:
    """Return `(project_name, services_dict)` from `docker compose config --format json`."""
    try:
        proc = subprocess.run(
            [*base_cmd, "config", "--format", "json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "", {}

    if proc.returncode != 0 or not proc.stdout.strip():
        return "", {}

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return "", {}

    if not isinstance(data, dict):
        return "", {}

    project_name = str(data.get("name") or "")
    services = data.get("services")
    if not isinstance(services, dict):
        return project_name, {}

    return project_name, {
        str(k): v for k, v in services.items() if isinstance(v, dict)
    }


def get_image_id(
    image: str,
    *,
    timeout: float = DEFAULT_DOCKER_TIMEOUT,
) -> str | None:
    """Return the local Docker image ID for `image`, or `None` if not present."""
    if not image:
        return None
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    if proc.returncode != 0:
        return None
    image_id = proc.stdout.strip()
    return image_id or None


def _buildkit_did_build(output: str) -> bool:
    """Return True if BuildKit output shows any non-internal stage executed without cache."""
    stage_steps: set[str] = set()
    done_steps: set[str] = set()
    cached_steps: set[str] = set()

    for raw_line in output.splitlines():
        line = raw_line.strip()
        m_stage = _BUILDKIT_STAGE_RE.match(line)
        if m_stage:
            stage_steps.add(m_stage.group(1))
            continue
        m_done = _BUILDKIT_DONE_RE.match(line)
        if m_done:
            done_steps.add(m_done.group(1))
            continue
        m_cached = _BUILDKIT_CACHED_RE.match(line)
        if m_cached:
            cached_steps.add(m_cached.group(1))

    executed_stages = (stage_steps & done_steps) - cached_steps
    return bool(executed_stages)


def _format_failure_lines(output: str, step_label: str, rc: int) -> list[str]:
    """Format captured command output and an `Error:` line for failed Compose steps."""
    lines = [line for line in output.splitlines() if line.strip()]
    lines.append(f"Error: docker compose {step_label} failed (exit {rc})")
    return lines


def compose_pull_summary(
    base_cmd: list[str],
    *,
    timeout: float = 600.0,
) -> tuple[bool, list[str]]:
    """Run `docker compose pull --ignore-buildable` quietly and summarize image updates."""
    _, services = get_compose_services_info(base_cmd)
    pullable: list[tuple[str, str]] = []
    before_ids: dict[str, str | None] = {}

    for svc_name, svc_cfg in services.items():
        if svc_cfg.get("build"):
            continue
        image = str(svc_cfg.get("image") or "")
        if image:
            pullable.append((svc_name, image))
            before_ids[svc_name] = get_image_id(image)

    try:
        proc = subprocess.run(
            [*base_cmd, "pull", "--ignore-buildable"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, [f"Error: docker compose pull timed out after {int(timeout)}s"]
    except OSError as exc:
        return False, [f"Error: could not execute docker compose pull: {exc}"]

    if proc.returncode != 0:
        return False, _format_failure_lines(proc.stdout, "pull", proc.returncode)

    if not pullable:
        lower_out = proc.stdout.lower()
        if "downloaded newer image" in lower_out or "pull complete" in lower_out:
            return True, ["  - Downloaded new upstream image(s)"]
        return True, ["  - Upstream images checked"]

    summary: list[str] = []
    for svc_name, image in pullable:
        before_id = before_ids.get(svc_name)
        after_id = get_image_id(image)
        if after_id is not None and after_id != before_id:
            summary.append(f"  - {svc_name}: downloaded new image ({image})")
        elif before_id is None and after_id is None:
            lower_out = proc.stdout.lower()
            if "downloaded newer image" in lower_out:
                summary.append(f"  - {svc_name}: downloaded new image ({image})")
            else:
                summary.append(f"  - {svc_name}: image checked ({image})")
        else:
            summary.append(f"  - {svc_name}: image is up to date ({image})")

    return True, summary


def compose_build_summary(
    base_cmd: list[str],
    *,
    timeout: float = 600.0,
) -> tuple[bool, list[str]]:
    """Run `docker compose build` quietly and summarize whether a build took place."""
    project_name, services = get_compose_services_info(base_cmd)
    buildable: list[tuple[str, str]] = []
    before_ids: dict[str, str | None] = {}

    for svc_name, svc_cfg in services.items():
        if not svc_cfg.get("build"):
            continue
        image = str(svc_cfg.get("image") or "")
        if not image and project_name:
            image = f"{project_name}-{svc_name}"
        buildable.append((svc_name, image))
        before_ids[svc_name] = get_image_id(image) if image else None

    try:
        proc = subprocess.run(
            [*base_cmd, "build"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, [f"Error: docker compose build timed out after {int(timeout)}s"]
    except OSError as exc:
        return False, [f"Error: could not execute docker compose build: {exc}"]

    if proc.returncode != 0:
        return False, _format_failure_lines(proc.stdout, "build", proc.returncode)

    built_from_output = _buildkit_did_build(proc.stdout)

    if not buildable:
        if built_from_output:
            return True, ["  - Local image(s) built"]
        return True, ["  - Local image(s) up to date (build cached)"]

    summary: list[str] = []
    for svc_name, image in buildable:
        before_id = before_ids.get(svc_name)
        after_id = get_image_id(image) if image else None
        id_changed = after_id is not None and after_id != before_id
        if id_changed or built_from_output:
            summary.append(f"  - {svc_name}: built image")
        else:
            summary.append(f"  - {svc_name}: build cached (no changes)")

    return True, summary


def compose_run_quiet(
    base_cmd: list[str],
    args: list[str],
    *,
    success_msg: str,
    step_label: str,
    timeout: float = 300.0,
) -> tuple[bool, list[str]]:
    """Run a `docker compose` subcommand quietly, surfacing output only on failure."""
    try:
        proc = subprocess.run(
            [*base_cmd, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, [
            f"Error: docker compose {step_label} timed out after {int(timeout)}s"
        ]
    except OSError as exc:
        return False, [f"Error: could not execute docker compose {step_label}: {exc}"]

    if proc.returncode != 0:
        return False, _format_failure_lines(proc.stdout, step_label, proc.returncode)

    return True, [f"  - {success_msg}"]
