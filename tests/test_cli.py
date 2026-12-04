"""Isolated integration tests for bin/doctor, bin/install, and system hooks.

Runs everything against temp `HOME` directories and fake `docker` / `mise`
shims so tests never touch live dotfiles or containers.
"""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import pty
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DOCTOR = REPO_ROOT / "bin" / "doctor"
BIN_INSTALL = REPO_ROOT / "bin" / "install"


class _OkHandler(http.server.BaseHTTPRequestHandler):
    """Minimal HTTP handler returning 200 OK to stand in for LiteLLM's health endpoint."""

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"I'm alive!")

    def log_message(self, format, *args):
        return


class CliTests(unittest.TestCase):
    """End-to-end CLI tests across all systems using isolated temp homes and shims."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-cfg-test-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.fake_bin = self.tmp / "fake_bin"
        self.fake_bin.mkdir()
        self.docker_log = self.tmp / "docker.log"
        self.docker_state = self.tmp / "docker_state.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Build an isolated subprocess env pointing `HOME` and `PATH` at temp dirs."""
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        env["NO_COLOR"] = "1"
        env["PATH"] = f"{self.fake_bin}:{env.get('PATH', '')}"
        env["FAKE_DOCKER_LOG"] = str(self.docker_log)
        env["FAKE_DOCKER_STATE"] = str(self.docker_state)
        if extra:
            env.update(extra)
        return env

    def _install_fake_docker(
        self,
        *,
        daemon_ok: bool = True,
        containers: list[dict] | None = None,
        services: list[str] | None = None,
    ) -> None:
        """Drop a stateful `docker` shim on `PATH` so Compose hooks run without Docker."""
        if containers is None:
            containers = [
                {"Service": "litellm", "State": "running", "Health": ""},
                {
                    "Service": "gemini-decision-adapter",
                    "State": "running",
                    "Health": "healthy",
                },
                {"Service": "db", "State": "running", "Health": "healthy"},
            ]
        if services is None:
            services = ["litellm", "gemini-decision-adapter", "db"]
        self.docker_state.write_text(
            json.dumps(
                {
                    "daemon_ok": daemon_ok,
                    "containers": containers,
                    "services": services,
                }
            ),
            encoding="utf-8",
        )
        script = self.fake_bin / "docker"
        script.write_text(
            """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

log_path = Path(os.environ["FAKE_DOCKER_LOG"])
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")

state = json.loads(Path(os.environ["FAKE_DOCKER_STATE"]).read_text(encoding="utf-8"))
args = sys.argv[1:]

if args == ["info"]:
    if state.get("daemon_ok", True):
        sys.exit(0)
    print("Cannot connect to the Docker daemon", file=sys.stderr)
    sys.exit(1)

if len(args) >= 1 and args[0] == "compose":
    if "config" in args and "--services" in args:
        print("\\n".join(state.get("services", ["litellm", "gemini-decision-adapter", "db"])))
        sys.exit(0)
    if "ps" in args and "--format" in args and "json" in args:
        for item in state.get("containers", []):
            print(json.dumps(item))
        sys.exit(0)
    if "ps" in args:
        print("NAME  STATUS")
        sys.exit(0)
    sys.exit(0)

sys.exit(0)
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def _run(
        self, cmd: Path, args: list[str], extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Run `bin/doctor` or `bin/install` with isolated env and captured output."""
        return subprocess.run(
            [str(cmd), *args],
            env=self._base_env(extra_env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def _run_tty(
        self, cmd: Path, args: list[str], extra_env: dict[str, str] | None = None
    ) -> tuple[int, str]:
        """Run a CLI command attached to a PTY so ANSI color branches activate."""
        env = self._base_env(extra_env)
        env.pop("NO_COLOR", None)
        master_fd, slave_fd = pty.openpty()
        try:
            proc = subprocess.Popen(
                [str(cmd), *args],
                env=env,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
        finally:
            os.close(slave_fd)

        chunks: list[bytes] = []
        try:
            while True:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
        finally:
            os.close(master_fd)

        rc = proc.wait()
        return rc, b"".join(chunks).decode("utf-8", errors="replace")

    def _make_isolated_repo(self, *, repo_env_content: str | None = None) -> Path:
        """Copy `bin/`, `litellm-proxy/`, and `safehouse/` into a temp repo without `.env`."""
        repo = self.tmp / "repo"
        shutil.copytree(
            REPO_ROOT / "bin",
            repo / "bin",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copytree(
            REPO_ROOT / "litellm-proxy",
            repo / "litellm-proxy",
            ignore=shutil.ignore_patterns(".env", "__pycache__", "*.pyc"),
        )
        shutil.copytree(
            REPO_ROOT / "safehouse",
            repo / "safehouse",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        if repo_env_content is not None:
            env_path = repo / "litellm-proxy.env"
            env_path.write_text(repo_env_content, encoding="utf-8")
            env_path.chmod(0o600)
        return repo

    def _create_fake_task_dispatcher_repo(
        self, name: str = "task_dispatcher_origin"
    ) -> tuple[Path, str]:
        """Create a local git repo mimicking `llm-task-dispatcher` for offline tests."""
        origin = self.tmp / name
        (origin / "commands").mkdir(parents=True)
        (origin / "agents").mkdir(parents=True)
        (origin / "bin").mkdir(parents=True)

        (origin / ".gitignore").write_text("/.env\n", encoding="utf-8")
        (origin / "commands" / "task-dispatcher.md").write_text(
            "# Task Dispatcher\n\nVersion 1.\n", encoding="utf-8"
        )
        (origin / "agents" / "task-dispatcher-planning.md").write_text(
            "# Planning Agent\n\nVersion 1.\n", encoding="utf-8"
        )
        junie_script = origin / "bin" / "junie"
        junie_script.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
REPO_ROOT="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_HOME="${JUNIE_HOME:-$HOME/.junie}"
cmd="${1:-help}"
case "$cmd" in
  install)
    installed=0
    updated=0
    unchanged=0
    for rel in commands/task-dispatcher.md agents/task-dispatcher-planning.md; do
      src="$REPO_ROOT/$rel"
      dest="$TARGET_HOME/$rel"
      mkdir -p "$(dirname "$dest")"
      if [[ ! -e "$dest" ]]; then
        cp "$src" "$dest"
        installed=$((installed + 1))
      elif cmp -s "$src" "$dest"; then
        unchanged=$((unchanged + 1))
      else
        cp "$src" "$dest"
        updated=$((updated + 1))
      fi
    done
    echo "Done: $installed installed, $updated updated, $unchanged unchanged."
    ;;
  doctor)
    ok=0
    problems=0
    for rel in commands/task-dispatcher.md agents/task-dispatcher-planning.md; do
      src="$REPO_ROOT/$rel"
      dest="$TARGET_HOME/$rel"
      if [[ ! -e "$dest" ]]; then
        echo "missing    $dest"
        problems=$((problems + 1))
      elif ! cmp -s "$src" "$dest"; then
        echo "differs    $dest"
        problems=$((problems + 1))
      else
        echo "ok         $dest"
        ok=$((ok + 1))
      fi
    done
    if [[ $problems -gt 0 ]]; then
      echo "Problems found: $ok ok, $problems with issues."
      exit 1
    fi
    echo "All good: $ok files installed and up to date."
    ;;
  *)
    echo "unknown command: $cmd" >&2
    exit 2
    ;;
esac
""",
            encoding="utf-8",
        )
        junie_script.chmod(0o755)

        subprocess.run(["git", "-C", str(origin), "init", "-q"], check=True)
        subprocess.run(
            ["git", "-C", str(origin), "config", "user.email", "test@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(origin), "config", "user.name", "Test"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(origin), "config", "commit.gpgsign", "false"],
            check=True,
        )
        subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(origin), "commit", "-q", "-m", "initial"],
            check=True,
        )
        return origin, f"file://{origin}"

    def test_list_and_unknown_system(self) -> None:
        """Verify `--list` system discovery and exit code 2 on unknown system names."""
        res = self._run(BIN_DOCTOR, ["--list"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            res.stdout.splitlines(),
            ["junie", "litellm-proxy", "mise", "docmancer", "safehouse", "steel-browser"],
        )

        bad = self._run(BIN_DOCTOR, ["does-not-exist"])
        self.assertEqual(bad.returncode, 2)
        self.assertIn("Unknown system(s): does-not-exist", bad.stderr)

    def test_litellm_install_doctor_and_drift_repair(self) -> None:
        """Verify `litellm-proxy` dry-run, sync install, doctor checks, and drift repair."""
        self._install_fake_docker()
        initial_env = (
            "LITELLM_MASTER_KEY=sk-local-initial\n"
            "ANTHROPIC_API_KEY=sk-ant-initial\n"
            "GEMINI_API_KEY=initial-gemini-key\n"
        )
        repo = self._make_isolated_repo(repo_env_content=initial_env)
        bin_doctor = repo / "bin" / "doctor"
        bin_install = repo / "bin" / "install"

        # Before install, doctor fails on missing files.
        pre = self._run(bin_doctor, ["litellm-proxy"])
        self.assertEqual(pre.returncode, 1)
        self.assertIn("missing: ~/litellm-proxy/config.yaml", pre.stdout)

        # Dry run must not write files or invoke docker.
        self.docker_log.unlink(missing_ok=True)
        dry = self._run(bin_install, ["--dry-run", "litellm-proxy"])
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertFalse((self.home / "litellm-proxy").exists())
        self.assertFalse((self.home / ".bash_profile").exists())
        self.assertFalse(self.docker_log.exists())
        self.assertIn("hook=dry-run", dry.stdout)

        # Real install creates files, syncs .env (0600), syncs ~/.bash_profile, and runs compose workflow.
        inst = self._run(bin_install, ["litellm-proxy"])
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        self.assertIn("installed=6", inst.stdout)
        self.assertIn("hook=ok", inst.stdout)
        self.assertIn("[ADDED] ~/.bash_profile", inst.stdout)

        bash_profile = self.home / ".bash_profile"
        self.assertTrue(bash_profile.is_file())
        self.assertEqual(stat.S_IMODE(bash_profile.stat().st_mode), 0o600)
        self.assertEqual(
            bash_profile.read_text(encoding="utf-8"),
            'export LITELLM_MASTER_KEY=sk-local-initial\nexport JUNIE_LITELLM_SESSION_ID=""\n',
        )

        env_file = self.home / "litellm-proxy" / ".env"
        self.assertTrue(env_file.is_file())
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

        docker_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("pull --ignore-buildable" in c for c in docker_cmds))
        self.assertTrue(any("compose" in c and " build" in c for c in docker_cmds))
        self.assertTrue(any("compose" in c and " down" in c for c in docker_cmds))
        self.assertTrue(any("compose" in c and " up -d --wait" in c for c in docker_cmds))

        # Update ~/litellm-proxy/.env locally; doctor catches sha256 mismatch and ~/.bash_profile drift.
        custom_env = (
            "LITELLM_MASTER_KEY=sk-real-master\n"
            "ANTHROPIC_API_KEY=sk-ant-real\n"
            "GEMINI_API_KEY=real-gemini-key\n"
        )
        env_file.write_text(custom_env, encoding="utf-8")

        # Start ephemeral HTTP server to satisfy litellm liveliness probe.
        server = http.server.HTTPServer(("127.0.0.1", 0), _OkHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health_url = f"http://127.0.0.1:{server.server_port}/health/liveliness"

            # Doctor catches both sha256 mismatch on .env and ~/.bash_profile key mismatch.
            doc_stale = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_stale.returncode, 1)
            self.assertIn("sha256 mismatch: ~/litellm-proxy/.env", doc_stale.stdout)
            self.assertIn(
                "~/.bash_profile LITELLM_MASTER_KEY does not match ~/litellm-proxy/.env",
                doc_stale.stdout,
            )

            # Update repo litellm-proxy.env to match custom_env, then sync via bin/install.
            (repo / "litellm-proxy.env").write_text(custom_env, encoding="utf-8")
            env_file.write_text(custom_env, encoding="utf-8")

            # Running bin/install with unchanged manifest files and a healthy stack updates
            # ~/.bash_profile and skips docker compose pull/build/down/up.
            self.docker_log.unlink(missing_ok=True)
            sync_inst = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(sync_inst.returncode, 0, sync_inst.stdout + sync_inst.stderr)
            self.assertIn("[UPDATED] ~/.bash_profile", sync_inst.stdout)
            self.assertIn(
                "Stack is already running and healthy; skipping image pull, build, and stack start.",
                sync_inst.stdout,
            )
            self.assertEqual(
                bash_profile.read_text(encoding="utf-8"),
                'export LITELLM_MASTER_KEY=sk-real-master\nexport JUNIE_LITELLM_SESSION_ID=""\n',
            )
            unchanged_docker_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
            self.assertFalse(any("pull --ignore-buildable" in c for c in unchanged_docker_cmds))
            self.assertFalse(any("compose" in c and " build" in c for c in unchanged_docker_cmds))
            self.assertFalse(any("compose" in c and " down" in c for c in unchanged_docker_cmds))
            self.assertFalse(any("compose" in c and " up -d --wait" in c for c in unchanged_docker_cmds))
            self.assertTrue(any("compose" in c and " ps" in c for c in unchanged_docker_cmds))

            doc_ok = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)
            self.assertIn(
                "[OK] ~/.bash_profile exports LITELLM_MASTER_KEY matching ~/litellm-proxy/.env",
                doc_ok.stdout,
            )
            self.assertIn(
                '[OK] ~/.bash_profile exports JUNIE_LITELLM_SESSION_ID=""',
                doc_ok.stdout,
            )

            # Corrupt config.yaml and verify doctor catches SHA-256 mismatch.
            cfg = self.home / "litellm-proxy" / "config.yaml"
            cfg.write_text("tampered: true\n", encoding="utf-8")
            doc_bad = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_bad.returncode, 1)
            self.assertIn("sha256 mismatch: ~/litellm-proxy/config.yaml", doc_bad.stdout)

            # Repair via bin/install --no-hooks and re-check.
            repair = self._run(bin_install, ["--no-hooks", "litellm-proxy"])
            self.assertEqual(repair.returncode, 0)
            self.assertIn("updated=1", repair.stdout)

            doc_fixed = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_fixed.returncode, 0, doc_fixed.stdout + doc_fixed.stderr)

            # Force reinstall marks files updated (FILES_CHANGED=1) and runs pull/build/down/up.
            self.docker_log.unlink(missing_ok=True)
            forced = self._run(bin_install, ["--force", "litellm-proxy"])
            self.assertEqual(forced.returncode, 0, forced.stdout + forced.stderr)
            self.assertIn("updated=6", forced.stdout)
            forced_docker_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any("pull --ignore-buildable" in c for c in forced_docker_cmds))
            self.assertTrue(any("compose" in c and " build" in c for c in forced_docker_cmds))
            self.assertTrue(any("compose" in c and " down" in c for c in forced_docker_cmds))
            self.assertTrue(any("compose" in c and " up -d --wait" in c for c in forced_docker_cmds))

            # Unhealthy container fails doctor.
            self._install_fake_docker(
                containers=[
                    {"Service": "litellm", "State": "running", "Health": ""},
                    {
                        "Service": "gemini-decision-adapter",
                        "State": "running",
                        "Health": "unhealthy",
                    },
                    {"Service": "db", "State": "running", "Health": "healthy"},
                ]
            )
            doc_unhealthy = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_unhealthy.returncode, 1)
            self.assertIn("service 'gemini-decision-adapter' is unhealthy", doc_unhealthy.stdout)

            # With unchanged manifest files and an unhealthy stack, bin/install skips
            # pull/build/down but still runs `compose up -d --wait`.
            self.docker_log.unlink(missing_ok=True)
            unhealthy_inst = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(unhealthy_inst.returncode, 0, unhealthy_inst.stdout + unhealthy_inst.stderr)
            self.assertIn("Stack is not running or is unhealthy", unhealthy_inst.stdout)
            unhealthy_docker_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
            self.assertFalse(any("pull --ignore-buildable" in c for c in unhealthy_docker_cmds))
            self.assertFalse(any("compose" in c and " build" in c for c in unhealthy_docker_cmds))
            self.assertFalse(any("compose" in c and " down" in c for c in unhealthy_docker_cmds))
            self.assertTrue(any("compose" in c and " up -d --wait" in c for c in unhealthy_docker_cmds))

            # With unchanged manifest files and stopped/missing containers, bin/install starts stack.
            self._install_fake_docker(containers=[])
            self.docker_log.unlink(missing_ok=True)
            stopped_inst = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(stopped_inst.returncode, 0, stopped_inst.stdout + stopped_inst.stderr)
            self.assertIn("Stack is not running or is unhealthy", stopped_inst.stdout)
            stopped_docker_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
            self.assertFalse(any("pull --ignore-buildable" in c for c in stopped_docker_cmds))
            self.assertFalse(any("compose" in c and " build" in c for c in stopped_docker_cmds))
            self.assertFalse(any("compose" in c and " down" in c for c in stopped_docker_cmds))
            self.assertTrue(any("compose" in c and " up -d --wait" in c for c in stopped_docker_cmds))

            # With healthy containers but unreachable HTTP endpoint, bin/install starts stack.
            self._install_fake_docker()
            self.docker_log.unlink(missing_ok=True)
            server.shutdown()
            server.server_close()
            dead_http_inst = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(dead_http_inst.returncode, 0, dead_http_inst.stdout + dead_http_inst.stderr)
            self.assertIn("Stack is not running or is unhealthy", dead_http_inst.stdout)
            dead_http_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
            self.assertFalse(any("pull --ignore-buildable" in c for c in dead_http_cmds))
            self.assertFalse(any("compose" in c and " build" in c for c in dead_http_cmds))
            self.assertFalse(any("compose" in c and " down" in c for c in dead_http_cmds))
            self.assertTrue(any("compose" in c and " up -d --wait" in c for c in dead_http_cmds))
        finally:
            server.shutdown()
            server.server_close()

    def test_safehouse_install_and_doctor(self) -> None:
        """Verify `safehouse` binary/profile/ACP rendering, install, and doctor checks."""
        acp_path = self.home / ".jetbrains" / "acp.json"
        local_profile = self.home / ".config" / "safehouse" / "junie-local.sb"
        wrapper = self.home / "bin" / "junie-safehouse"
        policy_files = sorted(
            (REPO_ROOT / "safehouse" / "policies").glob("*.sb"),
            key=lambda p: p.name,
        )
        expected_acp = (REPO_ROOT / "safehouse" / "acp.json").read_text(
            encoding="utf-8"
        ).replace("${HOME}", str(self.home))

        # Dry run must not create manifest targets, ~/.config/safehouse/junie-local.sb, or ~/.jetbrains/acp.json.
        dry = self._run(BIN_INSTALL, ["--dry-run", "safehouse"])
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertFalse(wrapper.exists())
        self.assertFalse(local_profile.exists())
        self.assertFalse(acp_path.exists())
        self.assertIn("hook=dry-run", dry.stdout)

        # Install syncs manifest files, compiles policies/*.sb, and renders ~/.jetbrains/acp.json.
        inst = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        self.assertIn("installed=1", inst.stdout)
        self.assertIn("[INSTALLED] ~/.config/safehouse/junie-local.sb", inst.stdout)
        self.assertIn("[INSTALLED] ~/.jetbrains/acp.json", inst.stdout)
        self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode), 0o755)
        wrapper_text = wrapper.read_text(encoding="utf-8")
        self.assertIn("JUNIE_LITELLM_SESSION_ID=", wrapper_text)
        self.assertIn("--env-pass=JUNIE_LITELLM_SESSION_ID", wrapper_text)
        self.assertTrue(local_profile.is_file())
        self.assertFalse(local_profile.is_symlink())
        self.assertEqual(stat.S_IMODE(local_profile.stat().st_mode), 0o644)
        profile_text = local_profile.read_text(encoding="utf-8")
        self.assertIn('(subpath "/Applications")', profile_text)
        self.assertIn('(subpath "/Applications/Docker.app/Contents/Resources/bin")', profile_text)
        self.assertIn('(home-literal "/Applications/PhpStorm.app/Contents/MacOS/phpstorm")', profile_text)
        self.assertIn('(home-subpath "/Applications/PhpStorm.app/Contents/jbr")', profile_text)
        self.assertIn('(home-subpath "/.docmancer")', profile_text)
        self.assertIn('(home-subpath "/.homebrew")', profile_text)
        self.assertIn('(home-subpath "/.mcporter")', profile_text)
        self.assertTrue(acp_path.is_file())
        self.assertFalse(acp_path.is_symlink())
        self.assertEqual(stat.S_IMODE(acp_path.stat().st_mode), 0o644)
        self.assertEqual(acp_path.read_text(encoding="utf-8"), expected_acp)
        self.assertNotIn("${HOME}", acp_path.read_text(encoding="utf-8"))
        acp_data = json.loads(acp_path.read_text(encoding="utf-8"))
        self.assertEqual(
            acp_data["agent_servers"]["junie-safehouse"]["command"],
            str(wrapper),
        )

        # Create prerequisite binaries under fake HOME.
        for rel in (".homebrew/bin/safehouse", ".local/bin/junie"):
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            p.chmod(0o755)

        # Doctor passes cleanly with compiled junie-local.sb and ${HOME}-rendered ACP config.
        doc_ok = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)
        self.assertIn("[OK] ~/.config/safehouse/junie-local.sb", doc_ok.stdout)
        self.assertIn("[OK] ~/.jetbrains/acp.json", doc_ok.stdout)
        self.assertIn(f"[OK] ACP server command executable: {wrapper}", doc_ok.stdout)

        # Re-running install is idempotent.
        reinst = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(reinst.returncode, 0, reinst.stdout + reinst.stderr)
        self.assertIn(
            f"[OK] ~/.config/safehouse/junie-local.sb (unchanged, {len(policy_files)} policy file(s))",
            reinst.stdout,
        )
        self.assertIn("[OK] ~/.jetbrains/acp.json (unchanged)", reinst.stdout)

        # Mode drift on wrapper is caught by doctor and repaired by install.
        wrapper.chmod(0o644)
        doc_mode = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc_mode.returncode, 1)
        self.assertIn("mode mismatch: ~/bin/junie-safehouse", doc_mode.stdout)

        repair = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(repair.returncode, 0, repair.stdout + repair.stderr)
        self.assertEqual(stat.S_IMODE(wrapper.stat().st_mode), 0o755)

        # Content drift in ~/.config/safehouse/junie-local.sb triggers doctor failure and install repair.
        local_profile.write_text(";; stale\n", encoding="utf-8")
        doc_profile_drift = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc_profile_drift.returncode, 1)
        self.assertIn("sha256 mismatch: ~/.config/safehouse/junie-local.sb", doc_profile_drift.stdout)

        fix_profile = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(fix_profile.returncode, 0, fix_profile.stdout + fix_profile.stderr)
        self.assertIn("[UPDATED] ~/.config/safehouse/junie-local.sb", fix_profile.stdout)
        self.assertEqual(local_profile.read_text(encoding="utf-8"), profile_text)

        # Mode drift in ~/.config/safehouse/junie-local.sb triggers doctor failure and install repair.
        local_profile.chmod(0o600)
        doc_profile_mode = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc_profile_mode.returncode, 1)
        self.assertIn("mode mismatch: ~/.config/safehouse/junie-local.sb", doc_profile_mode.stdout)

        fix_profile_mode = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(fix_profile_mode.returncode, 0, fix_profile_mode.stdout + fix_profile_mode.stderr)
        self.assertIn("mode 0600 -> 0644", fix_profile_mode.stdout)
        self.assertEqual(stat.S_IMODE(local_profile.stat().st_mode), 0o644)

        # Symlink target in ~/.config/safehouse/junie-local.sb is rejected and replaced without clobbering target.
        profile_sentinel = self.tmp / "profile-sentinel.sb"
        profile_sentinel.write_text("keep-profile-sentinel\n", encoding="utf-8")
        local_profile.unlink()
        local_profile.symlink_to(profile_sentinel)
        doc_profile_sym = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc_profile_sym.returncode, 1)
        self.assertIn(
            "symlink (expected regular file): ~/.config/safehouse/junie-local.sb",
            doc_profile_sym.stdout,
        )

        fix_profile_sym = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(fix_profile_sym.returncode, 0, fix_profile_sym.stdout + fix_profile_sym.stderr)
        self.assertIn("symlink replaced", fix_profile_sym.stdout)
        self.assertFalse(local_profile.is_symlink())
        self.assertEqual(local_profile.read_text(encoding="utf-8"), profile_text)
        self.assertEqual(profile_sentinel.read_text(encoding="utf-8"), "keep-profile-sentinel\n")

        # Content drift in ~/.jetbrains/acp.json triggers doctor failure and install repair.
        acp_path.write_text('{"agent_servers": {}}\n', encoding="utf-8")
        doc_acp_drift = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc_acp_drift.returncode, 1)
        self.assertIn("sha256 mismatch: ~/.jetbrains/acp.json", doc_acp_drift.stdout)

        fix_acp = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(fix_acp.returncode, 0, fix_acp.stdout + fix_acp.stderr)
        self.assertIn("[UPDATED] ~/.jetbrains/acp.json", fix_acp.stdout)
        self.assertEqual(acp_path.read_text(encoding="utf-8"), expected_acp)

        # Mode drift in ~/.jetbrains/acp.json triggers doctor failure and install repair.
        acp_path.chmod(0o600)
        doc_acp_mode = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc_acp_mode.returncode, 1)
        self.assertIn("mode mismatch: ~/.jetbrains/acp.json", doc_acp_mode.stdout)

        fix_acp_mode = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(fix_acp_mode.returncode, 0, fix_acp_mode.stdout + fix_acp_mode.stderr)
        self.assertIn("mode 0600 -> 0644", fix_acp_mode.stdout)
        self.assertEqual(stat.S_IMODE(acp_path.stat().st_mode), 0o644)

        # Symlink target in ~/.jetbrains/acp.json is rejected and replaced without clobbering target.
        sentinel = self.tmp / "acp-sentinel.json"
        sentinel.write_text("keep-me\n", encoding="utf-8")
        acp_path.unlink()
        acp_path.symlink_to(sentinel)
        doc_acp_sym = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc_acp_sym.returncode, 1)
        self.assertIn("symlink (expected regular file): ~/.jetbrains/acp.json", doc_acp_sym.stdout)

        fix_acp_sym = self._run(BIN_INSTALL, ["safehouse"])
        self.assertEqual(fix_acp_sym.returncode, 0, fix_acp_sym.stdout + fix_acp_sym.stderr)
        self.assertIn("symlink replaced", fix_acp_sym.stdout)
        self.assertFalse(acp_path.is_symlink())
        self.assertEqual(acp_path.read_text(encoding="utf-8"), expected_acp)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep-me\n")

    def test_symlink_replacement_does_not_clobber_target(self) -> None:
        """Verify replacing a symlinked target swaps atomically without editing its referent."""
        sentinel = self.tmp / "sentinel.txt"
        sentinel.write_text("do-not-overwrite\n", encoding="utf-8")
        target = self.home / "bin" / "junie-safehouse"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(sentinel)

        res = self._run(BIN_INSTALL, ["--no-hooks", "safehouse"])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(target.is_symlink())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-overwrite\n")

    def test_custom_system_autodiscovery(self) -> None:
        """Verify dropping in a new `<system>/` with `manifest` + `hooks/` works automatically."""
        # Build an isolated copy of bin/ plus a custom system to verify extensibility.
        mini_repo = self.tmp / "mini_repo"
        shutil.copytree(REPO_ROOT / "bin", mini_repo / "bin")
        custom = mini_repo / "my-agent"
        (custom / "hooks").mkdir(parents=True)
        (custom / "settings.json").write_text('{"ok": true}\n', encoding="utf-8")
        (custom / "manifest").write_text(
            "0644 settings.json ~/.my-agent/settings.json\n", encoding="utf-8"
        )
        hook_out = self.tmp / "hook_env.txt"
        post_hook = custom / "hooks" / "post-install"
        post_hook.write_text(
            f"#!/bin/sh\necho \"installed=$FILES_INSTALLED changed=$FILES_CHANGED\" > {hook_out}\n",
            encoding="utf-8",
        )
        post_hook.chmod(0o755)
        doc_hook = custom / "hooks" / "doctor"
        doc_hook.write_text("#!/bin/sh\necho 'custom check ok'\n", encoding="utf-8")
        doc_hook.chmod(0o755)

        inst = self._run(mini_repo / "bin" / "install", [])
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        self.assertEqual(
            hook_out.read_text(encoding="utf-8").strip(), "installed=1 changed=1"
        )

        doc = self._run(mini_repo / "bin" / "doctor", [])
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        self.assertIn("custom check ok", doc.stdout)

    def test_litellm_bash_profile_edge_cases(self) -> None:
        """Verify `LITELLM_MASTER_KEY` deduping, updating, and symlink preservation in `~/.bash_profile`."""
        self._install_fake_docker()
        env_content = (
            "LITELLM_MASTER_KEY=sk-real-master\n"
            "ANTHROPIC_API_KEY=sk-ant-real\n"
            "GEMINI_API_KEY=real-gemini-key\n"
        )
        repo = self._make_isolated_repo(repo_env_content=env_content)
        bin_doctor = repo / "bin" / "doctor"
        bin_install = repo / "bin" / "install"
        env_dir = self.home / "litellm-proxy"
        env_dir.mkdir(parents=True, exist_ok=True)
        env_file = env_dir / ".env"
        env_file.write_text(env_content, encoding="utf-8")
        env_file.chmod(0o600)

        # Existing ~/.bash_profile without trailing newline, with comments & similar var name.
        bash_profile = self.home / ".bash_profile"
        bash_profile.write_text(
            "# export LITELLM_MASTER_KEY=commented-out\n"
            "export LITELLM_MASTER_KEY_BACKUP=keep-this\n"
            "export PATH=\"$HOME/bin:$PATH\"",
            encoding="utf-8",
        )
        bash_profile.chmod(0o600)

        server = http.server.HTTPServer(("127.0.0.1", 0), _OkHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health_url = f"http://127.0.0.1:{server.server_port}/health/liveliness"

            # Install syncs all manifest files first, then adds export to ~/.bash_profile.
            # Run doctor before install to verify missing export detection (install manifest first).
            pre_sync = self._run(bin_install, ["--no-hooks", "litellm-proxy"])
            self.assertEqual(pre_sync.returncode, 0, pre_sync.stdout + pre_sync.stderr)

            doc_missing = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_missing.returncode, 1)
            self.assertIn(
                "~/.bash_profile is missing export LITELLM_MASTER_KEY",
                doc_missing.stdout,
            )

            # Install appends export on a new line, preserving existing content and mode.
            inst_add = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(inst_add.returncode, 0, inst_add.stdout + inst_add.stderr)
            self.assertIn("[ADDED] ~/.bash_profile", inst_add.stdout)
            self.assertEqual(stat.S_IMODE(bash_profile.stat().st_mode), 0o600)
            self.assertEqual(
                bash_profile.read_text(encoding="utf-8"),
                "# export LITELLM_MASTER_KEY=commented-out\n"
                "export LITELLM_MASTER_KEY_BACKUP=keep-this\n"
                "export PATH=\"$HOME/bin:$PATH\"\n"
                "export LITELLM_MASTER_KEY=sk-real-master\n"
                'export JUNIE_LITELLM_SESSION_ID=""\n',
            )

            # Second install reports already matches.
            inst_ok = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(inst_ok.returncode, 0, inst_ok.stdout + inst_ok.stderr)
            self.assertIn(
                "[OK] ~/.bash_profile: export LITELLM_MASTER_KEY already matches",
                inst_ok.stdout,
            )

            # Quoted matching value is accepted by doctor and untouched by install.
            bash_profile.write_text(
                'export LITELLM_MASTER_KEY="sk-real-master"\n'
                "export JUNIE_LITELLM_SESSION_ID=''\n",
                encoding="utf-8",
            )
            doc_quoted = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_quoted.returncode, 0, doc_quoted.stdout + doc_quoted.stderr)
            inst_quoted = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(inst_quoted.returncode, 0, inst_quoted.stdout + inst_quoted.stderr)
            self.assertIn("already matches", inst_quoted.stdout)
            self.assertEqual(
                bash_profile.read_text(encoding="utf-8"),
                'export LITELLM_MASTER_KEY="sk-real-master"\n'
                "export JUNIE_LITELLM_SESSION_ID=''\n",
            )

            # Duplicate export lines and non-empty session ID drift are flagged by doctor and cleaned up by install.
            bash_profile.write_text(
                "export LITELLM_MASTER_KEY=sk-old\n"
                "export PATH=\"$HOME/bin:$PATH\"\n"
                "export LITELLM_MASTER_KEY=sk-real-master\n"
                "export JUNIE_LITELLM_SESSION_ID=stale-uuid\n"
                'export JUNIE_LITELLM_SESSION_ID=""\n',
                encoding="utf-8",
            )
            doc_dup = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_dup.returncode, 1)
            self.assertIn("LITELLM_MASTER_KEY does not match", doc_dup.stdout)
            self.assertIn("JUNIE_LITELLM_SESSION_ID does not match", doc_dup.stdout)

            inst_dedup = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(inst_dedup.returncode, 0, inst_dedup.stdout + inst_dedup.stderr)
            self.assertIn("[UPDATED] ~/.bash_profile", inst_dedup.stdout)
            self.assertEqual(
                bash_profile.read_text(encoding="utf-8"),
                "export LITELLM_MASTER_KEY=sk-real-master\n"
                "export PATH=\"$HOME/bin:$PATH\"\n"
                'export JUNIE_LITELLM_SESSION_ID=""\n',
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_litellm_repo_env_syncs_and_updates_bash_profile(self) -> None:
        """Verify repo `/litellm-proxy.env` sync behavior and `~/.bash_profile` key updates."""
        self._install_fake_docker()
        initial_env = (
            "LITELLM_MASTER_KEY=sk-initial-key\n"
            "ANTHROPIC_API_KEY=sk-ant-real\n"
            "GEMINI_API_KEY=real-gemini-key\n"
        )
        repo = self._make_isolated_repo(repo_env_content=initial_env)
        bin_doctor = repo / "bin" / "doctor"
        bin_install = repo / "bin" / "install"
        repo_env = repo / "litellm-proxy.env"

        server = http.server.HTTPServer(("127.0.0.1", 0), _OkHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health_url = f"http://127.0.0.1:{server.server_port}/health/liveliness"

            # Initial install syncs repo /litellm-proxy.env and updates ~/.bash_profile.
            inst = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
            self.assertIn("installed=6", inst.stdout)
            self.assertNotIn("seeded=", inst.stdout)
            self.assertIn("[ADDED] ~/.bash_profile", inst.stdout)

            target_env = self.home / "litellm-proxy" / ".env"
            self.assertEqual(target_env.read_text(encoding="utf-8"), initial_env)
            self.assertEqual(stat.S_IMODE(target_env.stat().st_mode), 0o600)
            bash_profile = self.home / ".bash_profile"
            self.assertEqual(
                bash_profile.read_text(encoding="utf-8"),
                'export LITELLM_MASTER_KEY=sk-initial-key\nexport JUNIE_LITELLM_SESSION_ID=""\n',
            )

            doc_ok = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)

            # Rotate LITELLM_MASTER_KEY in repo's litellm-proxy/.env.
            rotated_env = (
                "LITELLM_MASTER_KEY=sk-rotated-key\n"
                "ANTHROPIC_API_KEY=sk-ant-real\n"
                "GEMINI_API_KEY=real-gemini-key\n"
            )
            repo_env.write_text(rotated_env, encoding="utf-8")

            # Doctor catches the sha256 mismatch on ~/litellm-proxy/.env.
            doc_drift = self._run(
                bin_doctor,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(doc_drift.returncode, 1)
            self.assertIn("sha256 mismatch: ~/litellm-proxy/.env", doc_drift.stdout)

            # Install updates ~/litellm-proxy/.env, updates ~/.bash_profile, and restarts compose.
            self.docker_log.unlink(missing_ok=True)
            inst_rotate = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(
                inst_rotate.returncode, 0, inst_rotate.stdout + inst_rotate.stderr
            )
            self.assertIn("updated=1", inst_rotate.stdout)
            self.assertIn("[UPDATED] ~/litellm-proxy/.env", inst_rotate.stdout)
            self.assertIn("[UPDATED] ~/.bash_profile: updated export LITELLM_MASTER_KEY", inst_rotate.stdout)
            self.assertNotIn("LITELLM_MASTER_KEY already matches", inst_rotate.stdout)
            self.assertEqual(target_env.read_text(encoding="utf-8"), rotated_env)
            self.assertEqual(
                bash_profile.read_text(encoding="utf-8"),
                'export LITELLM_MASTER_KEY=sk-rotated-key\nexport JUNIE_LITELLM_SESSION_ID=""\n',
            )
            rotated_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any("compose" in c and " down" in c for c in rotated_cmds))
            self.assertTrue(
                any("compose" in c and " up -d --wait" in c for c in rotated_cmds)
            )

            # Re-running install when nothing changed skips compose restart and reports already matches.
            self.docker_log.unlink(missing_ok=True)
            inst_noop = self._run(
                bin_install,
                ["litellm-proxy"],
                extra_env={"LITELLM_HEALTH_URL": health_url},
            )
            self.assertEqual(
                inst_noop.returncode, 0, inst_noop.stdout + inst_noop.stderr
            )
            self.assertIn("unchanged=6", inst_noop.stdout)
            self.assertIn(
                "[OK] ~/.bash_profile: export LITELLM_MASTER_KEY already matches",
                inst_noop.stdout,
            )
            noop_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
            self.assertFalse(any("compose" in c and " down" in c for c in noop_cmds))
            self.assertFalse(
                any("compose" in c and " up -d --wait" in c for c in noop_cmds)
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_install_status_line_colors_under_tty(self) -> None:
        """Verify `Install Status:` uses green/yellow/red ANSI colors when attached to a TTY."""
        mini_repo = self.tmp / "color_repo"
        shutil.copytree(
            REPO_ROOT / "bin",
            mini_repo / "bin",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )

        alpha = mini_repo / "alpha"
        alpha.mkdir(parents=True)
        (alpha / "a.conf").write_text("a=1\n", encoding="utf-8")
        (alpha / "manifest").write_text(
            "0644 a.conf ~/.alpha/a.conf\n", encoding="utf-8"
        )

        beta = mini_repo / "beta"
        (beta / "hooks").mkdir(parents=True)
        (beta / "b.conf").write_text("b=1\n", encoding="utf-8")
        (beta / "manifest").write_text(
            "0644 b.conf ~/.beta/b.conf\n", encoding="utf-8"
        )
        fail_hook = beta / "hooks" / "post-install"
        fail_hook.write_text("#!/bin/sh\necho 'Error: hook boom'\nexit 1\n", encoding="utf-8")
        fail_hook.chmod(0o755)

        bin_install = mini_repo / "bin" / "install"

        # --dry-run with changes: yellow status line for alpha.
        rc_dry, out_dry = self._run_tty(bin_install, ["--dry-run", "alpha"])
        self.assertEqual(rc_dry, 0, out_dry)
        self.assertIn(
            "\033[33m  - alpha: installed=1, updated=0, unchanged=0, failed=0, hook=none\033[0m",
            out_dry,
        )

        # Real install with changes: also yellow status line for alpha.
        rc_inst, out_inst = self._run_tty(bin_install, ["alpha"])
        self.assertEqual(rc_inst, 0, out_inst)
        self.assertIn(
            "\033[33m  - alpha: installed=1, updated=0, unchanged=0, failed=0, hook=none\033[0m",
            out_inst,
        )
        self.assertNotIn("Failed Checks:", out_inst)

        # Second run with no changes for alpha (green) and failing hook for beta (red even with install change).
        rc_both, out_both = self._run_tty(bin_install, [])
        self.assertEqual(rc_both, 1, out_both)
        self.assertIn(
            "\033[32m  - alpha: installed=0, updated=0, unchanged=1, failed=0, hook=none\033[0m",
            out_both,
        )
        self.assertIn(
            "\033[31m  - beta: installed=1, updated=0, unchanged=0, failed=1, hook=failed (exit 1)\033[0m",
            out_both,
        )
        self.assertIn("Failed Checks:", out_both)
        self.assertIn("hooks/post-install failed (exit 1): Error: hook boom", out_both)

    def test_doctor_and_install_failed_checks_summary_at_bottom(self) -> None:
        """Verify `Failed Checks:` groups manifest and hook failures at the end of output."""
        self._install_fake_docker(
            containers=[
                {"Service": "litellm", "State": "running", "Health": ""},
                {
                    "Service": "gemini-decision-adapter",
                    "State": "running",
                    "Health": "unhealthy",
                },
                {"Service": "db", "State": "running", "Health": "healthy"},
            ]
        )
        repo = self._make_isolated_repo(
            repo_env_content=(
                "LITELLM_MASTER_KEY=sk-local-test\n"
                "ANTHROPIC_API_KEY=sk-ant-test\n"
                "GEMINI_API_KEY=test-gemini-key\n"
            )
        )
        bin_doctor = repo / "bin" / "doctor"
        bin_install = repo / "bin" / "install"

        # Add a custom third system with a failing doctor hook that prints no [FAIL] tag.
        gamma = repo / "gamma"
        (gamma / "hooks").mkdir(parents=True)
        (gamma / "g.conf").write_text("ok\n", encoding="utf-8")
        (gamma / "manifest").write_text(
            "0644 g.conf ~/.gamma/g.conf\n", encoding="utf-8"
        )
        gamma_doc = gamma / "hooks" / "doctor"
        gamma_doc.write_text("#!/bin/sh\necho 'gamma daemon down'\nexit 2\n", encoding="utf-8")
        gamma_doc.chmod(0o755)

        # Install litellm-proxy and gamma cleanly, leaving safehouse missing its binaries.
        inst_ok = self._run(bin_install, ["gamma"])
        self.assertEqual(inst_ok.returncode, 0, inst_ok.stdout + inst_ok.stderr)
        self.assertNotIn("Failed Checks:", inst_ok.stdout)

        inst_lp = self._run(bin_install, ["litellm-proxy"])
        self.assertEqual(inst_lp.returncode, 0, inst_lp.stdout + inst_lp.stderr)

        # Doctor across gamma, litellm-proxy, and safehouse shows Failed Checks at the bottom after Summary.
        doc = self._run(bin_doctor, [])
        self.assertEqual(doc.returncode, 1)
        summary_idx = doc.stdout.index("Summary:")
        failed_idx = doc.stdout.index("Failed Checks:")
        self.assertGreater(failed_idx, summary_idx)

        failed_section = doc.stdout[failed_idx:]
        self.assertIn("  - gamma:", failed_section)
        self.assertIn("    - hooks/doctor failed (exit 2): gamma daemon down", failed_section)
        self.assertIn("  - litellm-proxy:", failed_section)
        self.assertIn(
            "    - hooks/doctor: service 'gemini-decision-adapter' is unhealthy (state=running, health=unhealthy)",
            failed_section,
        )
        self.assertIn("  - safehouse:", failed_section)
        self.assertIn("    - missing: ~/bin/junie-safehouse", failed_section)
        self.assertIn("    - hooks/doctor: missing safehouse binary:", failed_section)

        # Install failure across multiple systems (directory target conflict + docker daemon down).
        (self.home / ".gamma" / "g.conf").unlink()
        (self.home / ".gamma" / "g.conf").mkdir()
        self._install_fake_docker(daemon_ok=False)
        inst_fail = self._run(bin_install, ["--force", "gamma", "litellm-proxy"])
        self.assertEqual(inst_fail.returncode, 1)
        status_idx = inst_fail.stdout.index("Install Status:")
        inst_failed_idx = inst_fail.stdout.index("Failed Checks:")
        self.assertGreater(inst_failed_idx, status_idx)

        inst_failed_section = inst_fail.stdout[inst_failed_idx:]
        self.assertIn("  - gamma:", inst_failed_section)
        self.assertIn("    - target is a directory: ~/.gamma/g.conf", inst_failed_section)
        self.assertIn("  - litellm-proxy:", inst_failed_section)
        self.assertIn(
            "    - hooks/post-install failed (exit 1): Error: Docker daemon is not running or not reachable",
            inst_failed_section,
        )

    def _fake_mise_script(self, log_path: Path, *, installed_tools: bool = True) -> str:
        """Generate a stateful `mise` shim supporting tool specs, `env --json`, and `docmancer`."""
        return f"""#!/usr/bin/env python3
import json
import os
import sys
import tomllib
from pathlib import Path

log_file = Path({str(log_path)!r})
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
home = Path.home()
cfg_path = home / ".config" / "mise" / "config.toml"
conf_d = home / ".config" / "mise" / "conf.d"
state_path = home / ".fake_mise_installed.json"

def load_tools():
    if not cfg_path.is_file():
        return {{}}
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    out = {{}}
    for k, v in data.get("tools", {{}}).items():
        if isinstance(v, dict):
            ver = str(v.get("version", ""))
            opts = {{str(ok): (",".join(ov) if isinstance(ov, list) else str(ov)) for ok, ov in v.items() if ok != "version"}}
            out[str(k)] = {{"version": ver, "options": opts}}
        else:
            out[str(k)] = {{"version": str(v), "options": {{}}}}
    return out

def write_tools(tools):
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["[tools]"]
    for k, spec in sorted(tools.items()):
        key_fmt = f'"{{k}}"' if ":" in k else k
        if spec["options"]:
            opts_parts = [f'version = "{{spec["version"]}}"']
            for ok, ov in sorted(spec["options"].items()):
                opts_parts.append(f'{{ok}} = "{{ov}}"')
            lines.append(f'{{key_fmt}} = {{{{ {{", ".join(opts_parts)}} }}}}')
        else:
            lines.append(f'{{key_fmt}} = "{{spec["version"]}}"')
    cfg_path.write_text("\\n".join(lines) + "\\n", encoding="utf-8")

def load_state():
    if state_path.is_file():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {{"installed": {installed_tools!r}, "installed_tools": {{}}}}

def save_state(state):
    state_path.write_text(json.dumps(state), encoding="utf-8")

def ensure_docmancer_bins(ver, extras, with_pkgs=""):
    base = home / ".local" / "share" / "mise" / "installs" / "pipx-docmancer" / ver
    py_bin = base / "docmancer" / "bin" / "python"
    doc_bin = base / "bin" / "docmancer"
    marker = base / "extras.txt"
    with_marker = base / "with.txt"
    chromium_marker = home / "Library" / "Caches" / "ms-playwright" / "chromium-installed"
    py_bin.parent.mkdir(parents=True, exist_ok=True)
    doc_bin.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(extras, encoding="utf-8")
    with_marker.write_text(with_pkgs, encoding="utf-8")
    py_bin.write_text(
        f'''#!{{sys.executable}}
import sys
from pathlib import Path
extras = [e.strip() for e in Path({{str(marker)!r}}).read_text(encoding="utf-8").split(",") if e.strip()]
with_pkgs = [p.lower() for p in Path({{str(with_marker)!r}}).read_text(encoding="utf-8").split(",") if p]
chromium_marker = Path({{str(chromium_marker)!r}})
if len(sys.argv) >= 3 and sys.argv[1] == "-c" and "import openai" in sys.argv[2]:
    if "embeddings-openai" in extras:
        sys.exit(0)
    print("ModuleNotFoundError: No module named 'openai'", file=sys.stderr)
    sys.exit(1)
if len(sys.argv) >= 3 and sys.argv[1] == "-c" and "import socks" in sys.argv[2]:
    if "pysocks" in with_pkgs:
        sys.exit(0)
    print("ModuleNotFoundError: No module named 'socks'", file=sys.stderr)
    sys.exit(1)
if len(sys.argv) >= 3 and sys.argv[1] == "-c" and "import playwright" in sys.argv[2]:
    if "browser" in extras:
        sys.exit(0)
    print("ModuleNotFoundError: No module named 'playwright'", file=sys.stderr)
    sys.exit(1)
if len(sys.argv) >= 3 and sys.argv[1] == "-c" and "chromium.executable_path" in sys.argv[2]:
    if "browser" in extras and chromium_marker.is_file():
        sys.exit(0)
    sys.exit(1)
if sys.argv[1:] == ["-m", "playwright", "install", "chromium"]:
    if "browser" not in extras:
        print("No module named playwright", file=sys.stderr)
        sys.exit(1)
    chromium_marker.parent.mkdir(parents=True, exist_ok=True)
    chromium_marker.write_text("installed", encoding="utf-8")
    sys.exit(0)
sys.exit(0)
''',
        encoding="utf-8",
    )
    py_bin.chmod(0o755)
    doc_bin.write_text(f"#!{{py_bin}}\\n", encoding="utf-8")
    doc_bin.chmod(0o755)
    return doc_bin

def parse_cli_spec(spec):
    name_part, ver = spec.rsplit("@", 1)
    opts = {{}}
    if "[" in name_part and name_part.endswith("]"):
        name, opt_str = name_part[:-1].split("[", 1)
        last_key = None
        for item in opt_str.split(","):
            if "=" in item:
                ok, ov = item.split("=", 1)
                last_key = ok.strip()
                opts[last_key] = ov.strip()
            elif last_key is not None:
                opts[last_key] = opts[last_key] + "," + item.strip()
        return name, ver, opts
    return name_part, ver, opts

def load_conf_d_env():
    env_map = {{}}
    if conf_d.is_dir():
        for p in sorted(conf_d.glob("*.toml")):
            data = tomllib.loads(p.read_text(encoding="utf-8"))
            for k, v in data.get("env", {{}}).items():
                env_map[str(k)] = str(v)
    return env_map

if args == ["--version"]:
    print("2026.11.14 macos-arm64 (fake)")
    sys.exit(0)

if args[:2] == ["use", "--global"]:
    tools = load_tools()
    state = load_state()
    state["installed"] = True
    inst_map = state.setdefault("installed_tools", {{}})
    for spec in args[2:]:
        name, ver, opts = parse_cli_spec(spec)
        tools[name] = {{"version": ver, "options": opts}}
        # Mimic real mise: only install if not already installed at that version.
        if name not in inst_map or inst_map[name].get("version") != ver:
            inst_map[name] = {{"version": ver, "extras": opts.get("extras", ""), "with": opts.get("with", "")}}
            if name == "pipx:docmancer":
                ensure_docmancer_bins(ver, opts.get("extras", ""), opts.get("with", ""))
    write_tools(tools)
    save_state(state)
    sys.exit(0)

if args[:2] == ["install", "--force"]:
    tools = load_tools()
    state = load_state()
    inst_map = state.setdefault("installed_tools", {{}})
    for spec in args[2:]:
        name, ver, _ = parse_cli_spec(spec)
        cfg_spec = tools.get(name, {{"version": ver, "options": {{}}}})
        extras = cfg_spec["options"].get("extras", "")
        with_pkgs = cfg_spec["options"].get("with", "")
        inst_map[name] = {{"version": cfg_spec["version"], "extras": extras, "with": with_pkgs}}
        if name == "pipx:docmancer":
            ensure_docmancer_bins(cfg_spec["version"], extras, with_pkgs)
    save_state(state)
    sys.exit(0)

if args == ["ls", "--global", "--json"]:
    tools = load_tools()
    state = load_state()
    is_installed = state.get("installed", {installed_tools!r})
    out = {{}}
    for name, spec in tools.items():
        ver = spec["version"]
        out[name] = [{{"version": ver, "requested_version": ver, "installed": is_installed, "active": is_installed}}]
    print(json.dumps(out))
    sys.exit(0)

if args == ["env", "--json"]:
    print(json.dumps(load_conf_d_env()))
    sys.exit(0)

if args == ["which", "docmancer"]:
    tools = load_tools()
    if "pipx:docmancer" not in tools:
        print("docmancer not installed", file=sys.stderr)
        sys.exit(1)
    spec = tools["pipx:docmancer"]
    ver = spec["version"]
    state = load_state()
    inst_info = state.get("installed_tools", {{}}).get("pipx:docmancer")
    extras = inst_info["extras"] if inst_info else spec["options"].get("extras", "")
    with_pkgs = inst_info.get("with", "") if inst_info else spec["options"].get("with", "")
    doc_bin = ensure_docmancer_bins(ver, extras, with_pkgs)
    print(str(doc_bin))
    sys.exit(0)

if len(args) >= 3 and args[0] == "exec" and args[1] == "--":
    cmd = args[2:]
    if cmd == ["docmancer", "--version"]:
        tools = load_tools()
        if "pipx:docmancer" not in tools:
            print("docmancer not installed", file=sys.stderr)
            sys.exit(1)
        print("docmancer 0.9.17")
        sys.exit(0)

sys.exit(0)
"""

    def test_mise_install_downloads_binary_syncs_bash_profile_and_global_tools(self) -> None:
        """Verify `mise` downloads `~/bin/mise`, hooks `~/.bash_profile`, and installs tools."""
        mise_log = self.tmp / "mise.log"
        fake_binary_bytes = self._fake_mise_script(mise_log).encode("utf-8")
        fake_sha = hashlib.sha256(fake_binary_bytes).hexdigest()
        shasums_bytes = "".join(
            f"{fake_sha}  ./mise-v2026.11.14-{os_name}-{arch}\n"
            for os_name in ("macos", "linux")
            for arch in ("arm64", "x64")
        ).encode("utf-8")

        class _MiseReleaseHandler(http.server.BaseHTTPRequestHandler):
            def do_HEAD(self):
                if self.path == "/releases/latest":
                    self.send_response(302)
                    self.send_header("Location", "/releases/tag/v2026.11.14")
                    self.end_headers()
                    return
                if self.path == "/releases/tag/v2026.11.14":
                    self.send_response(200)
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def do_GET(self):
                if self.path == "/releases/latest":
                    self.send_response(302)
                    self.send_header("Location", "/releases/tag/v2026.11.14")
                    self.end_headers()
                    return
                if self.path == "/releases/tag/v2026.11.14":
                    self.send_response(200)
                    self.end_headers()
                    return
                if self.path == "/releases/download/v2026.11.14/SHASUMS256.txt":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(shasums_bytes)))
                    self.end_headers()
                    self.wfile.write(shasums_bytes)
                    return
                if self.path.startswith("/releases/download/v2026.11.14/mise-v2026.11.14-"):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(fake_binary_bytes)))
                    self.end_headers()
                    self.wfile.write(fake_binary_bytes)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), _MiseReleaseHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        extra_env = {
            "MISE_RELEASES_LATEST_URL": f"{base_url}/releases/latest",
            "MISE_RELEASES_DOWNLOAD_BASE": f"{base_url}/releases/download",
        }
        try:
            # Pre-install doctor fails because ~/bin/mise and ~/.bash_profile are missing.
            pre = self._run(BIN_DOCTOR, ["mise"], extra_env=extra_env)
            self.assertEqual(pre.returncode, 1)
            self.assertIn("missing ~/bin/mise", pre.stdout)
            self.assertIn("~/.bash_profile does not exist", pre.stdout)

            # Seed ~/.bash_profile with commented hook + direnv hook to verify placement.
            bash_profile = self.home / ".bash_profile"
            bash_profile.write_text(
                '# eval "$(mise activate bash)"\n'
                'eval "$(/opt/homebrew/bin/brew shellenv)"\n'
                'eval "$(direnv hook bash)"\n',
                encoding="utf-8",
            )
            bash_profile.chmod(0o600)

            inst = self._run(BIN_INSTALL, ["mise"], extra_env=extra_env)
            self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
            self.assertIn("[INSTALLED] ~/bin/mise", inst.stdout)
            self.assertIn("[ADDED] ~/.bash_profile", inst.stdout)
            self.assertIn("Configured and installed global mise tools", inst.stdout)

            mise_bin = self.home / "bin" / "mise"
            self.assertTrue(mise_bin.is_file())
            self.assertEqual(stat.S_IMODE(mise_bin.stat().st_mode), 0o755)

            profile_lines = bash_profile.read_text(encoding="utf-8").splitlines()
            self.assertEqual(stat.S_IMODE(bash_profile.stat().st_mode), 0o600)
            self.assertIn('eval "$(mise activate bash)"', profile_lines)
            self.assertLess(
                profile_lines.index('eval "$(mise activate bash)"'),
                profile_lines.index('eval "$(direnv hook bash)"'),
            )

            cfg_toml = self.home / ".config" / "mise" / "config.toml"
            cfg_text = cfg_toml.read_text(encoding="utf-8")
            self.assertIn('node = "lts"', cfg_text)
            self.assertIn('"npm:mcporter" = "0.17.1"', cfg_text)
            self.assertIn('python = "3.15"', cfg_text)
            self.assertIn('uv = "0.13.10"', cfg_text)
            self.assertIn('yarn = "1"', cfg_text)
            self.assertIn(
                '"pipx:docmancer" = { version = "0.9.17", extras = "browser,embeddings-openai", with = "pysocks" }',
                cfg_text,
            )

            # Doctor passes now.
            doc_ok = self._run(BIN_DOCTOR, ["mise"], extra_env=extra_env)
            self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)

            # Re-running install is idempotent and skips re-downloading or re-running mise use.
            mise_log.unlink(missing_ok=True)
            reinst = self._run(BIN_INSTALL, ["mise"], extra_env=extra_env)
            self.assertEqual(reinst.returncode, 0, reinst.stdout + reinst.stderr)
            self.assertIn("already installed", reinst.stdout)
            self.assertIn("already includes", reinst.stdout)
            self.assertIn("already configured and installed", reinst.stdout)
            logged_cmds = mise_log.read_text(encoding="utf-8").splitlines()
            self.assertFalse(any(c.startswith("use --global") for c in logged_cmds))

            # Simulating an older install without the embeddings-openai extra triggers forced reinstall.
            cfg_toml.write_text(
                '[tools]\n"pipx:docmancer" = "0.9.17"\npython = "3.15"\nuv = "0.13.10"\n',
                encoding="utf-8",
            )
            state_path = self.home / ".fake_mise_installed.json"
            state_path.write_text(
                json.dumps(
                    {
                        "installed": True,
                        "installed_tools": {
                            "pipx:docmancer": {"version": "0.9.17", "extras": ""},
                            "python": {"version": "3.15", "extras": ""},
                            "uv": {"version": "0.13.10", "extras": ""},
                        },
                    }
                ),
                encoding="utf-8",
            )
            doc_old = self._run(BIN_DOCTOR, ["mise"], extra_env=extra_env)
            self.assertEqual(doc_old.returncode, 1)
            self.assertIn(
                "expected 'pipx:docmancer[extras=browser,embeddings-openai,with=pysocks]@0.9.17'",
                doc_old.stdout,
            )

            mise_log.unlink(missing_ok=True)
            upgrade_inst = self._run(BIN_INSTALL, ["mise"], extra_env=extra_env)
            self.assertEqual(upgrade_inst.returncode, 0, upgrade_inst.stdout + upgrade_inst.stderr)
            upgrade_cmds = mise_log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any(c.startswith("use --global") for c in upgrade_cmds))
            self.assertTrue(
                any(c == "install --force pipx:docmancer@0.9.17" for c in upgrade_cmds),
                upgrade_cmds,
            )
            doc_after_upgrade = self._run(BIN_DOCTOR, ["mise"], extra_env=extra_env)
            self.assertEqual(doc_after_upgrade.returncode, 0, doc_after_upgrade.stdout + doc_after_upgrade.stderr)

            # Removing mise activate from ~/.bash_profile makes doctor fail.
            bash_profile.write_text('eval "$(direnv hook bash)"\n', encoding="utf-8")
            doc_missing_hook = self._run(BIN_DOCTOR, ["mise"], extra_env=extra_env)
            self.assertEqual(doc_missing_hook.returncode, 1)
            self.assertIn('missing `eval "$(mise activate bash)"`', doc_missing_hook.stdout)
        finally:
            server.shutdown()
            server.server_close()

    def test_docmancer_install_and_doctor(self) -> None:
        """Verify `docmancer` Mise env wiring and `openai`/`socks` dependency checks."""
        mise_log = self.tmp / "docmancer_mise.log"
        mise_bin = self.home / "bin" / "mise"
        mise_bin.parent.mkdir(parents=True, exist_ok=True)
        mise_bin.write_text(self._fake_mise_script(mise_log), encoding="utf-8")
        mise_bin.chmod(0o755)

        # Install docmancer files (--no-hooks first to test doctor before global tools exist).
        inst_no_hooks = self._run(BIN_INSTALL, ["--no-hooks", "docmancer"])
        self.assertEqual(inst_no_hooks.returncode, 0, inst_no_hooks.stdout + inst_no_hooks.stderr)
        self.assertIn("installed=3", inst_no_hooks.stdout)

        yaml_path = self.home / ".docmancer" / "docmancer.yaml"
        conf_d_path = self.home / ".config" / "mise" / "conf.d" / "docmancer.toml"
        skill_path = self.home / ".junie" / "skills" / "docmancer" / "SKILL.md"
        self.assertTrue(yaml_path.is_file())
        self.assertTrue(conf_d_path.is_file())
        self.assertTrue(skill_path.is_file())

        yaml_text = yaml_path.read_text(encoding="utf-8")
        self.assertIn('db_path: "./docmancer.db"', yaml_text)
        self.assertIn('provider: "openai"', yaml_text)
        self.assertIn('model: "embeddinggemma-2:740m"', yaml_text)

        conf_d_text = conf_d_path.read_text(encoding="utf-8")
        self.assertIn('OPENAI_BASE_URL = "http://localhost:11434/v1"', conf_d_text)
        self.assertIn('OPENAI_API_KEY = "ollama"', conf_d_text)

        skill_text = skill_path.read_text(encoding="utf-8")
        self.assertIn("mise exec -- docmancer", skill_text)
        self.assertIn("docmancer docs query", skill_text)
        self.assertIn("docmancer docs sync", skill_text)
        self.assertIn("--format json", skill_text)
        self.assertIn("--expand page", skill_text)
        self.assertNotIn(".estel-local", skill_text)
        self.assertNotIn("docmancer section", skill_text)
        self.assertNotIn("docmancer page", skill_text)
        self.assertNotIn("docs refresh", skill_text)
        self.assertNotIn("--source ", skill_text)
        self.assertNotIn("--name ", skill_text)

        # Doctor fails because pipx:docmancer is not yet configured in ~/.config/mise/config.toml.
        doc_before_tools = self._run(BIN_DOCTOR, ["docmancer"])
        self.assertEqual(doc_before_tools.returncode, 1)
        self.assertIn("mise exec -- docmancer --version failed", doc_before_tools.stdout)

        # Configure global tools without extras or pysocks: doctor fails on all three.
        cfg_toml = self.home / ".config" / "mise" / "config.toml"
        cfg_toml.write_text(
            '[tools]\n"pipx:docmancer" = "0.9.17"\npython = "3.15"\nuv = "0.13.10"\n',
            encoding="utf-8",
        )
        doc_missing_extra = self._run(BIN_DOCTOR, ["docmancer"])
        self.assertEqual(doc_missing_extra.returncode, 1)
        self.assertIn("missing the 'embeddings-openai' extra", doc_missing_extra.stdout)
        self.assertIn("missing the 'pysocks' dependency", doc_missing_extra.stdout)
        self.assertIn("missing the 'browser' extra", doc_missing_extra.stdout)

        # Configure global tools with embeddings-openai extra only: doctor fails on missing pysocks and browser.
        cfg_toml.write_text(
            '[tools]\n"pipx:docmancer" = { version = "0.9.17", extras = "embeddings-openai" }\npython = "3.15"\nuv = "0.13.10"\n',
            encoding="utf-8",
        )
        doc_missing_socks = self._run(BIN_DOCTOR, ["docmancer"])
        self.assertEqual(doc_missing_socks.returncode, 1)
        self.assertIn("[OK] docmancer embeddings-openai extra (openai) is installed", doc_missing_socks.stdout)
        self.assertIn("missing the 'pysocks' dependency", doc_missing_socks.stdout)
        self.assertIn("missing the 'browser' extra", doc_missing_socks.stdout)

        # Configure global tools with browser, embeddings-openai, and pysocks, but without Chromium: doctor fails on Chromium.
        cfg_toml.write_text(
            '[tools]\n"pipx:docmancer" = { version = "0.9.17", extras = "browser,embeddings-openai", with = "pysocks" }\npython = "3.15"\nuv = "0.13.10"\n',
            encoding="utf-8",
        )
        doc_missing_chromium = self._run(BIN_DOCTOR, ["docmancer"])
        self.assertEqual(doc_missing_chromium.returncode, 1)
        self.assertIn("[OK] docmancer browser extra (playwright) is installed", doc_missing_chromium.stdout)
        self.assertIn("playwright chromium browser is not installed", doc_missing_chromium.stdout)

        # Running `bin/install docmancer` installs Playwright's Chromium binary via post-install hook.
        inst_with_hooks = self._run(BIN_INSTALL, ["docmancer"])
        self.assertEqual(inst_with_hooks.returncode, 0, inst_with_hooks.stdout + inst_with_hooks.stderr)
        self.assertIn("installed docmancer playwright chromium browser", inst_with_hooks.stdout)

        # Now docmancer doctor passes all checks.
        doc_ok = self._run(BIN_DOCTOR, ["docmancer"])
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)
        self.assertIn("OPENAI_BASE_URL=http://localhost:11434/v1", doc_ok.stdout)
        self.assertIn("[OK] mise exec -- docmancer (docmancer 0.9.17)", doc_ok.stdout)
        self.assertIn("[OK] docmancer embeddings-openai extra (openai) is installed", doc_ok.stdout)
        self.assertIn("[OK] docmancer pysocks dependency (socks) is installed", doc_ok.stdout)
        self.assertIn("[OK] docmancer browser extra (playwright) is installed", doc_ok.stdout)
        self.assertIn("[OK] docmancer playwright chromium browser is installed", doc_ok.stdout)

        # If conf.d env vars are removed, docmancer doctor detects the missing env vars.
        conf_d_path.write_text("[env]\n", encoding="utf-8")
        doc_no_env = self._run(BIN_DOCTOR, ["docmancer"])
        self.assertEqual(doc_no_env.returncode, 1)
        self.assertIn("Mise environment missing OPENAI_BASE_URL, OPENAI_API_KEY", doc_no_env.stdout)

    def test_junie_install_and_doctor(self) -> None:
        """Verify `junie` rule compilation, config rendering, skills sync, and doctor checks."""
        _, td_url = self._create_fake_task_dispatcher_repo()
        td_env = {"TASK_DISPATCHER_REPO_URL": td_url}
        agents_path = self.home / ".junie" / "AGENTS.md"
        config_path = self.home / ".junie" / "config.json"
        skill_path = self.home / ".junie" / "skills" / "personal-voice" / "SKILL.md"
        repo_skill_path = REPO_ROOT / "junie" / "skills" / "personal-voice" / "SKILL.md"
        repo_config_path = REPO_ROOT / "junie" / "config.json"
        manifest_count = 4
        expected_model_names = [
            "anthropic-ladder.json",
            "gemini-ladder.json",
            "litellm-claude-haiku-5-5-high.json",
            "litellm-claude-haiku-5-5-low.json",
            "litellm-claude-haiku-5-5-medium.json",
            "litellm-claude-opus-5-5-high.json",
            "litellm-claude-opus-5-5-low.json",
            "litellm-claude-opus-5-5-medium.json",
            "litellm-claude-sonnet-5-5-high.json",
            "litellm-claude-sonnet-5-5-low.json",
            "litellm-claude-sonnet-5-5-medium.json",
            "litellm-gemini-4-hydrogen-high.json",
            "litellm-gemini-4-hydrogen-low.json",
            "litellm-gemini-4-hydrogen-medium.json",
            "litellm-gemini-4-neon-high.json",
            "litellm-gemini-4-neon-low.json",
            "litellm-gemini-4-neon-medium.json",
        ]
        rule_files = sorted(
            (REPO_ROOT / "junie" / "rules").glob("*.md"),
            key=lambda p: p.name,
        )
        rule_path = rule_files[0]
        expected_text = (
            "\n\n".join(
                p.read_text(encoding="utf-8").replace("\r\n", "\n").strip("\n")
                for p in rule_files
            )
            + "\n"
        )
        expected_config = (
            repo_config_path.read_text(encoding="utf-8")
            .replace("\r\n", "\n")
            .replace("${HOME}", json.dumps(str(self.home))[1:-1])
        )
        expected_skill = repo_skill_path.read_text(encoding="utf-8")

        # Personal voice is an on-demand skill, not compiled into global rules.
        self.assertFalse((REPO_ROOT / "junie" / "rules" / "personal-voice.md").exists())
        self.assertTrue(repo_skill_path.is_file())
        self.assertFalse((REPO_ROOT / "junie" / "models").exists())

        # Pre-install doctor fails because ~/.junie/AGENTS.md, config.json, models, and skills are missing.
        pre = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(pre.returncode, 1)
        self.assertIn("missing: ~/.junie/skills/personal-voice/SKILL.md", pre.stdout)
        self.assertIn("missing: ~/.junie/models/anthropic-ladder.json", pre.stdout)
        self.assertIn("missing: ~/.junie/models/gemini-ladder.json", pre.stdout)
        self.assertIn("missing: ~/.junie/AGENTS.md", pre.stdout)
        self.assertIn("missing: ~/.junie/config.json", pre.stdout)

        # Dry run must not create ~/.junie/AGENTS.md, config.json, models, or ~/.junie/skills/*/SKILL.md.
        dry = self._run(BIN_INSTALL, ["--dry-run", "junie"])
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertFalse(agents_path.exists())
        self.assertFalse(config_path.exists())
        self.assertFalse(skill_path.exists())
        self.assertFalse((self.home / ".junie" / "models").exists())
        self.assertIn(f"installed={manifest_count}", dry.stdout)
        self.assertIn("hook=dry-run", dry.stdout)

        # Install creates the skills, models, ~/.junie/AGENTS.md, and ~/.junie/config.json with mode 0644.
        inst = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        self.assertIn(f"installed={manifest_count}", inst.stdout)
        self.assertIn("[INSTALLED] ~/.junie/llm-task-dispatcher", inst.stdout)
        self.assertIn("[OK] llm-task-dispatcher (2 installed, 0 updated, 0 unchanged)", inst.stdout)
        self.assertTrue((self.home / ".junie" / "commands" / "task-dispatcher.md").is_file())
        self.assertTrue((self.home / ".junie" / "agents" / "task-dispatcher-planning.md").is_file())
        self.assertIn("[INSTALLED] ~/.junie/skills/mcporter-add/SKILL.md", inst.stdout)
        self.assertIn("[INSTALLED] ~/.junie/skills/mcporter-migrate/SKILL.md", inst.stdout)
        self.assertIn("[INSTALLED] ~/.junie/skills/mcporter-sync/SKILL.md", inst.stdout)
        self.assertIn("[INSTALLED] ~/.junie/skills/personal-voice/SKILL.md", inst.stdout)
        self.assertIn("[INSTALLED] ~/.junie/models/anthropic-ladder.json", inst.stdout)
        self.assertIn("[INSTALLED] ~/.junie/models/gemini-ladder.json", inst.stdout)
        self.assertIn("[INSTALLED] ~/.junie/AGENTS.md", inst.stdout)
        self.assertIn("[INSTALLED] ~/.junie/config.json", inst.stdout)
        for model_name in expected_model_names:
            installed_model = self.home / ".junie" / "models" / model_name
            self.assertTrue(installed_model.is_file(), f"missing {model_name}")
            self.assertFalse(installed_model.is_symlink())
            self.assertEqual(stat.S_IMODE(installed_model.stat().st_mode), 0o644)
        self.assertFalse((self.home / ".junie" / "models" / "litellm-gemini-decision-1.json").exists())
        for skill_name in ("mcporter-add", "mcporter-migrate", "mcporter-sync"):
            extra_skill = self.home / ".junie" / "skills" / skill_name / "SKILL.md"
            self.assertTrue(extra_skill.is_file())
            self.assertEqual(stat.S_IMODE(extra_skill.stat().st_mode), 0o644)
        self.assertTrue(skill_path.is_file())
        self.assertFalse(skill_path.is_symlink())
        self.assertEqual(stat.S_IMODE(skill_path.stat().st_mode), 0o644)
        self.assertEqual(skill_path.read_text(encoding="utf-8"), expected_skill)
        self.assertTrue(agents_path.is_file())
        self.assertFalse(agents_path.is_symlink())
        self.assertEqual(stat.S_IMODE(agents_path.stat().st_mode), 0o644)
        self.assertEqual(agents_path.read_text(encoding="utf-8"), expected_text)
        self.assertNotIn("Personal Voice & Documentation Style", expected_text)
        self.assertTrue(config_path.is_file())
        self.assertFalse(config_path.is_symlink())
        self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o644)
        self.assertEqual(config_path.read_text(encoding="utf-8"), expected_config)
        self.assertEqual(
            json.loads(config_path.read_text(encoding="utf-8")),
            {
                "mcp-default-locations": False,
                "mcp-locations": [f"{self.home}/.junie/mcp/"],
            },
        )

        # Doctor passes now.
        doc_ok = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)
        self.assertIn("[OK] ~/.junie/skills/personal-voice/SKILL.md", doc_ok.stdout)
        self.assertIn("[OK] ~/.junie/models/anthropic-ladder.json", doc_ok.stdout)
        self.assertIn("[OK] ~/.junie/AGENTS.md", doc_ok.stdout)
        self.assertIn("[OK] ~/.junie/config.json", doc_ok.stdout)
        self.assertIn("[OK] ~/.junie/llm-task-dispatcher", doc_ok.stdout)
        self.assertIn("[OK] llm-task-dispatcher commands and agents match repo", doc_ok.stdout)

        # Re-running install is idempotent.
        reinst = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(reinst.returncode, 0, reinst.stdout + reinst.stderr)
        self.assertIn(f"unchanged={manifest_count}", reinst.stdout)
        self.assertIn("[OK] ~/.junie/skills/personal-voice/SKILL.md (unchanged)", reinst.stdout)
        self.assertIn("[OK] ~/.junie/models/anthropic-ladder.json (unchanged)", reinst.stdout)
        self.assertIn(
            f"[OK] ~/.junie/AGENTS.md (unchanged, {len(rule_files)} rule(s))",
            reinst.stdout,
        )
        self.assertIn("[OK] ~/.junie/config.json (unchanged)", reinst.stdout)
        self.assertIn("[OK] ~/.junie/llm-task-dispatcher (unchanged,", reinst.stdout)
        self.assertIn("[OK] llm-task-dispatcher (0 installed, 0 updated, 2 unchanged)", reinst.stdout)

        # Content drift triggers doctor failure and install repair.
        agents_path.write_text("# stale\n", encoding="utf-8")
        doc_drift = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_drift.returncode, 1)
        self.assertIn("sha256 mismatch: ~/.junie/AGENTS.md", doc_drift.stdout)

        fix_content = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(fix_content.returncode, 0, fix_content.stdout + fix_content.stderr)
        self.assertIn("[UPDATED] ~/.junie/AGENTS.md", fix_content.stdout)
        self.assertEqual(agents_path.read_text(encoding="utf-8"), expected_text)

        # Mode drift triggers doctor failure and install repair.
        agents_path.chmod(0o600)
        doc_mode = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_mode.returncode, 1)
        self.assertIn("mode mismatch: ~/.junie/AGENTS.md", doc_mode.stdout)

        fix_mode = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(fix_mode.returncode, 0, fix_mode.stdout + fix_mode.stderr)
        self.assertIn("mode 0600 -> 0644", fix_mode.stdout)
        self.assertEqual(stat.S_IMODE(agents_path.stat().st_mode), 0o644)

        # Symlink target is rejected by doctor and replaced with regular file by install.
        agents_path.unlink()
        agents_path.symlink_to(rule_path)
        doc_sym = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_sym.returncode, 1)
        self.assertIn("symlink (expected regular file): ~/.junie/AGENTS.md", doc_sym.stdout)

        fix_sym = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(fix_sym.returncode, 0, fix_sym.stdout + fix_sym.stderr)
        self.assertIn("symlink replaced", fix_sym.stdout)
        self.assertFalse(agents_path.is_symlink())
        self.assertEqual(agents_path.read_text(encoding="utf-8"), expected_text)

        # Config drift, mode drift, and symlink replacement for ~/.junie/config.json.
        config_path.write_text("{}\n", encoding="utf-8")
        doc_cfg_drift = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_cfg_drift.returncode, 1)
        self.assertIn("sha256 mismatch: ~/.junie/config.json", doc_cfg_drift.stdout)

        fix_cfg_content = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(fix_cfg_content.returncode, 0, fix_cfg_content.stdout + fix_cfg_content.stderr)
        self.assertIn("[UPDATED] ~/.junie/config.json", fix_cfg_content.stdout)
        self.assertEqual(config_path.read_text(encoding="utf-8"), expected_config)

        config_path.chmod(0o600)
        doc_cfg_mode = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_cfg_mode.returncode, 1)
        self.assertIn("mode mismatch: ~/.junie/config.json", doc_cfg_mode.stdout)

        fix_cfg_mode = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(fix_cfg_mode.returncode, 0, fix_cfg_mode.stdout + fix_cfg_mode.stderr)
        self.assertIn("mode 0600 -> 0644", fix_cfg_mode.stdout)
        self.assertEqual(stat.S_IMODE(config_path.stat().st_mode), 0o644)

        cfg_sentinel = self.tmp / "junie-config-sentinel.json"
        cfg_sentinel.write_text("keep-me\n", encoding="utf-8")
        config_path.unlink()
        config_path.symlink_to(cfg_sentinel)
        doc_cfg_sym = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_cfg_sym.returncode, 1)
        self.assertIn("symlink (expected regular file): ~/.junie/config.json", doc_cfg_sym.stdout)

        fix_cfg_sym = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(fix_cfg_sym.returncode, 0, fix_cfg_sym.stdout + fix_cfg_sym.stderr)
        self.assertIn("symlink replaced", fix_cfg_sym.stdout)
        self.assertFalse(config_path.is_symlink())
        self.assertEqual(config_path.read_text(encoding="utf-8"), expected_config)
        self.assertEqual(cfg_sentinel.read_text(encoding="utf-8"), "keep-me\n")

    def test_junie_task_dispatcher_update_and_doctor(self) -> None:
        """Verify shallow clone updates, drift detection, and `--force` recovery for `llm-task-dispatcher`."""
        origin, td_url = self._create_fake_task_dispatcher_repo("td_update_origin")
        td_env = {"TASK_DISPATCHER_REPO_URL": td_url}
        td_clone = self.home / ".junie" / "llm-task-dispatcher"
        cmd_file = self.home / ".junie" / "commands" / "task-dispatcher.md"

        inst = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        rev_count = subprocess.run(
            ["git", "-C", str(td_clone), "rev-list", "--count", "HEAD"],
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(rev_count.stdout.strip(), "1")

        # Installed file drift fails `bin/doctor junie` and is repaired by `bin/install junie`.
        cmd_file.write_text("# drifted\n", encoding="utf-8")
        doc_drift = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_drift.returncode, 1)
        self.assertIn("llm-task-dispatcher doctor:", doc_drift.stdout)
        self.assertIn("differs", doc_drift.stdout)

        repaired = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        self.assertIn("0 installed, 1 updated, 1 unchanged", repaired.stdout)
        self.assertEqual(
            cmd_file.read_text(encoding="utf-8"), "# Task Dispatcher\n\nVersion 1.\n"
        )

        # Upstream commit updates the shallow clone and re-syncs installed files.
        (origin / "commands" / "task-dispatcher.md").write_text(
            "# Task Dispatcher\n\nVersion 2.\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(origin), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(origin), "commit", "-q", "-m", "v2"],
            check=True,
        )
        updated = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertIn("[UPDATED] ~/.junie/llm-task-dispatcher", updated.stdout)
        self.assertIn("0 installed, 1 updated, 1 unchanged", updated.stdout)
        self.assertEqual(
            cmd_file.read_text(encoding="utf-8"), "# Task Dispatcher\n\nVersion 2.\n"
        )
        rev_count_after = subprocess.run(
            ["git", "-C", str(td_clone), "rev-list", "--count", "HEAD"],
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(rev_count_after.stdout.strip(), "1")

        # Local modifications block update unless `--force` is passed.
        (td_clone / "commands" / "task-dispatcher.md").write_text(
            "# dirty\n", encoding="utf-8"
        )
        dirty = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(dirty.returncode, 1)
        self.assertIn("has local modifications", dirty.stdout)

        forced = self._run(BIN_INSTALL, ["--force", "junie"], extra_env=td_env)
        self.assertEqual(forced.returncode, 0, forced.stdout + forced.stderr)
        self.assertEqual(
            (td_clone / "commands" / "task-dispatcher.md").read_text(encoding="utf-8"),
            "# Task Dispatcher\n\nVersion 2.\n",
        )

        # Non-git directory at ~/.junie/llm-task-dispatcher fails doctor and requires `--force` to replace.
        shutil.rmtree(td_clone)
        td_clone.mkdir(parents=True)
        (td_clone / "stray.txt").write_text("stray\n", encoding="utf-8")
        doc_missing_git = self._run(BIN_DOCTOR, ["junie"])
        self.assertEqual(doc_missing_git.returncode, 1)
        self.assertIn("missing: ~/.junie/llm-task-dispatcher", doc_missing_git.stdout)

        blocked = self._run(BIN_INSTALL, ["junie"], extra_env=td_env)
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("exists and is not a git repo", blocked.stdout)

        replaced = self._run(BIN_INSTALL, ["--force", "junie"], extra_env=td_env)
        self.assertEqual(replaced.returncode, 0, replaced.stdout + replaced.stderr)
        self.assertIn("[INSTALLED] ~/.junie/llm-task-dispatcher", replaced.stdout)

    def test_junie_task_dispatcher_env_sync_and_doctor(self) -> None:
        """Verify repo-root `llm-task-dispatcher.env` syncs to `~/.junie/llm-task-dispatcher/.env` before install/doctor."""
        repo = self.tmp / "junie_env_repo"
        shutil.copytree(
            REPO_ROOT / "bin",
            repo / "bin",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copytree(
            REPO_ROOT / "junie",
            repo / "junie",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (repo / "litellm-proxy").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            REPO_ROOT / "litellm-proxy" / "config.yaml",
            repo / "litellm-proxy" / "config.yaml",
        )

        _, td_url = self._create_fake_task_dispatcher_repo("td_env_origin")
        td_env = {"TASK_DISPATCHER_REPO_URL": td_url}
        bin_install = repo / "bin" / "install"
        bin_doctor = repo / "bin" / "doctor"

        repo_env = repo / "llm-task-dispatcher.env"
        initial_env = "JUNIE_DEFAULT_MODEL=anthropic-ladder\n"
        repo_env.write_text(initial_env, encoding="utf-8")
        repo_env.chmod(0o600)

        target_env = self.home / ".junie" / "llm-task-dispatcher" / ".env"

        inst = self._run(bin_install, ["junie"], extra_env=td_env)
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        self.assertIn("[INSTALLED] ~/.junie/llm-task-dispatcher/.env", inst.stdout)
        self.assertTrue(target_env.is_file())
        self.assertEqual(target_env.read_text(encoding="utf-8"), initial_env)
        self.assertEqual(stat.S_IMODE(target_env.stat().st_mode), 0o600)

        doc_ok = self._run(bin_doctor, ["junie"])
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)
        self.assertIn("[OK] ~/.junie/llm-task-dispatcher/.env", doc_ok.stdout)

        reinst = self._run(bin_install, ["junie"], extra_env=td_env)
        self.assertEqual(reinst.returncode, 0, reinst.stdout + reinst.stderr)
        self.assertIn(
            "[OK] ~/.junie/llm-task-dispatcher/.env (unchanged, llm-task-dispatcher.env)",
            reinst.stdout,
        )

        # Drift on deployed .env fails doctor and is repaired by install.
        target_env.write_text("JUNIE_DEFAULT_MODEL=stale\n", encoding="utf-8")
        doc_drift = self._run(bin_doctor, ["junie"])
        self.assertEqual(doc_drift.returncode, 1)
        self.assertIn("sha256 mismatch: ~/.junie/llm-task-dispatcher/.env", doc_drift.stdout)

        repaired = self._run(bin_install, ["junie"], extra_env=td_env)
        self.assertEqual(repaired.returncode, 0, repaired.stdout + repaired.stderr)
        self.assertIn("[UPDATED] ~/.junie/llm-task-dispatcher/.env", repaired.stdout)
        self.assertEqual(target_env.read_text(encoding="utf-8"), initial_env)

        # Mode drift fails doctor and is repaired by install.
        target_env.chmod(0o644)
        doc_mode = self._run(bin_doctor, ["junie"])
        self.assertEqual(doc_mode.returncode, 1)
        self.assertIn("mode mismatch: ~/.junie/llm-task-dispatcher/.env", doc_mode.stdout)

        repaired_mode = self._run(bin_install, ["junie"], extra_env=td_env)
        self.assertEqual(repaired_mode.returncode, 0, repaired_mode.stdout + repaired_mode.stderr)
        self.assertIn("mode 0644 -> 0600", repaired_mode.stdout)
        self.assertEqual(stat.S_IMODE(target_env.stat().st_mode), 0o600)

        # Updating repo llm-task-dispatcher.env updates deployed .env.
        updated_env = "JUNIE_DEFAULT_MODEL=gemini-ladder\n"
        repo_env.write_text(updated_env, encoding="utf-8")
        updated = self._run(bin_install, ["junie"], extra_env=td_env)
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertIn("[UPDATED] ~/.junie/llm-task-dispatcher/.env", updated.stdout)
        self.assertEqual(target_env.read_text(encoding="utf-8"), updated_env)

    def test_junie_multiple_rules_concatenation(self) -> None:
        """Verify `junie/rules/*.md` sort order, blank-file rejection, and empty-dir errors."""
        repo = self.tmp / "junie_repo"
        shutil.copytree(
            REPO_ROOT / "bin",
            repo / "bin",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copytree(
            REPO_ROOT / "junie",
            repo / "junie",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        (repo / "litellm-proxy").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            REPO_ROOT / "litellm-proxy" / "config.yaml",
            repo / "litellm-proxy" / "config.yaml",
        )
        bin_doctor = repo / "bin" / "doctor"
        bin_install = repo / "bin" / "install"
        _, td_url = self._create_fake_task_dispatcher_repo("td_rules_origin")
        td_env = {"TASK_DISPATCHER_REPO_URL": td_url}
        rules_dir = repo / "junie" / "rules"
        base_rules = sorted(rules_dir.glob("*.md"), key=lambda p: p.name)
        total_rules = len(base_rules) + 2

        (rules_dir / "00-first.md").write_text("# First Rule\n\nAlpha.\n\n", encoding="utf-8")
        (rules_dir / "zz-last.md").write_text("# Last Rule\n\nOmega.", encoding="utf-8")
        (rules_dir / "ignored.txt").write_text("should not be included\n", encoding="utf-8")

        inst = self._run(bin_install, ["junie"], extra_env=td_env)
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        self.assertIn(f"from {total_rules} rule(s)", inst.stdout)

        agents_path = self.home / ".junie" / "AGENTS.md"
        content = agents_path.read_text(encoding="utf-8")
        base_text = "\n\n".join(
            p.read_text(encoding="utf-8").replace("\r\n", "\n").strip("\n")
            for p in base_rules
        )
        expected = f"# First Rule\n\nAlpha.\n\n{base_text}\n\n# Last Rule\n\nOmega.\n"
        self.assertEqual(content, expected)
        self.assertNotIn("should not be included", content)

        doc_ok = self._run(bin_doctor, ["junie"])
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)
        self.assertIn(f"{total_rules} rule(s)", doc_ok.stdout)

        # Updating a rule file causes doctor to fail until install re-syncs.
        (rules_dir / "zz-last.md").write_text("# Last Rule\n\nUpdated.\n", encoding="utf-8")
        doc_stale = self._run(bin_doctor, ["junie"])
        self.assertEqual(doc_stale.returncode, 1)
        self.assertIn("sha256 mismatch: ~/.junie/AGENTS.md", doc_stale.stdout)

        reinst = self._run(bin_install, ["junie"], extra_env=td_env)
        self.assertEqual(reinst.returncode, 0, reinst.stdout + reinst.stderr)
        self.assertIn("Updated.\n", agents_path.read_text(encoding="utf-8"))

        # Empty rules directory fails cleanly.
        for md in rules_dir.glob("*.md"):
            md.unlink()
        doc_empty = self._run(bin_doctor, ["junie"])
        self.assertEqual(doc_empty.returncode, 1)
        self.assertIn("no *.md rule files found", doc_empty.stdout)
        inst_empty = self._run(bin_install, ["junie"], extra_env=td_env)
        self.assertEqual(inst_empty.returncode, 1)
        self.assertIn("no *.md rule files found", inst_empty.stdout)

    def test_junie_models_generation_from_litellm_config(self) -> None:
        """Verify `~/.junie/models/*.json` generation, new model pickup, and stale pruning."""
        junie_hooks = str(REPO_ROOT / "junie" / "hooks")
        if junie_hooks not in sys.path:
            sys.path.insert(0, junie_hooks)
        from _junie import build_litellm_models, sync_litellm_models

        generated = build_litellm_models(REPO_ROOT / "litellm-proxy" / "config.yaml")
        self.assertEqual(len(generated), 17)
        self.assertNotIn("litellm-gemini-decision-1.json", generated)

        for filename, content in generated.items():
            data = json.loads(content)
            self.assertEqual(data["id"], filename[:-5])
            self.assertEqual(data["apiKey"], "${LITELLM_MASTER_KEY}")
            self.assertEqual(
                data["extraHeaders"],
                {"x-litellm-session-id": "${JUNIE_LITELLM_SESSION_ID}"},
            )
            if "gemini" in filename:
                self.assertEqual(data["apiType"], "Google")
                self.assertTrue(data["baseUrl"].endswith(":generateContent"))
                self.assertEqual(data["fasterModel"]["apiType"], "OpenAICompletion")
                self.assertEqual(
                    data["fasterModel"]["baseUrl"],
                    "http://localhost:4000/v1/chat/completions",
                )
            else:
                self.assertEqual(data["apiType"], "OpenAICompletion")
                self.assertEqual(data["baseUrl"], "http://localhost:4000/v1/chat/completions")

        self.assertEqual(
            json.loads(generated["anthropic-ladder.json"])["displayName"],
            "LiteLLM (Anthropic Ladder: Haiku → Sonnet → Opus)",
        )
        self.assertEqual(
            json.loads(generated["gemini-ladder.json"])["displayName"],
            "LiteLLM (Gemini Ladder: Low → Medium → High)",
        )
        self.assertEqual(
            json.loads(generated["litellm-claude-haiku-5-5-low.json"])["displayName"],
            "LiteLLM (Claude Haiku 5.5 - Low)",
        )

        # Adding a new model (e.g. Gemini 4 Carbon) to config.yaml generates its profile,
        # and removing a LiteLLM profile prunes it without touching non-LiteLLM profiles.
        temp_repo = self.tmp / "dynamic_models_repo"
        (temp_repo / "junie").mkdir(parents=True)
        (temp_repo / "litellm-proxy").mkdir(parents=True)
        cfg_path = temp_repo / "litellm-proxy" / "config.yaml"
        cfg_path.write_text(
            "\n".join(
                [
                    "model_list:",
                    "    -",
                    "        model_name: gemini-4-carbon-low",
                    "        litellm_params:",
                    "            model: gemini/gemini-4-carbon",
                    "            api_key: os.environ/GEMINI_API_KEY",
                    "            reasoning_effort: low",
                    "    -",
                    "        model_name: claude-haiku-5-5-low",
                    "        litellm_params:",
                    "            model: anthropic/claude-haiku-5-5",
                    "            api_key: os.environ/ANTHROPIC_API_KEY",
                    "            reasoning_effort: low",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        models_dir = self.home / ".junie" / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        ollama_profile = models_dir / "ollama-qwen.json"
        ollama_profile.write_text('{"id": "ollama-qwen"}\n', encoding="utf-8")
        stale_litellm = models_dir / "litellm-old-model.json"
        stale_litellm.write_text(
            json.dumps(
                {
                    "id": "litellm-old-model",
                    "baseUrl": "http://localhost:4000/v1/chat/completions",
                    "apiKey": "${LITELLM_MASTER_KEY}",
                }
            ),
            encoding="utf-8",
        )

        ok, msgs = sync_litellm_models(temp_repo / "junie", models_dir)
        self.assertTrue(ok, msgs)
        carbon_file = models_dir / "litellm-gemini-4-carbon-low.json"
        self.assertTrue(carbon_file.is_file())
        carbon_data = json.loads(carbon_file.read_text(encoding="utf-8"))
        self.assertEqual(carbon_data["displayName"], "LiteLLM (Gemini 4 Carbon - Low)")
        self.assertEqual(carbon_data["apiType"], "Google")
        self.assertEqual(
            carbon_data["baseUrl"],
            "http://localhost:4000/v1beta/models/gemini-4-carbon-low:generateContent",
        )
        self.assertFalse(stale_litellm.exists())
        self.assertTrue(ollama_profile.is_file())

    def test_safehouse_multiple_policies_concatenation(self) -> None:
        """Verify `safehouse/policies/*.sb` ordering and empty-policy error handling."""
        repo = self.tmp / "safehouse_repo"
        shutil.copytree(
            REPO_ROOT / "bin",
            repo / "bin",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copytree(
            REPO_ROOT / "safehouse",
            repo / "safehouse",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        bin_doctor = repo / "bin" / "doctor"
        bin_install = repo / "bin" / "install"
        policies_dir = repo / "safehouse" / "policies"
        base_policies = sorted(policies_dir.glob("*.sb"), key=lambda p: p.name)
        total_policies = len(base_policies) + 2

        for rel in (".homebrew/bin/safehouse", ".local/bin/junie"):
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            p.chmod(0o755)

        (policies_dir / "00-first.sb").write_text(";; First Policy\n(deny lsopen)\n\n", encoding="utf-8")
        (policies_dir / "zz-last.sb").write_text(";; Last Policy\n(allow network-outbound)", encoding="utf-8")
        (policies_dir / "ignored.txt").write_text("should not be included\n", encoding="utf-8")

        inst = self._run(bin_install, ["safehouse"])
        self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
        self.assertIn(f"from {total_policies} policy file(s)", inst.stdout)

        profile_path = self.home / ".config" / "safehouse" / "junie-local.sb"
        content = profile_path.read_text(encoding="utf-8")
        self.assertNotIn("should not be included", content)
        self.assertLess(content.index(";; First Policy"), content.index('(subpath "/Applications")'))
        self.assertLess(content.index('(home-subpath "/.homebrew")'), content.index(";; Last Policy"))

        doc_ok = self._run(bin_doctor, ["safehouse"])
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)
        self.assertIn(f"{total_policies} policy file(s)", doc_ok.stdout)

        # Updating a policy file causes doctor to fail until install re-syncs.
        (policies_dir / "zz-last.sb").write_text(";; Last Policy\n;; Updated\n", encoding="utf-8")
        doc_stale = self._run(bin_doctor, ["safehouse"])
        self.assertEqual(doc_stale.returncode, 1)
        self.assertIn("sha256 mismatch: ~/.config/safehouse/junie-local.sb", doc_stale.stdout)

        reinst = self._run(bin_install, ["safehouse"])
        self.assertEqual(reinst.returncode, 0, reinst.stdout + reinst.stderr)
        self.assertIn(";; Updated\n", profile_path.read_text(encoding="utf-8"))

        # Empty policy file fails cleanly.
        (policies_dir / "zz-last.sb").write_text("\n   \n", encoding="utf-8")
        doc_blank = self._run(bin_doctor, ["safehouse"])
        self.assertEqual(doc_blank.returncode, 1)
        self.assertIn("policy file is empty: zz-last.sb", doc_blank.stdout)

        # Empty policies directory fails cleanly.
        for sb in policies_dir.glob("*.sb"):
            sb.unlink()
        doc_empty = self._run(bin_doctor, ["safehouse"])
        self.assertEqual(doc_empty.returncode, 1)
        self.assertIn("no *.sb policy files found", doc_empty.stdout)
        inst_empty = self._run(bin_install, ["safehouse"])
        self.assertEqual(inst_empty.returncode, 1)
        self.assertIn("no *.sb policy files found", inst_empty.stdout)

    def test_steel_browser_install_and_doctor(self) -> None:
        """Verify `steel-browser` dry-run, skill sync, Mise CLI/env checks, Compose, and doctor."""
        self._install_fake_docker(
            containers=[{"Service": "steel-browser", "State": "running", "Health": "healthy"}],
            services=["steel-browser"],
        )

        # Fake ~/bin/mise that reports STEEL_API_URL when mise-env.toml is synced
        # and runs `steel --version` when github:steel-dev/cli is configured.
        mise_cfg = self.home / ".config" / "mise" / "config.toml"
        mise_cfg.parent.mkdir(parents=True, exist_ok=True)
        mise_cfg.write_text('[tools]\n"github:steel-dev/cli" = "0.5.1"\n', encoding="utf-8")

        mise_bin = self.home / "bin" / "mise"
        mise_bin.parent.mkdir(parents=True, exist_ok=True)
        mise_bin.write_text(
            """#!/usr/bin/env python3
import json
import sys
from pathlib import Path

if sys.argv[1:3] == ["env", "--json"]:
    conf = Path.home() / ".config" / "mise" / "conf.d" / "steel-browser.toml"
    if conf.is_file() and "STEEL_API_URL" in conf.read_text(encoding="utf-8"):
        print(json.dumps({"STEEL_API_URL": "http://localhost:3000/v1"}))
    else:
        print(json.dumps({}))
    sys.exit(0)

if sys.argv[1:5] == ["exec", "--", "steel", "--version"]:
    cfg = Path.home() / ".config" / "mise" / "config.toml"
    if cfg.is_file() and "github:steel-dev/cli" in cfg.read_text(encoding="utf-8"):
        print("steel 0.5.1")
        sys.exit(0)
    print("steel: command not found", file=sys.stderr)
    sys.exit(127)

sys.exit(0)
""",
            encoding="utf-8",
        )
        mise_bin.chmod(0o755)

        class _SteelHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/v1/health":
                    body = b'{"status":"ok"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), _SteelHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health_url = f"http://127.0.0.1:{server.server_port}/v1/health"
            extra_env = {"STEEL_HEALTH_URL": health_url}

            # Dry-run does not write files or invoke docker.
            dry = self._run(BIN_INSTALL, ["--dry-run", "steel-browser"], extra_env=extra_env)
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertFalse((self.home / "steel-browser").exists())
            self.assertFalse(self.docker_log.exists())
            self.assertIn("hook=dry-run", dry.stdout)

            # Real install syncs compose, mise-env, skill files, and starts Compose.
            inst = self._run(BIN_INSTALL, ["steel-browser"], extra_env=extra_env)
            self.assertEqual(inst.returncode, 0, inst.stdout + inst.stderr)
            self.assertIn("installed=10", inst.stdout)
            self.assertIn("hook=ok", inst.stdout)
            self.assertTrue((self.home / "steel-browser" / "docker-compose.yml").is_file())
            mise_env_text = (self.home / ".config" / "mise" / "conf.d" / "steel-browser.toml").read_text(
                encoding="utf-8"
            )
            self.assertIn('STEEL_API_URL = "http://localhost:3000/v1"', mise_env_text)
            self.assertNotIn("~/.steel/bin", mise_env_text)

            skill_text = (self.home / ".junie" / "skills" / "steel-browser" / "SKILL.md").read_text(
                encoding="utf-8"
            )
            self.assertIn("mise exec -- steel", skill_text)
            self.assertNotIn("https://setup.steel.dev/install.md", skill_text)

            docker_cmds = self.docker_log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(any("pull --ignore-buildable" in c for c in docker_cmds))
            self.assertTrue(any("compose" in c and " down" in c for c in docker_cmds))
            self.assertTrue(any("compose" in c and " up -d --wait" in c for c in docker_cmds))

            # Doctor passes when Mise-managed CLI, Mise env, and Compose are healthy.
            doc = self._run(BIN_DOCTOR, ["steel-browser"], extra_env=extra_env)
            self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
            self.assertIn("mise exec -- steel (steel 0.5.1)", doc.stdout)
            self.assertIn("STEEL_API_URL=http://localhost:3000/v1", doc.stdout)
            self.assertIn("service 'steel-browser' running (healthy)", doc.stdout)

            # Re-running install with unchanged files and healthy stack skips pull/down/up.
            self.docker_log.unlink(missing_ok=True)
            reinst = self._run(BIN_INSTALL, ["steel-browser"], extra_env=extra_env)
            self.assertEqual(reinst.returncode, 0, reinst.stdout + reinst.stderr)
            self.assertIn(
                "Stack is already running and healthy; skipping image pull and stack start.",
                reinst.stdout,
            )

            # Doctor fails cleanly when Steel CLI is missing from Mise.
            mise_cfg.write_text("[tools]\n", encoding="utf-8")
            doc_no_cli = self._run(BIN_DOCTOR, ["steel-browser"], extra_env=extra_env)
            self.assertEqual(doc_no_cli.returncode, 1)
            self.assertIn("mise exec -- steel --version failed", doc_no_cli.stdout)
        finally:
            server.shutdown()
            server.server_close()

    def test_symlink_parity_and_special_targets_for_sync(self) -> None:
        """Verify sync broken-symlink, live-symlink, and symlink-to-dir parity, plus manifest validation."""
        repo = self._make_isolated_repo(repo_env_content=None)
        demo = repo / "demo"
        demo.mkdir()
        (demo / "sync.txt").write_text("sync-body\n", encoding="utf-8")
        (demo / "broken.txt").write_text("broken-body\n", encoding="utf-8")
        (demo / "manifest").write_text(
            "0644 sync.txt ~/.demo/sync.txt sync\n"
            "0600 broken.txt ~/.demo/broken.txt\n",
            encoding="utf-8",
        )
        bin_install = repo / "bin" / "install"
        bin_doctor = repo / "bin" / "doctor"

        demo_dir = self.home / ".demo"
        demo_dir.mkdir(parents=True)
        sync_target = demo_dir / "sync.txt"
        broken_target = demo_dir / "broken.txt"

        # 1. Broken symlink on a sync target fails doctor and is repaired by install.
        broken_target.symlink_to(self.tmp / "nonexistent-target")
        sync_target.write_text("sync-body\n", encoding="utf-8")
        sync_target.chmod(0o644)

        doc_broken = self._run(bin_doctor, ["demo"])
        self.assertEqual(doc_broken.returncode, 1)
        self.assertIn("broken symlink: ~/.demo/broken.txt", doc_broken.stdout)

        inst_repair = self._run(bin_install, ["demo"])
        self.assertEqual(inst_repair.returncode, 0, inst_repair.stdout + inst_repair.stderr)
        self.assertIn("broken symlink replaced", inst_repair.stdout)
        self.assertFalse(broken_target.is_symlink())
        self.assertEqual(broken_target.read_text(encoding="utf-8"), "broken-body\n")
        self.assertEqual(stat.S_IMODE(broken_target.stat().st_mode), 0o600)

        # 2. Live symlink on a sync target fails doctor even when content & mode match.
        real_copy = self.tmp / "real-sync.txt"
        real_copy.write_text("sync-body\n", encoding="utf-8")
        real_copy.chmod(0o644)
        sync_target.unlink()
        sync_target.symlink_to(real_copy)

        doc_symlink = self._run(bin_doctor, ["demo"])
        self.assertEqual(doc_symlink.returncode, 1)
        self.assertIn("symlink (expected regular file): ~/.demo/sync.txt", doc_symlink.stdout)

        # 3. Symlink to a directory on a sync target is replaced cleanly by install.
        some_dir = self.tmp / "target-dir"
        some_dir.mkdir()
        sync_target.unlink()
        sync_target.symlink_to(some_dir)

        inst_dir_symlink = self._run(bin_install, ["demo"])
        self.assertEqual(
            inst_dir_symlink.returncode, 0, inst_dir_symlink.stdout + inst_dir_symlink.stderr
        )
        self.assertIn("symlink replaced", inst_dir_symlink.stdout)
        self.assertTrue(sync_target.is_file() and not sync_target.is_symlink())
        self.assertTrue(some_dir.is_dir())

        doc_ok = self._run(bin_doctor, ["demo"])
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stdout + doc_ok.stderr)

        # 4. Legacy `seed` / `sync-or-seed` kinds and repo-root escapes are rejected.
        for bad_line, expected_err in (
            ("0600 broken.txt ~/.demo/broken.txt seed\n", "invalid kind 'seed'"),
            ("0600 .env|.env.example ~/.demo/.env sync-or-seed\n", "invalid kind 'sync-or-seed'"),
            ("0600 /../outside.env ~/.demo/.env\n", "escapes repository root"),
        ):
            (demo / "manifest").write_text(bad_line, encoding="utf-8")
            bad_res = self._run(bin_doctor, ["demo"])
            self.assertEqual(bad_res.returncode, 1)
            self.assertIn(expected_err, bad_res.stdout)

    def test_litellm_requires_root_env_with_all_vars(self) -> None:
        """Verify `litellm-proxy` requires `/litellm-proxy.env` with all required env vars."""
        self._install_fake_docker()
        repo = self._make_isolated_repo(repo_env_content=None)
        bin_install = repo / "bin" / "install"
        bin_doctor = repo / "bin" / "doctor"

        # Missing /litellm-proxy.env fails pre-install hook and stops install before syncing.
        missing_inst = self._run(bin_install, ["litellm-proxy"])
        self.assertEqual(missing_inst.returncode, 1)
        self.assertIn("missing litellm-proxy.env", missing_inst.stdout)
        self.assertIn("hook=pre-install failed (exit 1)", missing_inst.stdout)
        self.assertFalse((self.home / "litellm-proxy").exists())

        # Missing /litellm-proxy.env also fails doctor.
        missing_doc = self._run(bin_doctor, ["litellm-proxy"])
        self.assertEqual(missing_doc.returncode, 1)
        self.assertIn("missing repo source: litellm-proxy.env", missing_doc.stdout)

        # Incomplete /litellm-proxy.env (missing GEMINI_API_KEY) fails pre-install hook.
        repo_env = repo / "litellm-proxy.env"
        repo_env.write_text(
            "LITELLM_MASTER_KEY=sk-master\n"
            "ANTHROPIC_API_KEY=sk-ant-real\n"
            "GEMINI_API_KEY=\n",
            encoding="utf-8",
        )
        repo_env.chmod(0o600)
        incomplete_inst = self._run(bin_install, ["litellm-proxy"])
        self.assertEqual(incomplete_inst.returncode, 1)
        self.assertIn(
            "litellm-proxy.env is missing non-empty GEMINI_API_KEY",
            incomplete_inst.stdout,
        )
        self.assertFalse((self.home / "litellm-proxy" / ".env").exists())

    def test_manifest_depends_ordering_cycles_and_duplicate_targets(self) -> None:
        """Verify topological ordering, dependency error checks, and duplicate target rejection."""
        repo = self._make_isolated_repo(repo_env_content=None)
        shutil.rmtree(repo / "litellm-proxy")
        shutil.rmtree(repo / "safehouse")

        bin_install = repo / "bin" / "install"
        bin_doctor = repo / "bin" / "doctor"

        for name in ("alpha", "zeta"):
            d = repo / name
            d.mkdir()
            (d / "file.txt").write_text(f"{name}\n", encoding="utf-8")

        (repo / "alpha" / "manifest").write_text(
            "depends zeta\n0644 file.txt ~/.order/alpha.txt\n", encoding="utf-8"
        )
        (repo / "zeta" / "manifest").write_text(
            "0644 file.txt ~/.order/zeta.txt\n", encoding="utf-8"
        )

        listed = self._run(bin_install, ["--list"])
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout.splitlines(), ["zeta", "alpha"])

        # Duplicate targets across systems fail with exit 2.
        (repo / "alpha" / "manifest").write_text(
            "depends zeta\n0644 file.txt ~/.order/shared.txt\n", encoding="utf-8"
        )
        (repo / "zeta" / "manifest").write_text(
            "0644 file.txt ~/.order/shared.txt\n", encoding="utf-8"
        )
        dup_res = self._run(bin_doctor, [])
        self.assertEqual(dup_res.returncode, 2)
        self.assertIn("Duplicate manifest target", dup_res.stderr)

        # Cyclic dependencies fail with exit 2.
        (repo / "alpha" / "manifest").write_text(
            "depends zeta\n0644 file.txt ~/.order/alpha.txt\n", encoding="utf-8"
        )
        (repo / "zeta" / "manifest").write_text(
            "depends alpha\n0644 file.txt ~/.order/zeta.txt\n", encoding="utf-8"
        )
        cyc_res = self._run(bin_install, ["--list"])
        self.assertEqual(cyc_res.returncode, 2)
        self.assertIn("Cyclic system dependencies", cyc_res.stderr)

    def test_mise_shasum_mismatch_symlink_profile_and_malformed_toml(self) -> None:
        """Verify Mise download SHA-256 verification, symlink preservation, and TOML error handling."""
        spec = importlib.util.spec_from_file_location(
            "mise_hooks_mod", REPO_ROOT / "mise" / "hooks" / "_mise.py"
        )
        assert spec and spec.loader
        mise_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mise_mod)

        # 1. Symlinked ~/.bash_profile is updated through its referent, preserving the symlink,
        #    and inline comments mentioning `direnv hook bash` do not shift insertion order.
        dotfile_real = self.tmp / "dotfiles_bash_profile"
        dotfile_real.write_text(
            'export FOO=1  # note about direnv hook bash\n'
            'eval "$(direnv hook bash)"\n',
            encoding="utf-8",
        )
        dotfile_real.chmod(0o600)
        profile_link = self.home / ".bash_profile"
        profile_link.symlink_to(dotfile_real)

        status, _ = mise_mod.sync_bash_profile(profile_link)
        self.assertEqual(status, "added")
        self.assertTrue(profile_link.is_symlink())
        self.assertEqual(profile_link.resolve(), dotfile_real.resolve())
        lines = dotfile_real.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], 'export FOO=1  # note about direnv hook bash')
        self.assertEqual(lines[1], mise_mod.MISE_ACTIVATE_LINE)
        self.assertEqual(lines[2], 'eval "$(direnv hook bash)"')

        # 2. Tampered binary is rejected before execution when SHASUMS256.txt mismatches.
        tampered_bytes = b"#!/bin/sh\necho PWNED\n"
        wrong_sha = "0" * 64
        shasums = "".join(
            f"{wrong_sha}  ./mise-v9.9.9-{os_name}-{arch}\n"
            for os_name in ("macos", "linux")
            for arch in ("arm64", "x64")
        ).encode("utf-8")

        class _TamperedHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.endswith("/SHASUMS256.txt"):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(shasums)))
                    self.end_headers()
                    self.wfile.write(shasums)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(tampered_bytes)))
                self.end_headers()
                self.wfile.write(tampered_bytes)

            def log_message(self, format, *args):
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), _TamperedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            old_env = {
                k: os.environ.get(k)
                for k in ("MISE_RELEASE_TAG", "MISE_RELEASES_DOWNLOAD_BASE", "MISE_DOWNLOAD_URL")
            }
            os.environ["MISE_RELEASE_TAG"] = "v9.9.9"
            os.environ["MISE_RELEASES_DOWNLOAD_BASE"] = base_url
            os.environ.pop("MISE_DOWNLOAD_URL", None)
            try:
                target_bin = self.home / "bin" / "mise"
                st, msg = mise_mod.ensure_mise_binary(target_bin)
                self.assertEqual(st, "error")
                self.assertIn("SHA-256 mismatch", msg)
                self.assertFalse(target_bin.exists())
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        finally:
            server.shutdown()
            server.server_close()

        # 3. Malformed ~/.config/mise/config.toml returns [FAIL] instead of raising TOMLDecodeError.
        bad_toml = self.tmp / "bad_config.toml"
        bad_toml.write_text("[tools\npython = 3.12\n", encoding="utf-8")
        ok, msgs = mise_mod.check_global_tools(
            self.home / "bin" / "mise",
            bad_toml,
            {"python": mise_mod.ToolSpec(version="3.15")},
            self.home,
        )
        self.assertFalse(ok)
        self.assertTrue(any("invalid" in m for m in msgs))

        # 4. Fallback TOML comment stripping handles inline comments on headers and values.
        self.assertEqual(
            mise_mod._strip_toml_comment('python = "3.15" # main runtime'),
            'python = "3.15"',
        )
        self.assertEqual(
            mise_mod._strip_toml_comment('key = "has # hash" # trailing'),
            'key = "has # hash"',
        )

    def test_dotenv_inline_comments_shebang_env_flags_and_compose_multi_containers(self) -> None:
        """Verify dotenv comment parsing, `env -S` shebangs, and multi-container Compose grouping."""
        # 1. parse_dotenv strips unquoted inline comments while keeping '#' inside quotes.
        bp_spec = importlib.util.spec_from_file_location(
            "litellm_bp_mod", REPO_ROOT / "litellm-proxy" / "hooks" / "_bash_profile.py"
        )
        assert bp_spec and bp_spec.loader
        bp_mod = importlib.util.module_from_spec(bp_spec)
        bp_spec.loader.exec_module(bp_mod)

        dotenv = self.tmp / ".env"
        dotenv.write_text(
            'LITELLM_MASTER_KEY=sk-123 # local comment\n'
            'QUOTED="abc # keep" # trailing\n'
            'EMPTY=# comment only\n',
            encoding="utf-8",
        )
        parsed = bp_mod.parse_dotenv(dotenv)
        self.assertEqual(parsed["LITELLM_MASTER_KEY"], "sk-123")
        self.assertEqual(parsed["QUOTED"], "abc # keep")
        self.assertEqual(parsed["EMPTY"], "")

        # 2. read_shebang_interpreter handles `env -S`, `env VAR=1`, and malformed quotes safely.
        dm_spec = importlib.util.spec_from_file_location(
            "docmancer_mod", REPO_ROOT / "docmancer" / "hooks" / "_docmancer.py"
        )
        assert dm_spec and dm_spec.loader
        dm_mod = importlib.util.module_from_spec(dm_spec)
        dm_spec.loader.exec_module(dm_mod)

        env_s_script = self.tmp / "env_s.py"
        env_s_script.write_text("#!/usr/bin/env -S FOO=1 python3\n", encoding="utf-8")
        self.assertEqual(dm_mod.read_shebang_interpreter(env_s_script), "python3")

        bad_shebang = self.tmp / "bad_shebang.py"
        bad_shebang.write_text('#!/usr/bin/env "unterminated\n', encoding="utf-8")
        self.assertIsNone(dm_mod.read_shebang_interpreter(bad_shebang))

        # 3. _compose.py prefers running containers over exited one-off containers.
        bin_dir = str(REPO_ROOT / "bin")
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        import _compose  # noqa: PLC0415

        selected = _compose._select_service_container(
            [
                {"Service": "litellm", "State": "running", "Health": "healthy"},
                {"Service": "litellm", "State": "exited", "Health": ""},
            ]
        )
        self.assertEqual(selected["State"], "running")

        unhealthy = _compose._select_service_container(
            [
                {"Service": "litellm", "State": "running", "Health": "healthy"},
                {"Service": "litellm", "State": "running", "Health": "unhealthy"},
            ]
        )
        self.assertEqual(unhealthy["Health"], "unhealthy")

    def test_force_flag_reaches_hooks_and_malformed_acp_json_does_not_crash(self) -> None:
        """Verify `--force` exports `FORCE=1` to hooks and non-object `acp.json` fails cleanly."""
        # `--force` triggers `(forced)` update in junie's post-install hook.
        inst1 = self._run(BIN_INSTALL, ["junie"])
        self.assertEqual(inst1.returncode, 0, inst1.stdout + inst1.stderr)
        inst_force = self._run(BIN_INSTALL, ["--force", "junie"])
        self.assertEqual(inst_force.returncode, 0, inst_force.stdout + inst_force.stderr)
        self.assertIn("[UPDATED] ~/.junie/AGENTS.md (forced", inst_force.stdout)
        self.assertIn("[UPDATED] ~/.junie/config.json (forced)", inst_force.stdout)

        # Non-object JSON in ~/.jetbrains/acp.json fails cleanly without AttributeError.
        acp_path = self.home / ".jetbrains" / "acp.json"
        acp_path.parent.mkdir(parents=True, exist_ok=True)
        acp_path.write_text("[]\n", encoding="utf-8")
        doc = self._run(BIN_DOCTOR, ["safehouse"])
        self.assertEqual(doc.returncode, 1)
        self.assertNotIn("Traceback", doc.stdout + doc.stderr)
        self.assertIn("missing agent_servers.junie-safehouse.command", doc.stdout)

    def test_litellm_compose_lifecycle_summarizes_pull_and_build(self) -> None:
        """Verify `litellm-proxy` install hides raw `docker compose` spam and summarizes steps."""
        initial_env = (
            "LITELLM_MASTER_KEY=sk-local-initial\n"
            "ANTHROPIC_API_KEY=sk-ant-initial\n"
            "GEMINI_API_KEY=initial-gemini-key\n"
        )
        repo = self._make_isolated_repo(repo_env_content=initial_env)
        bin_install = repo / "bin" / "install"

        state_data = {
            "images": {
                "ghcr.io/berriai/litellm:main-stable": "sha256:old-litellm",
                "postgres:16-alpine": "sha256:same-db",
                "litellm-proxy-gemini-decision-adapter": "sha256:old-adapter",
            },
            "pull_updates": {
                "ghcr.io/berriai/litellm:main-stable": "sha256:new-litellm",
            },
            "build_cached": False,
            "fail_step": None,
        }
        self.docker_state.write_text(json.dumps(state_data), encoding="utf-8")

        script = self.fake_bin / "docker"
        script.write_text(
            """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state_path = Path(os.environ["FAKE_DOCKER_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
args = sys.argv[1:]

if args == ["info"]:
    sys.exit(0)

if len(args) >= 3 and args[:2] == ["image", "inspect"]:
    img = args[-1]
    img_id = state.get("images", {}).get(img)
    if not img_id:
        print(f"Error: No such image: {img}", file=sys.stderr)
        sys.exit(1)
    print(img_id)
    sys.exit(0)

if len(args) >= 1 and args[0] == "compose":
    if "config" in args and "--format" in args and "json" in args:
        print(json.dumps({
            "name": "litellm-proxy",
            "services": {
                "litellm": {"image": "ghcr.io/berriai/litellm:main-stable"},
                "gemini-decision-adapter": {"build": {"context": "."}},
                "db": {"image": "postgres:16-alpine"},
            },
        }))
        sys.exit(0)
    if "pull" in args:
        for i in range(50):
            print(f"Downloading layer {i}: [=====>] 12MB/12MB")
        if state.get("fail_step") == "pull":
            print("pull access denied", file=sys.stderr)
            sys.exit(1)
        for img, new_id in state.get("pull_updates", {}).items():
            state["images"][img] = new_id
        state_path.write_text(json.dumps(state), encoding="utf-8")
        sys.exit(0)
    if "build" in args:
        print("#1 [internal] load build definition from Dockerfile.adapter")
        print("#1 DONE 0.0s")
        if state.get("fail_step") == "build":
            print("ERROR: failed to solve: pip install failed", file=sys.stderr)
            sys.exit(1)
        if state.get("build_cached"):
            print("#6 [1/2] FROM python:3.12-slim")
            print("#6 CACHED")
            print("#7 [2/2] RUN pip install httpx")
            print("#7 CACHED")
        else:
            print("#6 [1/2] FROM python:3.12-slim")
            print("#6 CACHED")
            print("#7 [2/2] RUN pip install httpx")
            print("Collecting httpx...")
            print("#7 DONE 2.4s")
            state["images"]["litellm-proxy-gemini-decision-adapter"] = "sha256:new-adapter"
            state_path.write_text(json.dumps(state), encoding="utf-8")
        sys.exit(0)
    if "down" in args:
        print("Container litellm-proxy-litellm-1 Removing")
        print("Network litellm-proxy_default Removing")
        sys.exit(0)
    if "up" in args:
        print("Container litellm-proxy-db-1 Starting")
        print("Container litellm-proxy-litellm-1 Healthy")
        sys.exit(0)
    if "ps" in args:
        print("NAME  STATUS")
        sys.exit(0)

sys.exit(0)
""",
            encoding="utf-8",
        )
        script.chmod(0o755)

        # 1. First install: litellm downloads new image, db is up to date, adapter builds.
        inst1 = self._run(bin_install, ["litellm-proxy"])
        self.assertEqual(inst1.returncode, 0, inst1.stdout + inst1.stderr)
        self.assertNotIn("Downloading layer", inst1.stdout)
        self.assertNotIn("Collecting httpx", inst1.stdout)
        self.assertNotIn("Container litellm-proxy-db-1 Starting", inst1.stdout)
        self.assertIn(
            "litellm: downloaded new image (ghcr.io/berriai/litellm:main-stable)",
            inst1.stdout,
        )
        self.assertIn("db: image is up to date (postgres:16-alpine)", inst1.stdout)
        self.assertIn("gemini-decision-adapter: built image", inst1.stdout)
        self.assertIn("Stack stopped", inst1.stdout)
        self.assertIn("Stack started and healthy", inst1.stdout)

        # 2. Forced install with no new pull and cached build reports up-to-date/cached.
        state_data["images"]["ghcr.io/berriai/litellm:main-stable"] = "sha256:new-litellm"
        state_data["images"]["litellm-proxy-gemini-decision-adapter"] = "sha256:new-adapter"
        state_data["pull_updates"] = {}
        state_data["build_cached"] = True
        self.docker_state.write_text(json.dumps(state_data), encoding="utf-8")

        inst2 = self._run(bin_install, ["--force", "litellm-proxy"])
        self.assertEqual(inst2.returncode, 0, inst2.stdout + inst2.stderr)
        self.assertIn(
            "litellm: image is up to date (ghcr.io/berriai/litellm:main-stable)",
            inst2.stdout,
        )
        self.assertIn("gemini-decision-adapter: build cached (no changes)", inst2.stdout)

        # 3. Build failure surfaces captured error output cleanly.
        state_data["fail_step"] = "build"
        self.docker_state.write_text(json.dumps(state_data), encoding="utf-8")

        inst_fail = self._run(bin_install, ["--force", "litellm-proxy"])
        self.assertEqual(inst_fail.returncode, 1)
        self.assertIn("pip install failed", inst_fail.stdout + inst_fail.stderr)
        self.assertIn("Error: docker compose build failed (exit 1)", inst_fail.stdout + inst_fail.stderr)


if __name__ == "__main__":
    unittest.main()
