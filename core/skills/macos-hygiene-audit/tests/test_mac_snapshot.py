#!/usr/bin/env python3
"""Unit and adversarial tests for macos-hygiene-audit / mac_snapshot.py."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

SKILL_DIR = Path(__file__).resolve().parents[1]
SCRIPT_PATH = SKILL_DIR / "scripts" / "mac_snapshot.py"

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")


def _load_module():
    spec = importlib.util.spec_from_file_location("mac_snapshot", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


class TestMacSnapshotCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module()

    def test_help_advertises_json_flag(self) -> None:
        res = _run_cli("--help")
        self.assertEqual(res.returncode, 0)
        self.assertIn("--json", res.stdout)

        for sub in ("snapshot", "diff"):
            sub_res = _run_cli(sub, "--help")
            self.assertEqual(sub_res.returncode, 0)
            self.assertIn("--json", sub_res.stdout)

    def test_snapshot_exact_bytes_symlink_skip_readonly_and_no_home_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_home = tmp_path / "synthetic_user_home_99"
            fake_home.mkdir()

            outside_secret = tmp_path / "outside_big_file.bin"
            outside_secret.write_bytes(b"X" * 5000)

            _write_bytes(fake_home / "Library/Developer/Xcode/DerivedData/AppA/build.o", b"A" * 120)
            _write_bytes(fake_home / "Library/Developer/Xcode/DerivedData/AppB/index.db", b"B" * 80)
            _write_bytes(fake_home / "Library/Developer/CoreSimulator/Caches/sim.cache", b"C" * 50)
            _write_bytes(fake_home / "Library/Caches/Homebrew/downloads/pkg.tar", b"D" * 300)
            _write_bytes(fake_home / ".cargo/registry/cache/crate.crate", b"E" * 40)
            _write_bytes(fake_home / ".npm/_cacache/entry", b"F" * 70)
            _write_bytes(fake_home / ".cache/uv/wheel.whl", b"G" * 15)

            # Symlink inside cache pointing outside must be skipped (never tallied).
            link_inside = fake_home / "Library/Developer/Xcode/DerivedData/escape_link.bin"
            os.symlink(outside_secret, link_inside)

            # Symlink as an entire cache directory root must be skipped safely.
            uv_link_target = tmp_path / "external_cache"
            uv_link_target.mkdir()
            (uv_link_target / "big.bin").write_bytes(b"Z" * 9999)
            sim_dir = fake_home / "Library/Caches/Homebrew"
            link_dir = sim_dir / "linked_subdir"
            os.symlink(uv_link_target, link_dir)

            res = _run_cli("snapshot", "--home", str(fake_home), "--json")
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            raw_json = res.stdout
            payload = json.loads(raw_json)

            self.assertEqual(payload["status"], "ok")
            self.assertTrue(payload["read_only"])
            self.assertTrue(payload["dry_run"])
            self.assertFalse(payload["sudo_invoked"])
            self.assertEqual(payload["executed_deletions"], 0)

            # Verify zero raw home path or synthetic username leakage anywhere in JSON output.
            self.assertNotIn("synthetic_user_home_99", raw_json)
            self.assertNotIn(str(fake_home), raw_json)
            self.assertNotIn(str(Path.home()), raw_json)
            self.assertNotIn(Path.home().name, json.dumps(payload["caches"]))
            self.assertNotIn(Path.home().name, json.dumps(payload["cleanup_candidates"]))

            by_id = {c["id"]: c for c in payload["caches"]}
            self.assertEqual(by_id["xcode_derived_data"]["bytes"], 200)
            self.assertEqual(by_id["xcode_derived_data"]["file_count"], 2)
            self.assertEqual(by_id["xcode_derived_data"]["symlinks_skipped"], 1)
            self.assertEqual(by_id["core_simulator_caches"]["bytes"], 50)
            self.assertEqual(by_id["homebrew_caches"]["bytes"], 300)
            self.assertEqual(by_id["homebrew_caches"]["symlinks_skipped"], 1)
            self.assertEqual(by_id["cargo_registry_cache"]["bytes"], 40)
            self.assertEqual(by_id["npm_cache"]["bytes"], 70)
            self.assertEqual(by_id["uv_cache"]["bytes"], 15)
            self.assertEqual(payload["total_reclaimable_bytes"], 200 + 50 + 300 + 40 + 70 + 15)

            # Cleanup candidates ranked strictly descending by bytes.
            cand_ids = [c["id"] for c in payload["cleanup_candidates"]]
            self.assertEqual(
                cand_ids,
                [
                    "homebrew_caches",
                    "xcode_derived_data",
                    "npm_cache",
                    "core_simulator_caches",
                    "cargo_registry_cache",
                    "uv_cache",
                ],
            )
            for cand in payload["cleanup_candidates"]:
                self.assertTrue(cand["path"].startswith("~/"))
                self.assertFalse(cand["requires_sudo"])
                self.assertNotIn("rm -rf", cand["safe_dry_run_command"])

            # Strict read-only invariant: all synthetic files and symlinks remain intact.
            self.assertTrue(outside_secret.exists())
            self.assertTrue(link_inside.is_symlink())
            self.assertTrue((fake_home / "Library/Caches/Homebrew/downloads/pkg.tar").exists())
            self.assertEqual((fake_home / "Library/Caches/Homebrew/downloads/pkg.tar").stat().st_size, 300)

    def test_snapshot_rejects_symlink_home_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            real_home = tmp_path / "real_home"
            real_home.mkdir()
            sym_home = tmp_path / "sym_home"
            os.symlink(real_home, sym_home)

            res_sym = _run_cli("snapshot", "--home", str(sym_home), "--json")
            self.assertEqual(res_sym.returncode, 1)
            self.assertEqual(json.loads(res_sym.stdout)["status"], "error")

            res_trav = _run_cli("snapshot", "--home", str(tmp_path / ".." / "real_home"), "--json")
            self.assertEqual(res_trav.returncode, 1)
            self.assertEqual(json.loads(res_trav.stdout)["status"], "error")

    def test_snapshot_skips_symlinked_cache_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_home = tmp_path / "home_fixture"
            target = tmp_path / "ext_cargo"
            _write_bytes(target / "crate.crate", b"Z" * 1024)
            parent = fake_home / ".cargo" / "registry"
            parent.mkdir(parents=True)
            os.symlink(target, parent / "cache")

            res = _run_cli("snapshot", "--home", str(fake_home), "--json")
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            payload = json.loads(res.stdout)
            by_id = {c["id"]: c for c in payload["caches"]}
            self.assertEqual(by_id["cargo_registry_cache"]["bytes"], 0)
            self.assertEqual(by_id["cargo_registry_cache"]["skip_reason"], "symlink_root")
            self.assertEqual(by_id["cargo_registry_cache"]["symlinks_skipped"], 1)

    def test_diff_exact_delta_math(self) -> None:
        before = {
            "schema_version": 1,
            "timestamp_utc": "2026-01-01T00:00:00Z",
            "disk": {"total_bytes": 10000, "used_bytes": 7000, "free_bytes": 3000},
            "caches": [
                {"id": "homebrew_caches", "path": "~/Library/Caches/Homebrew", "bytes": 1200},
                {"id": "xcode_derived_data", "path": "~/Library/Developer/Xcode/DerivedData", "bytes": 800},
                {"id": "uv_cache", "path": "~/.cache/uv", "bytes": 100},
            ],
            "darwin_telemetry": {
                "available": True,
                "swapusage": {"used_bytes": 2048},
                "memory_pressure": {"free_percentage": 42},
            },
        }
        after = {
            "schema_version": 1,
            "timestamp_utc": "2026-01-01T00:10:00Z",
            "disk": {"total_bytes": 10000, "used_bytes": 5500, "free_bytes": 4500},
            "caches": [
                {"id": "homebrew_caches", "path": "~/Library/Caches/Homebrew", "bytes": 200},
                {"id": "xcode_derived_data", "path": "~/Library/Developer/Xcode/DerivedData", "bytes": 300},
                {"id": "uv_cache", "path": "~/.cache/uv", "bytes": 150},
            ],
            "darwin_telemetry": {
                "available": True,
                "swapusage": {"used_bytes": 1024},
                "memory_pressure": {"free_percentage": 55},
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            b_file = Path(tmp) / "before.json"
            a_file = Path(tmp) / "after.json"
            b_file.write_text(json.dumps(before), encoding="utf-8")
            a_file.write_text(json.dumps(after), encoding="utf-8")

            res = _run_cli("diff", "--before", str(b_file), "--after", str(a_file), "--json")
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            delta = json.loads(res.stdout)

            self.assertEqual(delta["status"], "ok")
            self.assertEqual(delta["disk"]["reclaimed_bytes"], 1500)
            self.assertEqual(delta["disk"]["used_delta_bytes"], -1500)
            self.assertEqual(delta["swap"]["freed_bytes"], 1024)
            self.assertEqual(delta["swap"]["used_delta_bytes"], -1024)
            self.assertEqual(delta["memory_pressure"]["free_percentage_delta"], 13)
            self.assertEqual(delta["total_cache_before_bytes"], 2100)
            self.assertEqual(delta["total_cache_after_bytes"], 650)
            self.assertEqual(delta["total_cache_reclaimed_bytes"], 1450)
            self.assertEqual(delta["caches"][0]["id"], "homebrew_caches")
            self.assertEqual(delta["caches"][0]["reclaimed_bytes"], 1000)
            self.assertEqual(delta["caches"][1]["id"], "xcode_derived_data")
            self.assertEqual(delta["caches"][1]["reclaimed_bytes"], 500)
            self.assertEqual(delta["caches"][2]["id"], "uv_cache")
            self.assertEqual(delta["caches"][2]["reclaimed_bytes"], -50)

    def test_diff_rejects_symlink_and_malformed_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            good = tmp_path / "good.json"
            good.write_text(json.dumps({"disk": {"free_bytes": 1, "used_bytes": 1}, "caches": []}), encoding="utf-8")
            sym = tmp_path / "sym.json"
            os.symlink(good, sym)
            bad = tmp_path / "bad.json"
            bad.write_text("{not-json", encoding="utf-8")

            res_sym = _run_cli("diff", "--before", str(sym), "--after", str(good), "--json")
            self.assertEqual(res_sym.returncode, 1)
            self.assertEqual(json.loads(res_sym.stdout)["status"], "error")

            res_bad = _run_cli("diff", "--before", str(bad), "--after", str(good), "--json")
            self.assertEqual(res_bad.returncode, 1)
            self.assertEqual(json.loads(res_bad.stdout)["status"], "error")

    def test_pure_parsers_pmset_swap_and_memory_pressure(self) -> None:
        sample_pmset = (
            "System-wide power settings:\n"
            "Currently in use:\n"
            " standby              1\n"
            " Sleep On Power Button 1\n"
            " lowpowermode         0\n"
            " displaysleep         10\n"
            " sleep                1 (sleep prevented by ExampleApp)\n"
            " powernap             0\n"
            " tcpkeepalive         1\n"
        )
        pm = self.mod.parse_pmset_output(sample_pmset)
        self.assertEqual(pm["settings"]["standby"], 1)
        self.assertEqual(pm["settings"]["lowpowermode"], 0)
        self.assertEqual(pm["settings"]["displaysleep"], 10)
        self.assertEqual(pm["settings"]["sleep"], 1)
        self.assertEqual(pm["notes"]["sleep"], "sleep prevented by ExampleApp")
        self.assertEqual(pm["settings"]["powernap"], 0)

        sample_swap = "vm.swapusage: total = 4096.00M  used = 1536.50M  free = 2559.50M  (encrypted)"
        sw = self.mod.parse_swapusage_output(sample_swap)
        self.assertEqual(sw["total_bytes"], 4096 * 1024 * 1024)
        self.assertEqual(sw["used_bytes"], int(round(1536.50 * 1024 * 1024)))
        self.assertEqual(sw["free_bytes"], int(round(2559.50 * 1024 * 1024)))
        self.assertTrue(sw["encrypted"])

        sample_swap_gb = "vm.swapusage: total = 2.00G  used = 0.50G  free = 1.50G"
        sw_gb = self.mod.parse_swapusage_output(sample_swap_gb)
        self.assertEqual(sw_gb["total_bytes"], 2 * 1024**3)
        self.assertEqual(sw_gb["used_bytes"], int(0.5 * 1024**3))
        self.assertFalse(sw_gb["encrypted"])

        sample_mem = f"The system has {16 * 1024**3} (4194304 pages with a page size of 4096).\nSystem-wide memory free percentage: 61%"
        mp = self.mod.parse_memory_pressure_output(sample_mem)
        self.assertEqual(mp["free_percentage"], 61)
        self.assertIn("61%", mp["summary"])

    def test_redact_text_scrubs_paths_and_tokens(self) -> None:
        fake_unix_path = "/" + "Users" + "/" + "exampleuser" + "/secret.txt"
        fake_api_token = "s" + "k-" + "test-" + "1234567890abcdef"
        fake_bearer = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.payload.sig"
        raw = f"path={fake_unix_path} key={fake_api_token} auth={fake_bearer} api_key=mysecretvalue"
        redacted = self.mod.redact_text(raw)
        self.assertNotIn("exampleuser", redacted)
        self.assertNotIn(fake_api_token, redacted)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", redacted)
        self.assertNotIn("mysecretvalue", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_zero_cjk_and_zero_personal_terms_across_skill(self) -> None:
        # Assemble tokens dynamically so this OSS test file contains zero literal vendor/personal terms.
        forbidden_tokens = (
            "pob" + "guard",
            "pob" + "bot",
            "pob" + "ear",
            "mac" + "doctor",
            "ru" + "ska",
            "127.0.0.1:" + "48" + "93",
            "48" + "93",
        )
        files = [p for p in SKILL_DIR.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        self.assertGreaterEqual(len(files), 3)
        for path in files:
            content = path.read_text(encoding="utf-8")
            self.assertIsNone(_CJK_RE.search(content), msg=f"CJK character found in {path}")
            lower = content.lower()
            for token in forbidden_tokens:
                self.assertNotIn(token, lower, msg=f"Forbidden personal/vendor term detected in {path}")

        # Verify SKILL.md frontmatter description byte budget <= 160 bytes.
        skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        desc_match = re.search(r'^description:\s*"([^"]+)"\s*$', skill_md, re.MULTILINE)
        self.assertIsNotNone(desc_match, msg="SKILL.md missing double-quoted description")
        desc_bytes = len(desc_match.group(1).encode("utf-8"))
        self.assertLessEqual(desc_bytes, 160, msg=f"description too long: {desc_bytes} bytes")


if __name__ == "__main__":
    unittest.main()
