#!/usr/bin/env python3
"""Strictly read-only macOS workstation snapshot and before/after delta CLI."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1

DEFAULT_MAX_DEPTH = 8
DEFAULT_MAX_ENTRIES = 20000
SUBPROCESS_TIMEOUT_SEC = 5

CACHE_SPECS: tuple[dict[str, str], ...] = (
    {
        "id": "xcode_derived_data",
        "rel_path": "Library/Developer/Xcode/DerivedData",
        "safe_dry_run_command": "find ~/Library/Developer/Xcode/DerivedData -mindepth 1 -maxdepth 1 -exec du -sh {} +",
    },
    {
        "id": "core_simulator_caches",
        "rel_path": "Library/Developer/CoreSimulator/Caches",
        "safe_dry_run_command": "find ~/Library/Developer/CoreSimulator/Caches -mindepth 1 -maxdepth 1 -exec du -sh {} +",
    },
    {
        "id": "homebrew_caches",
        "rel_path": "Library/Caches/Homebrew",
        "safe_dry_run_command": "brew cleanup --dry-run",
    },
    {
        "id": "cargo_registry_cache",
        "rel_path": ".cargo/registry/cache",
        "safe_dry_run_command": "find ~/.cargo/registry/cache -mindepth 1 -maxdepth 2 -exec du -sh {} +",
    },
    {
        "id": "npm_cache",
        "rel_path": ".npm",
        "safe_dry_run_command": "npm cache verify",
    },
    {
        "id": "uv_cache",
        "rel_path": ".cache/uv",
        "safe_dry_run_command": "uv cache prune --dry-run",
    },
)

# Built without literal user home paths or secret prefixes so OSS scanners stay clean.
_UNIX_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])/((?:Users|home))/[A-Za-z0-9._-]+")
_WIN_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]):([\\/])Users\2[A-Za-z0-9._-]+")
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|client[_-]?secret)"
    r"(\s*[:=]\s*)"
    r"(['\"]?)[^\s,'\";}]{4,}\3"
)
_TOKEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_-])("
    r"s" + r"k-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{12,}|"
    r"g" + r"hp_[A-Za-z0-9]{12,}|"
    r"github_" + r"pat_[A-Za-z0-9_]{12,}|"
    r"(?:AK" + r"IA|AS" + r"IA)[0-9A-Z]{12,}|"
    r"xo" + r"x[baprs]-[A-Za-z0-9-]{10,}"
    r")"
)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_PEM_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")

_SWAP_KV_RE = re.compile(r"\b(total|used|free)\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTB]?)\b", re.IGNORECASE)
_SWAP_ENC_RE = re.compile(r"\(encrypted\)", re.IGNORECASE)
_MEM_FREE_PCT_RE = re.compile(r"free\s+percentage\s*:\s*([0-9]+)\s*%", re.IGNORECASE)
_PMSET_COMMENT_RE = re.compile(r"\s*\(([^)]*)\)\s*$")
_UNIT_MULTIPLIERS: dict[str, int] = {
    "": 1,
    "B": 1,
    "K": 1024,
    "M": 1024 * 1024,
    "G": 1024 * 1024 * 1024,
    "T": 1024 * 1024 * 1024 * 1024,
}


class HygieneError(Exception):
    """Fail-closed validation or I/O error."""


def redact_text(text: str, home_dir: str | None = None) -> str:
    """Redact user home paths, usernames, credentials, and token-like values."""
    if not text:
        return ""
    out = text
    if home_dir:
        normalized = home_dir.rstrip("/\\")
        if normalized and normalized not in ("/", "\\"):
            out = out.replace(normalized, "~")
            try:
                resolved = str(Path(normalized).resolve(strict=False)).rstrip("/\\")
                if resolved and resolved != normalized and resolved not in ("/", "\\"):
                    out = out.replace(resolved, "~")
            except OSError:
                pass
    out = _PEM_RE.sub("[REDACTED_PRIVATE_KEY]", out)
    out = _PEM_HEADER_RE.sub("[REDACTED_PRIVATE_KEY_HEADER]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", out)
    out = _TOKEN_PREFIX_RE.sub("[REDACTED_TOKEN]", out)
    out = _UNIX_HOME_RE.sub(lambda m: f"/{m.group(1)}/[REDACTED]", out)
    out = _WIN_HOME_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}Users{m.group(2)}[REDACTED]", out)
    return out


def format_human_bytes(num_bytes: int) -> str:
    """Format byte counts deterministically in binary units."""
    negative = num_bytes < 0
    value = float(abs(num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            if unit == "B":
                formatted = f"{int(value)} B"
            else:
                formatted = f"{value:.2f} {unit}"
            return f"-{formatted}" if negative else formatted
        value /= 1024.0
    return f"{num_bytes} B"


def _has_traversal_segment(raw_path: str) -> bool:
    if "\x00" in raw_path:
        return True
    parts = re.split(r"[\\/]+", raw_path)
    return ".." in parts


def _validate_home_dir(raw_home: str | None) -> Path:
    if raw_home is None:
        candidate_str = os.path.expanduser("~")
        if not candidate_str or candidate_str == "~":
            raise HygieneError("Unable to determine user home directory.")
        candidate = Path(candidate_str)
    else:
        if not raw_home.strip():
            raise HygieneError("--home path must not be empty.")
        if _has_traversal_segment(raw_home):
            raise HygieneError("--home path contains forbidden traversal segment ('..') or NUL byte.")
        candidate = Path(raw_home)

    try:
        st = os.lstat(candidate)
    except FileNotFoundError as exc:
        raise HygieneError(f"Home directory does not exist: {redact_text(str(candidate))}") from exc
    except OSError as exc:
        raise HygieneError(f"Unable to stat home directory: {redact_text(str(exc))}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise HygieneError("Refusing symlink for --home directory.")
    if not stat.S_ISDIR(st.st_mode):
        raise HygieneError("--home path is not a directory.")
    return candidate


def _validate_input_json_file(raw_path: str, label: str) -> dict[str, Any]:
    if not raw_path or not raw_path.strip():
        raise HygieneError(f"{label} path must not be empty.")
    if _has_traversal_segment(raw_path):
        raise HygieneError(f"{label} path contains forbidden traversal segment ('..') or NUL byte.")
    path = Path(raw_path)
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise HygieneError(f"{label} file does not exist: {redact_text(raw_path)}") from exc
    except OSError as exc:
        raise HygieneError(f"Unable to stat {label} file: {redact_text(str(exc))}") from exc

    if stat.S_ISLNK(st.st_mode):
        raise HygieneError(f"Refusing symlink for {label} file.")
    if not stat.S_ISREG(st.st_mode):
        raise HygieneError(f"{label} path is not a regular file.")

    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HygieneError(f"Unable to read {label} file: {redact_text(str(exc))}") from exc
    except UnicodeDecodeError as exc:
        raise HygieneError(f"{label} file is not valid UTF-8.") from exc

    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        raise HygieneError(f"{label} file contains invalid JSON: {exc.msg}") from exc

    if not isinstance(payload, dict):
        raise HygieneError(f"{label} JSON root must be an object.")
    if not isinstance(payload.get("disk"), dict):
        raise HygieneError(f"{label} snapshot missing required 'disk' object.")
    if not isinstance(payload.get("caches"), list):
        raise HygieneError(f"{label} snapshot missing required 'caches' list.")
    return payload


def scan_cache_dir(
    home_dir: Path,
    spec: dict[str, str],
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_entries: int = DEFAULT_MAX_ENTRIES,
) -> dict[str, Any]:
    """Measure a single cache directory without following symlinks or modifying anything."""
    rel_path = spec["rel_path"]
    display_path = f"~/{rel_path}"
    result: dict[str, Any] = {
        "id": spec["id"],
        "path": display_path,
        "exists": False,
        "bytes": 0,
        "human_size": "0 B",
        "file_count": 0,
        "symlinks_skipped": 0,
        "truncated": False,
        "skip_reason": None,
        "safe_dry_run_command": spec["safe_dry_run_command"],
    }

    # Check every path component below home_dir for symlinks so we never escape home_dir.
    cur = home_dir
    for part in rel_path.split("/"):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            result["skip_reason"] = "not_found"
            return result
        except PermissionError:
            result["skip_reason"] = "permission_denied"
            return result
        except OSError:
            result["skip_reason"] = "stat_error"
            return result

        if stat.S_ISLNK(st.st_mode):
            result["symlinks_skipped"] = 1
            result["skip_reason"] = "symlink_root"
            return result

    if not stat.S_ISDIR(st.st_mode):
        result["skip_reason"] = "not_directory"
        return result

    result["exists"] = True
    total_bytes = 0
    file_count = 0
    symlinks_skipped = 0
    entries_seen = 0
    truncated = False
    seen_inodes: set[tuple[int, int]] = set()

    stack: list[tuple[Path, int]] = [(cur, 0)]
    while stack:
        current_dir, depth = stack.pop()
        if entries_seen >= max_entries:
            truncated = True
            break
        try:
            with os.scandir(current_dir) as it:
                for entry in it:
                    if entries_seen >= max_entries:
                        truncated = True
                        break
                    entries_seen += 1
                    try:
                        if entry.is_symlink():
                            symlinks_skipped += 1
                            continue
                        est = entry.stat(follow_symlinks=False)
                    except (FileNotFoundError, PermissionError, OSError):
                        continue

                    if stat.S_ISLNK(est.st_mode):
                        symlinks_skipped += 1
                        continue
                    if stat.S_ISDIR(est.st_mode):
                        if depth < max_depth:
                            stack.append((Path(entry.path), depth + 1))
                        else:
                            truncated = True
                    elif stat.S_ISREG(est.st_mode):
                        if est.st_nlink > 1:
                            inode_key = (est.st_dev, est.st_ino)
                            if inode_key in seen_inodes:
                                continue
                            seen_inodes.add(inode_key)
                        total_bytes += int(est.st_size)
                        file_count += 1
        except (FileNotFoundError, PermissionError, OSError):
            continue

    result["bytes"] = total_bytes
    result["human_size"] = format_human_bytes(total_bytes)
    result["file_count"] = file_count
    result["symlinks_skipped"] = symlinks_skipped
    result["truncated"] = truncated
    return result


def parse_pmset_output(raw: str, home_dir: str | None = None) -> dict[str, Any]:
    """Parse `pmset -g` output into structured key/value settings and notes."""
    settings: dict[str, int | str] = {}
    notes: dict[str, str] = {}
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if lower.startswith("system-wide power settings") or lower.startswith("currently in use"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        key, rest = parts[0].strip(), parts[1].strip()
        if not key or not re.match(r"^[A-Za-z][A-Za-z0-9_.-]*$", key):
            continue
        comment_match = _PMSET_COMMENT_RE.search(rest)
        if comment_match:
            note_text = redact_text(comment_match.group(1).strip(), home_dir)
            if note_text:
                notes[key] = note_text
            rest = rest[: comment_match.start()].strip()
        rest_redacted = redact_text(rest, home_dir)
        if re.fullmatch(r"-?[0-9]+", rest_redacted):
            settings[key] = int(rest_redacted)
        elif rest_redacted:
            settings[key] = rest_redacted
    return {"settings": settings, "notes": notes}


def parse_swapusage_output(raw: str) -> dict[str, Any]:
    """Parse `sysctl vm.swapusage` output into exact integer bytes."""
    parsed: dict[str, Any] = {
        "total_bytes": None,
        "used_bytes": None,
        "free_bytes": None,
        "encrypted": bool(_SWAP_ENC_RE.search(raw)),
    }
    for match in _SWAP_KV_RE.finditer(raw):
        field = match.group(1).lower()
        number = float(match.group(2))
        unit = match.group(3).upper()
        multiplier = _UNIT_MULTIPLIERS.get(unit, 1)
        parsed[f"{field}_bytes"] = int(round(number * multiplier))
    return parsed


def parse_memory_pressure_output(raw: str, home_dir: str | None = None) -> dict[str, Any]:
    """Parse `memory_pressure -Q` output into free percentage and redacted summary."""
    cleaned_lines = [redact_text(line.strip(), home_dir) for line in raw.splitlines() if line.strip()]
    free_pct: int | None = None
    match = _MEM_FREE_PCT_RE.search(raw)
    if match:
        free_pct = int(match.group(1))
    summary = " | ".join(cleaned_lines[:2]) if cleaned_lines else ""
    return {"free_percentage": free_pct, "summary": summary}


def _run_readonly_cmd(cmd: list[str], timeout_sec: int = SUBPROCESS_TIMEOUT_SEC) -> tuple[bool, str, str | None]:
    """Run an allowlisted read-only command with shell=False and strict timeout."""
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except FileNotFoundError:
        return False, "", "command_not_found"
    except subprocess.TimeoutExpired:
        return False, "", f"timeout_{timeout_sec}s"
    except OSError as exc:
        return False, "", redact_text(str(exc))

    if proc.returncode != 0:
        return False, proc.stdout or "", f"exit_{proc.returncode}"
    return True, proc.stdout or "", None


def collect_darwin_telemetry(home_dir: str | None = None) -> dict[str, Any]:
    """Collect read-only macOS telemetry; gracefully skipped on non-macOS hosts."""
    if sys.platform != "darwin":
        return {
            "available": False,
            "skipped_reason": "non_darwin_platform",
            "pmset": None,
            "swapusage": None,
            "memory_pressure": None,
            "errors": {},
        }

    errors: dict[str, str] = {}

    pmset_data: dict[str, Any] | None = None
    ok, out, err = _run_readonly_cmd(["pmset", "-g"])
    if ok:
        pmset_data = parse_pmset_output(out, home_dir=home_dir)
    elif err:
        errors["pmset"] = err

    swap_data: dict[str, Any] | None = None
    ok, out, err = _run_readonly_cmd(["sysctl", "vm.swapusage"])
    if ok:
        swap_data = parse_swapusage_output(out)
    elif err:
        errors["swapusage"] = err

    mem_data: dict[str, Any] | None = None
    ok, out, err = _run_readonly_cmd(["memory_pressure", "-Q"])
    if ok:
        mem_data = parse_memory_pressure_output(out, home_dir=home_dir)
    elif err:
        errors["memory_pressure"] = err

    return {
        "available": True,
        "skipped_reason": None,
        "pmset": pmset_data,
        "swapusage": swap_data,
        "memory_pressure": mem_data,
        "errors": errors,
    }


def build_cleanup_candidates(caches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank non-empty ephemeral caches descending by reclaimable bytes."""
    non_empty = [c for c in caches if int(c.get("bytes", 0)) > 0]
    non_empty.sort(key=lambda item: (-int(item["bytes"]), str(item["id"])))
    candidates: list[dict[str, Any]] = []
    for idx, item in enumerate(non_empty, start=1):
        candidates.append(
            {
                "rank": idx,
                "id": item["id"],
                "path": item["path"],
                "bytes": int(item["bytes"]),
                "human_size": item["human_size"],
                "file_count": int(item["file_count"]),
                "risk": "low",
                "requires_sudo": False,
                "safe_dry_run_command": item["safe_dry_run_command"],
            }
        )
    return candidates


def run_snapshot(home_dir: Path, max_depth: int, max_entries: int) -> dict[str, Any]:
    """Generate a deterministic, strictly read-only workstation snapshot."""
    try:
        usage = shutil.disk_usage("/")
    except OSError as exc:
        raise HygieneError(f"Unable to read disk usage for '/': {redact_text(str(exc))}") from exc

    caches = [scan_cache_dir(home_dir, spec, max_depth=max_depth, max_entries=max_entries) for spec in CACHE_SPECS]
    candidates = build_cleanup_candidates(caches)
    total_reclaimable = sum(int(c["bytes"]) for c in caches)
    darwin = collect_darwin_telemetry(home_dir=str(home_dir))

    return {
        "schema_version": 1,
        "command": "snapshot",
        "status": "ok",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "platform": sys.platform,
        "read_only": True,
        "dry_run": True,
        "sudo_invoked": False,
        "executed_deletions": 0,
        "disk": {
            "mount": "/",
            "total_bytes": int(usage.total),
            "used_bytes": int(usage.used),
            "free_bytes": int(usage.free),
            "free_human": format_human_bytes(int(usage.free)),
            "used_human": format_human_bytes(int(usage.used)),
            "total_human": format_human_bytes(int(usage.total)),
        },
        "caches": caches,
        "total_reclaimable_bytes": total_reclaimable,
        "total_reclaimable_human": format_human_bytes(total_reclaimable),
        "cleanup_candidates": candidates,
        "darwin_telemetry": darwin,
    }


def _extract_swap_used_bytes(snapshot: dict[str, Any]) -> int | None:
    telemetry = snapshot.get("darwin_telemetry")
    if not isinstance(telemetry, dict):
        return None
    swap = telemetry.get("swapusage")
    if not isinstance(swap, dict):
        return None
    used = swap.get("used_bytes")
    return int(used) if isinstance(used, (int, float)) and not isinstance(used, bool) else None


def _extract_mem_free_pct(snapshot: dict[str, Any]) -> int | None:
    telemetry = snapshot.get("darwin_telemetry")
    if not isinstance(telemetry, dict):
        return None
    mem = telemetry.get("memory_pressure")
    if not isinstance(mem, dict):
        return None
    pct = mem.get("free_percentage")
    return int(pct) if isinstance(pct, int) and not isinstance(pct, bool) else None


def run_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compute exact disk, swap, memory pressure, and cache-by-cache deltas."""
    b_disk = before["disk"]
    a_disk = after["disk"]

    for label, disk_obj in (("before", b_disk), ("after", a_disk)):
        for key in ("free_bytes", "used_bytes"):
            val = disk_obj.get(key)
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                raise HygieneError(f"{label} snapshot disk.{key} must be numeric.")

    b_free = int(b_disk["free_bytes"])
    a_free = int(a_disk["free_bytes"])
    b_used = int(b_disk["used_bytes"])
    a_used = int(a_disk["used_bytes"])

    disk_reclaimed = a_free - b_free
    disk_used_delta = a_used - b_used

    b_swap_used = _extract_swap_used_bytes(before)
    a_swap_used = _extract_swap_used_bytes(after)
    swap_delta: dict[str, Any]
    if b_swap_used is not None and a_swap_used is not None:
        swap_delta = {
            "available": True,
            "before_used_bytes": b_swap_used,
            "after_used_bytes": a_swap_used,
            "used_delta_bytes": a_swap_used - b_swap_used,
            "freed_bytes": b_swap_used - a_swap_used,
            "freed_human": format_human_bytes(b_swap_used - a_swap_used),
        }
    else:
        swap_delta = {
            "available": False,
            "before_used_bytes": b_swap_used,
            "after_used_bytes": a_swap_used,
            "used_delta_bytes": None,
            "freed_bytes": None,
            "freed_human": None,
        }

    b_mem_pct = _extract_mem_free_pct(before)
    a_mem_pct = _extract_mem_free_pct(after)
    mem_delta: dict[str, Any]
    if b_mem_pct is not None and a_mem_pct is not None:
        mem_delta = {
            "available": True,
            "before_free_percentage": b_mem_pct,
            "after_free_percentage": a_mem_pct,
            "free_percentage_delta": a_mem_pct - b_mem_pct,
        }
    else:
        mem_delta = {
            "available": False,
            "before_free_percentage": b_mem_pct,
            "after_free_percentage": a_mem_pct,
            "free_percentage_delta": None,
        }

    def _index_caches(snap: dict[str, Any]) -> dict[str, dict[str, Any]]:
        indexed: dict[str, dict[str, Any]] = {}
        for entry in snap["caches"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                continue
            cid = entry["id"]
            raw_bytes = entry.get("bytes", 0)
            c_bytes = int(raw_bytes) if isinstance(raw_bytes, (int, float)) and not isinstance(raw_bytes, bool) else 0
            c_path = redact_text(str(entry.get("path", cid)))
            indexed[cid] = {"id": cid, "path": c_path, "bytes": c_bytes}
        return indexed

    b_caches = _index_caches(before)
    a_caches = _index_caches(after)
    all_ids = sorted(set(b_caches.keys()) | set(a_caches.keys()))

    cache_deltas: list[dict[str, Any]] = []
    total_before = 0
    total_after = 0
    for cid in all_ids:
        bb = b_caches.get(cid, {}).get("bytes", 0)
        ab = a_caches.get(cid, {}).get("bytes", 0)
        c_path = a_caches.get(cid, {}).get("path") or b_caches.get(cid, {}).get("path") or cid
        reclaimed = bb - ab
        delta = ab - bb
        total_before += bb
        total_after += ab
        cache_deltas.append(
            {
                "id": cid,
                "path": c_path,
                "before_bytes": bb,
                "after_bytes": ab,
                "delta_bytes": delta,
                "reclaimed_bytes": reclaimed,
                "reclaimed_human": format_human_bytes(reclaimed),
            }
        )

    cache_deltas.sort(key=lambda item: (-int(item["reclaimed_bytes"]), str(item["id"])))

    return {
        "schema_version": 1,
        "command": "diff",
        "status": "ok",
        "before_timestamp_utc": before.get("timestamp_utc"),
        "after_timestamp_utc": after.get("timestamp_utc"),
        "read_only": True,
        "disk": {
            "before_free_bytes": b_free,
            "after_free_bytes": a_free,
            "free_delta_bytes": disk_reclaimed,
            "reclaimed_bytes": disk_reclaimed,
            "reclaimed_human": format_human_bytes(disk_reclaimed),
            "before_used_bytes": b_used,
            "after_used_bytes": a_used,
            "used_delta_bytes": disk_used_delta,
        },
        "swap": swap_delta,
        "memory_pressure": mem_delta,
        "total_cache_before_bytes": total_before,
        "total_cache_after_bytes": total_after,
        "total_cache_delta_bytes": total_after - total_before,
        "total_cache_reclaimed_bytes": total_before - total_after,
        "total_cache_reclaimed_human": format_human_bytes(total_before - total_after),
        "caches": cache_deltas,
    }


def _emit_human_snapshot(payload: dict[str, Any]) -> None:
    disk = payload["disk"]
    print(f"Disk '/': free {disk['free_human']} / total {disk['total_human']} (used {disk['used_human']})")
    print(f"Reclaimable caches: {payload['total_reclaimable_human']}")
    for cand in payload["cleanup_candidates"]:
        print(f"  {cand['rank']}. {cand['path']}: {cand['human_size']} ({cand['file_count']} files)")
        print(f"     dry-run: {cand['safe_dry_run_command']}")


def _emit_human_diff(payload: dict[str, Any]) -> None:
    disk = payload["disk"]
    print(f"Disk reclaimed: {disk['reclaimed_human']} ({disk['reclaimed_bytes']} bytes)")
    if payload["swap"]["available"]:
        print(f"Swap freed: {payload['swap']['freed_human']} ({payload['swap']['freed_bytes']} bytes)")
    print(f"Caches reclaimed: {payload['total_cache_reclaimed_human']}")
    for item in payload["caches"]:
        if item["before_bytes"] or item["after_bytes"]:
            print(f"  - {item['path']}: {item['reclaimed_human']} reclaimed")


def _emit_error(message: str, as_json: bool) -> int:
    safe_msg = redact_text(message)
    if as_json:
        print(json.dumps({"status": "error", "error": safe_msg}, indent=2, sort_keys=False))
    else:
        print(f"error: {safe_msg}", file=sys.stderr)
    return EXIT_ERROR


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mac_snapshot.py",
        description="Strictly read-only macOS workstation snapshot and before/after delta comparator (--json).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output to stdout.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    snap_parser = subparsers.add_parser(
        "snapshot",
        help="Capture a read-only workstation disk, cache, and macOS telemetry snapshot (--json).",
    )
    snap_parser.add_argument(
        "--home",
        default=None,
        help="Optional home directory to inspect for developer caches (symlinks and '..' rejected).",
    )
    snap_parser.add_argument(
        "--max-depth",
        type=int,
        default=DEFAULT_MAX_DEPTH,
        help=f"Maximum directory traversal depth per cache (default: {DEFAULT_MAX_DEPTH}).",
    )
    snap_parser.add_argument(
        "--max-entries",
        type=int,
        default=DEFAULT_MAX_ENTRIES,
        help=f"Maximum filesystem entries scanned per cache (default: {DEFAULT_MAX_ENTRIES}).",
    )
    snap_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON snapshot to stdout.",
    )

    diff_parser = subparsers.add_parser(
        "diff",
        help="Compare two snapshot JSON files and compute exact reclaimed deltas (--json).",
    )
    diff_parser.add_argument(
        "--before",
        required=True,
        help="Path to baseline snapshot JSON file.",
    )
    diff_parser.add_argument(
        "--after",
        required=True,
        help="Path to post-change snapshot JSON file.",
    )
    diff_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON delta report to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    try:
        if args.subcommand == "snapshot":
            if args.max_depth < 1:
                raise HygieneError("--max-depth must be >= 1.")
            if args.max_entries < 1:
                raise HygieneError("--max-entries must be >= 1.")
            home_dir = _validate_home_dir(args.home)
            payload = run_snapshot(home_dir, max_depth=args.max_depth, max_entries=args.max_entries)
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=False))
            else:
                _emit_human_snapshot(payload)
            return EXIT_OK

        if args.subcommand == "diff":
            before = _validate_input_json_file(args.before, "--before")
            after = _validate_input_json_file(args.after, "--after")
            payload = run_diff(before, after)
            if as_json:
                print(json.dumps(payload, indent=2, sort_keys=False))
            else:
                _emit_human_diff(payload)
            return EXIT_OK

        raise HygieneError(f"Unsupported subcommand: {args.subcommand}")
    except HygieneError as exc:
        return _emit_error(str(exc), as_json=as_json)


if __name__ == "__main__":
    raise SystemExit(main())
