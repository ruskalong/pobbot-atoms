"""Unit tests for router, dispatcher (pull/dispatch/propose), and CLI contracts."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from pob_atoms import (
    CODE_AUTH_FAILED,
    CODE_CHECK_FAILED,
    CODE_GIT_DIRTY,
    CODE_GIT_DIVERGED,
    CODE_HOST_BOOTSTRAP_REQUIRED,
    CODE_HOST_UNREACHABLE,
    CODE_OK,
    EXIT_CHECK_FAILED,
    EXIT_GIT_ERROR,
    EXIT_OK,
)
from pob_atoms.cli import main as cli_main
from pob_atoms.dispatcher import (
    CommandResult,
    dispatch_agent,
    propose_changes,
    pull_fleet,
)
from pob_atoms.manifest import HostConfig, HostPeer
from pob_atoms.router import route_agent

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_CLI = REPO_ROOT / "bin" / "pob-atoms"


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_and_clone(root: Path) -> tuple[Path, Path]:
    """Create an isolated bare remote + working clone with main branch."""
    bare = root / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")

    work = root / "work-core"
    _git(root, "clone", str(bare), str(work))
    _git(work, "config", "user.name", "Fleet Test")
    _git(work, "config", "user.email", "fleet-test@example.com")

    _write(
        work / "atoms.manifest.json",
        json.dumps(
            {
                "schema_version": 1,
                "default_affinity": "any",
                "agent_affinity": {"dev-mac-builder": "macos", "ops-linux-worker": "linux-home"},
                "reviewed_safety_exceptions": [],
            },
            indent=2,
        )
        + "\n",
    )
    _write(
        work / "core/agents/dev-mac-builder.md",
        '---\nname: dev-mac-builder\ndescription: "macOS build specialist."\n---\n\n# Builder\n',
    )
    _write(
        work / "core/agents/ops-linux-worker.md",
        '---\nname: ops-linux-worker\ndescription: "Linux background worker."\n---\n\n# Worker\n',
    )
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init fleet")
    _git(work, "branch", "-M", "main")
    _git(work, "push", "-u", "origin", "main")
    return bare, work


class TestRouterAndDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bare, self.work = _init_bare_and_clone(self.root)
        self.gemini = self.root / "gemini"
        self.gemini.mkdir()

        self.config = HostConfig(
            host_id="mac-primary",
            platform="macos",
            core_repo=self.work,
            target_gemini_dir=self.gemini,
            hosts={
                "mac-primary": HostPeer(
                    host_id="mac-primary",
                    platform="macos",
                    affinity_tags=("macos", "any"),
                    ssh_target="mac-primary-ssh",
                ),
                "linux-worker": HostPeer(
                    host_id="linux-worker",
                    platform="linux-home",
                    affinity_tags=("linux-home", "any"),
                    ssh_target="linux-worker-ssh",
                    ws_url="ws://linux-worker.example.invalid:8765/ws",
                    preferred_transport="ssh-agy",
                ),
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_route_affinity_local_remote_and_missing(self) -> None:
        r_mac = route_agent(self.config, "dev-mac-builder")
        self.assertTrue(r_mac.ok)
        self.assertTrue(r_mac.data["is_local"])
        self.assertEqual(r_mac.data["target_host"], "mac-primary")
        self.assertEqual(r_mac.data["transport"], "local")

        r_any = route_agent(self.config, "dev-generic-agent")
        self.assertTrue(r_any.ok)
        self.assertTrue(r_any.data["is_local"])
        self.assertEqual(r_any.data["affinity"], "any")

        r_linux = route_agent(self.config, "ops-linux-worker")
        self.assertTrue(r_linux.ok)
        self.assertFalse(r_linux.data["is_local"])
        self.assertEqual(r_linux.data["target_host"], "linux-worker")
        self.assertEqual(r_linux.data["transport"], "ssh-agy")

        # Without a linux peer configured -> E_HOST_UNREACHABLE
        cfg_solo = HostConfig(
            host_id="mac-primary",
            platform="macos",
            core_repo=self.work,
            target_gemini_dir=self.gemini,
            hosts={},
        )
        r_missing = route_agent(cfg_solo, "ops-linux-worker")
        self.assertFalse(r_missing.ok)
        self.assertEqual(r_missing.code, CODE_HOST_UNREACHABLE)

    def test_dispatch_dry_run_json_contract_and_live_mock(self) -> None:
        res_dry = dispatch_agent(
            self.config,
            agent_id="ops-linux-worker",
            prompt="Run unit tests",
            cwd="/srv/app",
            transport="auto",
            dry_run=True,
        )
        self.assertTrue(res_dry.ok)
        self.assertEqual(res_dry.code, CODE_OK)
        self.assertTrue(res_dry.data["dry_run"])
        plan = res_dry.data["plan"]
        self.assertEqual(plan["target_host"], "linux-worker")
        self.assertEqual(plan["transport"], "ssh-agy")
        self.assertEqual(
            plan["freshness_barrier"],
            ["ssh", "-o", "BatchMode=yes", "--", "linux-worker-ssh", "pob-atoms pull --json"],
        )
        self.assertEqual(
            plan["dispatch_command"][0:5],
            ["ssh", "-o", "BatchMode=yes", "--", "linux-worker-ssh"],
        )
        self.assertIn("agy --print --output-format json --agent ops-linux-worker --", plan["dispatch_command"][5])

        # Live mocked SSH dispatch: freshness barrier succeeds + agy returns JSON
        seen_cmds: list[list[str]] = []

        def fake_runner_ok(argv: list[str], cwd: Path | None, timeout: int | None) -> CommandResult:
            seen_cmds.append(argv)
            if "pob-atoms pull --json" in argv[-1]:
                return CommandResult(0, json.dumps({"ok": True, "code": "OK"}), "")
            return CommandResult(0, json.dumps({"result": "done"}), "")

        res_live = dispatch_agent(
            self.config,
            agent_id="ops-linux-worker",
            prompt="Build",
            runner=fake_runner_ok,
        )
        self.assertTrue(res_live.ok)
        self.assertEqual(len(seen_cmds), 2)
        self.assertEqual(res_live.data["response"], {"result": "done"})

        # Missing pob-atoms on remote -> E_HOST_BOOTSTRAP_REQUIRED
        def fake_runner_missing(argv: list[str], cwd: Path | None, timeout: int | None) -> CommandResult:
            return CommandResult(127, "", "bash: pob-atoms: command not found")

        res_boot = dispatch_agent(
            self.config,
            agent_id="ops-linux-worker",
            prompt="Build",
            runner=fake_runner_missing,
        )
        self.assertFalse(res_boot.ok)
        self.assertEqual(res_boot.code, CODE_HOST_BOOTSTRAP_REQUIRED)

        # SSH auth failure -> E_AUTH_FAILED
        def fake_runner_auth(argv: list[str], cwd: Path | None, timeout: int | None) -> CommandResult:
            return CommandResult(255, "", "Permission denied (publickey).")

        res_auth = dispatch_agent(
            self.config,
            agent_id="ops-linux-worker",
            prompt="Build",
            runner=fake_runner_auth,
        )
        self.assertFalse(res_auth.ok)
        self.assertEqual(res_auth.code, CODE_AUTH_FAILED)

    def test_pull_dirty_diverged_and_clean_ff(self) -> None:
        # 1. Dirty tree -> E_GIT_DIRTY (exit 3)
        _write(self.work / "core/rules/dirty.md", "uncommitted\n")
        res_dirty = pull_fleet(self.config)
        self.assertFalse(res_dirty.ok)
        self.assertEqual(res_dirty.code, CODE_GIT_DIRTY)
        (self.work / "core/rules/dirty.md").unlink()

        # 2. Push upstream change from a second clone, then pull cleanly & apply
        other = self.root / "other-clone"
        _git(self.root, "clone", str(self.bare), str(other))
        _git(other, "config", "user.name", "Other")
        _git(other, "config", "user.email", "other@example.com")
        _write(other / "core/rules/from-upstream.md", "Upstream rule\n")
        _git(other, "add", "-A")
        _git(other, "commit", "-m", "upstream update")
        _git(other, "push", "origin", "main")

        res_clean = pull_fleet(self.config)
        self.assertTrue(res_clean.ok, res_clean.findings)
        self.assertTrue((self.gemini / "rules/from-upstream.md").is_file())

        # 3. Diverge local and remote -> E_GIT_DIVERGED (exit 3)
        _write(other / "core/rules/conflict.md", "remote version\n")
        _git(other, "add", "-A")
        _git(other, "commit", "-m", "remote commit")
        _git(other, "push", "origin", "main")

        _write(self.work / "core/rules/local-only.md", "local version\n")
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-m", "local diverged commit")

        res_div = pull_fleet(self.config, no_apply=True)
        self.assertFalse(res_div.ok)
        self.assertEqual(res_div.code, CODE_GIT_DIVERGED)

    def test_propose_workflow_on_local_bare_repo(self) -> None:
        worker_cfg = HostConfig(
            host_id="linux-worker",
            platform="linux-home",
            core_repo=self.work,
            target_gemini_dir=self.gemini,
        )
        _write(self.work / "core/rules/proposed.md", "Clean proposed rule.\n")

        fixed_now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
        res = propose_changes(
            worker_cfg,
            slug="add-clean-rule",
            repo="core",
            message="Add clean rule",
            now_utc=fixed_now,
        )
        self.assertTrue(res.ok, res.findings)
        self.assertEqual(res.data["branch"], "linux-worker/20261228-add-clean-rule")
        self.assertEqual(res.data["returned_to"], "main")

        # Verify we switched back to main cleanly
        current_branch = _git(self.work, "rev-parse", "--abbrev-ref", "HEAD")
        self.assertEqual(current_branch, "main")
        self.assertEqual(_git(self.work, "status", "--porcelain"), "")

        # Verify branch exists on bare origin
        remote_refs = _git(self.bare, "branch", "--list")
        self.assertIn("linux-worker/20261228-add-clean-rule", remote_refs)

        # Verify propose blocks if strict-oss check fails on core repo
        _write(self.work / "core/rules/leak.md", "bad " + "192" + ".168.0.5\n")
        res_bad = propose_changes(worker_cfg, slug="bad-leak", repo="core", now_utc=fixed_now)
        self.assertFalse(res_bad.ok)
        self.assertEqual(res_bad.code, CODE_CHECK_FAILED)

    def test_cli_subprocess_exit_codes_and_json_envelope(self) -> None:
        cfg_file = self.root / "host.config.json"
        _write(
            cfg_file,
            json.dumps(
                {
                    "schema_version": 1,
                    "host_id": "mac-primary",
                    "platform": "macos",
                    "core_repo": str(self.work),
                    "target_gemini_dir": str(self.gemini),
                    "hosts": {
                        "linux-worker": {
                            "platform": "linux-home",
                            "affinity_tags": ["linux-home", "any"],
                            "ssh_target": "linux-worker-ssh",
                        }
                    },
                }
            ),
        )

        # 1. check --strict-oss --json -> exit 0
        p_ok = subprocess.run(
            [sys.executable, str(BIN_CLI), "check", "--core", str(self.work), "--strict-oss", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_ok.returncode, EXIT_OK, p_ok.stdout + p_ok.stderr)
        env_ok = json.loads(p_ok.stdout)
        self.assertTrue(env_ok["ok"])
        self.assertEqual(env_ok["code"], CODE_OK)
        self.assertIn("findings", env_ok)

        # 2. dispatch --dry-run --json -> exit 0
        p_disp = subprocess.run(
            [
                sys.executable,
                str(BIN_CLI),
                "dispatch",
                "--config",
                str(cfg_file),
                "--agent",
                "ops-linux-worker",
                "--prompt",
                "Hello",
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_disp.returncode, EXIT_OK, p_disp.stdout + p_disp.stderr)
        env_disp = json.loads(p_disp.stdout)
        self.assertTrue(env_disp["ok"])
        self.assertEqual(env_disp["data"]["plan"]["target_host"], "linux-worker")

        # 3. pull on dirty tree -> exit 3
        _write(self.work / "core/rules/dirty_cli.md", "dirty\n")
        p_dirty = subprocess.run(
            [sys.executable, str(BIN_CLI), "pull", "--config", str(cfg_file), "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_dirty.returncode, EXIT_GIT_ERROR, p_dirty.stdout + p_dirty.stderr)
        env_dirty = json.loads(p_dirty.stdout)
        self.assertFalse(env_dirty["ok"])
        self.assertEqual(env_dirty["code"], CODE_GIT_DIRTY)
        (self.work / "core/rules/dirty_cli.md").unlink()

        # 4. In-process CLI check on bad config returns EXIT_CHECK_FAILED (2)
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["apply", "--config", str(self.root / "nonexistent.json"), "--json"])
        self.assertEqual(rc, EXIT_CHECK_FAILED)
        self.assertEqual(json.loads(buf.getvalue())["code"], CODE_CHECK_FAILED)


if __name__ == "__main__":
    unittest.main()
