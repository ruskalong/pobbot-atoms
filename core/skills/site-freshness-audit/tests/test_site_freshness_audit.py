"""Adversarial red-green unit tests for site-freshness-audit (contract)."""

from __future__ import annotations

import http.server
import importlib.util
import json
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "audit_site_freshness.py"
EXAMPLE_REGISTRY = SKILL_DIR / "examples" / "site_registry.example.json"


def _run_cli(*args: str, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _write_file(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _build_multi_site_fixture(base: Path, *, fresh: bool = False) -> Path:
    """Create a synthetic two-site portfolio with optional freshness drift."""
    main_dir = base / "sites" / "main"
    play_dir = base / "sites" / "play"

    if fresh:
        main_html = (
            "<!doctype html>\n"
            "<html>\n"
            "<head>\n"
            "  <title>Example Platform - v2.4.0</title>\n"
            '  <meta property="og:title" content="Example Platform" />\n'
            '  <meta property="og:description" content="Explore Example 2.4.0 with 14 modules." />\n'
            "</head>\n"
            "<body>\n"
            "  <p>Repo: https://github.com/example-org/primary-app</p>\n"
            "  <p>Release: primary-app v2.4.0 and cli-toolkit v1.8.2</p>\n"
            "  <p>Includes 14 built-in modules and 28 integrations.</p>\n"
            '  <a href="https://example.com/">Home</a>\n'
            '  <a href="https://play.example.com/">Play</a>\n'
            '  <a href="https://docs.example.com/">Docs</a>\n'
            "</body>\n"
            "</html>\n"
        )
        play_html = (
            "<!doctype html>\n"
            "<html>\n"
            "<head>\n"
            "  <title>Play Example</title>\n"
            '  <meta property="og:title" content="Play Example" />\n'
            '  <meta property="og:description" content="An interactive sandbox." />\n'
            "</head>\n"
            '<body data-version="2.4.0">\n'
            '  <a href="https://example.com/">Home</a>\n'
            '  <a href="https://play.example.com/">Play</a>\n'
            "</body>\n"
            "</html>\n"
        )
    else:
        main_html = (
            "<!doctype html>\n"
            "<html>\n"
            "<head>\n"
            "  <title>LegacyBrand Portal</title>\n"
            '  <meta property="og:title" content="LegacyBrand" />\n'
            '  <meta content="Old deprecated summary." property="og:description" />\n'
            "</head>\n"
            "<body>\n"
            "  <p>Repo: https://github.com/example-org/legacy-app</p>\n"
            "  <p>Release: primary-app v2.1.0 and cli-toolkit v1.5.0</p>\n"
            "  <p>Includes 9 built-in modules and 12 integrations.</p>\n"
            '  <a href="https://example.com/">Home</a>\n'
            '  <a href="https://old-docs.example.com/">Old Docs</a>\n'
            "</body>\n"
            "</html>\n"
        )
        play_html = (
            "<!doctype html>\n"
            "<html>\n"
            "<head>\n"
            "  <title>Sandbox</title>\n"
            '  <meta property="og:description" content="Try it now." />\n'
            "</head>\n"
            '<body data-version="1.9.9">\n'
            '  <a href="https://play.example.com/">Play</a>\n'
            "</body>\n"
            "</html>\n"
        )

    _write_file(main_dir / "index.html", main_html)
    _write_file(play_dir / "index.html", play_html)
    _write_file(
        base / "packages" / "cli" / "Cargo.toml",
        '[package]\nname = "cli-toolkit"\nversion = "1.8.2"\n',
    )
    _write_file(
        base / "packages" / "web" / "package.json",
        json.dumps({"name": "play-web", "version": "2.4.0"}),
    )

    registry = {
        "schema_version": 1,
        "facts": {
            "versions": {"app": "2.4.0", "cli": "1.8.2"},
            "counts": {"modules": 14, "integrations": 28},
            "active_repos": ["example-org/primary-app", "example-org/cli-toolkit"],
            "retired_terms": [
                "example-org/legacy-app",
                "LegacyBrand",
                {
                    "term": "old-docs.example.com",
                    "replacement": "docs.example.com",
                    "severity": "P0",
                    "case_sensitive": False,
                },
            ],
            "required_links": ["https://example.com/", "https://play.example.com/"],
        },
        "sites": [
            {
                "id": "main-site",
                "domain": "example.com",
                "root_dir": "./sites/main",
                "glob_include": ["**/*.html", "**/*.md", "**/*.js", "**/*.ts", "**/*.json"],
                "owner_agent": "dev-web",
                "verifier_agent": "review-site",
                "style_ref": "editorial-v2",
                "version_checks": [
                    {
                        "id": "primary-app-version",
                        "key": "app",
                        "pattern": r"primary-app\s+v?(\d+\.\d+\.\d+)",
                        "severity": "P0",
                    },
                    {
                        "id": "cli-cargo-version",
                        "key": "cli",
                        "pattern": r"cli-toolkit\s+v?(\d+\.\d+\.\d+)",
                        "truth_file": "./packages/cli/Cargo.toml",
                        "truth_key": "package.version",
                        "severity": "P0",
                    },
                ],
                "count_checks": [
                    {
                        "id": "module-count",
                        "key": "modules",
                        "pattern": r"(\d+)\s+built-in modules",
                        "severity": "P1",
                    },
                    {
                        "id": "integration-count",
                        "key": "integrations",
                        "pattern": r"(\d+)\s+integrations",
                        "severity": "P1",
                    },
                ],
                "required_links": ["https://docs.example.com/"],
                "meta_checks": {
                    "file": "index.html",
                    "title_contains": ["Example"],
                    "title_excludes": ["LegacyBrand"],
                    "og_title_contains": ["Example"],
                    "og_description_contains": ["2.4.0"],
                    "og_description_excludes": ["deprecated"],
                },
            },
            {
                "id": "play-site",
                "domain": "play.example.com",
                "root_dir": "./sites/play",
                "glob_include": ["**/*.html", "**/*.md", "**/*.js", "**/*.ts", "**/*.json"],
                "owner_agent": "dev-docs",
                "verifier_agent": "review-site",
                "style_ref": "editorial-v2",
                "version_checks": [
                    {
                        "id": "playground-pkg-version",
                        "key": "app",
                        "pattern": r'data-version="(\d+\.\d+\.\d+)"',
                        "truth_file": "./packages/web/package.json",
                        "truth_key": "version",
                        "severity": "P0",
                    }
                ],
                "required_links": ["https://example.com/"],
                "meta_checks": {
                    "file": "index.html",
                    "title_contains": ["Play"],
                    "og_title_contains": ["Play"],
                    "og_description_contains": ["interactive"],
                },
            },
        ],
    }
    return _write_file(base / "sites-registry.json", json.dumps(registry, indent=2))


class _LiveHandler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, str]] = {}

    def do_GET(self) -> None:  # noqa: N802
        status, body = self.routes.get(self.path, (404, "not found"))
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class TestSiteFreshnessAudit(unittest.TestCase):
    def test_executable_and_help_advertises_json(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file(), f"missing script: {SCRIPT_PATH}")
        self.assertTrue(SCRIPT_PATH.stat().st_mode & stat.S_IXUSR, "script must be executable")
        for help_args in (("--help",), ("validate-registry", "--help"), ("scan", "--help")):
            proc = _run_cli(*help_args, timeout=5)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("--json", proc.stdout)

    def test_example_registry_is_valid_json_and_oss_clean(self) -> None:
        raw = EXAMPLE_REGISTRY.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertIn("facts", data)
        self.assertIn("sites", data)
        self.assertGreaterEqual(len(data["sites"]), 2)
        for forbidden in ("pob" + "bot.com", "/Users/"):
            self.assertNotIn(forbidden, raw)

    def test_validate_registry_passes_for_clean_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = _build_multi_site_fixture(Path(tmp), fresh=True)
            proc = _run_cli("validate-registry", "--registry", str(reg), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "pass")
            self.assertEqual(payload["errors_count"], 0)
            self.assertEqual(payload["sites_count"], 2)

    def test_scan_detects_all_drift_types_with_exact_file_line_and_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = _build_multi_site_fixture(Path(tmp), fresh=False)
            proc = _run_cli("scan", "--registry", str(reg), "--fail-on-drift", "--json")
            self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "drift")
            self.assertTrue(payload["read_only"])
            self.assertEqual(payload["mutations"], 0)
            self.assertTrue(payload["summary"]["drift_detected"])
            self.assertGreaterEqual(payload["summary"]["p0_count"], 5)
            self.assertGreaterEqual(payload["summary"]["p1_count"], 4)

            findings = payload["findings"]
            by_rule: dict[str, list[dict[str, object]]] = {}
            for item in findings:
                by_rule.setdefault(str(item["rule"]), []).append(item)

            # Retired repo & terms hit exact line numbers
            retired_locations = {f["location"] for f in by_rule.get("retired_term", [])}
            self.assertIn("index.html:4", retired_locations)  # LegacyBrand title
            self.assertIn("index.html:9", retired_locations)  # example-org/legacy-app
            self.assertIn("index.html:13", retired_locations)  # old-docs.example.com

            # Stale versions (facts + Cargo.toml + package.json live truth)
            version_hits = {(f["site_id"], f["location"], f["found"], f["expected"]) for f in by_rule.get("stale_version", [])}
            self.assertIn(("main-site", "index.html:10", "2.1.0", "2.4.0"), version_hits)
            self.assertIn(("main-site", "index.html:10", "1.5.0", "1.8.2"), version_hits)
            self.assertIn(("play-site", "index.html:7", "1.9.9", "2.4.0"), version_hits)

            # Stale counts
            count_hits = {(f["site_id"], f["location"], f["found"], f["expected"]) for f in by_rule.get("stale_count", [])}
            self.assertIn(("main-site", "index.html:11", "9", "14"), count_hits)
            self.assertIn(("main-site", "index.html:11", "12", "28"), count_hits)

            # Missing required cross-site links
            missing_links = {(f["site_id"], f["expected"]) for f in by_rule.get("missing_required_link", [])}
            self.assertIn(("main-site", "https://play.example.com/"), missing_links)
            self.assertIn(("main-site", "https://docs.example.com/"), missing_links)
            self.assertIn(("play-site", "https://example.com/"), missing_links)

            # Meta drift checks
            self.assertTrue(by_rule.get("stale_meta_title"))
            self.assertTrue(by_rule.get("stale_og_title"))
            self.assertTrue(by_rule.get("stale_og_description"))
            self.assertTrue(by_rule.get("missing_meta_tag"))

            # Dispatch plan grouped by site + owner_agent + verifier_agent
            self.assertEqual(len(payload["dispatch_plan"]), 2)
            self.assertIn("dev-web", payload["dispatch_by_owner"])
            self.assertIn("dev-docs", payload["dispatch_by_owner"])
            self.assertEqual(payload["dispatch_by_owner"]["dev-web"]["sites"], ["main-site"])
            self.assertEqual(payload["dispatch_by_owner"]["dev-docs"]["sites"], ["play-site"])

    def test_scan_without_fail_on_drift_exits_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = _build_multi_site_fixture(Path(tmp), fresh=False)
            proc = _run_cli("scan", "--registry", str(reg), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "drift")
            self.assertTrue(payload["summary"]["drift_detected"])

    def test_updated_fresh_fixture_passes_exit_0_under_fail_on_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = _build_multi_site_fixture(Path(tmp), fresh=True)
            proc = _run_cli("scan", "--registry", str(reg), "--fail-on-drift", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "pass")
            self.assertEqual(payload["summary"]["findings_count"], 0)
            self.assertFalse(payload["summary"]["drift_detected"])

    def test_site_filter_scans_single_site_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reg = _build_multi_site_fixture(Path(tmp), fresh=False)
            proc = _run_cli("scan", "--registry", str(reg), "--site", "play-site", "--fail-on-drift", "--json")
            self.assertEqual(proc.returncode, 2)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["summary"]["sites_scanned"], 1)
            self.assertTrue(all(f["site_id"] == "play-site" for f in payload["findings"]))

            bad = _run_cli("scan", "--registry", str(reg), "--site", "no-such-site", "--json")
            self.assertEqual(bad.returncode, 1)
            bad_payload = json.loads(bad.stdout)
            self.assertEqual(bad_payload["status"], "fail")

    def test_symlinks_fail_closed_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reg = _build_multi_site_fixture(base, fresh=True)
            outside = _write_file(base / "outside.html", "<p>outside</p>\n")

            # Symlinked registry file
            reg_link = base / "registry-link.json"
            reg_link.symlink_to(reg)
            p1 = _run_cli("validate-registry", "--registry", str(reg_link), "--json")
            self.assertEqual(p1.returncode, 1)
            self.assertEqual(json.loads(p1.stdout)["status"], "fail")

            # Symlinked file inside site root
            site_link = base / "sites" / "main" / "escape.html"
            site_link.symlink_to(outside)
            p2 = _run_cli("scan", "--registry", str(reg), "--json")
            self.assertEqual(p2.returncode, 1)
            self.assertEqual(json.loads(p2.stdout)["status"], "fail")
            site_link.unlink()

            # Symlinked site root_dir
            real_play = base / "sites" / "play"
            moved_play = base / "real_play"
            real_play.rename(moved_play)
            real_play.symlink_to(moved_play)
            p3 = _run_cli("validate-registry", "--registry", str(reg), "--json")
            self.assertEqual(p3.returncode, 1)
            self.assertEqual(json.loads(p3.stdout)["status"], "fail")

    def test_path_traversal_fails_closed_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reg_path = _build_multi_site_fixture(base, fresh=True)
            data = json.loads(reg_path.read_text(encoding="utf-8"))

            # Traversal in root_dir
            bad_root = json.loads(json.dumps(data))
            bad_root["sites"][0]["root_dir"] = "../escape"
            p_root = _write_file(base / "bad_root.json", json.dumps(bad_root))
            r1 = _run_cli("validate-registry", "--registry", str(p_root), "--json")
            self.assertEqual(r1.returncode, 1)
            self.assertEqual(json.loads(r1.stdout)["status"], "fail")

            # Traversal in glob_include
            bad_glob = json.loads(json.dumps(data))
            bad_glob["sites"][0]["glob_include"] = ["../**/*.html"]
            p_glob = _write_file(base / "bad_glob.json", json.dumps(bad_glob))
            r2 = _run_cli("validate-registry", "--registry", str(p_glob), "--json")
            self.assertEqual(r2.returncode, 1)
            self.assertEqual(json.loads(r2.stdout)["status"], "fail")

            # Traversal in truth_file
            bad_truth = json.loads(json.dumps(data))
            bad_truth["sites"][0]["version_checks"][1]["truth_file"] = "../../etc/passwd"
            p_truth = _write_file(base / "bad_truth.json", json.dumps(bad_truth))
            r3 = _run_cli("validate-registry", "--registry", str(p_truth), "--json")
            self.assertEqual(r3.returncode, 1)
            self.assertEqual(json.loads(r3.stdout)["status"], "fail")

            # Traversal in meta_checks.file
            bad_meta = json.loads(json.dumps(data))
            bad_meta["sites"][0]["meta_checks"]["file"] = "../play/index.html"
            p_meta = _write_file(base / "bad_meta.json", json.dumps(bad_meta))
            r4 = _run_cli("scan", "--registry", str(p_meta), "--json")
            self.assertEqual(r4.returncode, 1)
            self.assertEqual(json.loads(r4.stdout)["status"], "fail")

    def test_invalid_inputs_fail_closed_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Missing registry
            r1 = _run_cli("validate-registry", "--registry", str(base / "missing.json"), "--json")
            self.assertEqual(r1.returncode, 1)
            self.assertEqual(json.loads(r1.stdout)["status"], "fail")

            # Malformed JSON
            bad_json = _write_file(base / "malformed.json", "{not json")
            r2 = _run_cli("validate-registry", "--registry", str(bad_json), "--json")
            self.assertEqual(r2.returncode, 1)
            self.assertEqual(json.loads(r2.stdout)["status"], "fail")

            # Invalid regex
            reg_path = _build_multi_site_fixture(base, fresh=True)
            data = json.loads(reg_path.read_text(encoding="utf-8"))
            data["sites"][0]["version_checks"][0]["pattern"] = "[unclosed"
            bad_re = _write_file(base / "bad_re.json", json.dumps(data))
            r3 = _run_cli("scan", "--registry", str(bad_re), "--json")
            self.assertEqual(r3.returncode, 1)
            self.assertEqual(json.loads(r3.stdout)["status"], "fail")

            # Non-http live_url
            data2 = json.loads(reg_path.read_text(encoding="utf-8"))
            data2["sites"][0]["live_url"] = "file:///etc/hosts"
            bad_url = _write_file(base / "bad_url.json", json.dumps(data2))
            r4 = _run_cli("scan", "--registry", str(bad_url), "--check-live", "--json")
            self.assertEqual(r4.returncode, 1)
            self.assertEqual(json.loads(r4.stdout)["status"], "fail")

    def test_secret_redaction_in_previews(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reg_path = _build_multi_site_fixture(base, fresh=True)
            fake_key = "sk-" + "demo" + "1234567890" + "abcdefghij"
            fake_bearer = "Bearer " + "tok_" + "9876543210" + "zyxwvutsrq"
            _write_file(
                base / "sites" / "main" / "notes.md",
                f"LegacyBrand leaked key={fake_key} auth={fake_bearer}\n",
            )
            proc = _run_cli("scan", "--registry", str(reg_path), "--fail-on-drift", "--json")
            self.assertEqual(proc.returncode, 2)
            self.assertNotIn(fake_key, proc.stdout)
            self.assertNotIn(fake_bearer, proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(any("[REDACTED]" in str(f.get("preview", "")) for f in payload["findings"]))

    def test_check_live_verifies_status_and_scans_live_html(self) -> None:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LiveHandler)
        port = server.server_address[1]
        _LiveHandler.routes = {
            "/ok": (
                200,
                "<html><head><title>Example Live</title>"
                '<meta property="og:title" content="Example">'
                '<meta property="og:description" content="Fresh 2.4.0"></head>'
                "<body>All good</body></html>",
            ),
            "/play-ok": (
                200,
                "<html><head><title>Play Example</title>"
                '<meta property="og:title" content="Play Example">'
                '<meta property="og:description" content="An interactive sandbox"></head>'
                "<body>Ready</body></html>",
            ),
            "/stale": (
                200,
                "<html><head><title>LegacyBrand</title></head>"
                "<body>example-org/legacy-app</body></html>",
            ),
            "/down": (503, "maintenance"),
        }
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                reg_path = _build_multi_site_fixture(base, fresh=True)
                data = json.loads(reg_path.read_text(encoding="utf-8"))

                # Fresh live check passes
                data["sites"][0]["live_url"] = f"http://127.0.0.1:{port}/ok"
                data["sites"][1]["live_url"] = f"http://127.0.0.1:{port}/play-ok"
                ok_reg = _write_file(base / "live_ok.json", json.dumps(data))
                r_ok = _run_cli("scan", "--registry", str(ok_reg), "--check-live", "--fail-on-drift", "--json")
                self.assertEqual(r_ok.returncode, 0, r_ok.stderr + r_ok.stdout)
                ok_payload = json.loads(r_ok.stdout)
                self.assertTrue(ok_payload["summary"]["live_checked"])
                self.assertEqual(len(ok_payload["live_results"]), 2)

                # Stale + 503 live check catches drift
                data["sites"][0]["live_url"] = f"http://127.0.0.1:{port}/stale"
                data["sites"][1]["live_url"] = f"http://127.0.0.1:{port}/down"
                bad_reg = _write_file(base / "live_bad.json", json.dumps(data))
                r_bad = _run_cli("scan", "--registry", str(bad_reg), "--check-live", "--fail-on-drift", "--json")
                self.assertEqual(r_bad.returncode, 2, r_bad.stderr + r_bad.stdout)
                bad_payload = json.loads(r_bad.stdout)
                rules = {f["rule"] for f in bad_payload["findings"]}
                self.assertIn("live_retired_term", rules)
                self.assertIn("live_http_error", rules)
        finally:
            server.shutdown()
            server.server_close()

    def test_unicode_and_empty_site_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            empty_dir = base / "empty_site"
            empty_dir.mkdir()
            _write_file(empty_dir / "note.md", "Unicode check: café — naïve — 100% ok\n")
            registry = {
                "schema_version": 1,
                "facts": {"versions": {}, "counts": {}, "active_repos": [], "retired_terms": [], "required_links": []},
                "sites": [
                    {
                        "id": "empty-site",
                        "domain": "empty.example.com",
                        "root_dir": "./empty_site",
                        "glob_include": ["**/*.html", "**/*.md"],
                        "owner_agent": "dev-web",
                        "verifier_agent": "review-site",
                        "style_ref": "minimal",
                    }
                ],
            }
            reg = _write_file(base / "empty_reg.json", json.dumps(registry))
            proc = _run_cli("scan", "--registry", str(reg), "--fail-on-drift", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "pass")
            self.assertEqual(payload["summary"]["files_scanned"], 1)

    def test_text_output_invalid_flags_and_schema_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reg_path = _build_multi_site_fixture(base, fresh=False)

            # Human-readable text output without --json
            text_run = _run_cli("scan", "--registry", str(reg_path))
            self.assertEqual(text_run.returncode, 0, text_run.stderr)
            self.assertIn("[DRIFT]", text_run.stdout)
            self.assertIn("retired_term", text_run.stdout)

            # Invalid CLI flag fails closed with exit 1
            bad_flag = _run_cli("scan", "--registry", str(reg_path), "--unknown-flag", "--json")
            self.assertEqual(bad_flag.returncode, 1)
            self.assertEqual(json.loads(bad_flag.stdout)["status"], "fail")

            # Non-positive timeout fails closed
            bad_timeout = _run_cli("scan", "--registry", str(reg_path), "--timeout", "0", "--json")
            self.assertEqual(bad_timeout.returncode, 1)

            # Duplicate site id, missing facts, invalid severity
            data = json.loads(reg_path.read_text(encoding="utf-8"))
            dup = json.loads(json.dumps(data))
            dup["sites"].append(json.loads(json.dumps(dup["sites"][0])))
            dup_reg = _write_file(base / "dup.json", json.dumps(dup))
            self.assertEqual(_run_cli("validate-registry", "--registry", str(dup_reg), "--json").returncode, 1)

            no_facts = _write_file(base / "no_facts.json", json.dumps({"sites": data["sites"]}))
            self.assertEqual(_run_cli("validate-registry", "--registry", str(no_facts), "--json").returncode, 1)

            bad_sev = json.loads(json.dumps(data))
            bad_sev["sites"][0]["version_checks"][0]["severity"] = "P9"
            sev_reg = _write_file(base / "bad_sev.json", json.dumps(bad_sev))
            self.assertEqual(_run_cli("validate-registry", "--registry", str(sev_reg), "--json").returncode, 1)

            # Symlinked directory inside site root fails closed
            fresh_base = base / "symdir_case"
            fresh_reg = _build_multi_site_fixture(fresh_base, fresh=True)
            ext_dir = fresh_base / "ext_dir"
            ext_dir.mkdir()
            (fresh_base / "sites" / "main" / "linked_sub").symlink_to(ext_dir)
            self.assertEqual(_run_cli("scan", "--registry", str(fresh_reg), "--json").returncode, 1)

            # Missing truth_file and unsupported truth_file format
            bad_truth = json.loads(json.dumps(data))
            bad_truth["sites"][0]["version_checks"][1]["truth_file"] = "./missing.toml"
            missing_truth_reg = _write_file(base / "missing_truth.json", json.dumps(bad_truth))
            self.assertEqual(_run_cli("validate-registry", "--registry", str(missing_truth_reg), "--json").returncode, 1)

            bad_fmt = _write_file(base / "truth.txt", "version=1.0.0\n")
            bad_truth["sites"][0]["version_checks"][1]["truth_file"] = str(bad_fmt)
            fmt_reg = _write_file(base / "fmt_truth.json", json.dumps(bad_truth))
            self.assertEqual(_run_cli("scan", "--registry", str(fmt_reg), "--json").returncode, 1)

            # Unreachable live URL yields live_http_error finding
            reach_data = json.loads(reg_path.read_text(encoding="utf-8"))
            reach_data["sites"][0]["live_url"] = "http://127.0.0.1:1/unreachable"
            reach_data["sites"] = [reach_data["sites"][0]]
            reach_reg = _write_file(base / "reach.json", json.dumps(reach_data))
            reach_proc = _run_cli("scan", "--registry", str(reach_reg), "--check-live", "--timeout", "1", "--fail-on-drift", "--json")
            self.assertEqual(reach_proc.returncode, 2)
            self.assertIn("live_http_error", {f["rule"] for f in json.loads(reach_proc.stdout)["findings"]})

    def test_minimal_toml_fallback_and_direct_helpers(self) -> None:
        spec = importlib.util.spec_from_file_location("audit_site_freshness_mod", SCRIPT_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        parsed = mod._parse_minimal_toml(
            '# comment\n[package]\nname = "demo"\nversion = "3.2.1" # inline\ncount = 7\nflag = true\n'
        )
        self.assertEqual(parsed["package"]["version"], "3.2.1")
        self.assertEqual(parsed["package"]["count"], 7)
        self.assertEqual(parsed["package"]["flag"], "true")

        # Secret redaction covers long lines & Bearer/API keys
        long_line = "prefix " + ("x" * 200)
        self.assertTrue(mod._make_preview(long_line).endswith("..."))
        self.assertNotIn("secretvalue123", mod.redact_secrets("password=secretvalue123"))


if __name__ == "__main__":
    unittest.main()
