#!/usr/bin/env python3
"""Dual-tmp cleanroom security and symlink-escape auditor (Python 3 stdlib only)."""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

VERSION = "1.0.0"

IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "target"}

# Build detection patterns dynamically so this file never triggers self-scans.
_HOME_PATH_RE = re.compile(
    "(?:"
    + r"(?<![A-Za-z0-9_])/"
    + "(?:Users|home)"
    + r"/[A-Za-z0-9._-]+"
    + "|"
    + r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]Users[\\/][A-Za-z0-9._-]+"
    + ")"
)
_PRIVATE_KEY_HEADER_RE = re.compile(
    "-----" + "BEGIN " + r"[A-Z0-9 ]*PRIVATE" + r"\s+KEY" + "-----"
)

SENSITIVE_EXACT_NAMES = {
    ".env",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "credentials",
}
SENSITIVE_ENV_ALLOWED = {".env.example", ".env.sample", ".env.template", ".env.dist"}
SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore", ".jks"}


def _probe_sandbox(base_dir: Path, decoy_file: Path) -> dict[str, Any]:
    sandbox = Path(tempfile.mkdtemp(prefix="cleanroom-sb-", dir=str(base_dir)))
    link_path = sandbox / "escape_link"
    result: dict[str, Any] = {
        "requested_base": str(base_dir),
        "resolved_base": os.path.realpath(str(base_dir)),
        "sandbox_path": str(sandbox),
        "sandbox_realpath": os.path.realpath(str(sandbox)),
        "o_nofollow_supported": hasattr(os, "O_NOFOLLOW"),
        "o_nofollow_blocked_symlink": False,
        "o_nofollow_errno": None,
        "realpath_escape_detected": False,
        "error": None,
    }
    try:
        os.symlink(str(decoy_file), str(link_path))
        real_link = Path(os.path.realpath(str(link_path)))
        real_sb = Path(os.path.realpath(str(sandbox)))
        try:
            real_link.relative_to(real_sb)
            result["realpath_escape_detected"] = False
        except ValueError:
            result["realpath_escape_detected"] = True

        if hasattr(os, "O_NOFOLLOW"):
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW")
            try:
                fd = os.open(str(link_path), flags)
                os.close(fd)
                result["o_nofollow_blocked_symlink"] = False
            except OSError as exc:
                result["o_nofollow_errno"] = errno.errorcode.get(exc.errno, str(exc.errno))
                result["o_nofollow_blocked_symlink"] = exc.errno == errno.ELOOP
    except OSError as exc:
        result["error"] = str(exc)
    return result


def _is_binary_sample(raw: bytes) -> bool:
    return b"\x00" in raw[:4096]


def scan_target(target: Path, max_file_bytes: int) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    target_real = Path(os.path.realpath(str(target)))

    for dirpath, dirnames, filenames in os.walk(target_real, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
        cur = Path(dirpath)
        for entry in sorted(list(filenames) + [d for d in dirnames]):
            fpath = cur / entry
            rel = fpath.relative_to(target_real).as_posix()

            # Check symlink escape inside target.
            if fpath.is_symlink():
                resolved = Path(os.path.realpath(str(fpath)))
                try:
                    resolved.relative_to(target_real)
                except ValueError:
                    findings.append(
                        {
                            "rule": "symlink_escape",
                            "severity": "high",
                            "file": rel,
                            "line": None,
                            "detail": "symlink resolves outside target root",
                        }
                    )
                continue

            if not fpath.is_file():
                continue

            lower_name = entry.lower()
            is_env_file = (
                lower_name == ".env" or lower_name.startswith(".env.")
            ) and lower_name not in SENSITIVE_ENV_ALLOWED
            if (
                is_env_file
                or lower_name in SENSITIVE_EXACT_NAMES
                or fpath.suffix.lower() in SENSITIVE_SUFFIXES
            ):
                findings.append(
                    {
                        "rule": "sensitive_file",
                        "severity": "high",
                        "file": rel,
                        "line": None,
                        "detail": f"sensitive filename detected ({entry})",
                    }
                )

            try:
                size = fpath.stat().st_size
                if size > max_file_bytes:
                    continue
                raw = fpath.read_bytes()
            except OSError:
                continue

            if _is_binary_sample(raw):
                continue

            text = raw.decode("utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if _HOME_PATH_RE.search(line):
                    findings.append(
                        {
                            "rule": "hardcoded_personal_path",
                            "severity": "medium",
                            "file": rel,
                            "line": lineno,
                            "detail": "hardcoded user home directory path",
                        }
                    )
                if _PRIVATE_KEY_HEADER_RE.search(line):
                    findings.append(
                        {
                            "rule": "private_key_header",
                            "severity": "high",
                            "file": rel,
                            "line": lineno,
                            "detail": "private key PEM header marker detected",
                        }
                    )

    findings.sort(key=lambda f: (f["severity"], f["file"], f["line"] or 0, f["rule"]))
    return findings


def _run_smoke_cmd(cmd_str: str, cwd: Path, timeout: int) -> dict[str, Any]:
    argv = shlex.split(cmd_str)
    if not argv:
        return {"ran": False, "error": "empty command"}
    clean_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(cwd),
        "TMPDIR": str(cwd),
        "LC_ALL": "C",
    }
    start = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        duration_ms = round((time.monotonic() - start) * 1000, 1)
        return {
            "ran": True,
            "argv": argv,
            "env_keys": sorted(clean_env.keys()),
            "returncode": proc.returncode,
            "duration_ms": duration_ms,
            "stdout_tail": proc.stdout[-1000:],
            "stderr_tail": proc.stderr[-1000:],
            "ok": proc.returncode == 0,
        }
    except subprocess.TimeoutExpired:
        return {
            "ran": True,
            "argv": argv,
            "env_keys": sorted(clean_env.keys()),
            "returncode": None,
            "duration_ms": round((time.monotonic() - start) * 1000, 1),
            "error": f"command timed out after {timeout}s",
            "ok": False,
        }
    except OSError as exc:
        return {
            "ran": False,
            "argv": argv,
            "env_keys": sorted(clean_env.keys()),
            "error": str(exc),
            "ok": False,
        }


def _choose_tmp_roots(alt_tmp: str) -> list[Path]:
    primary = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
    if alt_tmp:
        secondary = Path(alt_tmp)
    elif Path("/private/tmp").is_dir():
        secondary = Path("/private/tmp")
    else:
        secondary = Path(os.path.realpath(str(primary)))
    return [primary, secondary]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Audit a target directory inside dual isolated temp sandboxes (/tmp and "
            "/private/tmp or --alt-tmp), probing O_NOFOLLOW symlink escapes, personal "
            "paths, key files, and optional clean env -i smoke commands."
        )
    )
    parser.add_argument("--target", required=True, help="Directory to audit.")
    parser.add_argument(
        "--cmd",
        default="",
        help="Optional smoke command executed inside a clean env -i sandbox.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="Timeout in seconds for --cmd (default: 30).",
    )
    parser.add_argument(
        "--alt-tmp",
        default="",
        help="Optional second temp root (default: /private/tmp if present).",
    )
    parser.add_argument(
        "--max-file-bytes",
        type=int,
        default=2_000_000,
        help="Skip content scanning for files larger than this byte count.",
    )
    parser.add_argument(
        "--fail-on-findings",
        action="store_true",
        help="Exit non-zero (2) if any findings are detected.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    target = Path(args.target)
    if not target.is_dir():
        msg = f"target directory not found: {target}"
        if args.json:
            print(json.dumps({"tool": "cleanroom-security", "ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1

    roots = _choose_tmp_roots(args.alt_tmp)
    for root in roots:
        if not root.is_dir():
            msg = f"temp root directory not found: {root}"
            if args.json:
                print(json.dumps({"tool": "cleanroom-security", "ok": False, "error": msg}))
            else:
                print(f"error: {msg}", file=sys.stderr)
            return 1

    decoy_dir = Path(tempfile.mkdtemp(prefix="cleanroom-decoy-"))
    decoy_file = decoy_dir / "outside_canary.txt"
    decoy_file.write_text("cleanroom-decoy", encoding="utf-8")

    created_sandboxes: list[Path] = []
    probes: list[dict[str, Any]] = []
    smoke: dict[str, Any] | None = None
    cleaned_paths: list[str] = []

    try:
        for base in roots:
            probe = _probe_sandbox(base, decoy_file)
            probes.append(probe)
            sb_path = Path(probe["sandbox_path"])
            created_sandboxes.append(sb_path)

        findings = scan_target(target, max(1024, args.max_file_bytes))

        if args.cmd:
            smoke = _run_smoke_cmd(args.cmd, created_sandboxes[0], max(1, args.timeout))
    finally:
        for sb in created_sandboxes:
            if sb.exists():
                shutil.rmtree(sb, ignore_errors=True)
                cleaned_paths.append(str(sb))
        if decoy_dir.exists():
            shutil.rmtree(decoy_dir, ignore_errors=True)
            cleaned_paths.append(str(decoy_dir))

    symlink_pair_differs = (
        len(probes) == 2 and probes[0]["requested_base"] != probes[1]["requested_base"]
    )
    high_count = sum(1 for f in findings if f["severity"] == "high")
    med_count = sum(1 for f in findings if f["severity"] == "medium")
    smoke_ok = True if smoke is None else bool(smoke.get("ok", False))
    probes_ok = all(
        (not p.get("error"))
        and p.get("realpath_escape_detected", False)
        and (not p.get("o_nofollow_supported") or p.get("o_nofollow_blocked_symlink"))
        for p in probes
    )

    report = {
        "tool": "cleanroom-security",
        "version": VERSION,
        "target": str(target.resolve()),
        "symlink_pair_differs": symlink_pair_differs,
        "symlink_probes": probes,
        "findings": findings,
        "smoke_command": smoke,
        "cleanup": {
            "sandboxes_removed": len(cleaned_paths),
            "all_removed": all(not Path(p).exists() for p in cleaned_paths),
        },
        "summary": {
            "total_findings": len(findings),
            "high": high_count,
            "medium": med_count,
            "probes_ok": probes_ok,
            "smoke_ok": smoke_ok,
        },
        "ok": probes_ok and smoke_ok and (high_count == 0 if not args.fail_on_findings else len(findings) == 0),
    }

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        s = report["summary"]
        print(
            f"cleanroom-security: findings={s['total_findings']} "
            f"(high={s['high']} medium={s['medium']}) probes_ok={s['probes_ok']} "
            f"smoke_ok={s['smoke_ok']} cleaned={report['cleanup']['all_removed']}"
        )
        for item in findings:
            loc = f"{item['file']}:{item['line']}" if item["line"] else item["file"]
            print(f"  [{item['severity']}] {item['rule']} {loc} - {item['detail']}")

    if not probes_ok or not smoke_ok:
        return 1
    if args.fail_on_findings and len(findings) > 0:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
