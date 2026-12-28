"""Atomic materializer, ownership ledger, snapshot, and rollback for pobbot-atoms."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tarfile
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import CODE_CHECK_FAILED, CODE_OK, CODE_UNMANAGED_COLLISION
from .checker import SKIP_DIRNAMES, SKIP_FILENAMES, run_check
from .manifest import (
    MANAGED_CATEGORIES,
    HostConfig,
    is_within_dir,
    load_merged_manifest,
    render_placeholders,
    resolve_asset_root,
)

LEDGER_FILENAME = ".atoms-managed.json"
PROTECTED_TOP_ENTRIES = frozenset({"plugins", "config.json", "mcp_config.json", "hooks.json"})
KNOWN_LEDGER_KEYS = frozenset({"schema_version", "managed_files", "updated_at"})
MASS_PRUNE_THRESHOLD = 0.20
MAX_SNAPSHOT_MEMBERS = 5000
MAX_SNAPSHOT_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB per file
MAX_SNAPSHOT_TOTAL_BYTES = 100 * 1024 * 1024  # 100 MiB total


@dataclass
class MaterializeResult:
    """Result envelope for apply, snapshot, and rollback operations."""

    ok: bool
    code: str
    data: dict[str, Any] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)

    def to_envelope(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "data": self.data,
            "findings": self.findings,
        }


def _make_finding(
    severity: str,
    rule: str,
    path: str,
    message: str,
    fix: str,
    line: int = 1,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "rule": rule,
        "path": path,
        "line": line,
        "message": message,
        "fix": fix,
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(dest: Path, data: bytes, mode: int | None = None) -> None:
    """Atomically write bytes to dest using temp file + fsync + os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".pob-atoms-", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def validate_target_path(target_gemini_dir: Path, rel_path: str) -> Path:
    """Validate that rel_path stays strictly inside target_gemini_dir/{agents,skills,rules}
    and does not traverse symlinks or protected paths.
    """
    norm = rel_path.replace("\\", "/")
    if not norm or norm.startswith("/") or "\x00" in norm:
        raise ValueError(f"Invalid target relative path: {rel_path!r}")

    parts = Path(norm).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Path traversal segment rejected: {rel_path!r}")

    category = parts[0]
    if category in PROTECTED_TOP_ENTRIES or category not in MANAGED_CATEGORIES:
        raise ValueError(
            f"Target path '{rel_path}' is outside managed categories {MANAGED_CATEGORIES}"
        )

    if len(parts) < 2:
        raise ValueError(f"Target path '{rel_path}' must reference a file inside '{category}/'")

    target_root = target_gemini_dir.resolve(strict=False)
    category_root = (target_root / category).resolve(strict=False)

    # Check every existing intermediate component is not a symlink
    cursor = target_gemini_dir
    for part in parts[:-1]:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(
                f"Unmanaged symlink component '{cursor}' rejected while resolving '{rel_path}'"
            )

    dest = target_gemini_dir.joinpath(*parts)
    # Verify resolved parent stays strictly inside category_root without following a leaf symlink;
    # leaf symlinks are rejected downstream as E_UNMANAGED_COLLISION.
    if not is_within_dir(dest.parent, category_root):
        raise ValueError(
            f"Resolved target parent '{dest.parent}' escapes managed category root '{category_root}'"
        )
    if not dest.is_symlink() and not is_within_dir(dest, category_root):
        raise ValueError(
            f"Resolved target path '{dest}' escapes managed category root '{category_root}'"
        )
    return dest


def _load_ledger(ledger_path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Load .atoms-managed.json returning (managed_files, unknown_top_level_keys)."""
    if not ledger_path.exists():
        return {}, {}
    if ledger_path.is_symlink():
        raise ValueError(f"Ledger file '{ledger_path}' must not be a symlink")

    raw = json.loads(ledger_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Ledger file '{ledger_path}' must be a JSON object")

    unknown_keys = {k: v for k, v in raw.items() if k not in KNOWN_LEDGER_KEYS}
    managed_raw = raw.get("managed_files", {})
    managed_files: dict[str, dict[str, Any]] = {}
    if isinstance(managed_raw, dict):
        for k, v in managed_raw.items():
            if isinstance(v, dict):
                managed_files[str(k)] = dict(v)
    return managed_files, unknown_keys


def _collect_desired_files(
    config: HostConfig,
    exclude_skills: set[str],
) -> dict[str, tuple[bytes, int, str]]:
    """Collect and render desired managed files from core + optional overlay.

    Returns mapping: rel_posix_path -> (rendered_bytes, file_mode, source_label).
    """
    desired: dict[str, tuple[bytes, int, str]] = {}

    sources: list[tuple[Path, str]] = [(config.core_repo, "core")]
    if config.overlay_repo is not None:
        sources.append((config.overlay_repo, "overlay"))

    for repo_root, source_label in sources:
        repo_resolved = repo_root.resolve()
        asset_root = resolve_asset_root(repo_root)

        for category in MANAGED_CATEGORIES:
            cat_dir = asset_root / category
            if not cat_dir.is_dir() or cat_dir.is_symlink():
                continue

            for dirpath, dirnames, filenames in os.walk(cat_dir, followlinks=False):
                current = Path(dirpath)
                kept_dirs: list[str] = []
                for dname in sorted(dirnames):
                    if dname in SKIP_DIRNAMES:
                        continue
                    dpath = current / dname
                    if dpath.is_symlink():
                        if not is_within_dir(dpath, repo_resolved):
                            raise ValueError(f"Symlink escapes repository: {dpath}")
                        continue
                    # Respect host_exclude_skills at skills/<skill_name> level
                    if category == "skills" and current == cat_dir and dname in exclude_skills:
                        continue
                    kept_dirs.append(dname)
                dirnames[:] = kept_dirs

                for fname in sorted(filenames):
                    if fname in SKIP_FILENAMES or fname.endswith(".pyc"):
                        continue
                    fpath = current / fname
                    if fpath.is_symlink():
                        if not is_within_dir(fpath, repo_resolved):
                            raise ValueError(f"Symlink escapes repository: {fpath}")
                        if not fpath.exists():
                            continue

                    if not fpath.is_file():
                        continue

                    rel_posix = fpath.relative_to(asset_root).as_posix()
                    # Also handle single-file skill exclusions if any
                    if category == "skills":
                        rel_parts = Path(rel_posix).parts
                        if len(rel_parts) >= 2 and rel_parts[1] in exclude_skills:
                            continue

                    raw_bytes = fpath.read_bytes()
                    rendered = render_placeholders(raw_bytes, config.variables)
                    st_mode = stat.S_IMODE(fpath.stat().st_mode)
                    # Preserve execute bit if set, else standard 0o644
                    target_mode = 0o755 if (st_mode & 0o111) else 0o644
                    desired[rel_posix] = (rendered, target_mode, source_label)

    return desired


def _cleanup_empty_dirs(start_dir: Path, stop_root: Path) -> None:
    """Remove empty parent directories strictly below stop_root."""
    stop_resolved = stop_root.resolve(strict=False)
    cur = start_dir
    while True:
        cur_resolved = cur.resolve(strict=False)
        if cur_resolved == stop_resolved or not is_within_dir(cur_resolved, stop_resolved):
            break
        if cur.is_symlink() or not cur.is_dir():
            break
        try:
            next(cur.iterdir())
            break  # Not empty
        except StopIteration:
            try:
                cur.rmdir()
            except OSError:
                break
        cur = cur.parent


def create_snapshot(
    target_gemini_dir: Path,
    backup_dir: Path,
) -> MaterializeResult:
    """Create a timestamped .tar.gz snapshot of {agents,skills,rules} and ledger."""
    if not target_gemini_dir.is_dir():
        return MaterializeResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="snapshot-missing-target",
                    path=str(target_gemini_dir),
                    message=f"Target Gemini directory does not exist: {target_gemini_dir}",
                    fix="Ensure target_gemini_dir exists before creating a snapshot.",
                )
            ],
        )

    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    short_id = uuid.uuid4().hex[:6]
    archive_path = backup_dir / f"pob-atoms-snapshot-{ts}-{short_id}.tar.gz"
    tmp_archive = backup_dir / f".tmp-snapshot-{ts}-{short_id}.tar.gz"

    file_count = 0
    try:
        with tarfile.open(tmp_archive, "w:gz") as tf:
            for category in MANAGED_CATEGORIES:
                cat_dir = target_gemini_dir / category
                if not cat_dir.is_dir() or cat_dir.is_symlink():
                    continue
                for dirpath, dirnames, filenames in os.walk(cat_dir, followlinks=False):
                    current = Path(dirpath)
                    dirnames[:] = [
                        d
                        for d in sorted(dirnames)
                        if d not in SKIP_DIRNAMES and not (current / d).is_symlink()
                    ]
                    for fname in sorted(filenames):
                        fpath = current / fname
                        if fpath.is_symlink() or not fpath.is_file():
                            continue
                        arcname = fpath.relative_to(target_gemini_dir).as_posix()
                        tf.add(fpath, arcname=arcname, recursive=False)
                        file_count += 1

            ledger_path = target_gemini_dir / LEDGER_FILENAME
            if ledger_path.is_file() and not ledger_path.is_symlink():
                tf.add(ledger_path, arcname=LEDGER_FILENAME, recursive=False)
                file_count += 1

        os.chmod(tmp_archive, 0o600)
        os.replace(tmp_archive, archive_path)
    except BaseException:
        tmp_archive.unlink(missing_ok=True)
        raise

    return MaterializeResult(
        ok=True,
        code=CODE_OK,
        data={
            "backup_path": str(archive_path),
            "file_count": file_count,
            "bytes": archive_path.stat().st_size,
        },
        findings=[],
    )


def restore_snapshot(
    backup_path: Path,
    target_gemini_dir: Path,
    max_members: int = MAX_SNAPSHOT_MEMBERS,
    max_file_bytes: int = MAX_SNAPSHOT_FILE_BYTES,
    max_total_bytes: int = MAX_SNAPSHOT_TOTAL_BYTES,
) -> MaterializeResult:
    """Safely validate (with member/size caps) and restore a .tar.gz snapshot into target_gemini_dir."""
    if not backup_path.is_file():
        return MaterializeResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="rollback-missing-backup",
                    path=str(backup_path),
                    message=f"Snapshot archive does not exist: {backup_path}",
                    fix="Provide a valid snapshot .tar.gz file created by 'pob-atoms snapshot'.",
                )
            ],
        )

    target_gemini_dir.mkdir(parents=True, exist_ok=True)
    target_resolved = target_gemini_dir.resolve()

    allowed_roots = set(MANAGED_CATEGORIES) | {LEDGER_FILENAME}
    members_to_extract: list[tuple[tarfile.TarInfo, str]] = []

    try:
        with tarfile.open(backup_path, "r:gz") as tf:
            members = tf.getmembers()
            if len(members) > max_members:
                return MaterializeResult(
                    ok=False,
                    code=CODE_CHECK_FAILED,
                    findings=[
                        _make_finding(
                            severity="ERROR",
                            rule="rollback-archive-limit-exceeded",
                            path=str(backup_path),
                            message=(
                                f"Snapshot archive contains {len(members)} members "
                                f"(exceeds cap of {max_members})."
                            ),
                            fix="Reject oversized/untrusted archive.",
                        )
                    ],
                )
            declared_total_bytes = 0
            for member in members:
                raw_name = member.name.replace("\\", "/")
                while raw_name.startswith("./"):
                    raw_name = raw_name[2:]
                if not raw_name:
                    continue
                if member.name.startswith("/") or "\x00" in raw_name:
                    return MaterializeResult(
                        ok=False,
                        code=CODE_CHECK_FAILED,
                        findings=[
                            _make_finding(
                                severity="ERROR",
                                rule="rollback-unsafe-archive",
                                path=member.name,
                                message=f"Unsafe absolute path in snapshot archive: {member.name!r}",
                                fix="Reject untrusted archive and restore from a verified snapshot.",
                            )
                        ],
                    )
                parts = Path(raw_name).parts
                if any(p in ("", ".", "..") for p in parts) or parts[0] not in allowed_roots:
                    return MaterializeResult(
                        ok=False,
                        code=CODE_CHECK_FAILED,
                        findings=[
                            _make_finding(
                                severity="ERROR",
                                rule="rollback-unsafe-archive",
                                path=raw_name,
                                message=(
                                    f"Archive member '{raw_name}' escapes managed scope "
                                    "{agents, skills, rules, .atoms-managed.json}."
                                ),
                                fix="Only archives containing managed categories can be restored.",
                            )
                        ],
                    )
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    return MaterializeResult(
                        ok=False,
                        code=CODE_CHECK_FAILED,
                        findings=[
                            _make_finding(
                                severity="ERROR",
                                rule="rollback-unsafe-archive",
                                path=raw_name,
                                message=f"Disallowed link/special file in archive: {raw_name!r}",
                                fix="Snapshots must contain regular files and directories only.",
                            )
                        ],
                    )
                dest_check = target_resolved.joinpath(*parts)
                if not is_within_dir(dest_check, target_resolved):
                    return MaterializeResult(
                        ok=False,
                        code=CODE_CHECK_FAILED,
                        findings=[
                            _make_finding(
                                severity="ERROR",
                                rule="rollback-unsafe-archive",
                                path=raw_name,
                                message=f"Archive member '{raw_name}' resolves outside target directory.",
                                fix="Reject archive with path traversal.",
                            )
                        ],
                    )
                if member.isfile():
                    if member.size < 0 or member.size > max_file_bytes:
                        return MaterializeResult(
                            ok=False,
                            code=CODE_CHECK_FAILED,
                            findings=[
                                _make_finding(
                                    severity="ERROR",
                                    rule="rollback-archive-limit-exceeded",
                                    path=raw_name,
                                    message=(
                                        f"Archive member '{raw_name}' size {member.size} B "
                                        f"exceeds per-file cap ({max_file_bytes} B)."
                                    ),
                                    fix="Reject oversized/untrusted archive.",
                                )
                            ],
                        )
                    declared_total_bytes += member.size
                    if declared_total_bytes > max_total_bytes:
                        return MaterializeResult(
                            ok=False,
                            code=CODE_CHECK_FAILED,
                            findings=[
                                _make_finding(
                                    severity="ERROR",
                                    rule="rollback-archive-limit-exceeded",
                                    path=raw_name,
                                    message=(
                                        f"Archive total size exceeds cap ({max_total_bytes} B)."
                                    ),
                                    fix="Reject oversized/untrusted archive.",
                                )
                            ],
                        )
                    members_to_extract.append((member, raw_name))

            # Extract into staging directory first, then swap cleanly
            staging_dir = Path(
                tempfile.mkdtemp(prefix=".pob-atoms-rollback-", dir=str(target_gemini_dir))
            )
            try:
                restored_files: list[str] = []
                extracted_total_bytes = 0
                for member, rel_name in members_to_extract:
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        continue
                    data = extracted.read(max_file_bytes + 1)
                    if len(data) > max_file_bytes:
                        return MaterializeResult(
                            ok=False,
                            code=CODE_CHECK_FAILED,
                            findings=[
                                _make_finding(
                                    severity="ERROR",
                                    rule="rollback-archive-limit-exceeded",
                                    path=rel_name,
                                    message=(
                                        f"Extracted bytes for '{rel_name}' exceed per-file cap "
                                        f"({max_file_bytes} B)."
                                    ),
                                    fix="Reject oversized/corrupted archive.",
                                )
                            ],
                        )
                    extracted_total_bytes += len(data)
                    if extracted_total_bytes > max_total_bytes:
                        return MaterializeResult(
                            ok=False,
                            code=CODE_CHECK_FAILED,
                            findings=[
                                _make_finding(
                                    severity="ERROR",
                                    rule="rollback-archive-limit-exceeded",
                                    path=rel_name,
                                    message=(
                                        f"Total extracted bytes exceed cap ({max_total_bytes} B)."
                                    ),
                                    fix="Reject oversized/corrupted archive.",
                                )
                            ],
                        )
                    dest_stage = staging_dir / rel_name
                    dest_stage.parent.mkdir(parents=True, exist_ok=True)
                    dest_stage.write_bytes(data)
                    mode = stat.S_IMODE(member.mode) if member.mode else 0o644
                    os.chmod(dest_stage, 0o755 if (mode & 0o111) else 0o644)
                    restored_files.append(rel_name)

                # Replace managed categories without touching plugins/, config.json, etc.
                for category in MANAGED_CATEGORIES:
                    live_cat = target_gemini_dir / category
                    staged_cat = staging_dir / category
                    if live_cat.is_symlink():
                        return MaterializeResult(
                            ok=False,
                            code=CODE_UNMANAGED_COLLISION,
                            findings=[
                                _make_finding(
                                    severity="ERROR",
                                    rule="rollback-unmanaged-symlink",
                                    path=category,
                                    message=f"Refusing to touch unmanaged symlink '{live_cat}'.",
                                    fix="Remove or resolve the unmanaged symlink manually before rollback.",
                                )
                            ],
                        )
                    if live_cat.exists():
                        shutil.rmtree(live_cat)
                    if staged_cat.exists():
                        shutil.move(str(staged_cat), str(live_cat))
                    else:
                        live_cat.mkdir(parents=True, exist_ok=True)

                staged_ledger = staging_dir / LEDGER_FILENAME
                live_ledger = target_gemini_dir / LEDGER_FILENAME
                if staged_ledger.is_file():
                    os.replace(staged_ledger, live_ledger)
                elif live_ledger.is_file() and not live_ledger.is_symlink():
                    live_ledger.unlink()
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)
    except tarfile.TarError as exc:
        return MaterializeResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="rollback-corrupt-archive",
                    path=str(backup_path),
                    message=f"Failed to read snapshot archive: {exc}",
                    fix="Verify the snapshot file is a valid .tar.gz archive.",
                )
            ],
        )

    return MaterializeResult(
        ok=True,
        code=CODE_OK,
        data={
            "backup_path": str(backup_path),
            "restored_count": len(restored_files),
            "reload_hint": (
                "Rollback completed; start a new session or reload Antigravity to pick up changes."
            ),
        },
        findings=[],
    )


def apply_fleet(
    config: HostConfig,
    dry_run: bool = False,
    adopt: bool = False,
    allow_mass_prune: bool = False,
) -> MaterializeResult:
    """Check, merge, render, and atomically materialize managed assets into target_gemini_dir."""
    if config.target_gemini_dir is None:
        return MaterializeResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="apply-missing-target",
                    path="config",
                    message="Host config is missing 'target_gemini_dir'.",
                    fix="Set 'target_gemini_dir' in your host config JSON.",
                )
            ],
        )

    # Step 1: Run static check gate FIRST (abort on any ERROR)
    check_res = run_check(
        core_dir=config.core_repo,
        overlay_dir=config.overlay_repo,
        strict_oss=False,
    )
    if not check_res.ok:
        return MaterializeResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            data={"check": check_res.data},
            findings=check_res.findings,
        )

    manifest = load_merged_manifest(config.core_repo, config.overlay_repo)
    exclude_skills = set(manifest.host_exclude_skills.get(config.host_id, []))

    # Step 2: Collect merged + rendered desired files
    try:
        desired = _collect_desired_files(config, exclude_skills=exclude_skills)
    except ValueError as exc:
        return MaterializeResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="materializer-collect-error",
                    path=str(config.core_repo),
                    message=str(exc),
                    fix="Remove escaping symlinks or invalid paths in fleet repositories.",
                )
            ],
        )

    target_dir = config.target_gemini_dir
    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)

    ledger_path = target_dir / LEDGER_FILENAME
    try:
        prev_managed, unknown_ledger_keys = _load_ledger(ledger_path)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        return MaterializeResult(
            ok=False,
            code=CODE_CHECK_FAILED,
            findings=[
                _make_finding(
                    severity="ERROR",
                    rule="materializer-invalid-ledger",
                    path=LEDGER_FILENAME,
                    message=f"Failed to read ownership ledger: {exc}",
                    fix="Repair or restore .atoms-managed.json from a snapshot before applying.",
                )
            ],
        )

    # Step 3: Validate containment & detect unmanaged collisions BEFORE writing anything
    validated_dests: dict[str, Path] = {}
    collision_findings: list[dict[str, Any]] = []
    adopted: list[str] = []

    for rel_path in sorted(desired.keys()):
        try:
            dest = validate_target_path(target_dir, rel_path)
        except ValueError as exc:
            return MaterializeResult(
                ok=False,
                code=CODE_CHECK_FAILED,
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="materializer-path-traversal",
                        path=rel_path,
                        message=str(exc),
                        fix="Ensure all target paths resolve strictly inside managed subdirectories.",
                    )
                ],
            )
        validated_dests[rel_path] = dest

        if dest.is_symlink():
            collision_findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="materializer-unmanaged-symlink",
                    path=rel_path,
                    message=f"Target '{rel_path}' is an unmanaged symlink; refusing to modify.",
                    fix="Manually remove or replace the symlink before running 'pob-atoms apply'.",
                )
            )
            continue

        if dest.exists() and rel_path not in prev_managed:
            if not adopt:
                collision_findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="materializer-unmanaged-collision",
                        path=rel_path,
                        message=(
                            f"Existing unmanaged file '{rel_path}' would be overwritten "
                            "without --adopt."
                        ),
                        fix=(
                            "Back up/remove the file or re-run 'pob-atoms apply --adopt' to "
                            "bring existing files under fleet ownership."
                        ),
                    )
                )
            else:
                adopted.append(rel_path)

    if collision_findings:
        return MaterializeResult(
            ok=False,
            code=CODE_UNMANAGED_COLLISION,
            data={"dry_run": dry_run, "collisions": len(collision_findings)},
            findings=collision_findings,
        )

    # Step 4: Compute prune set & > 20% mass-prune circuit breaker BEFORE any mutation
    to_prune = sorted(set(prev_managed.keys()) - set(desired.keys()))
    if prev_managed and to_prune:
        prune_ratio = len(to_prune) / len(prev_managed)
        if prune_ratio > MASS_PRUNE_THRESHOLD and not allow_mass_prune:
            pct = round(prune_ratio * 100.0, 1)
            return MaterializeResult(
                ok=False,
                code=CODE_CHECK_FAILED,
                data={
                    "dry_run": dry_run,
                    "prune_count": len(to_prune),
                    "managed_count": len(prev_managed),
                    "prune_percent": pct,
                },
                findings=[
                    _make_finding(
                        severity="ERROR",
                        rule="materializer-mass-prune-blocked",
                        path=LEDGER_FILENAME,
                        message=(
                            f"Mass-prune circuit breaker triggered: {len(to_prune)} of "
                            f"{len(prev_managed)} managed files ({pct}%) would be deleted "
                            "(threshold: > 20%)."
                        ),
                        fix=(
                            "Verify core/overlay repos are intact, or pass --allow-mass-prune "
                            "if bulk removal is intentional."
                        ),
                    )
                ],
            )

    # Step 5: Write changed files (skip identical SHA-256 for zero mtime churn)
    written: list[str] = []
    skipped: list[str] = []
    new_managed: dict[str, dict[str, Any]] = {}

    for rel_path in sorted(desired.keys()):
        content_bytes, target_mode, source_label = desired[rel_path]
        desired_sha = _sha256_bytes(content_bytes)
        dest = validated_dests[rel_path]

        unchanged = False
        if dest.is_file() and not dest.is_symlink():
            existing_sha = _sha256_bytes(dest.read_bytes())
            if existing_sha == desired_sha:
                unchanged = True

        if unchanged:
            skipped.append(rel_path)
        else:
            if not dry_run:
                _atomic_write_bytes(dest, content_bytes, mode=target_mode)
            written.append(rel_path)

        new_managed[rel_path] = {
            "sha256": desired_sha,
            "source": source_label,
        }

    # Step 6: Prune removed managed entries LAST
    pruned: list[str] = []
    for rel_path in to_prune:
        try:
            dest = validate_target_path(target_dir, rel_path)
        except ValueError:
            continue
        if dest.is_symlink():
            # Never unlink unmanaged symlinks
            continue
        if dest.is_file():
            if not dry_run:
                dest.unlink()
                category_root = target_dir / Path(rel_path).parts[0]
                _cleanup_empty_dirs(dest.parent, category_root)
            pruned.append(rel_path)

    # Step 7: Update ownership ledger preserving unknown top-level keys (never leaked to --json)
    ledger_changed = (prev_managed != new_managed) or (not ledger_path.exists())
    if not dry_run and ledger_changed:
        ledger_payload: dict[str, Any] = dict(unknown_ledger_keys)
        ledger_payload["schema_version"] = 1
        ledger_payload["managed_files"] = new_managed
        ledger_payload["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        encoded = (json.dumps(ledger_payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(ledger_path, encoded, mode=0o644)

    changed = bool(written or pruned)
    reload_hint = (
        "Managed Antigravity assets changed; start a new session or reload Antigravity "
        "to pick up updates."
        if changed
        else None
    )

    return MaterializeResult(
        ok=True,
        code=CODE_OK,
        data={
            "dry_run": dry_run,
            "host_id": config.host_id,
            "written": written,
            "skipped": skipped,
            "adopted": adopted,
            "pruned": pruned,
            "total_managed": len(new_managed),
            "reload_hint": reload_hint,
        },
        findings=check_res.findings,
    )
