#!/usr/bin/env python3
"""Deterministic runtime reliability, process-storm static scanner, live snapshotter, and diff CLI."""
# Owns: Static anti-pattern scanning, sanitized process/swap snapshotting, and threshold-based snapshot diffing.
# Does Not Own: Process termination, source code mutation, secret retrieval, or agent roster management.
# Invariants: Read-only except explicit atomic --out snapshot; fail-closed on symlinks/traversal/bad input; redact all previews.

from __future__ import annotations

import argparse
import collections
import datetime as dt
import ipaddress
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCK = 2

SCANNABLE_EXTS = frozenset({".rs", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".go"})
SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".venv",
        "venv",
        "vendor",
        ".next",
    }
)
TEST_DIR_NAMES = frozenset({"test", "tests", "__tests__", "fixtures", "fixture", "mocks"})
TEST_FILE_RE = re.compile(r"(?:^test_.*\.py$|.*_test\.(?:py|go)$|.*\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs)$)")
ORPHAN_WORKER_RE = re.compile(
    r"(?:^|[\s/\\_-])(?:worker|acp|mcp|agent-worker|stdio-proxy|mcp-server)(?:$|[\s/\\_-])",
    re.IGNORECASE,
)
CFG_TEST_RE = re.compile(r"#\[cfg\(test\)\]")

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PEM]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PEM_HEADER]"),
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), r"\1 [REDACTED_TOKEN]"),
    (re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|credential|token)"
            r"\s*([:=]|\s+--?\s*)\s*['\"]?([^\s'\",;}{]{4,})['\"]?"
        ),
        r"\1\2[REDACTED]",
    ),
    (
        re.compile(r"(?i)(--(?:token|api-key|secret|password|auth-token)\s+)['\"]?([^\s'\",;}{]{4,})['\"]?"),
        r"\1[REDACTED]",
    ),
)


class AuditError(Exception):
    """Fail-closed validation or I/O error mapped to exit code 1."""


def redact_secrets(text: str, max_len: int = 160) -> str:
    """Redact common credential/token patterns and truncate for safe output."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = cleaned.replace("\r", " ").replace("\n", " ").strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def validate_safe_path(raw: str, *, must_exist: bool = False, expect_dir: bool | None = None) -> Path:
    """Reject empty, null-byte, traversal ('..'), and symlink targets (fail-closed)."""
    if not raw or "\x00" in raw:
        raise AuditError("Path must be non-empty and contain no null bytes.")
    path = Path(raw)
    if ".." in path.parts:
        raise AuditError(f"Path traversal ('..') rejected: {raw}")
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        if must_exist:
            raise AuditError(f"Path does not exist: {raw}") from exc
        return path
    except OSError as exc:
        raise AuditError(f"Unable to inspect path '{raw}': {exc}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise AuditError(f"Symlink path rejected: {raw}")
    if expect_dir is True and not stat.S_ISDIR(st.st_mode):
        raise AuditError(f"Expected a directory: {raw}")
    if expect_dir is False and not stat.S_ISREG(st.st_mode):
        raise AuditError(f"Expected a regular file: {raw}")
    return path


def _is_loopback_host(host: str) -> bool:
    normalized = host.strip("[]").lower().rstrip(".")
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_http_url(url: str) -> str:
    """Allow only loopback http:// or https:// telemetry URLs without userinfo."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise AuditError(f"Invalid telemetry URL (must be http/https): {url}")
    if parsed.username is not None or parsed.password is not None:
        raise AuditError(f"Invalid telemetry URL (userinfo forbidden): {url}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise AuditError(f"Invalid telemetry URL port: {url}") from exc
    if port is not None and not (0 <= port <= 65535):
        raise AuditError(f"Invalid telemetry URL port out of range: {url}")
    host = parsed.hostname
    if not host or not _is_loopback_host(host):
        raise AuditError(f"Telemetry URL must target a loopback host (127.0.0.1/::1/localhost): {url}")
    return url.rstrip("/")


def atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON to a validated non-symlink file path."""
    if target.exists() or target.is_symlink():
        st = os.lstat(target)
        if stat.S_ISLNK(st.st_mode):
            raise AuditError(f"Refusing to overwrite symlink: {target}")
        if stat.S_ISDIR(st.st_mode):
            raise AuditError(f"Output path is a directory: {target}")
    parent = target.parent
    if not str(parent):
        parent = Path(".")
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AuditError(f"Failed to create output directory '{parent}': {exc}") from exc

    data = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".runtime_guard_", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except OSError as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise AuditError(f"Failed atomic write to '{target}': {exc}") from exc


# ---------------------------------------------------------------------------
# Layer 1: StaticScanner
# ---------------------------------------------------------------------------

_TIMEOUT_RE = re.compile(r"\b(?:tokio::time::timeout|asyncio\.wait_for|Promise\.race)\s*[<(]")
_SPAWN_RE = re.compile(
    r"(?:Command::new\s*\(|create_subprocess_(?:exec|shell)|subprocess\.(?:Popen|run)|"
    r"child_process\.(?:spawn|exec|execFile)|\bexec\.Command\s*\(|\bspawn\s*\()"
)
_TIMEOUT_GUARD_RE = re.compile(
    r"(?:kill_on_drop|process_group|killpg|\.kill\s*\(|\.terminate\s*\(|"
    r"\bfinally\s*:|AbortController|\bDrop\b|cancel\s*\(|\.signal\b)"
)
_LONG_LIVED_RE = re.compile(
    r"\b(?:daemon|mcp|mcp-server|worker|agent-worker|acp|server|stdio|background|long_lived)\b",
    re.IGNORECASE,
)
_PGROUP_GUARD_RE = re.compile(
    r"(?:process_group\s*\(\s*0?\s*\)|detached\s*:\s*true|start_new_session\s*=\s*True|"
    r"os\.setsid|Setpgid\s*:\s*true|preexec_fn\s*=\s*os\.setsid)"
)
_BYPASS_COOLDOWN_RE = re.compile(
    r"\b(?:bypass_cooldown|bypassCooldown)\s*[:=]\s*true\b|\bcooldown(?:_ms|_sec)?\s*[:=]\s*0\b"
)
_INFINITE_LOOP_RE = re.compile(r"\b(?:loop\s*\{|while\s+true\b|while\s+True\s*:|for\s*\{)")
_RETRY_KW_RE = re.compile(r"(?:retry|retries|reconnect|respawn|restart|backoff)", re.IGNORECASE)
_RETRY_BOUND_RE = re.compile(
    r"(?:max_retr|max_attempt|MAX_RETR|MAX_ATTEMPT|attempt\s*<|attempts\s*<|"
    r"retr(?:y|ies)\s*<|\bbackoff_limit\b|\bmax_backoff\b|\bbreak\b|\breturn\b)",
    re.IGNORECASE,
)
_UNBOUNDED_CHAN_RE = re.compile(
    r"(?:\bunbounded_channel\s*\(|\bmpsc::unbounded\s*\(|\bcrossbeam::channel::unbounded\s*\(|"
    r"\basyncio\.Queue\s*\(\s*\)|\bqueue\.Queue\s*\(\s*\))"
)
_LOOP_HEADER_RE = re.compile(r"^\s*(?:for\b|while\b|loop\s*\{)")
_COLLECTION_GROW_RE = re.compile(r"\.(?:append|push|extend|insert)\s*\(")
_COLLECTION_BOUND_RE = re.compile(
    r"(?:\bpop\s*\(|\btruncate\s*\(|\bdrain\s*\(|\bclear\s*\(|\bevict|\bdeque\b|"
    r"\bmax_len\b|\bmaxlen\b|\bmax_size\b|\bmax_events\b|\bcap\b|\blimit\b)",
    re.IGNORECASE,
)
_HANDLE_OPEN_RE = re.compile(r"(?:\bopen\s*\(|File::open\s*\(|\bfs\.open\s*\(|\bos\.Open\s*\()")
_HANDLE_SAFE_RE = re.compile(r"(?:\bwith\s+open\s*\(|defer\s+[^\n]*\.Close\s*\(|\.close\s*\(|\bfinally\s*:)")
_CONCURRENCY_CAP_RE = re.compile(
    r"(?:Semaphore|max_concurrent|concurrency|bounded|acquire\s*\(|ThreadPool|PoolExecutor|\blimit\b)",
    re.IGNORECASE,
)


class StaticScanner:
    """Read-only cross-language runtime reliability and process-storm anti-pattern scanner."""

    def __init__(self, root: Path, diff_ref: str | None = None) -> None:
        self.root = root
        self.diff_ref = diff_ref

    def _collect_files(self) -> list[Path]:
        if self.diff_ref is not None:
            if not self.diff_ref or self.diff_ref.startswith("-"):
                raise AuditError(f"Invalid git diff ref: {self.diff_ref}")
            proc = subprocess.run(
                ["git", "-C", str(self.root), "diff", "--name-only", "--diff-filter=ACMR", self.diff_ref],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise AuditError(f"git diff failed for ref '{self.diff_ref}': {proc.stderr.strip()}")
            files: list[Path] = []
            # Also include untracked files so newly added files in diff reviews are scanned
            untracked = subprocess.run(
                ["git", "-C", str(self.root), "ls-files", "--others", "--exclude-standard"],
                capture_output=True,
                text=True,
                check=False,
            )
            raw_names = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            if untracked.returncode == 0:
                raw_names.extend(line.strip() for line in untracked.stdout.splitlines() if line.strip())
            seen: set[str] = set()
            for rel in raw_names:
                if rel in seen:
                    continue
                seen.add(rel)
                if ".." in Path(rel).parts:
                    continue
                candidate = self.root / rel
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                if any(part in SKIP_DIRS for part in Path(rel).parts):
                    continue
                if candidate.suffix in SCANNABLE_EXTS:
                    files.append(candidate)
            return sorted(files)

        files = []
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not (Path(dirpath) / d).is_symlink())
            for name in sorted(filenames):
                fp = Path(dirpath) / name
                if fp.suffix in SCANNABLE_EXTS and not fp.is_symlink() and fp.is_file():
                    files.append(fp)
        return files

    @staticmethod
    def _is_test_path(rel_path: str) -> bool:
        parts = Path(rel_path).parts
        if any(p in TEST_DIR_NAMES for p in parts[:-1]):
            return True
        return bool(TEST_FILE_RE.match(parts[-1]))

    @staticmethod
    def _find_rust_cfg_test_line(lines: list[str], rel_path: str) -> int | None:
        if not rel_path.endswith(".rs"):
            return None
        for idx, line in enumerate(lines):
            if CFG_TEST_RE.search(line):
                return idx + 1
        return None

    @staticmethod
    def _window_text(lines: list[str], center_idx: int, before: int = 4, after: int = 8) -> str:
        start = max(0, center_idx - before)
        end = min(len(lines), center_idx + after + 1)
        return "\n".join(lines[start:end])

    @staticmethod
    def _is_comment_line(line: str) -> bool:
        stripped = line.strip()
        return stripped.startswith(("//", "#", "/*", "*")) and not stripped.startswith("#[cfg")

    @staticmethod
    def _in_loop_block(lines: list[str], idx: int) -> bool:
        target_indent = len(lines[idx]) - len(lines[idx].lstrip())
        for prev in range(idx - 1, max(-1, idx - 12), -1):
            text = lines[prev]
            if not text.strip():
                continue
            prev_indent = len(text) - len(text.lstrip())
            if _LOOP_HEADER_RE.match(text):
                if prev_indent < target_indent or "{" in text:
                    return True
            if prev_indent < target_indent and not text.strip().endswith("{"):
                return False
        return False

    def _add_finding(
        self,
        findings: list[dict[str, Any]],
        seen_keys: set[tuple[str, str, int]],
        *,
        rule_id: str,
        base_severity: str,
        in_test: bool,
        rel_path: str,
        line_no: int,
        snippet: str,
        remediation: str,
    ) -> None:
        key = (rule_id, rel_path, line_no)
        if key in seen_keys:
            return
        seen_keys.add(key)
        severity = "P2" if in_test else base_severity
        findings.append(
            {
                "rule_id": rule_id,
                "severity": severity,
                "in_test": in_test,
                "file": rel_path,
                "line": line_no,
                "snippet": redact_secrets(snippet),
                "remediation": remediation,
            }
        )

    def _scan_file(self, path: Path, findings: list[dict[str, Any]], seen_keys: set[tuple[str, str, int]]) -> None:
        rel_path = path.relative_to(self.root).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        lines = text.splitlines()
        path_is_test = self._is_test_path(rel_path)
        cfg_test_line = self._find_rust_cfg_test_line(lines, rel_path)
        file_has_long_lived_context = bool(_LONG_LIVED_RE.search(text))

        for idx, line in enumerate(lines):
            line_no = idx + 1
            if self._is_comment_line(line):
                continue
            in_test = path_is_test or (cfg_test_line is not None and line_no >= cfg_test_line)
            win = self._window_text(lines, idx, before=4, after=8)

            # Rule 1: UNGUARDED_SPAWN_TIMEOUT
            if _TIMEOUT_RE.search(line) and _SPAWN_RE.search(win) and not _TIMEOUT_GUARD_RE.search(win):
                self._add_finding(
                    findings,
                    seen_keys,
                    rule_id="UNGUARDED_SPAWN_TIMEOUT",
                    base_severity="P0",
                    in_test=in_test,
                    rel_path=rel_path,
                    line_no=line_no,
                    snippet=line,
                    remediation="Attach kill_on_drop(true), AbortController, or finally/Drop process-group cleanup.",
                )

            # Rule 2: MISSING_PROCESS_GROUP_ISOLATION
            if _SPAWN_RE.search(line):
                if (file_has_long_lived_context or _LONG_LIVED_RE.search(win)) and not _PGROUP_GUARD_RE.search(win):
                    # Avoid flagging subprocess.run short calls unless explicitly long-lived on same line
                    if "subprocess.run(" in line and not _LONG_LIVED_RE.search(line):
                        pass
                    else:
                        self._add_finding(
                            findings,
                            seen_keys,
                            rule_id="MISSING_PROCESS_GROUP_ISOLATION",
                            base_severity="P0",
                            in_test=in_test,
                            rel_path=rel_path,
                            line_no=line_no,
                            snippet=line,
                            remediation="Isolate spawned workers via process_group(0), start_new_session=True, detached: true, or Setpgid: true.",
                        )

            # Rule 3: UNBOUNDED_RETRY_OR_BYPASS
            if _BYPASS_COOLDOWN_RE.search(line):
                self._add_finding(
                    findings,
                    seen_keys,
                    rule_id="UNBOUNDED_RETRY_OR_BYPASS",
                    base_severity="P0",
                    in_test=in_test,
                    rel_path=rel_path,
                    line_no=line_no,
                    snippet=line,
                    remediation="Remove zero-cooldown bypass and enforce bounded exponential backoff with max attempts.",
                )
            elif _INFINITE_LOOP_RE.search(line):
                loop_win = self._window_text(lines, idx, before=1, after=8)
                if _RETRY_KW_RE.search(loop_win) and not _RETRY_BOUND_RE.search(loop_win):
                    self._add_finding(
                        findings,
                        seen_keys,
                        rule_id="UNBOUNDED_RETRY_OR_BYPASS",
                        base_severity="P1",
                        in_test=in_test,
                        rel_path=rel_path,
                        line_no=line_no,
                        snippet=line,
                        remediation="Add explicit retry cap, jittered backoff ceiling, and fail-closed exit.",
                    )

            # Rule 4: UNBOUNDED_BUFFER_OR_CHANNEL
            if _UNBOUNDED_CHAN_RE.search(line):
                self._add_finding(
                    findings,
                    seen_keys,
                    rule_id="UNBOUNDED_BUFFER_OR_CHANNEL",
                    base_severity="P1",
                    in_test=in_test,
                    rel_path=rel_path,
                    line_no=line_no,
                    snippet=line,
                    remediation="Replace unbounded channel/queue with a bounded capacity and backpressure policy.",
                )
            elif _COLLECTION_GROW_RE.search(line) and self._in_loop_block(lines, idx):
                loop_win = self._window_text(lines, idx, before=2, after=5)
                if not _COLLECTION_BOUND_RE.search(loop_win):
                    self._add_finding(
                        findings,
                        seen_keys,
                        rule_id="UNBOUNDED_BUFFER_OR_CHANNEL",
                        base_severity="P1",
                        in_test=in_test,
                        rel_path=rel_path,
                        line_no=line_no,
                        snippet=line,
                        remediation="Bound in-loop collection growth with a ring buffer, max length cap, or periodic drain.",
                    )

            # Rule 5: FD_OR_HANDLE_LEAK_RISK
            if self._in_loop_block(lines, idx):
                if _HANDLE_OPEN_RE.search(line) and not _HANDLE_SAFE_RE.search(
                    self._window_text(lines, idx, before=0, after=4)
                ):
                    self._add_finding(
                        findings,
                        seen_keys,
                        rule_id="FD_OR_HANDLE_LEAK_RISK",
                        base_severity="P1",
                        in_test=in_test,
                        rel_path=rel_path,
                        line_no=line_no,
                        snippet=line,
                        remediation="Close handles deterministically using 'with', 'defer Close()', or finally blocks.",
                    )
                elif _SPAWN_RE.search(line):
                    cap_win = self._window_text(lines, idx, before=4, after=3)
                    if not _CONCURRENCY_CAP_RE.search(cap_win):
                        self._add_finding(
                            findings,
                            seen_keys,
                            rule_id="FD_OR_HANDLE_LEAK_RISK",
                            base_severity="P1",
                            in_test=in_test,
                            rel_path=rel_path,
                            line_no=line_no,
                            snippet=line,
                            remediation="Guard in-loop subprocess spawns with a semaphore or bounded concurrency pool.",
                        )

    def scan(self) -> dict[str, Any]:
        files = self._collect_files()
        findings: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str, int]] = set()
        for fp in files:
            self._scan_file(fp, findings, seen_keys)

        summary = {"P0": 0, "P1": 0, "P2": 0, "total": len(findings)}
        for item in findings:
            summary[item["severity"]] += 1

        if summary["P0"] > 0:
            verdict = "BLOCK"
        elif summary["P1"] > 0:
            verdict = "CONDITIONAL_PASS"
        else:
            verdict = "PASS"

        return {
            "verdict": verdict,
            "root": str(self.root),
            "diff_ref": self.diff_ref,
            "files_scanned": len(files),
            "summary": summary,
            "findings": findings,
        }


# ---------------------------------------------------------------------------
# Layer 2: LiveSampler
# ---------------------------------------------------------------------------

def _to_mb(value: float, unit: str) -> float:
    u = unit.upper()
    if u.startswith("G"):
        return value * 1024.0
    if u.startswith("K"):
        return value / 1024.0
    if u.startswith("T"):
        return value * 1024.0 * 1024.0
    return value


def parse_darwin_swap(output: str) -> tuple[float, float]:
    """Parse macOS `sysctl vm.swapusage` output into (used_mb, total_mb)."""
    total_m = re.search(r"total\s*=\s*([0-9.]+)\s*([KMGT]?)", output, re.IGNORECASE)
    used_m = re.search(r"used\s*=\s*([0-9.]+)\s*([KMGT]?)", output, re.IGNORECASE)
    total_mb = _to_mb(float(total_m.group(1)), total_m.group(2) or "M") if total_m else 0.0
    used_mb = _to_mb(float(used_m.group(1)), used_m.group(2) or "M") if used_m else 0.0
    return round(used_mb, 2), round(total_mb, 2)


def parse_linux_swap(meminfo: str) -> tuple[float, float]:
    """Parse Linux `/proc/meminfo` text into (used_mb, total_mb)."""
    total_kb = 0.0
    free_kb = 0.0
    for line in meminfo.splitlines():
        if line.startswith("SwapTotal:"):
            parts = line.split()
            if len(parts) >= 2:
                total_kb = float(parts[1])
        elif line.startswith("SwapFree:"):
            parts = line.split()
            if len(parts) >= 2:
                free_kb = float(parts[1])
    used_kb = max(0.0, total_kb - free_kb)
    return round(used_kb / 1024.0, 2), round(total_kb / 1024.0, 2)


def _compute_descendants(procs: list[dict[str, Any]]) -> dict[str, int]:
    children: dict[int, list[int]] = collections.defaultdict(list)
    for proc in procs:
        children[proc["ppid"]].append(proc["pid"])

    memo: dict[int, int] = {}

    def count_desc(pid: int, visiting: set[int]) -> int:
        if pid in memo:
            return memo[pid]
        if pid in visiting:
            return 0
        visiting.add(pid)
        total = 0
        for child in children.get(pid, ()):
            total += 1 + count_desc(child, visiting)
        visiting.remove(pid)
        memo[pid] = total
        return total

    result: dict[str, int] = {}
    for ppid in sorted(children):
        if ppid <= 1:
            continue
        desc = count_desc(ppid, set())
        if desc > 0:
            result[str(ppid)] = desc
    return result


class LiveSampler:
    """Read-only optional loopback host telemetry API sampler with local OS fallback."""

    def __init__(self, telemetry_url: str | None = None, watch_pattern: str | None = None) -> None:
        self.telemetry_url = validate_http_url(telemetry_url) if telemetry_url else None
        self.watch_regex: re.Pattern[str] | None = None
        if watch_pattern:
            try:
                self.watch_regex = re.compile(watch_pattern)
            except re.error as exc:
                raise AuditError(f"Invalid --watch-pattern regex: {exc}") from exc

    def _http_get_json(self, path: str, timeout: float = 1.5) -> dict[str, Any] | None:
        if not self.telemetry_url:
            return None
        url = f"{self.telemetry_url}{path}"
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                return data if isinstance(data, dict) else None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            return None

    def _fetch_telemetry(self) -> tuple[list[dict[str, Any]], float, float] | None:
        if not self.telemetry_url:
            return None
        status = self._http_get_json("/api/status")
        tree = self._http_get_json("/api/process-tree")
        if status is None or tree is None:
            return None
        raw_procs = tree.get("processes")
        if not isinstance(raw_procs, list):
            return None
        procs: list[dict[str, Any]] = []
        for row in raw_procs:
            if not isinstance(row, dict):
                continue
            try:
                pid = int(row["pid"])
                ppid = int(row.get("ppid", 0))
                pgid = int(row.get("pgid", pid))
            except (KeyError, TypeError, ValueError):
                continue
            rss_mb = row.get("rss_mb")
            if rss_mb is None:
                rss_mb = float(row.get("rss_kb", row.get("rss", 0.0))) / 1024.0
            procs.append(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "pgid": pgid,
                    "rss_mb": round(float(rss_mb), 2),
                    "pcpu": float(row.get("pcpu", 0.0)),
                    "comm": os.path.basename(str(row.get("comm", ""))),
                    "args": redact_secrets(str(row.get("args", "")), max_len=140),
                }
            )
        swap_used_mb = round(float(status.get("swap_used_mb", 0.0)), 2)
        swap_total_mb = round(float(status.get("swap_total_mb", 0.0)), 2)
        return procs, swap_used_mb, swap_total_mb

    def _run_ps(self) -> str:
        proc = subprocess.run(
            ["ps", "-eo", "pid,ppid,pgid,rss,pcpu,comm,args"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AuditError(f"ps command failed: {proc.stderr.strip()}")
        return proc.stdout

    def _read_swap_mb(self) -> tuple[float, float]:
        system = platform.system().lower()
        if system == "darwin":
            proc = subprocess.run(["sysctl", "vm.swapusage"], capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                return parse_darwin_swap(proc.stdout)
            return 0.0, 0.0
        meminfo_path = Path("/proc/meminfo")
        if meminfo_path.is_file():
            try:
                return parse_linux_swap(meminfo_path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                return 0.0, 0.0
        return 0.0, 0.0

    @staticmethod
    def _parse_ps_output(output: str) -> list[dict[str, Any]]:
        procs: list[dict[str, Any]] = []
        lines = output.splitlines()
        for line in lines[1:]:
            parts = line.strip().split(None, 6)
            if len(parts) < 6:
                continue
            try:
                pid = int(parts[0])
                ppid = int(parts[1])
                pgid = int(parts[2])
                rss_kb = float(parts[3])
                pcpu = float(parts[4])
            except ValueError:
                continue
            comm = os.path.basename(parts[5])
            args = redact_secrets(parts[6] if len(parts) >= 7 else comm, max_len=140)
            procs.append(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "pgid": pgid,
                    "rss_mb": round(rss_kb / 1024.0, 2),
                    "pcpu": pcpu,
                    "comm": comm,
                    "args": args,
                }
            )
        return procs

    def _normalize(self, source: str, procs: list[dict[str, Any]], swap_used_mb: float, swap_total_mb: float) -> dict[str, Any]:
        by_comm_counter: collections.Counter[str] = collections.Counter()
        orphan_workers: list[dict[str, Any]] = []
        matched_watch: list[dict[str, Any]] = []
        total_rss_mb = 0.0

        for proc in procs:
            total_rss_mb += proc["rss_mb"]
            by_comm_counter[proc["comm"] or "unknown"] += 1
            haystack = f"{proc['comm']} {proc['args']}"
            summary = {
                "pid": proc["pid"],
                "pgid": proc["pgid"],
                "comm": proc["comm"],
                "rss_mb": proc["rss_mb"],
                "args_preview": proc["args"],
            }
            if proc["ppid"] == 1 and ORPHAN_WORKER_RE.search(haystack):
                orphan_workers.append(summary)
            if self.watch_regex is not None and self.watch_regex.search(haystack):
                matched_watch.append(summary)

        by_comm = dict(sorted(by_comm_counter.items(), key=lambda kv: (-kv[1], kv[0])))
        return {
            "source": source,
            "ts_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total_procs": len(procs),
            "total_rss_mb": round(total_rss_mb, 2),
            "swap_used_mb": round(swap_used_mb, 2),
            "swap_total_mb": round(swap_total_mb, 2),
            "by_comm": by_comm,
            "by_ppid_descendants": _compute_descendants(procs),
            "orphan_workers": orphan_workers,
            "matched_watch_procs": matched_watch,
        }

    def sample(self) -> dict[str, Any]:
        telemetry = self._fetch_telemetry()
        if telemetry is not None:
            procs, swap_used_mb, swap_total_mb = telemetry
            return self._normalize("host_telemetry", procs, swap_used_mb, swap_total_mb)
        procs = self._parse_ps_output(self._run_ps())
        swap_used_mb, swap_total_mb = self._read_swap_mb()
        return self._normalize("os_fallback", procs, swap_used_mb, swap_total_mb)


# ---------------------------------------------------------------------------
# Layer 3: SnapshotDiffer
# ---------------------------------------------------------------------------

def _load_snapshot(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuditError(f"Failed to read snapshot JSON '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise AuditError(f"Snapshot must be a JSON object: {path}")
    for key in ("total_procs", "swap_used_mb"):
        if key not in data or not isinstance(data[key], (int, float)):
            raise AuditError(f"Snapshot '{path}' missing numeric field '{key}'.")
    return data


class SnapshotDiffer:
    """Deterministic threshold-based comparator between two normalized snapshots."""

    def __init__(
        self,
        *,
        max_proc_delta: int = 5,
        max_orphan_delta: int = 0,
        max_rss_mb_delta: float = 200.0,
        max_swap_mb_delta: float = 512.0,
    ) -> None:
        self.max_proc_delta = max_proc_delta
        self.max_orphan_delta = max_orphan_delta
        self.max_rss_mb_delta = max_rss_mb_delta
        self.max_swap_mb_delta = max_swap_mb_delta

    def diff(self, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
        proc_delta = int(after["total_procs"]) - int(before["total_procs"])
        before_orphans = {int(o["pid"]): o for o in before.get("orphan_workers", []) if isinstance(o, dict) and "pid" in o}
        after_orphans = {int(o["pid"]): o for o in after.get("orphan_workers", []) if isinstance(o, dict) and "pid" in o}
        orphan_delta = len(after_orphans) - len(before_orphans)
        new_orphan_pids = sorted(set(after_orphans) - set(before_orphans))
        new_orphans = [after_orphans[pid] for pid in new_orphan_pids]

        rss_before = float(before.get("total_rss_mb", 0.0))
        rss_after = float(after.get("total_rss_mb", 0.0))
        rss_mb_delta = round(rss_after - rss_before, 2)
        swap_mb_delta = round(float(after["swap_used_mb"]) - float(before["swap_used_mb"]), 2)

        before_desc = {str(k): int(v) for k, v in before.get("by_ppid_descendants", {}).items()}
        after_desc = {str(k): int(v) for k, v in after.get("by_ppid_descendants", {}).items()}
        max_growth = {"ppid": None, "before": 0, "after": 0, "delta": 0}
        for ppid in sorted(set(before_desc) | set(after_desc)):
            b_val = before_desc.get(ppid, 0)
            a_val = after_desc.get(ppid, 0)
            delta = a_val - b_val
            if delta > max_growth["delta"]:
                max_growth = {"ppid": ppid, "before": b_val, "after": a_val, "delta": delta}

        violations: list[dict[str, Any]] = []
        if proc_delta > self.max_proc_delta:
            violations.append(
                {"metric": "proc_delta", "value": proc_delta, "threshold": self.max_proc_delta}
            )
        if orphan_delta > self.max_orphan_delta:
            violations.append(
                {"metric": "orphan_delta", "value": orphan_delta, "threshold": self.max_orphan_delta}
            )
        if rss_mb_delta > self.max_rss_mb_delta:
            violations.append(
                {"metric": "rss_mb_delta", "value": rss_mb_delta, "threshold": self.max_rss_mb_delta}
            )
        if swap_mb_delta > self.max_swap_mb_delta:
            violations.append(
                {"metric": "swap_mb_delta", "value": swap_mb_delta, "threshold": self.max_swap_mb_delta}
            )

        verdict = "BLOCK" if violations else "PASS"
        return {
            "verdict": verdict,
            "proc_delta": proc_delta,
            "orphan_delta": orphan_delta,
            "new_orphan_pids": new_orphan_pids,
            "new_orphans": new_orphans,
            "rss_mb_delta": rss_mb_delta,
            "swap_mb_delta": swap_mb_delta,
            "max_ppid_growth": max_growth,
            "thresholds": {
                "max_proc_delta": self.max_proc_delta,
                "max_orphan_delta": self.max_orphan_delta,
                "max_rss_mb_delta": self.max_rss_mb_delta,
                "max_swap_mb_delta": self.max_swap_mb_delta,
            },
            "violations": violations,
        }


# ---------------------------------------------------------------------------
# Layer 4: CLI
# ---------------------------------------------------------------------------

class CLI:
    """Argument parser and dispatcher for runtime-guard-audit."""

    @staticmethod
    def build_parser() -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog="audit_runtime_guard.py",
            description="Deterministic runtime reliability and process-storm audit CLI. All subcommands support --json.",
        )
        parser.add_argument("--json", action="store_true", help="Emit structured JSON on stdout.")
        sub = parser.add_subparsers(dest="command", required=True)

        p_scan = sub.add_parser("scan", help="Static cross-language scan for runtime reliability anti-patterns.")
        p_scan.add_argument("--root", required=True, help="Repository root directory to scan.")
        p_scan.add_argument("--diff", dest="diff_ref", default=None, help="Git ref to restrict scan to changed files.")
        p_scan.add_argument("--fail-on-p0", action="store_true", help="Exit 2 when verdict is BLOCK.")
        p_scan.add_argument("--json", action="store_true", help="Emit structured JSON on stdout.")

        p_snap = sub.add_parser("snapshot", help="Capture sanitized process/swap snapshot (optional loopback telemetry API or OS fallback).")
        p_snap.add_argument("--out", required=True, help="Atomic output snapshot JSON path.")
        p_snap.add_argument("--telemetry-url", default=None, help="Optional loopback HTTP URL for host telemetry API (e.g. http://127.0.0.1:<port>).")
        p_snap.add_argument("--watch-pattern", default=None, help="Optional regex for matched_watch_procs.")
        p_snap.add_argument("--json", action="store_true", help="Emit structured JSON on stdout.")

        p_diff = sub.add_parser("diff", help="Compare two snapshots against process/orphan/RSS/swap thresholds.")
        p_diff.add_argument("--before", required=True, help="Baseline snapshot JSON file.")
        p_diff.add_argument("--after", required=True, help="Post-run snapshot JSON file.")
        p_diff.add_argument("--max-proc-delta", type=int, default=5, help="Max allowed total process net increase.")
        p_diff.add_argument("--max-orphan-delta", type=int, default=0, help="Max allowed orphan worker net increase.")
        p_diff.add_argument("--max-rss-mb-delta", type=float, default=200.0, help="Max allowed RSS MB net increase.")
        p_diff.add_argument("--max-swap-mb-delta", type=float, default=512.0, help="Max allowed Swap MB net increase.")
        p_diff.add_argument("--fail-on-p0", action="store_true", help="Exit 2 when verdict is BLOCK.")
        p_diff.add_argument("--json", action="store_true", help="Emit structured JSON on stdout.")

        return parser

    @staticmethod
    def _emit(payload: dict[str, Any], as_json: bool) -> None:
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=False))
        else:
            print(json.dumps(payload, indent=2, sort_keys=False))

    @classmethod
    def main(cls, argv: list[str] | None = None) -> int:
        parser = cls.build_parser()
        try:
            args = parser.parse_args(argv)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else EXIT_ERROR
            # Reserve exit code 2 strictly for policy BLOCK under --fail-on-p0.
            return EXIT_OK if code == EXIT_OK else EXIT_ERROR

        as_json = bool(getattr(args, "json", False))
        try:
            if args.command == "scan":
                root = validate_safe_path(args.root, must_exist=True, expect_dir=True)
                result = StaticScanner(root, diff_ref=args.diff_ref).scan()
                cls._emit(result, as_json)
                if args.fail_on_p0 and result["verdict"] == "BLOCK":
                    return EXIT_BLOCK
                return EXIT_OK

            if args.command == "snapshot":
                out_path = validate_safe_path(args.out, must_exist=False, expect_dir=False)
                result = LiveSampler(telemetry_url=args.telemetry_url, watch_pattern=args.watch_pattern).sample()
                atomic_write_json(out_path, result)
                cls._emit(result, as_json)
                return EXIT_OK

            if args.command == "diff":
                before_path = validate_safe_path(args.before, must_exist=True, expect_dir=False)
                after_path = validate_safe_path(args.after, must_exist=True, expect_dir=False)
                before_data = _load_snapshot(before_path)
                after_data = _load_snapshot(after_path)
                result = SnapshotDiffer(
                    max_proc_delta=args.max_proc_delta,
                    max_orphan_delta=args.max_orphan_delta,
                    max_rss_mb_delta=args.max_rss_mb_delta,
                    max_swap_mb_delta=args.max_swap_mb_delta,
                ).diff(before_data, after_data)
                cls._emit(result, as_json)
                if args.fail_on_p0 and result["verdict"] == "BLOCK":
                    return EXIT_BLOCK
                return EXIT_OK

            raise AuditError(f"Unsupported command: {args.command}")
        except AuditError as exc:
            err_payload = {"verdict": "ERROR", "error": redact_secrets(str(exc), max_len=240)}
            print(json.dumps(err_payload), file=sys.stderr if not as_json else sys.stdout)
            return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(CLI.main())
