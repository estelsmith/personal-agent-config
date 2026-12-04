"""Shared Docker daemon, Compose stack, and loopback HTTP health checks.

Used by Docker-backed systems (`litellm-proxy` and `steel-browser`) so timeouts,
proxy-free loopback probes, and multi-container grouping stay consistent.
"""

from __future__ import annotations

import json
import os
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
