#!/usr/bin/env python3
"""Helpers to check Docker Compose stack and Steel Browser endpoint health.

Shared by `doctor` (which fails on stopped containers) and `post-install`
(which passes `--fail-prefix` to decide whether to restart Compose).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_BIN_DIR = str(Path(__file__).resolve().parents[2] / "bin")
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from _compose import (
    check_compose_stack as _check_compose_stack,
    check_docker_daemon,
    check_http_endpoint as _check_http_endpoint,
    parse_compose_ps_json,
)


DEFAULT_HEALTH_URL = "http://127.0.0.1:3000/v1/health"


def check_http_endpoint(url: str, *, fail_prefix: str = "[FAIL]") -> tuple[bool, str]:
    """Probe Steel Browser's health URL and accept any 2xx-4xx HTTP response."""
    return _check_http_endpoint(url, label="steel-browser", fail_prefix=fail_prefix)


def check_compose_stack(
    target_dir: Path,
    compose_file: Path,
    *,
    health_url: str | None = None,
    fail_prefix: str = "[FAIL]",
) -> tuple[bool, list[str]]:
    """Verify every service in `docker-compose.yml` is running/healthy and Steel answers HTTP."""
    return _check_compose_stack(
        target_dir,
        compose_file,
        endpoint_service="steel-browser",
        endpoint_label="steel-browser",
        default_health_url=DEFAULT_HEALTH_URL,
        health_url_env="STEEL_HEALTH_URL",
        health_url=health_url,
        fail_prefix=fail_prefix,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI wrapper for checking `~/steel-browser` Compose health from shell hooks."""
    parser = argparse.ArgumentParser(
        description="Check steel-browser Docker Compose stack health."
    )
    parser.add_argument(
        "--fail-prefix",
        default="[FAIL]",
        help="Prefix for unhealthy/missing service messages (default: [FAIL]).",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    target_dir = Path.home() / "steel-browser"
    compose_file = target_dir / "docker-compose.yml"
    ok, messages = check_compose_stack(
        target_dir,
        compose_file,
        fail_prefix=args.fail_prefix,
    )
    for msg in messages:
        print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
