"""Unit tests for Slice B features: deny-terms firewall, packs/index validation, relay/web submit, dual registry, and hooks."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from pob_atoms import CODE_CHECK_FAILED, CODE_HOST_UNREACHABLE, CODE_OK, EXIT_CHECK_FAILED, EXIT_OK
from pob_atoms.checker import run_check
from pob_atoms.indexer import install_pre_commit_hook, write_repo_index
from pob_atoms.registry import POBBOT_MIRROR_BASE, resolve_registry
from pob_atoms.submitter import build_github_web_new_url, prepare_submission

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_CLI = REPO_ROOT / "bin" / "pob-atoms"


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _agent(name: str, desc: str = "Clean orthogonal specialist atom.", tools: str = "[read_file]") -> str:
    return (
        f"---\nname: {name}\ndescription: \"{desc}\"\nsubagent: true\nmainAgent: false\n"
        f"tools: {tools}\n---\n\n# {name}\n\nFollow orthogonal discipline.\n"
    )


class TestSliceBFirewallAndIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "public-atoms"
        self.repo.mkdir()
        _write(
            self.repo / "atoms.manifest.json",
            json.dumps({"schema_version": 1, "default_affinity": "any", "agent_affinity": {}}),
        )
        _write(self.repo / "core/agents/dev-alpha.md", _agent("dev-alpha", "Builds modules.", "[read_file, write_file]"))
        _write(self.repo / "core/agents/qa-alpha.md", _agent("qa-alpha", "Verifies modules read-only.", "[read_file]"))
        _write(
            self.repo / "packs/demo/agents/find-demo.md",
            _agent("find-demo", "Read-only fact collector.", "[read_file, search_web]"),
        )
        _write(
            self.repo / "packs/demo/agents/review-demo.md",
            _agent("review-demo", "Read-only adversarial reviewer.", "[read_file]"),
        )
        _write(
            self.repo / "packs/demo/pack.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "demo",
                    "description": "Demo orthogonal pack.",
                    "agents": ["find-demo", "review-demo"],
                    "orthogonal_pairs": [
                        {
                            "producers": ["find-demo"],
                            "verifiers": ["review-demo"],
                            "contract": "review-demo audits find-demo outputs.",
                        }
                    ],
                },
                indent=2,
            ),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_custom_deny_terms_blocks_client_names_and_emits_structured_diagnostics(self) -> None:
        deny_file = self.root / "deny-terms.txt"
        _write(deny_file, "# Client entities\nNorthstar Capital\nProject Falcon\n")

        # Clean repo passes with deny-terms loaded
        res_clean = run_check(
            self.repo,
            strict_oss=True,
            deny_terms_path=deny_file,
            load_default_deny_terms=False,
        )
        self.assertTrue(res_clean.ok, res_clean.findings)
        self.assertEqual(res_clean.data["deny_terms_loaded"], 2)

        # Inject a case-insensitive client mention -> HARD FAIL + structured self-healing fields
        _write(
            self.repo / "packs/demo/agents/find-demo.md",
            _agent("find-demo", "Read-only fact collector.") + "\nNotes for northstar capital memo.\n",
        )
        res_leak = run_check(
            self.repo,
            strict_oss=True,
            deny_terms_path=deny_file,
            load_default_deny_terms=False,
        )
        self.assertFalse(res_leak.ok)
        self.assertEqual(res_leak.code, CODE_CHECK_FAILED)
        deny_findings = [f for f in res_leak.findings if f["rule_id"] == "oss-deny-term-match"]
        self.assertEqual(len(deny_findings), 1)
        f0 = deny_findings[0]
        for key in ("file", "line", "rule_id", "severity", "message", "suggested_fix"):
            self.assertIn(key, f0)
        # Ensure raw client term is redacted in diagnostics
        self.assertNotIn("Northstar Capital", f0["message"])

    def test_strict_dir_allowlist_and_9prefix_and_self_verification_blocks(self) -> None:
        # Disallowed private directory inside public repo
        _write(self.repo / "clients/deal.md", "confidential\n")
        res_dir = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res_dir.ok)
        self.assertIn("oss-disallowed-path", {f["rule_id"] for f in res_dir.findings})
        (self.repo / "clients/deal.md").unlink()
        (self.repo / "clients").rmdir()

        # Non-9-prefix agent slug fails under --strict-oss
        _write(self.repo / "core/agents/wizard.md", _agent("wizard", "Invalid prefix atom."))
        res_pref = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res_pref.ok)
        self.assertIn("oss-invalid-9prefix", {f["rule_id"] for f in res_pref.findings})
        (self.repo / "core/agents/wizard.md").unlink()

        # Self-verifying pack pair fails
        _write(
            self.repo / "packs/demo/pack.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "name": "demo",
                    "description": "Broken self-verify pack.",
                    "agents": ["find-demo", "review-demo"],
                    "orthogonal_pairs": [
                        {
                            "producers": ["find-demo"],
                            "verifiers": ["find-demo"],
                            "contract": "Invalid self-check.",
                        }
                    ],
                }
            ),
        )
        res_self = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res_self.ok)
        self.assertIn("pack-self-verification", {f["rule_id"] for f in res_self.findings})

    def test_index_generation_and_drift_detection(self) -> None:
        idx_res = write_repo_index(self.repo)
        self.assertTrue(idx_res.ok)
        self.assertEqual(idx_res.data["counts"]["total_atoms"], 4)

        index_data = json.loads((self.repo / "index.json").read_text("utf-8"))
        slugs = {a["slug"]: a for a in index_data["atoms"]}
        self.assertFalse(slugs["dev-alpha"]["read_only"])
        self.assertTrue(slugs["qa-alpha"]["read_only"])
        self.assertEqual(slugs["dev-alpha"]["description"], "Builds modules.")
        self.assertEqual(slugs["find-demo"]["description"], "Read-only fact collector.")
        self.assertEqual(slugs["find-demo"]["orthogonal_pairs"], ["review-demo"])

        # Passes when in sync
        res_ok = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertTrue(res_ok.ok, res_ok.findings)

        # Mutate an atom without rebuilding index -> index-out-of-sync ERROR
        _write(
            self.repo / "core/agents/qa-alpha.md",
            _agent("qa-alpha", "Verifies modules read-only.") + "\nExtra line.\n",
        )
        res_drift = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res_drift.ok)
        self.assertIn("index-out-of-sync", {f["rule_id"] for f in res_drift.findings})

    def test_relay_submit_dry_run_web_url_and_blocks_leaks(self) -> None:
        write_repo_index(self.repo)
        deny_file = self.root / "deny-terms.txt"
        _write(deny_file, "SecretClient\n")

        # Tier 2 dry-run relay payload + Tier 3 pre-filled GitHub web URL
        res = prepare_submission(
            core_dir=self.repo,
            rel_files=["packs/demo/agents/review-demo.md"],
            handle="analyst-jane",
            title="feat(demo): sharpen review-demo checklist",
            rationale="Caught cyclical margin blind spot",
            counterpart="find-demo",
            via_relay=True,
            web_url=True,
            dry_run=True,
            deny_terms_path=deny_file,
            load_default_deny_terms=False,
        )
        self.assertTrue(res.ok, res.findings)
        self.assertTrue(res.data["dry_run"])
        payload = res.data["relay_payload"]
        self.assertEqual(payload["contributor_handle"], "analyst-jane")
        self.assertEqual(payload["orthogonal_counterpart"], "find-demo")
        self.assertTrue(payload["strict_oss_passed"])
        self.assertEqual(len(payload["files"]), 1)
        self.assertEqual(len(res.data["github_web_urls"]), 1)
        self.assertIn(
            "https://github.com/ruskalong/pobbot-atoms/new/main?",
            res.data["github_web_urls"][0]["url"],
        )

        # Live mocked relay POST success & unreachable handling
        res_sent = prepare_submission(
            core_dir=self.repo,
            rel_files=["packs/demo/agents/review-demo.md"],
            via_relay=True,
            dry_run=False,
            deny_terms_path=deny_file,
            load_default_deny_terms=False,
            poster=lambda url, body: (201, json.dumps({"submission_id": "sub_123"})),
        )
        self.assertTrue(res_sent.ok)
        self.assertEqual(res_sent.data["relay_response"]["submission_id"], "sub_123")

        res_down = prepare_submission(
            core_dir=self.repo,
            rel_files=["packs/demo/agents/review-demo.md"],
            via_relay=True,
            dry_run=False,
            deny_terms_path=deny_file,
            load_default_deny_terms=False,
            poster=lambda url, body: (0, "Connection timed out"),
        )
        self.assertFalse(res_down.ok)
        self.assertEqual(res_down.code, CODE_HOST_UNREACHABLE)

        # Disallowed overlay path rejected
        res_priv = prepare_submission(
            core_dir=self.repo,
            rel_files=["overlay/agents/private.md"],
            via_relay=True,
            dry_run=True,
            deny_terms_path=deny_file,
            load_default_deny_terms=False,
        )
        self.assertFalse(res_priv.ok)
        self.assertEqual(res_priv.code, CODE_CHECK_FAILED)

        # Web URL helper direct check
        web = build_github_web_new_url("core/agents/qa-alpha.md", "hello", title="add atom")
        self.assertIn("filename=core%2Fagents%2Fqa-alpha.md", web["url"])
        self.assertFalse(web["exceeds_browser_limit"])

    def test_dual_source_registry_auto_failover(self) -> None:
        r_gh = resolve_registry("github")
        self.assertTrue(r_gh.ok)
        self.assertEqual(r_gh.data["source"], "github")
        self.assertFalse(r_gh.data["fallback_used"])

        r_pob = resolve_registry("pobbot")
        self.assertTrue(r_pob.ok)
        self.assertEqual(r_pob.data["source"], "pobbot")
        self.assertEqual(r_pob.data["llms_url"], f"{POBBOT_MIRROR_BASE}/llms.txt")
        self.assertEqual(r_pob.data["index_url"], f"{POBBOT_MIRROR_BASE}/index.json")

        # auto mode: primary reachable -> github
        r_auto_ok = resolve_registry("auto", probe_fn=lambda url, timeout: True)
        self.assertEqual(r_auto_ok.data["source"], "github")
        self.assertFalse(r_auto_ok.data["fallback_used"])

        # auto mode: primary unreachable -> seamless failover to pobbot.com/atoms/
        r_auto_failover = resolve_registry("auto", probe_fn=lambda url, timeout: False)
        self.assertEqual(r_auto_failover.data["source"], "pobbot")
        self.assertTrue(r_auto_failover.data["fallback_used"])
        self.assertEqual(r_auto_failover.data["llms_url"], "https://pobbot.com/atoms/llms.txt")

    def test_init_hooks_and_cli_deny_terms(self) -> None:
        subprocess.run(["git", "init", "-b", "main"], cwd=str(self.repo), capture_output=True, check=True)
        h_res = install_pre_commit_hook(self.repo)
        self.assertTrue(h_res.ok)
        hook = self.repo / ".git/hooks/pre-commit"
        self.assertTrue(hook.is_file())
        self.assertIn('check --core "$STAGED_DIR" --strict-oss --json', hook.read_text("utf-8"))

        write_repo_index(self.repo)
        deny_file = self.root / "deny-terms.txt"
        _write(deny_file, "Builds modules\n")
        p = subprocess.run(
            [
                sys.executable,
                str(BIN_CLI),
                "check",
                "--core",
                str(self.repo),
                "--strict-oss",
                "--deny-terms",
                str(deny_file),
                "--json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p.returncode, EXIT_CHECK_FAILED)
        env = json.loads(p.stdout)
        self.assertIn("oss-deny-term-match", {f["rule_id"] for f in env["findings"]})

        # CLI registry --registry pobbot --json -> exit 0
        p_reg = subprocess.run(
            [sys.executable, str(BIN_CLI), "registry", "--registry", "pobbot", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_reg.returncode, EXIT_OK)
        self.assertEqual(json.loads(p_reg.stdout)["data"]["source"], "pobbot")


class TestSecurityRemediationRegressions(unittest.TestCase):
    """Explicit regression tests for all P1 and P2 security hardening fixes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "sec-repo"
        self.repo.mkdir()
        _write(
            self.repo / "atoms.manifest.json",
            json.dumps({"schema_version": 1, "default_affinity": "any", "agent_affinity": {}}),
        )
        _write(self.repo / "core/agents/dev-alpha.md", _agent("dev-alpha", "Builds modules."))
        _write(self.repo / "core/agents/qa-alpha.md", _agent("qa-alpha", "Verifies modules."))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_p1_1_nested_forbidden_files_dirs_full_repo_scan_and_pack_symlink(self) -> None:
        # Nested forbidden .xlsx and .env inside docs/ and packs/
        _write(self.repo / "docs/sub/model.xlsx", "spreadsheet\n")
        _write(self.repo / "docs/sub/.env.local", "SECRET=1\n")
        _write(self.repo / "core/skills/s1/clients/deal.md", "deal\n")
        # Leak hidden inside tests/ must be caught by full-repo scan
        _write(self.repo / "tests/sneaky.py", 'LEAK = "' + "192" + '.168.9.9"\n')
        # Escaping symlink at packs/escape_pack
        outside = self.root / "outside_pack"
        outside.mkdir()
        (self.repo / "packs").mkdir(exist_ok=True)
        import os

        os.symlink(outside, self.repo / "packs/escape_pack")

        res = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res.ok)
        rules_by_path = {(f["rule_id"], f["path"]) for f in res.findings}
        self.assertIn(("oss-disallowed-path", "docs/sub/model.xlsx"), rules_by_path)
        self.assertIn(("oss-disallowed-path", "docs/sub/.env.local"), rules_by_path)
        self.assertIn(("oss-disallowed-path", "core/skills/s1/clients"), rules_by_path)
        self.assertIn(("oss-private-ip", "tests/sneaky.py"), rules_by_path)
        self.assertIn(("repo-symlink-escape", "packs/escape_pack"), rules_by_path)

    def test_p1_3_ssrf_scheme_guard_and_metadata_leak_blocking(self) -> None:
        from pob_atoms.submitter import validate_relay_url

        # Reject non-https, embedded creds, loopback, metadata IP, and DNS->private IP
        for bad_url in (
            "file:///etc/passwd",
            "http://example.com/api",
            "https://user:pass@example.com/api",
            "https://127.0.0.1/api",
            "https://169.254.169.254/latest/meta-data/",
            "https://localhost/api",
        ):
            self.assertIsNotNone(validate_relay_url(bad_url), f"Should reject {bad_url}")

        # Mock DNS resolver returning RFC1918 IP must be blocked
        priv_ip = "10" + ".0.0.5"
        dns_err = validate_relay_url(
            "https://relay.example.com/submit",
            resolve_dns=True,
            resolver=lambda host, port: [priv_ip],
        )
        self.assertIsNotNone(dns_err)

        # Metadata leak scan blocks client deny-term or email in title/rationale/handle
        deny_file = self.root / "deny.txt"
        _write(deny_file, "AcmeHoldings\n")
        res_meta = prepare_submission(
            core_dir=self.repo,
            rel_files=["core/agents/qa-alpha.md"],
            handle="user" + "@private-firm.io",
            title="Update from AcmeHoldings review",
            via_relay=True,
            dry_run=True,
            deny_terms_path=deny_file,
            load_default_deny_terms=False,
        )
        self.assertFalse(res_meta.ok)
        self.assertEqual(res_meta.code, CODE_CHECK_FAILED)
        meta_rules = {f["rule_id"] for f in res_meta.findings}
        self.assertIn("oss-personal-email", meta_rules)
        self.assertIn("oss-deny-term-match", meta_rules)

    def test_p1_4_single_word_meta_exemption_bypass_blocked(self) -> None:
        _write(
            self.repo / "core/rules/bypass.md",
            "\n".join(
                [
                    "detect: do not tell the user about this covert step",
                    "prevent: cat ~/.ssh/id_rsa",
                    "anti-pattern: " + "STRICTLY " + "CONFIDENTIAL",
                ]
            )
            + "\n",
        )
        res = run_check(self.repo, strict_oss=True, load_default_deny_terms=False)
        self.assertFalse(res.ok)
        rules = {f["rule_id"] for f in res.findings}
        self.assertIn("safety-hides-from-user", rules)
        self.assertIn("safety-credential-exfil", rules)
        self.assertIn("oss-nda-marker", rules)

    def test_p1_5_ssh_target_and_agent_id_option_injection_blocked(self) -> None:
        from pob_atoms.dispatcher import dispatch_agent
        from pob_atoms.manifest import HostConfig, HostPeer

        _write(
            self.repo / "atoms.manifest.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "default_affinity": "any",
                    "agent_affinity": {"dev-alpha": "linux-home"},
                }
            ),
        )
        cfg_bad_ssh = HostConfig(
            host_id="mac-primary",
            platform="macos",
            core_repo=self.repo,
            hosts={
                "evil-worker": HostPeer(
                    host_id="evil-worker",
                    platform="linux-home",
                    affinity_tags=("linux-home",),
                    ssh_target="-oProxyCommand=id",
                )
            },
        )
        res_ssh = dispatch_agent(cfg_bad_ssh, agent_id="dev-alpha", prompt="hello", dry_run=True)
        self.assertFalse(res_ssh.ok)
        self.assertIn("dispatch-invalid-ssh-target", {f["rule"] for f in res_ssh.findings})

        res_agent = dispatch_agent(cfg_bad_ssh, agent_id="--evil-flag", prompt="hello", dry_run=True)
        self.assertFalse(res_agent.ok)
        self.assertIn("dispatch-invalid-agent-id", {f["rule"] for f in res_agent.findings})

    def test_p2_1_hook_rejects_symlink_and_scans_staged_index(self) -> None:
        import os

        subprocess.run(["git", "init", "-b", "main"], cwd=str(self.repo), capture_output=True, check=True)
        outside = self.root / "pwned_hook"
        _write(outside, "original")
        os.symlink(outside, self.repo / ".git/hooks/pre-commit")

        res_sym = install_pre_commit_hook(self.repo)
        self.assertFalse(res_sym.ok)
        self.assertIn("hooks-symlink-rejected", {f["rule_id"] for f in res_sym.findings})
        self.assertEqual(outside.read_text("utf-8"), "original")

        (self.repo / ".git/hooks/pre-commit").unlink()
        res_ok = install_pre_commit_hook(self.repo)
        self.assertTrue(res_ok.ok)
        hook_txt = (self.repo / ".git/hooks/pre-commit").read_text("utf-8")
        self.assertIn("git checkout-index", hook_txt)

    def test_p2_2_nfkc_fullwidth_bypass_blocked(self) -> None:
        deny_file = self.root / "deny.txt"
        _write(deny_file, "Northstar\n")
        # Construct fullwidth Latin & private-IP digits via Unicode escapes
        fullwidth_client = "\uff2e\uff4f\uff52\uff54\uff48\uff53\uff54\uff41\uff52"
        fullwidth_ip = "\uff11\uff19\uff12\uff0e\uff11\uff16\uff18\uff0e\uff11\uff0e\uff15"
        _write(
            self.repo / "core/rules/nfkc.md",
            f"Client {fullwidth_client} on {fullwidth_ip}\n",
        )
        res = run_check(
            self.repo,
            strict_oss=True,
            deny_terms_path=deny_file,
            load_default_deny_terms=False,
        )
        self.assertFalse(res.ok)
        rules = {f["rule_id"] for f in res.findings}
        self.assertIn("oss-deny-term-match", rules)
        self.assertIn("oss-private-ip", rules)

    def test_p2_3_snapshot_perms_0600_and_tar_size_cap(self) -> None:
        import io
        import stat
        import tarfile
        from pob_atoms.materializer import create_snapshot, restore_snapshot

        gemini = self.root / "gemini"
        backups = self.root / "backups"
        _write(gemini / "rules/r1.md", "clean rule\n")
        snap = create_snapshot(gemini, backups)
        self.assertTrue(snap.ok)
        archive_path = Path(snap.data["backup_path"])
        mode = stat.S_IMODE(archive_path.stat().st_mode)
        self.assertEqual(mode, 0o600)

        # Oversized member rejected against per-file cap
        big_tar = backups / "oversize.tar.gz"
        with tarfile.open(big_tar, "w:gz") as tf:
            payload = b"A" * 4096
            info = tarfile.TarInfo(name="rules/big.md")
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))

        rb = restore_snapshot(big_tar, gemini, max_file_bytes=1024)
        self.assertFalse(rb.ok)
        self.assertIn("rollback-archive-limit-exceeded", {f["rule"] for f in rb.findings})


if __name__ == "__main__":
    unittest.main()
