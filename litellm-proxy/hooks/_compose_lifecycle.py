#!/usr/bin/env python3
"""CLI wrapper to run `~/litellm-proxy` Docker Compose lifecycle steps quietly.

Captures verbose `docker compose` output and prints concise step summaries
(e.g., whether an upstream image was downloaded or a local image was built).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_BIN_DIR = str(Path(__file__).resolve().parents[2] / "bin")
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)

from _compose import (
    compose_build_summary,
    compose_pull_summary,
    compose_run_quiet,
)


def main(argv: list[str] | None = None) -> int:
    """Execute a single Compose lifecycle step and print its summary."""
    parser = argparse.ArgumentParser(
        description="Run litellm-proxy Docker Compose lifecycle steps with concise summaries."
    )
    parser.add_argument(
        "step",
        choices=["pull", "build", "down", "up"],
        help="Compose lifecycle step to run.",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    target_dir = Path.home() / "litellm-proxy"
    compose_file = target_dir / "docker-compose.yml"
    base_cmd = [
        "docker",
        "compose",
        "--project-directory",
        str(target_dir),
        "-f",
        str(compose_file),
    ]

    if args.step == "pull":
        ok, lines = compose_pull_summary(base_cmd)
    elif args.step == "build":
        ok, lines = compose_build_summary(base_cmd)
    elif args.step == "down":
        ok, lines = compose_run_quiet(
            base_cmd,
            ["down"],
            success_msg="Stack stopped",
            step_label="down",
        )
    else:
        ok, lines = compose_run_quiet(
            base_cmd,
            ["up", "-d", "--wait"],
            success_msg="Stack started and healthy",
            step_label="up",
        )

    stream = sys.stdout if ok else sys.stderr
    for line in lines:
        print(line, file=stream)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
