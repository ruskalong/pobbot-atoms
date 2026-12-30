#!/usr/bin/env python3
"""Offline deterministic unit tests for runtime-guard-audit CLI."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "audit_runtime_guard.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("audit_runtime_guard", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module from {SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _fake_token() -> str:
    return "sk-" + "test_" + "0123456789abcdef"


def _fake_bearer() -> str:
    return "Bearer " + "tok_" + "abcdef0123456789"


class _MockTelemetryHandler(BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, dict]] = {}

    def do_GET(self) -> None:  # noqa: N802
        status, payload = self.routes.get(self.path, (404, {"error": "not found"}))
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


class TestRuntimeGuardAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_module()

    # ------------------------------------------------------------------
    # CLI contract & help
    # ------------------------------------------------------------------
    def test_help_advertises_json(self) -> None:
        res = _run_cli("--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--json", res.stdout)
        for sub in ("scan", "snapshot", "diff"):
            sub_res = _run_cli(sub, "--help")
            self.assertEqual(sub_res.returncode, 0, sub_res.stderr)
            self.assertIn("--json", sub_res.stdout)

    # ------------------------------------------------------------------
    # StaticScanner: all 5 rules (positive + compliant negative cases)
    # ------------------------------------------------------------------
    def test_scan_rule_unguarded_spawn_timeout_hits_and_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Bad Rust
            (root / "bad.rs").write_text(
                "async fn run_cmd() {\n"
                "    let out = tokio::time::timeout(Duration::from_secs(5), async {\n"
                "        tokio::process::Command::new(\"worker\").output().await\n"
                "    }).await;\n"
                "}\n",
                encoding="utf-8",
            )
            # Good Rust (has kill_on_drop)
            (root / "good.rs").write_text(
                "async fn run_cmd() {\n"
                "    let mut cmd = tokio::process::Command::new(\"worker\");\n"
                "    cmd.kill_on_drop(true);\n"
                "    let out = tokio::time::timeout(Duration::from_secs(5), cmd.output()).await;\n"
                "}\n",
                encoding="utf-8",
            )
            # Bad Python
            (root / "bad.py").write_text(
                "async def run():\n"
                "    proc = await asyncio.wait_for(asyncio.create_subprocess_exec('tool'), timeout=3)\n",
                encoding="utf-8",
            )
            # Good Python (try/finally kill)
            (root / "good.py").write_text(
                "async def run():\n"
                "    proc = await asyncio.create_subprocess_exec('tool')\n"
                "    try:\n"
                "        await asyncio.wait_for(proc.wait(), timeout=3)\n"
                "    finally:\n"
                "        proc.kill()\n",
                encoding="utf-8",
            )
            # Bad TS
            (root / "bad.ts").write_text(
                "async function run() {\n"
                "  return Promise.race([child_process.spawn('svc'), timeout(1000)]);\n"
                "}\n",
                encoding="utf-8",
            )
            # Good TS (AbortController)
            (root / "good.ts").write_text(
                "async function run() {\n"
                "  const ac = new AbortController();\n"
                "  return Promise.race([child_process.spawn('svc', { signal: ac.signal }), timeout(1000)]);\n"
                "}\n",
                encoding="utf-8",
            )

            res = _run_cli("scan", "--root", str(root), "--fail-on-p0", "--json")
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["verdict"], "BLOCK")
            hits = [f for f in data["findings"] if f["rule_id"] == "UNGUARDED_SPAWN_TIMEOUT"]
            hit_files = {h["file"] for h in hits}
            self.assertEqual(hit_files, {"bad.rs", "bad.py", "bad.ts"})
            for h in hits:
                self.assertEqual(h["severity"], "P0")
                self.assertFalse(h["in_test"])

    def test_scan_rule_missing_process_group_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bad_mcp.rs").write_text(
                "fn start_mcp() {\n"
                "    std::process::Command::new(\"mcp-server\").spawn().unwrap();\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "good_mcp.rs").write_text(
                "fn start_mcp() {\n"
                "    std::process::Command::new(\"mcp-server\").process_group(0).spawn().unwrap();\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "bad_daemon.py").write_text(
                "def start_worker():\n"
                "    subprocess.Popen(['python3', 'daemon.py'])\n",
                encoding="utf-8",
            )
            (root / "good_daemon.py").write_text(
                "def start_worker():\n"
                "    subprocess.Popen(['python3', 'daemon.py'], start_new_session=True)\n",
                encoding="utf-8",
            )
            (root / "bad_worker.go").write_text(
                "func startAgent() {\n"
                "    cmd := exec.Command(\"agent-worker\")\n"
                "    _ = cmd.Start()\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "good_worker.go").write_text(
                "func startAgent() {\n"
                "    cmd := exec.Command(\"agent-worker\")\n"
                "    cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}\n"
                "    _ = cmd.Start()\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "bad_worker.js").write_text(
                "function startDaemon() {\n"
                "  return spawn('mcp-worker', []);\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "good_worker.js").write_text(
                "function startDaemon() {\n"
                "  return spawn('mcp-worker', [], { detached: true });\n"
                "}\n",
                encoding="utf-8",
            )

            data = self.mod.StaticScanner(root).scan()
            hits = [f for f in data["findings"] if f["rule_id"] == "MISSING_PROCESS_GROUP_ISOLATION"]
            self.assertEqual(
                {h["file"] for h in hits},
                {"bad_mcp.rs", "bad_daemon.py", "bad_worker.go", "bad_worker.js"},
            )

    def test_scan_rule_unbounded_retry_and_bypass_cooldown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bypass.ts").write_text(
                "const opts = { bypass_cooldown: true };\n",
                encoding="utf-8",
            )
            (root / "retry_bad.py").write_text(
                "while True:\n"
                "    reconnect_worker()\n",
                encoding="utf-8",
            )
            (root / "retry_good.py").write_text(
                "attempts = 0\n"
                "while attempts < max_retries:\n"
                "    attempts += 1\n"
                "    if reconnect_worker():\n"
                "        break\n",
                encoding="utf-8",
            )
            data = self.mod.StaticScanner(root).scan()
            hits = [f for f in data["findings"] if f["rule_id"] == "UNBOUNDED_RETRY_OR_BYPASS"]
            by_file = {h["file"]: h["severity"] for h in hits}
            self.assertEqual(by_file, {"bypass.ts": "P0", "retry_bad.py": "P1"})
            self.assertEqual(data["verdict"], "BLOCK")

    def test_scan_rule_unbounded_buffer_or_channel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "chan_bad.rs").write_text(
                "fn daemon_loop() {\n"
                "    let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();\n"
                "    loop { process(rx.recv().await); }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "chan_good.rs").write_text(
                "fn daemon_loop() {\n"
                "    let (tx, mut rx) = tokio::sync::mpsc::channel(64);\n"
                "    loop { process(rx.recv().await); }\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "q_bad.py").write_text(
                "def worker():\n"
                "    q = asyncio.Queue()\n"
                "    return q\n",
                encoding="utf-8",
            )
            (root / "q_good.py").write_text(
                "def worker():\n"
                "    q = asyncio.Queue(maxsize=100)\n"
                "    return q\n",
                encoding="utf-8",
            )
            (root / "grow_bad.py").write_text(
                "events = []\n"
                "while running:\n"
                "    events.append(read_event())\n",
                encoding="utf-8",
            )
            (root / "grow_good.py").write_text(
                "events = []\n"
                "while running:\n"
                "    events.append(read_event())\n"
                "    if len(events) > max_events:\n"
                "        events.pop(0)\n",
                encoding="utf-8",
            )
            data = self.mod.StaticScanner(root).scan()
            hits = [f for f in data["findings"] if f["rule_id"] == "UNBOUNDED_BUFFER_OR_CHANNEL"]
            self.assertEqual({h["file"] for h in hits}, {"chan_bad.rs", "q_bad.py", "grow_bad.py"})
            self.assertEqual(data["verdict"], "CONDITIONAL_PASS")

    def test_scan_rule_fd_or_handle_leak_risk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "fd_bad.py").write_text(
                "for p in paths:\n"
                "    f = open(p, 'r')\n"
                "    data = f.read()\n",
                encoding="utf-8",
            )
            (root / "fd_good.py").write_text(
                "for p in paths:\n"
                "    with open(p, 'r') as f:\n"
                "        data = f.read()\n",
                encoding="utf-8",
            )
            (root / "spawn_bad.js").write_text(
                "for (const job of jobs) {\n"
                "  spawn('runner', [job]);\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "spawn_good.js").write_text(
                "for (const job of jobs) {\n"
                "  await semaphore.acquire();\n"
                "  spawn('runner', [job]);\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "go_bad.go").write_text(
                "for _, p := range paths {\n"
                "    f, _ := os.Open(p)\n"
                "    readAll(f)\n"
                "}\n",
                encoding="utf-8",
            )
            (root / "go_good.go").write_text(
                "for _, p := range paths {\n"
                "    f, _ := os.Open(p)\n"
                "    defer f.Close()\n"
                "}\n",
                encoding="utf-8",
            )
            data = self.mod.StaticScanner(root).scan()
            hits = [f for f in data["findings"] if f["rule_id"] == "FD_OR_HANDLE_LEAK_RISK"]
            self.assertEqual({h["file"] for h in hits}, {"fd_bad.py", "spawn_bad.js", "go_bad.go"})

    def test_scan_downgrades_test_files_and_cfg_test_and_redacts_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            test_dir = root / "tests"
            test_dir.mkdir()
            token = _fake_token()
            (test_dir / "test_worker.py").write_text(
                f"key = '{token}'\n"
                "def test_it():\n"
                "    subprocess.Popen(['mcp-server'])\n",
                encoding="utf-8",
            )
            (root / "lib.rs").write_text(
                "pub fn ok() {}\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    fn run() {\n"
                "        std::process::Command::new(\"mcp-server\").spawn();\n"
                "    }\n"
                "}\n",
                encoding="utf-8",
            )
            data = self.mod.StaticScanner(root).scan()
            self.assertEqual(data["verdict"], "PASS")
            self.assertEqual(data["summary"]["P0"], 0)
            self.assertTrue(len(data["findings"]) >= 2)
            for f in data["findings"]:
                self.assertTrue(f["in_test"])
                self.assertEqual(f["severity"], "P2")
                self.assertNotIn(token, f["snippet"])

    def test_scan_diff_mode_filters_changed_files_and_rejects_bad_ref(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
            (root / "old_bad.py").write_text(
                "while True:\n    reconnect()\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
            (root / "new_clean.py").write_text("def hello():\n    return 1\n", encoding="utf-8")

            res = _run_cli("scan", "--root", str(root), "--diff", "HEAD", "--json")
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["verdict"], "PASS")
            self.assertEqual(data["files_scanned"], 1)

            bad_ref = _run_cli("scan", "--root", str(root), "--diff", "--all", "--json")
            self.assertEqual(bad_ref.returncode, 1)

            dash_ref = _run_cli("scan", "--root", str(root), "--diff=-all", "--json")
            self.assertEqual(dash_ref.returncode, 1)

            missing_ref = _run_cli("scan", "--root", str(root), "--diff", "no-such-ref-xyz", "--json")
            self.assertEqual(missing_ref.returncode, 1)

    def test_scan_skips_ignored_dirs_and_empty_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nm = root / "node_modules" / "pkg"
            nm.mkdir(parents=True)
            (nm / "index.js").write_text("const x = { bypass_cooldown: true };\n", encoding="utf-8")
            res = _run_cli("scan", "--root", str(root), "--json")
            self.assertEqual(res.returncode, 0)
            data = json.loads(res.stdout)
            self.assertEqual(data["verdict"], "PASS")
            self.assertEqual(data["files_scanned"], 0)

    def test_scan_clean_code_exit_zero_and_block_without_flag_exit_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bad.js").write_text("const c = { bypassCooldown: true };\n", encoding="utf-8")
            res = _run_cli("scan", "--root", str(root), "--json")
            self.assertEqual(res.returncode, 0)
            self.assertEqual(json.loads(res.stdout)["verdict"], "BLOCK")

    # ------------------------------------------------------------------
    # LiveSampler: mock host telemetry HTTP + OS fallback parsing
    # ------------------------------------------------------------------
    def test_snapshot_telemetry_http_mock(self) -> None:
        bearer = _fake_bearer()
        _MockTelemetryHandler.routes = {
            "/api/status": (200, {"swap_used_mb": 128.5, "swap_total_mb": 2048.0}),
            "/api/process-tree": (
                200,
                {
                    "processes": [
                        {"pid": 100, "ppid": 1, "pgid": 100, "rss_mb": 50.0, "pcpu": 1.2, "comm": "launchd", "args": "/sbin/launchd"},
                        {"pid": 200, "ppid": 100, "pgid": 200, "rss_mb": 30.0, "pcpu": 0.5, "comm": "node", "args": f"node app.js --auth {bearer}"},
                        {"pid": 201, "ppid": 200, "pgid": 200, "rss_mb": 20.0, "pcpu": 0.2, "comm": "worker", "args": "worker run"},
                        {"pid": 300, "ppid": 1, "pgid": 300, "rss_mb": 15.5, "pcpu": 0.1, "comm": "mcp-server", "args": "mcp-server --stdio"},
                    ]
                },
            ),
        }
        server = HTTPServer(("127.0.0.1", 0), _MockTelemetryHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "snap.json"
                res = _run_cli(
                    "snapshot",
                    "--out",
                    str(out),
                    "--telemetry-url",
                    f"http://127.0.0.1:{port}",
                    "--watch-pattern",
                    "mcp-server",
                    "--json",
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                data = json.loads(res.stdout)
                self.assertEqual(data["source"], "host_telemetry")
                self.assertEqual(data["total_procs"], 4)
                self.assertEqual(data["swap_used_mb"], 128.5)
                self.assertEqual(data["swap_total_mb"], 2048.0)
                self.assertEqual(data["by_ppid_descendants"]["100"], 2)
                self.assertEqual(len(data["orphan_workers"]), 1)
                self.assertEqual(data["orphan_workers"][0]["pid"], 300)
                self.assertEqual(len(data["matched_watch_procs"]), 1)
                self.assertTrue(out.is_file())
                written = out.read_text(encoding="utf-8")
                self.assertNotIn(bearer, written)
                self.assertEqual(json.loads(written)["total_procs"], 4)
        finally:
            server.shutdown()
            server.server_close()

    def test_snapshot_os_fallback_parsing_macos_and_linux(self) -> None:
        ps_sample = (
            "  PID  PPID  PGID    RSS  %CPU COMM             ARGS\n"
            "  100     1   100  10240   0.1 init             /sbin/init\n"
            "  200   100   200  20480   1.0 app              app --token " + _fake_token() + "\n"
            "  201   200   200  10240   0.5 helper           helper run\n"
            "  305     1   305   5120   0.0 acp-worker       acp-worker --stdio\n"
        )
        sampler = self.mod.LiveSampler(telemetry_url="http://127.0.0.1:1", watch_pattern="helper")
        with mock.patch.object(sampler, "_fetch_telemetry", return_value=None):
            with mock.patch.object(sampler, "_run_ps", return_value=ps_sample):
                with mock.patch.object(sampler, "_read_swap_mb", return_value=(512.25, 4096.0)):
                    snap = sampler.sample()
        self.assertEqual(snap["source"], "os_fallback")
        self.assertEqual(snap["total_procs"], 4)
        self.assertAlmostEqual(snap["total_rss_mb"], 45.0, places=2)
        self.assertEqual(snap["swap_used_mb"], 512.25)
        self.assertEqual(snap["swap_total_mb"], 4096.0)
        self.assertEqual(snap["by_ppid_descendants"]["100"], 2)
        self.assertEqual([o["pid"] for o in snap["orphan_workers"]], [305])
        self.assertEqual([m["pid"] for m in snap["matched_watch_procs"]], [201])
        self.assertNotIn(_fake_token(), json.dumps(snap))

        # Direct parser checks for sysctl and /proc/meminfo
        used, total = self.mod.parse_darwin_swap("vm.swapusage: total = 2048.00M  used = 768.50M  free = 1279.50M  (encrypted)")
        self.assertEqual((used, total), (768.5, 2048.0))
        used_g, total_g = self.mod.parse_darwin_swap("vm.swapusage: total = 2.00G  used = 1.50G  free = 0.50G")
        self.assertEqual((used_g, total_g), (1536.0, 2048.0))
        meminfo = "MemTotal: 16384 kB\nSwapTotal: 2048000 kB\nSwapFree: 1024000 kB\n"
        self.assertEqual(self.mod.parse_linux_swap(meminfo), (1000.0, 2000.0))

    def test_snapshot_omitted_telemetry_url_skips_http(self) -> None:
        sampler = self.mod.LiveSampler()
        self.assertIsNone(sampler.telemetry_url)
        ps_sample = (
            "  PID  PPID  PGID    RSS  %CPU COMM             ARGS\n"
            "  100     1   100  10240   0.1 init             /sbin/init\n"
        )
        with mock.patch.object(sampler, "_http_get_json") as mock_http:
            with mock.patch.object(sampler, "_run_ps", return_value=ps_sample):
                with mock.patch.object(sampler, "_read_swap_mb", return_value=(0.0, 0.0)):
                    snap = sampler.sample()
        mock_http.assert_not_called()
        self.assertEqual(snap["source"], "os_fallback")
        self.assertEqual(snap["total_procs"], 1)

    def test_snapshot_invalid_url_and_regex_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "snap.json"
            private_ip_host = ".".join(("10", "0", "0", "1"))
            bad_urls = (
                "file:///etc/passwd",
                "http://example.com:8080",
                "http://169.254.169.254/latest/meta-data",
                f"http://{private_ip_host}:8080",
                "http://0.0.0.0:8080",
                "http://user:pass@127.0.0.1:8080",
                "http://127.0.0.1:notaport",
            )
            for bad_url in bad_urls:
                res_url = _run_cli("snapshot", "--out", str(out), "--telemetry-url", bad_url, "--json")
                self.assertEqual(res_url.returncode, 1, f"Expected exit 1 for {bad_url}: {res_url.stdout}")
            res_re = _run_cli("snapshot", "--out", str(out), "--watch-pattern", "[unclosed", "--json")
            self.assertEqual(res_re.returncode, 1)

    def test_snapshot_validates_loopback_hosts(self) -> None:
        self.assertEqual(self.mod.validate_http_url("http://127.0.0.1:0/"), "http://127.0.0.1:0")
        self.assertEqual(self.mod.validate_http_url("http://localhost:8080/"), "http://localhost:8080")
        self.assertEqual(self.mod.validate_http_url("http://[::1]:8080/"), "http://[::1]:8080")
        with self.assertRaises(self.mod.AuditError):
            self.mod.validate_http_url("http://127.0.0.1.evil.com:8080")
        with self.assertRaises(self.mod.AuditError):
            self.mod.validate_http_url("http://127.0.0.1:99999")

    def test_snapshot_cli_falls_back_gracefully_when_telemetry_down(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "live.json"
            res = _run_cli(
                "snapshot",
                "--out",
                str(out),
                "--telemetry-url",
                "http://127.0.0.1:1",
                "--json",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            data = json.loads(res.stdout)
            self.assertEqual(data["source"], "os_fallback")
            self.assertGreater(data["total_procs"], 0)
            self.assertTrue(out.is_file())

    # ------------------------------------------------------------------
    # SnapshotDiffer: PASS and BLOCK exit 2
    # ------------------------------------------------------------------
    def test_diff_pass_and_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            before = Path(tmp) / "before.json"
            after_ok = Path(tmp) / "after_ok.json"
            after_bad = Path(tmp) / "after_bad.json"
            before.write_text(
                json.dumps(
                    {
                        "source": "host_telemetry",
                        "ts_utc": "2026-12-30T00:00:00Z",
                        "total_procs": 100,
                        "total_rss_mb": 1000.0,
                        "swap_used_mb": 200.0,
                        "swap_total_mb": 2048.0,
                        "by_comm": {"node": 2},
                        "by_ppid_descendants": {"10": 5},
                        "orphan_workers": [],
                        "matched_watch_procs": [],
                    }
                ),
                encoding="utf-8",
            )
            after_ok.write_text(
                json.dumps(
                    {
                        "source": "host_telemetry",
                        "ts_utc": "2026-12-30T00:05:00Z",
                        "total_procs": 103,
                        "total_rss_mb": 1050.0,
                        "swap_used_mb": 250.0,
                        "swap_total_mb": 2048.0,
                        "by_comm": {"node": 3},
                        "by_ppid_descendants": {"10": 7},
                        "orphan_workers": [],
                        "matched_watch_procs": [],
                    }
                ),
                encoding="utf-8",
            )
            after_bad.write_text(
                json.dumps(
                    {
                        "source": "host_telemetry",
                        "ts_utc": "2026-12-30T00:10:00Z",
                        "total_procs": 120,
                        "total_rss_mb": 1500.0,
                        "swap_used_mb": 900.0,
                        "swap_total_mb": 2048.0,
                        "by_comm": {"mcp-server": 10},
                        "by_ppid_descendants": {"10": 22},
                        "orphan_workers": [{"pid": 999, "pgid": 999, "comm": "mcp-server", "rss_mb": 40.0, "args_preview": "mcp-server"}],
                        "matched_watch_procs": [],
                    }
                ),
                encoding="utf-8",
            )

            res_ok = _run_cli("diff", "--before", str(before), "--after", str(after_ok), "--fail-on-p0", "--json")
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            d_ok = json.loads(res_ok.stdout)
            self.assertEqual(d_ok["verdict"], "PASS")
            self.assertEqual(d_ok["proc_delta"], 3)
            self.assertEqual(d_ok["orphan_delta"], 0)
            self.assertEqual(d_ok["max_ppid_growth"]["delta"], 2)

            res_bad = _run_cli("diff", "--before", str(before), "--after", str(after_bad), "--fail-on-p0", "--json")
            self.assertEqual(res_bad.returncode, 2, res_bad.stderr)
            d_bad = json.loads(res_bad.stdout)
            self.assertEqual(d_bad["verdict"], "BLOCK")
            self.assertEqual(d_bad["proc_delta"], 20)
            self.assertEqual(d_bad["orphan_delta"], 1)
            self.assertEqual(d_bad["new_orphan_pids"], [999])
            self.assertEqual(d_bad["rss_mb_delta"], 500.0)
            self.assertEqual(d_bad["swap_mb_delta"], 700.0)
            self.assertEqual(d_bad["max_ppid_growth"], {"ppid": "10", "before": 5, "after": 22, "delta": 17})
            self.assertEqual(len(d_bad["violations"]), 4)

    # ------------------------------------------------------------------
    # Fail-closed security: symlinks, traversal, missing/invalid files
    # ------------------------------------------------------------------
    def test_fail_closed_symlinks_traversal_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real"
            real_dir.mkdir()
            link_dir = root / "link_dir"
            os.symlink(real_dir, link_dir)

            real_file = root / "snap.json"
            real_file.write_text("{}", encoding="utf-8")
            link_file = root / "link_snap.json"
            os.symlink(real_file, link_file)

            # scan symlink root / missing root / traversal root
            self.assertEqual(_run_cli("scan", "--root", str(link_dir), "--json").returncode, 1)
            self.assertEqual(_run_cli("scan", "--root", str(root / "missing"), "--json").returncode, 1)
            self.assertEqual(_run_cli("scan", "--root", str(root / ".." / root.name), "--json").returncode, 1)

            # snapshot symlink out / traversal out / directory out
            self.assertEqual(_run_cli("snapshot", "--out", str(link_file), "--json").returncode, 1)
            self.assertEqual(_run_cli("snapshot", "--out", str(root / ".." / "escape.json"), "--json").returncode, 1)
            self.assertEqual(_run_cli("snapshot", "--out", str(real_dir), "--json").returncode, 1)

            # diff symlink / missing / malformed JSON / invalid schema
            self.assertEqual(_run_cli("diff", "--before", str(link_file), "--after", str(real_file), "--json").returncode, 1)
            self.assertEqual(_run_cli("diff", "--before", str(root / "nope.json"), "--after", str(real_file), "--json").returncode, 1)
            bad_json = root / "bad.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            self.assertEqual(_run_cli("diff", "--before", str(bad_json), "--after", str(real_file), "--json").returncode, 1)
            self.assertEqual(_run_cli("diff", "--before", str(real_file), "--after", str(real_file), "--json").returncode, 1)

    def test_secret_redaction_covers_pem_and_kv(self) -> None:
        pem = "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END " + "PRIVATE KEY-----"
        red = self.mod.redact_secrets(f"a={pem} api_key=" + _fake_token() + " " + _fake_bearer())
        self.assertNotIn("abc", red)
        self.assertNotIn(_fake_token(), red)
        self.assertNotIn("abcdef0123456789", red)
        self.assertIn("[REDACTED", red)
        long_red = self.mod.redact_secrets("x" * 200, max_len=40)
        self.assertEqual(len(long_red), 40)
        self.assertTrue(long_red.endswith("..."))

    # ------------------------------------------------------------------
    # In-process coverage for CLI, IO, git diff, telemetry, and differ
    # ------------------------------------------------------------------
    def _call_cli_inproc(self, *argv: str) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = self.mod.CLI.main(list(argv))
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_inproc_validate_safe_path_and_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "dir"
            real_dir.mkdir()
            reg = root / "file.json"
            self.mod.atomic_write_json(reg, {"ok": True})
            self.assertEqual(json.loads(reg.read_text(encoding="utf-8")), {"ok": True})
            self.mod.atomic_write_json(reg, {"ok": 2})
            self.assertEqual(json.loads(reg.read_text(encoding="utf-8")), {"ok": 2})

            link = root / "link.json"
            os.symlink(reg, link)

            self.assertEqual(self.mod.validate_safe_path(str(real_dir), must_exist=True, expect_dir=True), real_dir)
            self.assertEqual(self.mod.validate_safe_path(str(reg), must_exist=True, expect_dir=False), reg)
            self.assertEqual(self.mod.validate_safe_path(str(root / "new.json"), must_exist=False), root / "new.json")

            for bad in (
                lambda: self.mod.validate_safe_path(""),
                lambda: self.mod.validate_safe_path("a\x00b"),
                lambda: self.mod.validate_safe_path(str(root / ".." / "x")),
                lambda: self.mod.validate_safe_path(str(root / "missing"), must_exist=True),
                lambda: self.mod.validate_safe_path(str(link)),
                lambda: self.mod.validate_safe_path(str(reg), expect_dir=True),
                lambda: self.mod.validate_safe_path(str(real_dir), expect_dir=False),
                lambda: self.mod.atomic_write_json(link, {}),
                lambda: self.mod.atomic_write_json(real_dir, {}),
            ):
                with self.assertRaises(self.mod.AuditError):
                    bad()

    def test_inproc_cli_scan_diff_and_telemetry_paths(self) -> None:
        _MockTelemetryHandler.routes = {
            "/api/status": (200, {"swap_used_mb": 64.0, "swap_total_mb": 1024.0}),
            "/api/process-tree": (
                200,
                {
                    "processes": [
                        {"pid": 1, "ppid": 0, "pgid": 1, "rss_mb": 10.0, "pcpu": 0.1, "comm": "init", "args": "init"},
                        {"pid": 20, "ppid": 1, "pgid": 20, "rss_kb": 10240.0, "pcpu": 0.2, "comm": "worker", "args": "worker"},
                        {"pid": "bad", "ppid": 1},
                        "not-a-dict",
                    ]
                },
            ),
            "/api/notfound": (404, {"error": "nope"}),
        }
        server = HTTPServer(("127.0.0.1", 0), _MockTelemetryHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                subprocess.run(["git", "init", "-q", str(root)], check=True)
                subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
                subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
                (root / "base.py").write_text("x = 1\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(root), "add", "."], check=True)
                subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
                (root / "added.py").write_text("opts = { 'bypass_cooldown': True }\n", encoding="utf-8")
                (root / "storm.js").write_text("const o = { bypass_cooldown: true };\n", encoding="utf-8")

                # CLI scan with --diff (in-process)
                code, out, _ = self._call_cli_inproc("scan", "--root", str(root), "--diff", "HEAD", "--fail-on-p0", "--json")
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)["verdict"], "BLOCK")

                # CLI scan with invalid diff ref -> exit 1
                code, out, _ = self._call_cli_inproc("scan", "--root", str(root), "--diff=-bad", "--json")
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(out)["verdict"], "ERROR")
                code, _, _ = self._call_cli_inproc("scan", "--root", str(root), "--diff", "nonexistent-ref-99", "--json")
                self.assertEqual(code, 1)

                # CLI help & invalid arg handling
                code, _, _ = self._call_cli_inproc("--help")
                self.assertEqual(code, 0)
                code, _, _ = self._call_cli_inproc("--unknown-flag")
                self.assertEqual(code, 1)

                # CLI snapshot against loopback telemetry server
                snap_a = root / "snap_a.json"
                code, out, _ = self._call_cli_inproc(
                    "snapshot",
                    "--out",
                    str(snap_a),
                    "--telemetry-url",
                    f"http://127.0.0.1:{port}",
                    "--json",
                )
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["source"], "host_telemetry")

                # Direct _http_get_json edge cases
                sampler_none = self.mod.LiveSampler()
                self.assertIsNone(sampler_none._http_get_json("/api/status"))
                self.assertIsNone(sampler_none._fetch_telemetry())
                sampler_live = self.mod.LiveSampler(telemetry_url=f"http://127.0.0.1:{port}")
                self.assertIsNone(sampler_live._http_get_json("/api/notfound"))
                sampler_dead = self.mod.LiveSampler(telemetry_url="http://127.0.0.1:1")
                self.assertIsNone(sampler_dead._http_get_json("/api/status"))

                # Snapshot fallback directly in-process (runs _run_ps and _read_swap_mb)
                snap_b = root / "snap_b.json"
                code, out, _ = self._call_cli_inproc("snapshot", "--out", str(snap_b), "--json")
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["source"], "os_fallback")

                # CLI diff PASS and BLOCK in-process
                code, out, _ = self._call_cli_inproc("diff", "--before", str(snap_a), "--after", str(snap_a), "--fail-on-p0", "--json")
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["verdict"], "PASS")

                bad_after = root / "bad_after.json"
                bad_after.write_text(
                    json.dumps(
                        {
                            "total_procs": 999,
                            "total_rss_mb": 9999.0,
                            "swap_used_mb": 9999.0,
                            "by_ppid_descendants": {"10": 50},
                            "orphan_workers": [{"pid": 777, "pgid": 777, "comm": "worker", "rss_mb": 1.0, "args_preview": "w"}],
                        }
                    ),
                    encoding="utf-8",
                )
                code, out, _ = self._call_cli_inproc("diff", "--before", str(snap_a), "--after", str(bad_after), "--fail-on-p0", "--json")
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)["verdict"], "BLOCK")

                # _load_snapshot error paths
                bad_json = root / "bad.json"
                bad_json.write_text("{broken", encoding="utf-8")
                list_json = root / "list.json"
                list_json.write_text("[]", encoding="utf-8")
                missing_field = root / "miss.json"
                missing_field.write_text('{"total_procs": 1}', encoding="utf-8")
                for p in (bad_json, list_json, missing_field):
                    with self.assertRaises(self.mod.AuditError):
                        self.mod._load_snapshot(p)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
