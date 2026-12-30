"""Unit tests for Wave 2 (#6-#10) stdlib-only pobbot-atoms skill scripts."""

from __future__ import annotations

import json
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = REPO_ROOT / "core" / "skills"

CF_D1_SCRIPT = SKILLS_ROOT / "cf-d1-safe" / "scripts" / "cf_d1_safe_exec.py"
FLEET_SCRIPT = SKILLS_ROOT / "agent-fleet-audit" / "scripts" / "audit_agent_fleet.py"
I18N_SCRIPT = SKILLS_ROOT / "i18n-parity-audit" / "scripts" / "audit_i18n_parity.py"
PII_SCRIPT = SKILLS_ROOT / "pii-redact-scan" / "scripts" / "redact_and_scan_pii.py"
IOS_SCRIPT = SKILLS_ROOT / "ios-store-gate" / "scripts" / "audit_ios_store_gate.py"

ALL_WAVE2 = [
    ("cf-d1-safe", CF_D1_SCRIPT),
    ("agent-fleet-audit", FLEET_SCRIPT),
    ("i18n-parity-audit", I18N_SCRIPT),
    ("pii-redact-scan", PII_SCRIPT),
    ("ios-store-gate", IOS_SCRIPT),
]


def _run_py(script: Path, args: list[str], stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _fake_home_path(user: str = "sampledev") -> str:
    return "/U" + "sers/" + user + "/workspace/project"


def _fake_email() -> str:
    return "devperson" + "@" + "contoso-invalid.test"


def _fake_private_ip() -> str:
    return "192." + "168." + "10." + "42"


def _fake_phone() -> str:
    return "+86 " + "138" + "1234" + "5678"


def _fake_openai_key() -> str:
    return "".join(["sk-", "proj-", "AbCdEf", "123456", "7890Xy", "ZwVuTs"])


def _fake_github_token() -> str:
    return "".join(["gh", "p_", "A1b2C3", "d4E5f6", "G7h8I9", "j0K1l2"])


def _fake_aws_key() -> str:
    return "".join(["AK", "IA", "01234567", "89ABCDEF"])


def _fake_cf_token() -> str:
    return "".join(["cf", "ut_", "Z9y8X7", "w6V5u4", "T3s2R1q0"])


def _fake_slack_token() -> str:
    return "".join(["xo", "xb-", "1234567890", "-abcdef", "123456"])


def _fake_jwt() -> str:
    part1 = "".join(["eyJ", "hbGciOiJ", "IUzI1NiIs", "InR5cCI6", "IkpXVCJ9"])
    part2 = "".join(["eyJ", "zdWIiOiIx", "MjM0NTY3", "ODkwIiwi", "bmFtZSI6", "InRlc3QifQ"])
    part3 = "".join(["SflKxwRJ", "SMeKKF2Q", "T4fwpMeJ", "f36POk6y", "JV_adQssw5c"])
    return ".".join((part1, part2, part3))


def _fake_pem_body() -> str:
    return "".join(["MIIE", "FAKE", "KEYB", "ODY", "1234", "567890"])


def _fake_pem_block() -> str:
    header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    footer = "-----END " + "RSA PRIVATE KEY-----"
    return f"{header}\n{_fake_pem_body()}\n{footer}"


def _fake_high_entropy() -> str:
    return "".join(["Q7!mZ2", "#pL9$x", "R4%kN8", "^wT6&v", "B3*jH5"])


class Wave2MetadataTest(unittest.TestCase):
    def test_skill_docs_concise_and_scripts_executable(self) -> None:
        for slug, script in ALL_WAVE2:
            skill_md = SKILLS_ROOT / slug / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"missing SKILL.md for {slug}")
            lines = skill_md.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 40, f"{slug}/SKILL.md exceeds 40 lines ({len(lines)})")
            self.assertTrue(script.is_file(), f"missing script for {slug}")
            mode = script.stat().st_mode
            self.assertTrue(mode & stat.S_IXUSR, f"{script.name} must be executable")

            res = _run_py(script, ["--help"])
            self.assertEqual(res.returncode, 0, f"{script.name} --help failed: {res.stderr}")
            self.assertIn("--json", res.stdout)


class CfD1SafeTest(unittest.TestCase):
    def test_dry_run_read_only_and_write(self) -> None:
        r_read = _run_py(CF_D1_SCRIPT, ["--db", "app-db", "--sql", "SELECT * FROM items", "--local", "--dry-run", "--json"])
        self.assertEqual(r_read.returncode, 0)
        data = json.loads(r_read.stdout)
        self.assertEqual(data["status"], "dry-run")
        self.assertEqual(data["classification"], "read-only")

        r_comment = _run_py(
            CF_D1_SCRIPT,
            ["--db", "app-db", "--sql", "-- DROP TABLE items\nSELECT 'DROP TABLE x' AS label", "--dry-run", "--json"],
        )
        self.assertEqual(r_comment.returncode, 0)
        self.assertEqual(json.loads(r_comment.stdout)["classification"], "read-only")

        r_write = _run_py(
            CF_D1_SCRIPT,
            ["--db", "app-db", "--sql", "INSERT INTO items (id) VALUES (1)", "--local", "--dry-run", "--json"],
        )
        self.assertEqual(r_write.returncode, 0)
        self.assertEqual(json.loads(r_write.stdout)["classification"], "write")

    def test_blocks_destructive_sql_without_override(self) -> None:
        cases = [
            "DROP TABLE items",
            "TRUNCATE TABLE items",
            "DELETE FROM items",
            "DELETE FROM items WHERE 1=1",
        ]
        for sql in cases:
            res = _run_py(CF_D1_SCRIPT, ["--db", "app-db", "--sql", sql, "--local", "--dry-run", "--json"])
            self.assertEqual(res.returncode, 2, f"expected blocked exit=2 for: {sql}")
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "blocked")
            self.assertEqual(payload["classification"], "destructive")

        # Override lets dry-run proceed.
        ok = _run_py(
            CF_D1_SCRIPT,
            ["--db", "app-db", "--sql", "DELETE FROM items", "--allow-destructive", "--dry-run", "--json"],
        )
        self.assertEqual(ok.returncode, 0)
        self.assertEqual(json.loads(ok.stdout)["status"], "dry-run")

    def test_mock_wrangler_snapshot_and_row_delta_without_token_leak(self) -> None:
        fake_tok = _fake_cf_token()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_file = tmp_path / "count.txt"
            state_file.write_text("2", encoding="utf-8")
            snap_dir = tmp_path / "snaps"
            mock_bin = tmp_path / "mock_wrangler"
            mock_script = f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
state = Path({str(state_file)!r})
if args and args[0] == "whoami":
    print("logged in token={fake_tok}")
    sys.exit(0)
if args[:2] == ["d1", "execute"]:
    cmd_text = args[args.index("--command") + 1] if "--command" in args else ""
    if "SELECT * FROM" in cmd_text:
        print(json.dumps([{{"results": [{{"id": 1}}, {{"id": 2}}], "meta": {{"rows_read": 2}}}}]))
        sys.exit(0)
    if "SELECT COUNT(*)" in cmd_text:
        cnt = int(state.read_text(encoding="utf-8"))
        print(json.dumps([{{"results": [{{"cnt": cnt}}], "meta": {{"rows_read": 1}}}}]))
        sys.exit(0)
    state.write_text("3", encoding="utf-8")
    print(json.dumps([{{"results": [], "meta": {{"changes": 1, "rows_written": 1, "last_row_id": 3}}}}]))
    sys.exit(0)
sys.exit(1)
"""
            mock_bin.write_text(mock_script, encoding="utf-8")
            mock_bin.chmod(0o755)

            res = _run_py(
                CF_D1_SCRIPT,
                [
                    "--db", "app-db",
                    "--sql", "INSERT INTO items (id) VALUES (3)",
                    "--remote",
                    "--snapshot-table", "items",
                    "--snapshot-dir", str(snap_dir),
                    "--wrangler-bin", str(mock_bin),
                    "--json",
                ],
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertNotIn(fake_tok, res.stdout)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "executed")
            self.assertEqual(payload["rows_before"], 2)
            self.assertEqual(payload["rows_after"], 3)
            self.assertEqual(payload["row_delta"], 1)
            self.assertEqual(payload["meta"]["changes"], 1)
            self.assertTrue(Path(payload["snapshot"]["path"]).is_file())


class AgentFleetAuditTest(unittest.TestCase):
    def test_valid_fleet_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adir = Path(tmp)
            (adir / "review-code.md").write_text(
                "---\n"
                "name: review-code\n"
                'description: "Read-only code review for correctness and safety."\n'
                "tools: [read_file, search]\n"
                "---\n\n# Code Review\n",
                encoding="utf-8",
            )
            (adir / "dev-api.md").write_text(
                "---\n"
                "name: dev-api\n"
                'description: "Build API endpoints and integration tests."\n'
                "tools:\n  - read_file\n  - edit_file\n"
                "---\n\n# API Dev\n",
                encoding="utf-8",
            )
            res = _run_py(FLEET_SCRIPT, ["--agents-dir", str(adir), "--check-pii", "--json"])
            self.assertEqual(res.returncode, 0, res.stdout)
            data = json.loads(res.stdout)
            self.assertEqual(data["status"], "pass")
            self.assertEqual(data["agent_count"], 2)
            self.assertGreater(data["fleet_bytes"], 0)

    def test_detects_frontmatter_prefix_tool_drift_budget_and_pii(self) -> None:
        fake_path = _fake_home_path()
        fake_email = _fake_email()
        with tempfile.TemporaryDirectory() as tmp:
            adir = Path(tmp)
            (adir / "bad_role.md").write_text(
                "---\n"
                "name: helper-bad\n"
                "description: unquoted: desc # truncated\n"
                "label: 中文未引号\n"
                "---\n\nPath: " + fake_path + "\nMail: " + fake_email + "\n",
                encoding="utf-8",
            )
            (adir / "review-bad.md").write_text(
                "---\n"
                "name: review-bad\n"
                'description: "' + ("a" * 170) + '"\n'
                "tools: [read_file, write_file]\n"
                "---\n\n# Drift\n",
                encoding="utf-8",
            )
            res = _run_py(
                FLEET_SCRIPT,
                ["--agents-dir", str(adir), "--max-fleet-bytes", "50", "--check-pii", "--json"],
            )
            self.assertEqual(res.returncode, 1)
            self.assertNotIn("sampledev", res.stdout)
            self.assertNotIn(fake_email, res.stdout)
            rules = {f["rule"] for f in json.loads(res.stdout)["findings"]}
            self.assertTrue(
                {
                    "invalid_prefix_grammar",
                    "description_not_double_quoted",
                    "unquoted_colon_space",
                    "unquoted_hash_truncation",
                    "unquoted_cjk",
                    "hardcoded_home_path",
                    "pii_email",
                    "description_too_long",
                    "ro_write_tool_drift",
                    "fleet_budget_exceeded",
                }.issubset(rules),
                f"missing expected rules; got: {sorted(rules)}",
            )

    def test_dual_layer_i18n_coverage_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adir = root / "agents"
            adir.mkdir()
            (adir / "review-code.md").write_text(
                "---\nname: review-code\n"
                'description: "Read-only code review for correctness and safety."\n'
                "tools: [read_file]\n---\n\n# Review\n",
                encoding="utf-8",
            )
            (adir / "dev-demo.md").write_text(
                "---\nname: dev-demo\n"
                'description: "Build demo app features and tests."\n'
                "tools: [read_file, edit_file]\n---\n\n# Demo Dev\n",
                encoding="utf-8",
            )
            pub = root / "public-i18n.json"
            priv = root / "private-i18n.json"
            pub.write_text(
                json.dumps({
                    "version": 4,
                    "atoms": {
                        "review-code": {
                            "zh": {"title": "代码审校官", "summary": "只读审校"},
                            "en": {"title": "Code Reviewer", "summary": "Read-only review"},
                        }
                    },
                }),
                encoding="utf-8",
            )
            priv.write_text(
                json.dumps({
                    "version": 4,
                    "atoms": {
                        "dev-demo": {
                            "zh": {"title": "演示研发工程师", "summary": "负责研发"},
                            "en": {"title": "Demo Engineer", "summary": "Owns dev"},
                        }
                    },
                }),
                encoding="utf-8",
            )
            ok = _run_py(
                FLEET_SCRIPT,
                ["--agents-dir", str(adir), "--public-i18n", str(pub), "--private-i18n", str(priv), "--json"],
            )
            self.assertEqual(ok.returncode, 0, ok.stdout)
            ok_data = json.loads(ok.stdout)
            self.assertEqual(ok_data["i18n_coverage"]["coverage_pct"], 100.0)
            self.assertEqual(ok_data["i18n_coverage"]["missing_agents"], [])

            # Missing zh.title and missing entry must hard-fail.
            priv.write_text(
                json.dumps({
                    "version": 4,
                    "atoms": {
                        "dev-demo": {
                            "zh": {"title": "", "summary": "缺失中文名"},
                            "en": {"title": "Demo Engineer", "summary": "Owns dev"},
                        }
                    },
                }),
                encoding="utf-8",
            )
            (adir / "qa-demo.md").write_text(
                "---\nname: qa-demo\n"
                'description: "Read-only QA for demo app."\n'
                "tools: [read_file]\n---\n\n# Demo QA\n",
                encoding="utf-8",
            )
            bad = _run_py(
                FLEET_SCRIPT,
                ["--agents-dir", str(adir), "--public-i18n", str(pub), "--private-i18n", str(priv), "--json"],
            )
            self.assertEqual(bad.returncode, 1)
            bad_data = json.loads(bad.stdout)
            rules = {f["rule"] for f in bad_data["findings"]}
            self.assertIn("missing_i18n_title", rules)
            self.assertIn("missing_i18n_entry", rules)
            self.assertEqual(sorted(bad_data["i18n_coverage"]["missing_agents"]), ["dev-demo", "qa-demo"])


class I18nParityAuditTest(unittest.TestCase):
    def test_xcstrings_parity_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cat = Path(tmp) / "Localizable.xcstrings"
            payload = {
                "sourceLanguage": "en",
                "strings": {
                    "greeting": {
                        "localizations": {
                            "en": {"stringUnit": {"state": "translated", "value": "Hello %@"}},
                            "fr": {"stringUnit": {"state": "translated", "value": "Bonjour %d"}},
                        }
                    },
                    "save_btn": {
                        "localizations": {
                            "en": {"stringUnit": {"state": "translated", "value": "Save"}},
                            "fr": {"stringUnit": {"state": "translated", "value": "Enregistrer maintenant"}},
                        }
                    },
                    "missing_one": {
                        "localizations": {
                            "en": {"stringUnit": {"state": "translated", "value": "Close"}},
                        }
                    },
                    "empty_one": {
                        "localizations": {
                            "en": {"stringUnit": {"state": "translated", "value": "Open"}},
                            "fr": {"stringUnit": {"state": "translated", "value": "   "}},
                        }
                    },
                },
            }
            cat.write_text(json.dumps(payload), encoding="utf-8")
            res = _run_py(I18N_SCRIPT, ["--input", str(cat), "--json"])
            self.assertEqual(res.returncode, 1)
            report = json.loads(res.stdout)
            rules = {f["rule"] for f in report["findings"]}
            self.assertIn("format_mismatch", rules)
            self.assertIn("missing_key", rules)
            self.assertIn("empty_translation", rules)
            self.assertIn("expansion_risk", rules)

    def test_nested_json_clean_and_orphan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            loc_dir = Path(tmp)
            (loc_dir / "en.json").write_text(
                json.dumps({"auth": {"title": "Sign in {name}"}}),
                encoding="utf-8",
            )
            (loc_dir / "zh.json").write_text(
                json.dumps({"auth": {"title": "登录 {name}"}}),
                encoding="utf-8",
            )
            ok = _run_py(I18N_SCRIPT, ["--input", str(loc_dir), "--json"])
            self.assertEqual(ok.returncode, 0, ok.stdout)
            self.assertEqual(json.loads(ok.stdout)["status"], "pass")

            (loc_dir / "zh.json").write_text(
                json.dumps({"auth": {"title": "登录 {name}", "extra": "多余"}}),
                encoding="utf-8",
            )
            bad = _run_py(I18N_SCRIPT, ["--input", str(loc_dir), "--json"])
            self.assertEqual(bad.returncode, 1)
            rules = {f["rule"] for f in json.loads(bad.stdout)["findings"]}
            self.assertIn("orphan_key", rules)

    def test_android_strings_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res_dir = Path(tmp) / "res"
            (res_dir / "values").mkdir(parents=True)
            (res_dir / "values-es").mkdir(parents=True)
            (res_dir / "values" / "strings.xml").write_text(
                '<resources>'
                '<string name="brand" translatable="false">App</string>'
                '<string name="items">%1$d items for %2$s</string>'
                '</resources>',
                encoding="utf-8",
            )
            (res_dir / "values-es" / "strings.xml").write_text(
                '<resources>'
                '<string name="items">%2$s tiene %1$d</string>'
                '</resources>',
                encoding="utf-8",
            )
            res = _run_py(I18N_SCRIPT, ["--input", str(res_dir), "--json"])
            self.assertEqual(res.returncode, 0, res.stdout)
            report = json.loads(res.stdout)
            self.assertEqual(report["format"], "android-xml")
            self.assertEqual(report["errors_count"], 0)


class PiiRedactScanTest(unittest.TestCase):
    def _sample_text(self) -> tuple[str, list[str]]:
        secrets = [
            _fake_openai_key(),
            _fake_github_token(),
            _fake_aws_key(),
            _fake_cf_token(),
            _fake_slack_token(),
            _fake_jwt(),
            _fake_high_entropy(),
            _fake_email(),
            _fake_phone(),
            _fake_private_ip(),
        ]
        pem = _fake_pem_block()
        home = _fake_home_path()
        content = "\n".join(
            [
                f"openai={secrets[0]}",
                f"github={secrets[1]}",
                f"aws={secrets[2]}",
                f"cf={secrets[3]}",
                f"slack={secrets[4]}",
                f"jwt={secrets[5]}",
                f"api_secret={secrets[6]}",
                f"mail={secrets[7]}",
                f"safe_mail=user@example.com",
                f"phone={secrets[8]}",
                f"ip={secrets[9]}",
                f"path={home}",
                pem,
            ]
        ) + "\n"
        return content, secrets + ["sampledev", _fake_pem_body()]

    def test_scan_never_echoes_raw_secrets(self) -> None:
        content, forbidden = self._sample_text()
        res = _run_py(PII_SCRIPT, ["--scan", "--stdin", "--json"], stdin_text=content)
        self.assertEqual(res.returncode, 1)
        for val in forbidden:
            self.assertNotIn(val, res.stdout, f"raw secret echoed in scan output: {val[:6]}...")
        data = json.loads(res.stdout)
        rules = set(data["rule_counts"].keys())
        self.assertTrue(
            {
                "api_key_openai",
                "api_key_github",
                "api_key_aws",
                "api_key_cloudflare",
                "api_key_slack",
                "jwt_token",
                "high_entropy_secret",
                "pem_private_key",
                "home_path_unix",
                "email",
                "phone",
                "private_ip",
            }.issubset(rules),
            f"missing rules: {sorted(rules)}",
        )
        # Safe @example.com email should NOT be flagged as email.
        self.assertEqual(data["rule_counts"]["email"], 1)

    def test_redact_preview_and_in_place_atomic(self) -> None:
        content, forbidden = self._sample_text()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sample.txt"
            target.write_text(content, encoding="utf-8")

            preview = _run_py(PII_SCRIPT, ["--redact", "--preview", str(target), "--json"])
            self.assertEqual(preview.returncode, 0)
            for val in forbidden:
                self.assertNotIn(val, preview.stdout)
            # Original file untouched by --preview
            self.assertEqual(target.read_text(encoding="utf-8"), content)

            applied = _run_py(PII_SCRIPT, ["--redact", "--in-place", str(target), "--json"])
            self.assertEqual(applied.returncode, 0)
            updated = target.read_text(encoding="utf-8")
            for val in forbidden:
                self.assertNotIn(val, updated)
            self.assertIn("user@example.com", updated)
            self.assertIn("[REDACTED:OPENAI_KEY]", updated)
            self.assertIn("[REDACTED:PEM_KEY]", updated)

            # Re-scanning redacted file should be completely clean.
            rescan = _run_py(PII_SCRIPT, ["--scan", str(target), "--json"])
            self.assertEqual(rescan.returncode, 0, rescan.stdout)


class IosStoreGateTest(unittest.TestCase):
    def _write_plist(self, path: Path, data: dict) -> None:
        with path.open("wb") as handle:
            plistlib.dump(data, handle)

    def test_clean_ios_project_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_plist(
                root / "Info.plist",
                {
                    "ITSAppUsesNonExemptEncryption": False,
                    "NSMicrophoneUsageDescription": "Record voice notes.",
                    "CFBundleURLTypes": [{"CFBundleURLSchemes": ["demoapp"]}],
                },
            )
            self._write_plist(
                root / "PrivacyInfo.xcprivacy",
                {"NSPrivacyTracking": False, "NSPrivacyAccessedAPITypes": []},
            )
            (root / "Store.swift").write_text(
                "import Foundation\n"
                "func setup() {\n"
                "    _ = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask)\n"
                "    var values = URLResourceValues()\n"
                "    values.isExcludedFromBackup = true\n"
                "}\n"
                "#if os(macOS)\n"
                "let macCheckout = \"https://shop.example.com/checkout\"\n"
                "#endif\n",
                encoding="utf-8",
            )
            (root / "Audio.swift").write_text(
                "import AVFoundation\nlet engine = AVAudioEngine()\n",
                encoding="utf-8",
            )
            binary = root / "CleanApp"
            binary.write_bytes(b"\x00clean binary without home path\x00")

            res = _run_py(IOS_SCRIPT, ["--project-dir", str(root), "--binary", str(binary), "--json"])
            self.assertEqual(res.returncode, 0, res.stdout)
            report = json.loads(res.stdout)
            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["url_schemes"], ["demoapp"])

    def test_detects_store_violations_and_binary_path_leak(self) -> None:
        fake_path = _fake_home_path()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_plist(
                root / "Info.plist",
                {
                    "CFBundleURLTypes": [{"CFBundleURLSchemes": [""]}],
                },
            )
            (root / "PayView.swift").write_text(
                "#if os(iOS)\n"
                'let buy = "https://billing.example.com/checkout"\n'
                "let provider = \"stripe\"\n"
                "#endif\n"
                "let store = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)\n",
                encoding="utf-8",
            )
            binary = root / "LeakyApp"
            binary.write_bytes(b"\x00" + fake_path.encode("utf-8") + b"\x00")

            res = _run_py(IOS_SCRIPT, ["--project-dir", str(root), "--binary", str(binary), "--json"])
            self.assertEqual(res.returncode, 1)
            self.assertNotIn("sampledev", res.stdout)
            rules = {f["rule"] for f in json.loads(res.stdout)["findings"]}
            self.assertTrue(
                {
                    "missing_encryption_declaration",
                    "privacy_manifest_missing",
                    "invalid_url_scheme",
                    "guideline_3_1_1_external_payment",
                    "missing_backup_exclusion",
                    "binary_path_leak",
                }.issubset(rules),
                f"missing expected rules; got: {sorted(rules)}",
            )


if __name__ == "__main__":
    unittest.main()
