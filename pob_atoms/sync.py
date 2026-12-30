"""Open-source, zero-dependency 3-way subagent sync engine (YAML field-level + body diff3 + binary SHA-256)."""

from __future__ import annotations

import datetime as _dt
import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import (
    CODE_HOST_BUDGET_EXCEEDED,
    CODE_OK,
    CODE_SYNC_ADOPT_REQUIRED,
    CODE_SYNC_CONFLICT,
    CODE_SYNC_INVALID_INPUT,
    CODE_SYNC_IO_ERROR,
    CODE_SYNC_LOCKED,
    CODE_SYNC_PROMOTE_BLOCKED,
    CODE_SYNC_ROLLBACK_ERROR,
    CODE_SYNC_SYMLINK_REJECTED,
)
from .adapters.antigravity import check_agent_english_body, parse_agent_frontmatter
from .checker import (
    _default_deny_terms_path,
    _scan_invisible_unicode,
    _scan_strict_oss,
    _scan_text_safety,
    load_deny_terms,
)
from .indexer import VALID_9_PREFIXES
from .manifest import is_within_dir

if os.name == "nt":
    import msvcrt  # type: ignore[import-not-found]
else:
    import fcntl

STATE_SCHEMA_VERSION = 1
MAX_SNAPSHOT_RUNS = 5

POB_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "name_zh",
        "name_en",
        "description_zh",
        "description_en",
        "prefix",
        "layer",
        "pack",
        "shareable",
        "orthogonal_pairs",
        "pob_type",
        "pob_version",
    }
)

VALID_HOSTS: tuple[str, ...] = ("antigravity", "claude-code", "opencode", "codex")

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_FM_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")

BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pptx",
        ".ppt",
        ".xlsx",
        ".xls",
        ".docx",
        ".doc",
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".tiff",
        ".tif",
        ".sqlite",
        ".sqlite3",
        ".db",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".wasm",
        ".bin",
        ".exe",
        ".dmg",
        ".pkg",
        ".so",
        ".dylib",
        ".dll",
        ".mp3",
        ".mp4",
        ".m4a",
        ".wav",
        ".mov",
        ".avi",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".p12",
        ".pfx",
    }
)

PROMOTE_BLOCKED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pptx",
        ".ppt",
        ".xlsx",
        ".xls",
        ".docx",
        ".doc",
        ".pdf",
        ".sqlite",
        ".sqlite3",
        ".db",
        ".csv",
        ".env",
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".zip",
        ".tar",
        ".gz",
        ".7z",
        ".rar",
        ".exe",
        ".dmg",
        ".pkg",
    }
)

PROMOTE_ALLOWED_OSS_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".svg", ".webp"})
PROMOTE_MAX_IMAGE_BYTES = 1024 * 1024  # 1 MiB

SKIP_NAMES: frozenset[str] = frozenset(
    {".DS_Store", ".gitkeep", "__pycache__", "memory.md", "memory-archive"}
)


@dataclass(frozen=True)
class HostAdapter:
    """Target host AI directory layout and budget constraints."""

    name: str
    default_rel_home: tuple[str, ...]
    enforce_antigravity_gate: bool = False
    desc_warn_bytes: int = 160
    desc_max_bytes: int = 180
    total_budget_max_bytes: int = 28000

    def default_dir(self) -> Path:
        return Path.home().joinpath(*self.default_rel_home)


HOST_ADAPTERS: dict[str, HostAdapter] = {
    "antigravity": HostAdapter(
        name="antigravity",
        default_rel_home=(".gemini", "config", "agents"),
        enforce_antigravity_gate=True,
        desc_warn_bytes=160,
        desc_max_bytes=180,
        total_budget_max_bytes=28000,
    ),
    "claude-code": HostAdapter(
        name="claude-code",
        default_rel_home=(".claude", "agents"),
        enforce_antigravity_gate=False,
    ),
    "opencode": HostAdapter(
        name="opencode",
        default_rel_home=(".config", "opencode", "agents"),
        enforce_antigravity_gate=False,
    ),
    "codex": HostAdapter(
        name="codex",
        default_rel_home=(".codex", "agents"),
        enforce_antigravity_gate=False,
    ),
}


@dataclass
class SyncResult:
    """Standardized JSON envelope for all pob-atoms sync subcommands."""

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


class _SyncGateError(Exception):
    """Internal fail-closed error carrying machine-readable code and finding."""

    def __init__(self, code: str, rule: str, message: str, fix: str, path: str = "sync") -> None:
        super().__init__(message)
        self.code = code
        self.finding = _make_finding("ERROR", rule, path, 1, message, fix)


def _make_finding(
    severity: str,
    rule: str,
    path: str,
    line: int,
    message: str,
    fix: str,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "rule": rule,
        "rule_id": rule,
        "path": path,
        "file": path,
        "line": line,
        "message": message,
        "fix": fix,
        "suggested_fix": fix,
    }


def get_host_adapter(host: str) -> HostAdapter:
    if host not in HOST_ADAPTERS:
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-invalid-host",
            f"Unsupported host adapter '{host}'.",
            f"Use one of: {', '.join(VALID_HOSTS)}.",
        )
    return HOST_ADAPTERS[host]


def default_state_dir(adapter_name: str) -> Path:
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        base = Path(xdg_state).expanduser()
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".local" / "state"
    return base / "pob-atoms" / "host-sync" / adapter_name


def default_private_dir() -> Path:
    return Path.home() / ".local" / "share" / "pob-atoms" / "private"


def validate_slug(slug: str) -> str:
    if not isinstance(slug, str) or not _SLUG_RE.match(slug):
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-invalid-slug",
            f"Invalid atom slug {slug!r}.",
            "Use lowercase alphanumeric kebab/snake slug matching ^[a-z0-9][a-z0-9_-]{0,127}$.",
            path=str(slug),
        )
    return slug


def validate_rel_asset_path(rel_path: str) -> str:
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path:
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-invalid-asset-path",
            f"Invalid relative asset path {rel_path!r}.",
            "Provide a clean relative path without NUL bytes or '..' traversal.",
        )
    norm = rel_path.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-invalid-asset-path",
            f"Asset path must be relative, got {rel_path!r}.",
            "Pass a relative path inside the atom folder (e.g. 'assets/diagram.png').",
            path=rel_path,
        )
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-path-traversal",
            f"Path traversal segment rejected in asset path {rel_path!r}.",
            "Remove '..' segments from the asset path.",
            path=rel_path,
        )
    return "/".join(parts)


def _check_not_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise _SyncGateError(
            CODE_SYNC_SYMLINK_REJECTED,
            "sync-symlink-rejected",
            f"Symlink rejected at {label}: '{path.name}'.",
            "Replace symlinks with regular files or directories before running sync.",
            path=str(path),
        )


def _scan_dir_reject_symlinks(root: Path, label: str) -> None:
    _check_not_symlink(root, label)
    if not root.exists():
        return
    if not root.is_dir():
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-not-a-directory",
            f"Expected directory for {label}, found non-directory: '{root}'.",
            f"Pass a valid directory path for {label}.",
            path=str(root),
        )
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in SKIP_NAMES or dname == "_archive":
                continue
            dpath = cur / dname
            if dpath.is_symlink():
                rel = dpath.relative_to(root).as_posix()
                raise _SyncGateError(
                    CODE_SYNC_SYMLINK_REJECTED,
                    "sync-symlink-rejected",
                    f"Directory symlink rejected inside {label}: '{rel}'.",
                    "Remove symlinks inside managed sync directories.",
                    path=rel,
                )
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            if fname in SKIP_NAMES or fname.startswith(".tmp-pob-sync-"):
                continue
            fpath = cur / fname
            if fpath.is_symlink():
                rel = fpath.relative_to(root).as_posix()
                raise _SyncGateError(
                    CODE_SYNC_SYMLINK_REJECTED,
                    "sync-symlink-rejected",
                    f"File symlink rejected inside {label}: '{rel}'.",
                    "Replace symlinks with regular files inside managed sync directories.",
                    path=rel,
                )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_binary_file(path: Path, raw: bytes | None = None) -> bool:
    if path.suffix.lower() in BINARY_EXTENSIONS:
        return True
    data = raw if raw is not None else path.read_bytes()
    sample = data[:8192]
    if b"\x00" in sample:
        return True
    try:
        data.decode("utf-8")
        return False
    except UnicodeDecodeError:
        return True


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    _check_not_symlink(path, path.name)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    _check_not_symlink(parent, parent.name)
    fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix=".tmp-pob-sync-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _read_utf8_strict(path: Path, label: str) -> str:
    _check_not_symlink(path, label)
    raw = path.read_bytes()
    if b"\x00" in raw[:8192]:
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-binary-agent-md",
            f"Agent markdown file contains NUL bytes (binary data): '{label}'.",
            "Agent .md files must be valid UTF-8 text.",
            path=label,
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-invalid-utf8",
            f"Agent markdown file is not valid UTF-8 ({label}): {exc}",
            "Save the agent markdown file using UTF-8 encoding.",
            path=label,
        ) from exc


class SyncLock:
    """Cross-platform exclusive non-blocking file lock failing closed with E_SYNC_LOCKED."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.lock_path = state_dir / "sync.lock"
        self._fd: int | None = None

    def __enter__(self) -> SyncLock:
        _check_not_symlink(self.state_dir, "state-dir")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        _check_not_symlink(self.lock_path, "sync.lock")
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            fd = os.open(str(self.lock_path), flags, 0o600)
        except OSError as exc:
            raise _SyncGateError(
                CODE_SYNC_IO_ERROR,
                "sync-lock-open-failed",
                f"Unable to open sync lock file '{self.lock_path}': {exc}",
                "Check directory permissions on --state-dir.",
                path=str(self.lock_path),
            ) from exc

        try:
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise _SyncGateError(
                CODE_SYNC_LOCKED,
                "sync-locked",
                f"Another pob-atoms sync process holds the exclusive lock on '{self.lock_path}'.",
                "Wait for the active sync command to finish and retry.",
                path=str(self.lock_path),
            ) from exc

        self._fd = fd
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._fd is not None:
            try:
                if os.name == "nt":
                    msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


# ---------------------------------------------------------------------------
# Lossless YAML Frontmatter Parser, Projector & 3-Way Field Merger
# ---------------------------------------------------------------------------


@dataclass
class FrontmatterEntry:
    """Single top-level key block or comment/blank trivia line in YAML frontmatter."""

    kind: str  # "key" | "trivia"
    lines: list[str]
    key: str = ""
    canonical: str = ""


@dataclass
class MarkdownDoc:
    """Lossless representation of YAML frontmatter + Markdown body."""

    has_frontmatter: bool
    entries: list[FrontmatterEntry]
    body: str
    trailing_newline: bool = True

    def key_map(self) -> dict[str, FrontmatterEntry]:
        out: dict[str, FrontmatterEntry] = {}
        for e in self.entries:
            if e.kind == "key":
                out[e.key] = e
        return out

    def ordered_keys(self) -> list[str]:
        return [e.key for e in self.entries if e.kind == "key"]


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _canonicalize_fm_lines(lines: list[str]) -> str:
    return "\n".join(line.rstrip() for line in lines)


def parse_markdown_doc(text: str) -> MarkdownDoc:
    """Parse Markdown file into lossless frontmatter entries + body."""
    norm = _normalize_newlines(text)
    trailing_nl = norm.endswith("\n")
    lines = norm.split("\n")
    if trailing_nl and lines and lines[-1] == "":
        lines = lines[:-1]

    if not lines or lines[0].strip() != "---":
        return MarkdownDoc(
            has_frontmatter=False,
            entries=[],
            body=norm,
            trailing_newline=trailing_nl,
        )

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break

    if closing_idx is None:
        return MarkdownDoc(
            has_frontmatter=False,
            entries=[],
            body=norm,
            trailing_newline=trailing_nl,
        )

    fm_lines = lines[1:closing_idx]
    body_lines = lines[closing_idx + 1 :]
    body = "\n".join(body_lines)
    if trailing_nl and (body_lines or norm.endswith("---\n")):
        body += "\n"

    entries: list[FrontmatterEntry] = []
    i = 0
    n = len(fm_lines)
    while i < n:
        raw = fm_lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            entries.append(FrontmatterEntry(kind="trivia", lines=[raw]))
            i += 1
            continue

        m = _FM_KEY_RE.match(raw)
        if m:
            key = m.group(1)
            block = [raw]
            i += 1
            while i < n:
                nxt = fm_lines[i]
                if nxt and (nxt[0] in (" ", "\t")):
                    block.append(nxt)
                    i += 1
                else:
                    break
            entries.append(
                FrontmatterEntry(
                    kind="key",
                    key=key,
                    lines=block,
                    canonical=_canonicalize_fm_lines(block),
                )
            )
            continue

        # Fallback: preserve unrecognized raw line as trivia
        entries.append(FrontmatterEntry(kind="trivia", lines=[raw]))
        i += 1

    return MarkdownDoc(
        has_frontmatter=True,
        entries=entries,
        body=body,
        trailing_newline=trailing_nl,
    )


def render_markdown_doc(doc: MarkdownDoc) -> str:
    """Re-assemble lossless MarkdownDoc back into UTF-8 text."""
    if not doc.has_frontmatter:
        return doc.body
    out_lines: list[str] = ["---"]
    for entry in doc.entries:
        out_lines.extend(entry.lines)
    out_lines.append("---")
    fm_block = "\n".join(out_lines) + "\n"
    return fm_block + doc.body


def project_for_host(text: str, adapter: HostAdapter | None = None) -> str:
    """Project an atom Markdown file for a host AI by stripping POB_ONLY_KEYS losslessly."""
    _ = adapter
    doc = parse_markdown_doc(text)
    if not doc.has_frontmatter:
        return _normalize_newlines(text)
    kept = [
        e
        for e in doc.entries
        if not (e.kind == "key" and e.key in POB_ONLY_KEYS)
    ]
    return render_markdown_doc(
        MarkdownDoc(
            has_frontmatter=True,
            entries=kept,
            body=doc.body,
            trailing_newline=doc.trailing_newline,
        )
    )


def ensure_private_frontmatter(
    text: str,
    preserve_from: str | None = None,
    force_shareable_false: bool = True,
) -> str:
    """Ensure shareable: false and preserve POB_ONLY_KEYS when writing to private layer."""
    doc = parse_markdown_doc(text)
    if not doc.has_frontmatter:
        if not force_shareable_false and preserve_from is None:
            return _normalize_newlines(text)
        entries: list[FrontmatterEntry] = []
        if preserve_from is not None:
            src_doc = parse_markdown_doc(preserve_from)
            for e in src_doc.entries:
                if e.kind == "key" and e.key in POB_ONLY_KEYS:
                    entries.append(
                        FrontmatterEntry(
                            kind="key",
                            key=e.key,
                            lines=list(e.lines),
                            canonical=e.canonical,
                        )
                    )
        if force_shareable_false and not any(e.kind == "key" and e.key == "shareable" for e in entries):
            entries.append(
                FrontmatterEntry(
                    kind="key",
                    key="shareable",
                    lines=["shareable: false"],
                    canonical="shareable: false",
                )
            )
        body = doc.body if doc.body.startswith("\n") else ("\n" + doc.body if doc.body else "\n")
        return render_markdown_doc(MarkdownDoc(has_frontmatter=True, entries=entries, body=body))

    existing_keys = doc.key_map()
    new_entries: list[FrontmatterEntry] = []
    seen_shareable = False

    for e in doc.entries:
        if e.kind == "key" and e.key == "shareable" and force_shareable_false:
            seen_shareable = True
            new_entries.append(
                FrontmatterEntry(
                    kind="key",
                    key="shareable",
                    lines=["shareable: false"],
                    canonical="shareable: false",
                )
            )
        else:
            new_entries.append(
                FrontmatterEntry(
                    kind=e.kind,
                    key=e.key,
                    lines=list(e.lines),
                    canonical=e.canonical,
                )
            )

    if preserve_from is not None:
        src_doc = parse_markdown_doc(preserve_from)
        for e in src_doc.entries:
            if e.kind == "key" and e.key in POB_ONLY_KEYS and e.key not in existing_keys:
                if e.key == "shareable" and force_shareable_false:
                    if not seen_shareable:
                        seen_shareable = True
                        new_entries.append(
                            FrontmatterEntry(
                                kind="key",
                                key="shareable",
                                lines=["shareable: false"],
                                canonical="shareable: false",
                            )
                        )
                else:
                    new_entries.append(
                        FrontmatterEntry(
                            kind="key",
                            key=e.key,
                            lines=list(e.lines),
                            canonical=e.canonical,
                        )
                    )

    if force_shareable_false and not seen_shareable:
        new_entries.append(
            FrontmatterEntry(
                kind="key",
                key="shareable",
                lines=["shareable: false"],
                canonical="shareable: false",
            )
        )

    return render_markdown_doc(
        MarkdownDoc(
            has_frontmatter=True,
            entries=new_entries,
            body=doc.body,
            trailing_newline=doc.trailing_newline,
        )
    )


def strip_for_public_promote(text: str) -> str:
    """Prepare private ATOM.md candidate for public core/agents/<slug>.md (strips private-only keys)."""
    return project_for_host(text)


def merge_frontmatter_3way(
    base_doc: MarkdownDoc,
    left_doc: MarkdownDoc,
    right_doc: MarkdownDoc,
    *,
    host_side: str = "right",
    force_shareable_false: bool = False,
) -> tuple[MarkdownDoc, list[dict[str, Any]]]:
    """Field-level 3-way YAML frontmatter merge preserving key order, comments, and POB_ONLY_KEYS."""
    if not base_doc.has_frontmatter and not left_doc.has_frontmatter and not right_doc.has_frontmatter:
        return MarkdownDoc(has_frontmatter=False, entries=[], body=""), []

    b_map = base_doc.key_map()
    l_map = left_doc.key_map()
    r_map = right_doc.key_map()

    conflicts: list[dict[str, Any]] = []
    merged_entries: list[FrontmatterEntry] = []
    processed_keys: set[str] = set()

    def _resolve_key(k: str) -> FrontmatterEntry | None:
        if force_shareable_false and k == "shareable":
            return FrontmatterEntry(
                kind="key",
                key="shareable",
                lines=["shareable: false"],
                canonical="shareable: false",
            )

        # Host never sees POB_ONLY_KEYS; absence on host is NEVER deletion.
        if host_side == "right" and k in POB_ONLY_KEYS:
            le = l_map.get(k)
            if le is not None:
                return FrontmatterEntry(kind="key", key=k, lines=list(le.lines), canonical=le.canonical)
            return None

        be = b_map.get(k)
        le = l_map.get(k)
        re_ = r_map.get(k)

        bv = be.canonical if be is not None else None
        lv = le.canonical if le is not None else None
        rv = re_.canonical if re_ is not None else None

        if lv == rv:
            if le is not None:
                return FrontmatterEntry(kind="key", key=k, lines=list(le.lines), canonical=le.canonical)
            return None
        if lv == bv:
            if re_ is not None:
                return FrontmatterEntry(kind="key", key=k, lines=list(re_.lines), canonical=re_.canonical)
            return None
        if rv == bv:
            if le is not None:
                return FrontmatterEntry(kind="key", key=k, lines=list(le.lines), canonical=le.canonical)
            return None

        conflicts.append(
            {
                "kind": "frontmatter",
                "key": k,
                "base": bv,
                "left": lv,
                "right": rv,
            }
        )
        if le is not None:
            return FrontmatterEntry(kind="key", key=k, lines=list(le.lines), canonical=le.canonical)
        return None

    # First pass: walk left_doc entries in exact order (preserving comments/trivia)
    for entry in left_doc.entries:
        if entry.kind == "trivia":
            merged_entries.append(FrontmatterEntry(kind="trivia", lines=list(entry.lines)))
            continue
        k = entry.key
        if k in processed_keys:
            continue
        processed_keys.add(k)
        res = _resolve_key(k)
        if res is not None:
            merged_entries.append(res)

    # Second pass: keys present in base_doc or right_doc not in left_doc (e.g. newly added on right,
    # or deleted on left while modified on right)
    for src_doc in (right_doc, base_doc):
        for entry in src_doc.entries:
            if entry.kind != "key":
                continue
            k = entry.key
            if k in processed_keys:
                continue
            processed_keys.add(k)
            res = _resolve_key(k)
            if res is not None:
                merged_entries.append(res)

    if force_shareable_false and not any(e.kind == "key" and e.key == "shareable" for e in merged_entries):
        merged_entries.append(
            FrontmatterEntry(
                kind="key",
                key="shareable",
                lines=["shareable: false"],
                canonical="shareable: false",
            )
        )

    return MarkdownDoc(has_frontmatter=True, entries=merged_entries, body=""), conflicts


# ---------------------------------------------------------------------------
# Pure-Stdlib Line-Level Diff3 Engine (difflib.SequenceMatcher)
# ---------------------------------------------------------------------------


@dataclass
class Diff3Result:
    """Result of pure-stdlib line-level 3-way Markdown body merge."""

    ok: bool
    merged_text: str
    hunks: list[dict[str, Any]] = field(default_factory=list)
    conflict_preview: str = ""


@dataclass(frozen=True)
class _EditOp:
    side: str  # "left" | "right"
    i1: int
    i2: int
    replacement: tuple[str, ...]


def _extract_edits(base_lines: list[str], side_lines: list[str], side: str) -> list[_EditOp]:
    sm = difflib.SequenceMatcher(None, base_lines, side_lines, autojunk=False)
    edits: list[_EditOp] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        edits.append(_EditOp(side=side, i1=i1, i2=i2, replacement=tuple(side_lines[j1:j2])))
    return edits


def _ops_overlap(a: _EditOp, b: _EditOp) -> bool:
    if a.i1 == a.i2 and b.i1 == b.i2:
        return a.i1 == b.i1
    if a.i1 == a.i2:
        return b.i1 < a.i1 < b.i2
    if b.i1 == b.i2:
        return a.i1 < b.i1 < a.i2
    return a.i1 < b.i2 and b.i1 < a.i2


def _apply_side_ops(base_lines: list[str], s: int, e: int, ops: list[_EditOp]) -> list[str]:
    out: list[str] = []
    cursor = s
    for op in sorted(ops, key=lambda o: (o.i1, o.i2)):
        if op.i1 > cursor:
            out.extend(base_lines[cursor : op.i1])
        out.extend(op.replacement)
        cursor = op.i2
    if cursor < e:
        out.extend(base_lines[cursor:e])
    return out


def diff3_merge(
    base: str,
    left: str,
    right: str,
    *,
    left_label: str = "pobbot",
    right_label: str = "host",
) -> Diff3Result:
    """Pure-stdlib line-level 3-way merge using difflib.SequenceMatcher (zero git calls)."""
    b_norm = _normalize_newlines(base)
    l_norm = _normalize_newlines(left)
    r_norm = _normalize_newlines(right)

    if l_norm == r_norm:
        return Diff3Result(ok=True, merged_text=l_norm)
    if l_norm == b_norm:
        return Diff3Result(ok=True, merged_text=r_norm)
    if r_norm == b_norm:
        return Diff3Result(ok=True, merged_text=l_norm)

    base_lines = b_norm.splitlines(keepends=True)
    left_lines = l_norm.splitlines(keepends=True)
    right_lines = r_norm.splitlines(keepends=True)

    all_ops = _extract_edits(base_lines, left_lines, "left") + _extract_edits(
        base_lines, right_lines, "right"
    )
    all_ops.sort(key=lambda op: (op.i1, op.i2, 0 if op.side == "left" else 1))

    # Group transitively overlapping edit ops into clusters
    clusters: list[list[_EditOp]] = []
    for op in all_ops:
        if not clusters:
            clusters.append([op])
            continue
        cur_cluster = clusters[-1]
        if any(_ops_overlap(existing, op) for existing in cur_cluster):
            cur_cluster.append(op)
        else:
            # Also check if op falls inside the cluster's bounding span (e.g. insertion inside span)
            c_start = min(o.i1 for o in cur_cluster)
            c_end = max(o.i2 for o in cur_cluster)
            if (op.i1 == op.i2 and c_start < op.i1 < c_end) or (op.i1 < c_end and c_start < op.i2):
                cur_cluster.append(op)
            else:
                clusters.append([op])

    merged_out: list[str] = []
    preview_out: list[str] = []
    hunks: list[dict[str, Any]] = []
    cursor = 0

    for cluster in clusters:
        c_start = min(o.i1 for o in cluster)
        c_end = max(o.i2 for o in cluster)
        if c_start > cursor:
            unchanged = base_lines[cursor:c_start]
            merged_out.extend(unchanged)
            preview_out.extend(unchanged)

        left_ops = [o for o in cluster if o.side == "left"]
        right_ops = [o for o in cluster if o.side == "right"]

        if left_ops and not right_ops:
            res = _apply_side_ops(base_lines, c_start, c_end, left_ops)
            merged_out.extend(res)
            preview_out.extend(res)
        elif right_ops and not left_ops:
            res = _apply_side_ops(base_lines, c_start, c_end, right_ops)
            merged_out.extend(res)
            preview_out.extend(res)
        else:
            left_slice = _apply_side_ops(base_lines, c_start, c_end, left_ops)
            right_slice = _apply_side_ops(base_lines, c_start, c_end, right_ops)
            if left_slice == right_slice:
                merged_out.extend(left_slice)
                preview_out.extend(left_slice)
            else:
                base_slice = base_lines[c_start:c_end]
                base_str = "".join(base_slice)
                left_str = "".join(left_slice)
                right_str = "".join(right_slice)
                hunks.append(
                    {
                        "kind": "body",
                        "base_start_line": c_start + 1,
                        "base_end_line": max(c_start + 1, c_end),
                        "base": base_str,
                        "left": left_str,
                        "right": right_str,
                    }
                )
                preview_out.append(f"<<<<<<< {left_label}\n")
                preview_out.append(left_str if (not left_str or left_str.endswith("\n")) else left_str + "\n")
                preview_out.append("||||||| base\n")
                preview_out.append(base_str if (not base_str or base_str.endswith("\n")) else base_str + "\n")
                preview_out.append("=======\n")
                preview_out.append(right_str if (not right_str or right_str.endswith("\n")) else right_str + "\n")
                preview_out.append(f">>>>>>> {right_label}\n")

        cursor = c_end

    if cursor < len(base_lines):
        tail = base_lines[cursor:]
        merged_out.extend(tail)
        preview_out.extend(tail)

    if hunks:
        return Diff3Result(
            ok=False,
            merged_text="",
            hunks=hunks,
            conflict_preview="".join(preview_out),
        )
    return Diff3Result(ok=True, merged_text="".join(merged_out))


def merge_markdown_3way(
    base_text: str,
    left_text: str,
    right_text: str,
    *,
    host_side: str = "right",
    left_label: str = "pobbot",
    right_label: str = "host",
    force_shareable_false: bool = False,
) -> tuple[bool, str, list[dict[str, Any]], str]:
    """Full 3-way Markdown merge combining YAML field-level merge + line-level body diff3."""
    base_doc = parse_markdown_doc(base_text)
    left_doc = parse_markdown_doc(left_text)
    right_doc = parse_markdown_doc(right_text)

    merged_fm, fm_conflicts = merge_frontmatter_3way(
        base_doc,
        left_doc,
        right_doc,
        host_side=host_side,
        force_shareable_false=force_shareable_false,
    )
    body_res = diff3_merge(
        base_doc.body,
        left_doc.body,
        right_doc.body,
        left_label=left_label,
        right_label=right_label,
    )

    all_conflicts = list(fm_conflicts) + list(body_res.hunks)
    if all_conflicts:
        preview_parts: list[str] = []
        if fm_conflicts:
            preview_parts.append("<!-- Frontmatter conflicts (NEVER written to live files) -->\n")
            for fc in fm_conflicts:
                preview_parts.append(
                    f"<<<<<<< {left_label} (key: {fc['key']})\n"
                    f"{fc['left'] if fc['left'] is not None else '<deleted>'}\n"
                    f"||||||| base (key: {fc['key']})\n"
                    f"{fc['base'] if fc['base'] is not None else '<absent>'}\n"
                    f"=======\n"
                    f"{fc['right'] if fc['right'] is not None else '<deleted>'}\n"
                    f">>>>>>> {right_label} (key: {fc['key']})\n"
                )
        if body_res.conflict_preview:
            preview_parts.append(body_res.conflict_preview)
        else:
            preview_parts.append(body_res.merged_text)
        return False, "", all_conflicts, "".join(preview_parts)

    merged_doc = MarkdownDoc(
        has_frontmatter=merged_fm.has_frontmatter,
        entries=merged_fm.entries,
        body=body_res.merged_text,
        trailing_newline=left_doc.trailing_newline or right_doc.trailing_newline,
    )
    return True, render_markdown_doc(merged_doc), [], ""


# ---------------------------------------------------------------------------
# Discovery & State Management
# ---------------------------------------------------------------------------


def _discover_core_agents(core_dir: Path | None) -> dict[str, Path]:
    """Discover public core agents (<core>/core/agents/*.md and packs/*/agents/*.md)."""
    if core_dir is None or not core_dir.exists():
        return {}
    _scan_dir_reject_symlinks(core_dir / "core" / "agents", "core/agents")
    found: dict[str, Path] = {}
    core_agents_dir = core_dir / "core" / "agents"
    if core_agents_dir.is_dir():
        for p in sorted(core_agents_dir.iterdir()):
            if p.name in SKIP_NAMES or not p.is_file() or p.suffix.lower() != ".md":
                continue
            slug = p.stem
            if _SLUG_RE.match(slug):
                found[slug] = p

    packs_dir = core_dir / "packs"
    if packs_dir.is_dir() and not packs_dir.is_symlink():
        for pack_dir in sorted(packs_dir.iterdir()):
            if not pack_dir.is_dir() or pack_dir.is_symlink():
                continue
            p_agents = pack_dir / "agents"
            if p_agents.is_dir():
                _scan_dir_reject_symlinks(p_agents, f"packs/{pack_dir.name}/agents")
                for p in sorted(p_agents.iterdir()):
                    if p.name in SKIP_NAMES or not p.is_file() or p.suffix.lower() != ".md":
                        continue
                    slug = p.stem
                    if _SLUG_RE.match(slug) and slug not in found:
                        found[slug] = p
    return found


def _discover_private_atoms(private_dir: Path) -> dict[str, Path]:
    """Discover private atoms (<private_dir>/<slug>/ATOM.md)."""
    if not private_dir.exists():
        return {}
    _scan_dir_reject_symlinks(private_dir, "private-dir")
    found: dict[str, Path] = {}
    for entry in sorted(private_dir.iterdir()):
        if entry.name in SKIP_NAMES or entry.name == "_archive" or entry.name.startswith("."):
            continue
        if not entry.is_dir():
            continue
        atom_md = entry / "ATOM.md"
        if atom_md.is_file() and _SLUG_RE.match(entry.name):
            found[entry.name] = atom_md
    return found


def _discover_host_agents(host_dir: Path) -> dict[str, Path]:
    """Discover host AI agents (<host_dir>/<slug>.md)."""
    if not host_dir.exists():
        return {}
    _scan_dir_reject_symlinks(host_dir, "host-dir")
    found: dict[str, Path] = {}
    for entry in sorted(host_dir.iterdir()):
        if entry.name in SKIP_NAMES or entry.name.startswith(".") or entry.name == "_archive":
            continue
        if entry.is_file() and entry.suffix.lower() == ".md":
            slug = entry.stem
            if _SLUG_RE.match(slug):
                found[slug] = entry
    return found


def _discover_companion_files(slug_dir: Path, exclude_atom_md: bool = True) -> dict[str, Path]:
    """Discover companion files inside an atom folder (relative POSIX path -> Path)."""
    if not slug_dir.exists() or not slug_dir.is_dir():
        return {}
    _scan_dir_reject_symlinks(slug_dir, str(slug_dir))
    files: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(slug_dir, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_NAMES and d != "_archive" and not d.startswith(".")
        )
        for fname in sorted(filenames):
            if fname in SKIP_NAMES or fname.startswith(".tmp-pob-sync-"):
                continue
            fpath = cur / fname
            rel = fpath.relative_to(slug_dir).as_posix()
            if exclude_atom_md and rel == "ATOM.md":
                continue
            if fpath.is_file():
                files[rel] = fpath
    return files


def _discover_upstream_assets(core_dir: Path | None, slug: str) -> dict[str, Path]:
    """Discover optional upstream companion assets under <core>/core/assets/<slug>/."""
    if core_dir is None:
        return {}
    assets_dir = core_dir / "core" / "assets" / slug
    if assets_dir.is_dir():
        return _discover_companion_files(assets_dir, exclude_atom_md=False)
    return {}


def _validate_host_assets_disjoint(host_dir: Path, host_assets_dir: Path | None) -> None:
    """Reject --host-assets-dir if it equals or resides inside --host-dir (no-binary-in-host_dir invariant)."""
    if host_assets_dir is None:
        return
    _check_not_symlink(host_assets_dir, "host-assets-dir")
    resolved_host = host_dir.resolve()
    resolved_assets = host_assets_dir.resolve()
    if resolved_assets == resolved_host or is_within_dir(resolved_assets, resolved_host):
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-host-assets-overlap",
            f"--host-assets-dir ('{host_assets_dir}') must not equal or reside inside --host-dir ('{host_dir}').",
            "Pass a separate directory outside --host-dir for companion binary assets.",
            path=str(host_assets_dir),
        )


def _load_state(state_dir: Path, adapter_name: str) -> dict[str, Any]:
    state_path = state_dir / "state.json"
    _check_not_symlink(state_path, "state.json")
    if not state_path.exists():
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "adapter": adapter_name,
            "atoms": {},
            "runs": [],
        }
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("state.json root must be an object")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise _SyncGateError(
            CODE_SYNC_IO_ERROR,
            "sync-state-corrupt",
            f"Failed to parse state file '{state_path}': {exc}",
            "Inspect or restore state.json from snapshots/ via 'pob-atoms sync rollback'.",
            path=str(state_path),
        ) from exc

    ver = raw.get("schema_version", STATE_SCHEMA_VERSION)
    if not isinstance(ver, int) or isinstance(ver, bool) or ver < 1 or ver > STATE_SCHEMA_VERSION:
        raise _SyncGateError(
            CODE_SYNC_INVALID_INPUT,
            "sync-unsupported-state-version",
            f"Unsupported state.json schema_version {ver!r} (max supported: {STATE_SCHEMA_VERSION}).",
            "Upgrade pob-atoms CLI or inspect state.json before syncing.",
            path=str(state_path),
        )

    raw.setdefault("schema_version", STATE_SCHEMA_VERSION)
    raw.setdefault("adapter", adapter_name)
    raw.setdefault("atoms", {})
    raw.setdefault("runs", [])
    return raw


def _save_state(state_dir: Path, state: dict[str, Any]) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        state_dir / "state.json",
        json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
    )


_RUN_SEQ = 0


def _new_run_id() -> str:
    global _RUN_SEQ
    _RUN_SEQ += 1
    ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{ts}-{_RUN_SEQ:04d}-{secrets.token_hex(2)}"


def _base_file_path(state_dir: Path, slug: str) -> Path:
    return state_dir / "base" / f"{slug}.md"


def _base_upstream_path(state_dir: Path, slug: str) -> Path:
    return state_dir / "base-upstream" / f"{slug}.md"


def _conflict_file_path(state_dir: Path, slug: str, upstream: bool = False) -> Path:
    suffix = ".upstream.conflict.md" if upstream else ".conflict.md"
    return state_dir / "conflicts" / f"{slug}{suffix}"


# ---------------------------------------------------------------------------
# Pre-Write Host Budget & Antigravity Gate
# ---------------------------------------------------------------------------


def validate_projected_host(
    projected_host_files: dict[str, str],
    adapter: HostAdapter,
) -> tuple[bool, dict[str, Any], list[dict[str, Any]]]:
    """Validate full projected host directory before writing ANY file."""
    findings: list[dict[str, Any]] = []
    agents_summary: list[dict[str, Any]] = []
    total_bytes = 0

    budgets = {
        "description_warn_bytes": adapter.desc_warn_bytes,
        "description_error_bytes": adapter.desc_max_bytes,
        "total_subagents_max_bytes": adapter.total_budget_max_bytes,
    }

    for slug in sorted(projected_host_files):
        text = projected_host_files[slug]
        rel = f"{slug}.md"
        if adapter.enforce_antigravity_gate:
            meta, file_findings = parse_agent_frontmatter(
                text=text,
                rel_path=rel,
                stem=slug,
                budgets=budgets,
            )
            findings.extend(file_findings)
            if meta is not None:
                total_bytes += meta.budget_line_bytes
                agents_summary.append(
                    {
                        "slug": slug,
                        "name": meta.name,
                        "description_bytes": meta.description_bytes,
                        "budget_line_bytes": meta.budget_line_bytes,
                    }
                )
        else:
            agents_summary.append(
                {
                    "slug": slug,
                    "file_bytes": len(text.encode("utf-8")),
                }
            )

    if adapter.enforce_antigravity_gate and total_bytes > adapter.total_budget_max_bytes:
        overage = total_bytes - adapter.total_budget_max_bytes
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="ag-budget-exceeded",
                path="host-dir",
                line=1,
                message=(
                    f"Projected Antigravity <subagents> budget is {total_bytes} UTF-8 bytes "
                    f"across {len(agents_summary)} agents, exceeding {adapter.total_budget_max_bytes} B "
                    f"by {overage} B."
                ),
                fix=(
                    "Shorten descriptions or remove/detach agents until total "
                    f"'- <name>: <desc>\\n' bytes <= {adapter.total_budget_max_bytes} B."
                ),
            )
        )

    error_count = sum(1 for f in findings if f["severity"] == "ERROR")
    budget_info = {
        "adapter": adapter.name,
        "agent_count": len(agents_summary),
        "total_bytes": total_bytes,
        "max_bytes": adapter.total_budget_max_bytes if adapter.enforce_antigravity_gate else None,
        "headroom_bytes": (
            adapter.total_budget_max_bytes - total_bytes if adapter.enforce_antigravity_gate else None
        ),
        "agents": agents_summary,
    }
    return error_count == 0, budget_info, findings


# ---------------------------------------------------------------------------
# Pre-Apply 5-Run Backup Ring Buffer & Rollback
# ---------------------------------------------------------------------------


def _copy_tree_if_exists(src: Path, dst: Path) -> None:
    if not src.exists():
        return
    dst.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        cur = Path(dirpath)
        rel_dir = cur.relative_to(src)
        (dst / rel_dir).mkdir(parents=True, exist_ok=True)
        dirnames[:] = sorted(d for d in dirnames if not (cur / d).is_symlink())
        for fname in sorted(filenames):
            fpath = cur / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            _atomic_write_bytes(dst / rel_dir / fname, fpath.read_bytes())


def _replace_tree_from_backup(backup_dir: Path, target_dir: Path) -> None:
    if target_dir.exists():
        shutil.rmtree(target_dir)
    if backup_dir.exists():
        _copy_tree_if_exists(backup_dir, target_dir)


def _create_pre_apply_snapshot(
    *,
    state_dir: Path,
    run_id: str,
    touched_files: list[tuple[str, str, Path]],
    adapter_name: str,
) -> Path:
    """Capture exact pre-apply bytes for all touched files + full sync state; prune to 5 runs."""
    snapshots_root = state_dir / "snapshots"
    run_dir = snapshots_root / run_id
    files_dir = run_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    seen: set[tuple[str, str]] = set()
    entries: list[dict[str, Any]] = []

    for scope, rel_path, abs_path in touched_files:
        key = (scope, rel_path)
        if key in seen:
            continue
        seen.add(key)
        existed = abs_path.exists() and abs_path.is_file()
        backup_rel: str | None = None
        digest: str | None = None
        if existed:
            raw = abs_path.read_bytes()
            digest = sha256_bytes(raw)
            backup_rel = f"{scope}/{rel_path}"
            _atomic_write_bytes(files_dir / backup_rel, raw)
        entries.append(
            {
                "scope": scope,
                "rel_path": rel_path,
                "existed": existed,
                "backup_rel": backup_rel,
                "sha256": digest,
            }
        )

    state_backup = run_dir / "state_backup"
    state_backup.mkdir(parents=True, exist_ok=True)
    state_json = state_dir / "state.json"
    if state_json.is_file():
        _atomic_write_bytes(state_backup / "state.json", state_json.read_bytes())
    for sub in ("base", "base-upstream", "conflicts"):
        _copy_tree_if_exists(state_dir / sub, state_backup / sub)

    manifest = {
        "schema_version": STATE_SCHEMA_VERSION,
        "run_id": run_id,
        "adapter": adapter_name,
        "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "files": entries,
    }
    _atomic_write_text(
        run_dir / "manifest.json",
        json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
    )

    # Maintain 5-run ring buffer
    existing_runs = sorted(
        [d for d in snapshots_root.iterdir() if d.is_dir() and (d / "manifest.json").is_file()],
        key=lambda p: p.name,
    )
    if len(existing_runs) > MAX_SNAPSHOT_RUNS:
        for old_dir in existing_runs[: len(existing_runs) - MAX_SNAPSHOT_RUNS]:
            shutil.rmtree(old_dir, ignore_errors=True)

    return run_dir


# ---------------------------------------------------------------------------
# Companion Binary Asset Evaluation
# ---------------------------------------------------------------------------


def _evaluate_binary_assets(
    *,
    slug: str,
    private_dir: Path,
    host_assets_dir: Path | None,
    core_dir: Path | None,
    atom_state: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Evaluate companion binary assets (SHA-256 only; NEVER copied to base/ or host agents/).

    Returns (asset_actions, asset_conflicts, updated_tracked_assets_preview).
    """
    tracked: dict[str, dict[str, Any]] = {
        str(k): dict(v)
        for k, v in (atom_state.get("assets") or {}).items()
        if isinstance(v, dict)
    }

    priv_slug_dir = private_dir / slug
    priv_files = _discover_companion_files(priv_slug_dir, exclude_atom_md=True)
    host_files = (
        _discover_companion_files(host_assets_dir / slug, exclude_atom_md=False)
        if host_assets_dir is not None
        else {}
    )
    up_files = _discover_upstream_assets(core_dir, slug)

    all_rels = sorted(set(tracked) | set(priv_files) | set(host_files) | set(up_files))
    actions: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    next_tracked: dict[str, dict[str, Any]] = {}

    for rel in all_rels:
        validate_rel_asset_path(rel)
        p_path = priv_files.get(rel)
        h_path = host_files.get(rel)
        u_path = up_files.get(rel)

        p_raw = p_path.read_bytes() if p_path is not None else None
        h_raw = h_path.read_bytes() if h_path is not None else None
        u_raw = u_path.read_bytes() if u_path is not None else None

        is_bin = (
            (p_path is not None and is_binary_file(p_path, p_raw))
            or (h_path is not None and is_binary_file(h_path, h_raw))
            or (u_path is not None and is_binary_file(u_path, u_raw))
            or (tracked.get(rel, {}).get("kind") == "binary")
        )
        if not is_bin:
            # Non-binary companion files are tracked cleanly as metadata if needed, not text-diffed into host agents/
            continue

        p_sha = sha256_bytes(p_raw) if p_raw is not None else None
        h_sha = sha256_bytes(h_raw) if h_raw is not None else None
        u_sha = sha256_bytes(u_raw) if u_raw is not None else None
        p_len = len(p_raw) if p_raw is not None else None
        h_len = len(h_raw) if h_raw is not None else None
        u_len = len(u_raw) if u_raw is not None else None

        prev = tracked.get(rel)
        base_sha = prev.get("base_sha256") if prev else None
        up_base_sha = prev.get("upstream_base_sha256") if prev else None

        # 1) Upstream vs Private binary check (when upstream asset exists or was tracked)
        if u_sha is not None or up_base_sha is not None:
            if up_base_sha is None:
                if p_sha is None and u_sha is not None:
                    actions.append(
                        {
                            "op": "binary_ff_upstream_to_private",
                            "slug": slug,
                            "rel_path": rel,
                            "src_path": u_path,
                            "dst_path": priv_slug_dir / rel,
                            "sha256": u_sha,
                            "byte_len": u_len,
                        }
                    )
                    p_sha, p_len = u_sha, u_len
                elif p_sha == u_sha:
                    pass
                elif p_sha is not None and u_sha is not None:
                    conflicts.append(
                        {
                            "kind": "binary",
                            "scope": "upstream",
                            "slug": slug,
                            "rel_path": rel,
                            "base_sha256": None,
                            "local_sha256": p_sha,
                            "upstream_sha256": u_sha,
                        }
                    )
                    if prev:
                        next_tracked[rel] = prev
                    continue
            else:
                if u_sha != up_base_sha and p_sha == up_base_sha and u_sha is not None:
                    actions.append(
                        {
                            "op": "binary_ff_upstream_to_private",
                            "slug": slug,
                            "rel_path": rel,
                            "src_path": u_path,
                            "dst_path": priv_slug_dir / rel,
                            "sha256": u_sha,
                            "byte_len": u_len,
                        }
                    )
                    p_sha, p_len = u_sha, u_len
                elif u_sha != up_base_sha and p_sha != up_base_sha and u_sha != p_sha:
                    conflicts.append(
                        {
                            "kind": "binary",
                            "scope": "upstream",
                            "slug": slug,
                            "rel_path": rel,
                            "base_sha256": up_base_sha,
                            "local_sha256": p_sha,
                            "upstream_sha256": u_sha,
                        }
                    )
                    if prev:
                        next_tracked[rel] = prev
                    continue

        # 2) Private vs Host Assets Dir binary check (NEVER touches host_dir agents/)
        if host_assets_dir is not None:
            h_target = host_assets_dir / slug / rel
            if base_sha is None:
                if p_sha is not None and h_sha is None:
                    actions.append(
                        {
                            "op": "binary_ff_pobbot_to_host",
                            "slug": slug,
                            "rel_path": rel,
                            "src_path": p_path,
                            "dst_path": h_target,
                            "sha256": p_sha,
                            "byte_len": p_len,
                        }
                    )
                    next_tracked[rel] = {
                        "rel_path": rel,
                        "kind": "binary",
                        "base_sha256": p_sha,
                        "byte_len": p_len,
                        **({"upstream_base_sha256": u_sha} if u_sha is not None else {}),
                    }
                elif h_sha is not None and p_sha is None:
                    actions.append(
                        {
                            "op": "binary_ff_host_to_pobbot",
                            "slug": slug,
                            "rel_path": rel,
                            "src_path": h_path,
                            "dst_path": priv_slug_dir / rel,
                            "sha256": h_sha,
                            "byte_len": h_len,
                        }
                    )
                    next_tracked[rel] = {
                        "rel_path": rel,
                        "kind": "binary",
                        "base_sha256": h_sha,
                        "byte_len": h_len,
                        **({"upstream_base_sha256": u_sha} if u_sha is not None else {}),
                    }
                elif p_sha is not None and h_sha is not None:
                    if p_sha == h_sha:
                        next_tracked[rel] = {
                            "rel_path": rel,
                            "kind": "binary",
                            "base_sha256": p_sha,
                            "byte_len": p_len,
                            **({"upstream_base_sha256": u_sha} if u_sha is not None else {}),
                        }
                    else:
                        conflicts.append(
                            {
                                "kind": "binary",
                                "scope": "host",
                                "slug": slug,
                                "rel_path": rel,
                                "base_sha256": None,
                                "pobbot_sha256": p_sha,
                                "host_sha256": h_sha,
                            }
                        )
            else:
                if p_sha == h_sha:
                    if p_sha is not None:
                        next_tracked[rel] = {
                            "rel_path": rel,
                            "kind": "binary",
                            "base_sha256": p_sha,
                            "byte_len": p_len,
                            **({"upstream_base_sha256": u_sha} if u_sha is not None else {}),
                        }
                elif h_sha == base_sha and p_sha != base_sha:
                    if p_sha is not None:
                        actions.append(
                            {
                                "op": "binary_ff_pobbot_to_host",
                                "slug": slug,
                                "rel_path": rel,
                                "src_path": p_path,
                                "dst_path": h_target,
                                "sha256": p_sha,
                                "byte_len": p_len,
                            }
                        )
                        next_tracked[rel] = {
                            "rel_path": rel,
                            "kind": "binary",
                            "base_sha256": p_sha,
                            "byte_len": p_len,
                            **({"upstream_base_sha256": u_sha} if u_sha is not None else {}),
                        }
                    else:
                        actions.append(
                            {
                                "op": "binary_archive_host",
                                "slug": slug,
                                "rel_path": rel,
                                "dst_path": h_target,
                            }
                        )
                elif p_sha == base_sha and h_sha != base_sha:
                    if h_sha is not None:
                        actions.append(
                            {
                                "op": "binary_ff_host_to_pobbot",
                                "slug": slug,
                                "rel_path": rel,
                                "src_path": h_path,
                                "dst_path": priv_slug_dir / rel,
                                "sha256": h_sha,
                                "byte_len": h_len,
                            }
                        )
                        next_tracked[rel] = {
                            "rel_path": rel,
                            "kind": "binary",
                            "base_sha256": h_sha,
                            "byte_len": h_len,
                            **({"upstream_base_sha256": u_sha} if u_sha is not None else {}),
                        }
                    else:
                        actions.append(
                            {
                                "op": "binary_archive_private",
                                "slug": slug,
                                "rel_path": rel,
                                "dst_path": priv_slug_dir / rel,
                            }
                        )
                else:
                    conflicts.append(
                        {
                            "kind": "binary",
                            "scope": "host",
                            "slug": slug,
                            "rel_path": rel,
                            "base_sha256": base_sha,
                            "pobbot_sha256": p_sha,
                            "host_sha256": h_sha,
                        }
                    )
                    if prev:
                        next_tracked[rel] = prev
        else:
            # No host_assets_dir configured: track private binary metadata in state.json ONLY
            if p_sha is not None:
                next_tracked[rel] = {
                    "rel_path": rel,
                    "kind": "binary",
                    "base_sha256": p_sha,
                    "byte_len": p_len,
                    **({"upstream_base_sha256": u_sha} if u_sha is not None else {}),
                }

    return actions, conflicts, next_tracked


# ---------------------------------------------------------------------------
# Core Per-Slug 3-Way Evaluation
# ---------------------------------------------------------------------------


@dataclass
class _SlugPlan:
    slug: str
    status: str
    origin: str  # "public" | "private" | "private_override" | "host_new" | "deleted"
    has_conflict: bool = False
    conflict_kind: str = ""
    conflict_details: list[dict[str, Any]] = field(default_factory=list)
    conflict_preview: str = ""
    conflict_upstream: bool = False
    write_host_text: str | None = None
    delete_host: bool = False
    write_private_text: str | None = None
    archive_private: bool = False
    write_base_text: str | None = None
    delete_base: bool = False
    write_base_upstream_text: str | None = None
    set_detached_on_host: bool | None = None
    clear_state_entry: bool = False
    asset_actions: list[dict[str, Any]] = field(default_factory=list)
    next_assets: dict[str, dict[str, Any]] = field(default_factory=dict)


def _evaluate_slug(
    *,
    slug: str,
    adapter: HostAdapter,
    core_agents: dict[str, Path],
    private_atoms: dict[str, Path],
    host_agents: dict[str, Path],
    state: dict[str, Any],
    state_dir: Path,
    private_dir: Path,
    core_dir: Path | None,
    host_assets_dir: Path | None,
    adopt: str | None = None,
) -> _SlugPlan:
    atom_state = dict((state.get("atoms") or {}).get(slug) or {})
    detached_on_host = bool(atom_state.get("detached_on_host", False))

    core_path = core_agents.get(slug)
    priv_path = private_atoms.get(slug)
    host_path = host_agents.get(slug)
    base_path = _base_file_path(state_dir, slug)
    base_up_path = _base_upstream_path(state_dir, slug)

    core_text = _read_utf8_strict(core_path, f"core:{slug}.md") if core_path else None
    priv_text = _read_utf8_strict(priv_path, f"private:{slug}/ATOM.md") if priv_path else None
    host_text = _read_utf8_strict(host_path, f"host:{slug}.md") if host_path else None
    base_text = _read_utf8_strict(base_path, f"base:{slug}.md") if base_path.is_file() else None
    base_up_text = _read_utf8_strict(base_up_path, f"base-upstream:{slug}.md") if base_up_path.is_file() else None

    # Evaluate companion binary assets first
    asset_actions, asset_conflicts, next_assets = _evaluate_binary_assets(
        slug=slug,
        private_dir=private_dir,
        host_assets_dir=host_assets_dir,
        core_dir=core_dir,
        atom_state=atom_state,
    )

    # Determine origin & handle Upstream Public Update -> Private Override 3-way merge
    upstream_merged_priv: str | None = None
    write_base_upstream: str | None = None

    if core_text is not None and priv_text is not None:
        origin = "private_override"
        if base_up_text is not None and _normalize_newlines(core_text) != _normalize_newlines(base_up_text):
            ok_up, merged_up, up_conflicts, up_preview = merge_markdown_3way(
                base_up_text,
                priv_text,
                core_text,
                host_side="none",
                left_label="local",
                right_label="upstream",
                force_shareable_false=True,
            )
            if not ok_up:
                return _SlugPlan(
                    slug=slug,
                    status="upstream_conflict",
                    origin=origin,
                    has_conflict=True,
                    conflict_kind="upstream_conflict",
                    conflict_details=up_conflicts + asset_conflicts,
                    conflict_preview=up_preview,
                    conflict_upstream=True,
                    next_assets=next_assets,
                )
            upstream_merged_priv = merged_up
            priv_text = merged_up
            write_base_upstream = _normalize_newlines(core_text)
        elif base_up_text is None:
            write_base_upstream = _normalize_newlines(core_text)
    elif priv_text is not None:
        origin = "private"
    elif core_text is not None:
        origin = "public"
    elif host_text is not None:
        origin = "host_new"
    else:
        origin = "deleted"

    # Effective PobBot-side text
    pob_text = priv_text if priv_text is not None else core_text
    pob_proj = project_for_host(pob_text, adapter) if pob_text is not None else None
    base_proj = project_for_host(base_text, adapter) if base_text is not None else None
    host_norm = _normalize_newlines(host_text) if host_text is not None else None

    # Check anti-zombie detached_on_host state for public atoms
    if detached_on_host and origin == "public" and host_norm is None:
        if asset_conflicts:
            return _SlugPlan(
                slug=slug,
                status="binary_conflict",
                origin=origin,
                has_conflict=True,
                conflict_kind="binary_conflict",
                conflict_details=asset_conflicts,
                next_assets=next_assets,
            )
        return _SlugPlan(
            slug=slug,
            status="detached_on_host",
            origin=origin,
            set_detached_on_host=True,
            asset_actions=asset_actions,
            next_assets=next_assets,
        )

    # If host recreated a previously detached public atom, clear detached flag and continue normal logic
    clear_detach = False
    if detached_on_host and host_norm is not None:
        clear_detach = True

    def _with_asset_outcome(plan: _SlugPlan) -> _SlugPlan:
        plan.asset_actions = asset_actions
        plan.next_assets = next_assets
        if write_base_upstream is not None and plan.write_base_upstream_text is None:
            plan.write_base_upstream_text = write_base_upstream
        if upstream_merged_priv is not None and plan.write_private_text is None and not plan.has_conflict:
            plan.write_private_text = upstream_merged_priv
        if clear_detach and plan.set_detached_on_host is None:
            plan.set_detached_on_host = False
        if asset_conflicts:
            plan.has_conflict = True
            if not plan.conflict_kind:
                plan.conflict_kind = "binary_conflict"
                plan.status = "binary_conflict"
            plan.conflict_details = list(plan.conflict_details) + list(asset_conflicts)
        elif asset_actions and plan.status == "clean":
            plan.status = "binary_ff"
        return plan

    # ----------------- 12-State Truth Table -----------------

    # Case A: No base snapshot exists (first sync / brand new)
    if base_text is None:
        if pob_text is not None and host_norm is None:
            # T2: new_pobbot -> push to host
            return _with_asset_outcome(
                _SlugPlan(
                    slug=slug,
                    status="new_pobbot",
                    origin=origin,
                    write_host_text=pob_proj,
                    write_base_text=_normalize_newlines(pob_text),
                )
            )
        if pob_text is None and host_norm is not None:
            # T3: new_host -> ALWAYS import into Private with shareable: false
            priv_imported = ensure_private_frontmatter(host_norm, force_shareable_false=True)
            return _with_asset_outcome(
                _SlugPlan(
                    slug=slug,
                    status="new_host",
                    origin="private",
                    write_private_text=priv_imported,
                    write_base_text=priv_imported,
                )
            )
        if pob_text is not None and host_norm is not None:
            if pob_proj == host_norm:
                # T4: both_new_identical -> auto-adopt cleanly
                return _with_asset_outcome(
                    _SlugPlan(
                        slug=slug,
                        status="both_new_identical",
                        origin=origin,
                        write_base_text=_normalize_newlines(pob_text),
                    )
                )
            # T5: both_new_divergent -> require --adopt pobbot|host
            if adopt == "pobbot":
                return _with_asset_outcome(
                    _SlugPlan(
                        slug=slug,
                        status="both_new_divergent",
                        origin=origin,
                        write_host_text=pob_proj,
                        write_base_text=_normalize_newlines(pob_text),
                    )
                )
            if adopt == "host":
                priv_adopted = ensure_private_frontmatter(
                    host_norm,
                    preserve_from=pob_text,
                    force_shareable_false=True,
                )
                return _with_asset_outcome(
                    _SlugPlan(
                        slug=slug,
                        status="both_new_divergent",
                        origin="private_override" if core_text is not None else "private",
                        write_private_text=priv_adopted,
                        write_base_text=priv_adopted,
                        write_base_upstream_text=_normalize_newlines(core_text)
                        if core_text is not None
                        else None,
                    )
                )
            return _with_asset_outcome(
                _SlugPlan(
                    slug=slug,
                    status="both_new_divergent",
                    origin=origin,
                    has_conflict=True,
                    conflict_kind="adopt_required",
                    conflict_details=[
                        {
                            "kind": "adopt_required",
                            "slug": slug,
                            "message": (
                                f"Both PobBot and Host have divergent '{slug}' with no common base. "
                                "Re-run with '--adopt pobbot' or '--adopt host', or use 'sync resolve'."
                            ),
                        }
                    ],
                )
            )
        # Neither exists (stale state)
        return _with_asset_outcome(
            _SlugPlan(
                slug=slug,
                status="both_deleted",
                origin="deleted",
                clear_state_entry=True,
            )
        )

    # Case B: Base snapshot exists
    # T12: Both deleted
    if pob_text is None and host_norm is None:
        return _with_asset_outcome(
            _SlugPlan(
                slug=slug,
                status="both_deleted",
                origin="deleted",
                delete_base=True,
                clear_state_entry=True,
            )
        )

    # T10: Deleted on PobBot, present on Host
    if pob_text is None and host_norm is not None:
        if host_norm == base_proj:
            return _with_asset_outcome(
                _SlugPlan(
                    slug=slug,
                    status="deleted_on_pobbot",
                    origin="deleted",
                    delete_host=True,
                    delete_base=True,
                    clear_state_entry=True,
                )
            )
        return _with_asset_outcome(
            _SlugPlan(
                slug=slug,
                status="modify_delete_conflict",
                origin="deleted",
                has_conflict=True,
                conflict_kind="modify_delete_conflict",
                conflict_details=[
                    {
                        "kind": "modify_delete",
                        "slug": slug,
                        "deleted_side": "pobbot",
                        "modified_side": "host",
                        "message": f"'{slug}' was deleted on PobBot but modified on Host.",
                    }
                ],
            )
        )

    # T11: Present on PobBot, deleted on Host
    assert pob_text is not None
    pob_norm = _normalize_newlines(pob_text)
    base_norm = _normalize_newlines(base_text)
    pob_changed_vs_base = (pob_proj != base_proj) or (pob_norm != base_norm)

    if host_norm is None:
        if pob_changed_vs_base:
            return _with_asset_outcome(
                _SlugPlan(
                    slug=slug,
                    status="modify_delete_conflict",
                    origin=origin,
                    has_conflict=True,
                    conflict_kind="modify_delete_conflict",
                    conflict_details=[
                        {
                            "kind": "modify_delete",
                            "slug": slug,
                            "deleted_side": "host",
                            "modified_side": "pobbot",
                            "message": f"'{slug}' was deleted on Host but modified on PobBot.",
                        }
                    ],
                )
            )
        if core_text is not None:
            # Public atom (or overridden public atom) deleted on Host: NEVER delete --core; detach!
            return _with_asset_outcome(
                _SlugPlan(
                    slug=slug,
                    status="deleted_on_host",
                    origin="public",
                    archive_private=(priv_text is not None),
                    delete_base=True,
                    set_detached_on_host=True,
                )
            )
        # Private-only atom deleted cleanly on Host -> soft-archive private folder
        return _with_asset_outcome(
            _SlugPlan(
                slug=slug,
                status="deleted_on_host",
                origin="private",
                archive_private=True,
                delete_base=True,
                clear_state_entry=True,
            )
        )

    # Both PobBot and Host present, Base present
    host_changed = host_norm != base_proj
    pob_host_visible_changed = pob_proj != base_proj
    pob_any_changed = pob_norm != base_norm

    # T1: Clean (no change on either side)
    if not pob_any_changed and not host_changed:
        status = "upstream_update_clean" if upstream_merged_priv is not None else "clean"
        return _with_asset_outcome(_SlugPlan(slug=slug, status=status, origin=origin))

    # T6: Fast-forward PobBot -> Host (only PobBot changed)
    if pob_any_changed and not host_changed:
        status = "upstream_update_clean" if upstream_merged_priv is not None else "ff_pobbot_to_host"
        return _with_asset_outcome(
            _SlugPlan(
                slug=slug,
                status=status,
                origin=origin,
                write_host_text=pob_proj if pob_host_visible_changed else None,
                write_base_text=pob_norm,
            )
        )

    # T7: Fast-forward Host -> Private (only Host changed; or PobBot unchanged on host-visible fields)
    if not pob_any_changed and host_changed:
        ok_ff, merged_ff, _c_ff, _p_ff = merge_markdown_3way(
            base_norm,
            pob_norm,
            host_norm,
            host_side="right",
            left_label="pobbot",
            right_label="host",
            force_shareable_false=True,
        )
        merged_priv = (
            merged_ff
            if ok_ff
            else ensure_private_frontmatter(
                host_norm,
                preserve_from=pob_norm,
                force_shareable_false=True,
            )
        )
        new_origin = "private_override" if core_text is not None else "private"
        return _with_asset_outcome(
            _SlugPlan(
                slug=slug,
                status="ff_host_to_pobbot",
                origin=new_origin,
                write_private_text=merged_priv,
                write_base_text=merged_priv,
                write_base_upstream_text=_normalize_newlines(core_text)
                if (core_text is not None and base_up_text is None)
                else write_base_upstream,
            )
        )

    # T8 / T9: Both sides changed -> run YAML field-level + body diff3!
    ok_3w, merged_full, conflicts_3w, preview_3w = merge_markdown_3way(
        base_norm,
        pob_norm,
        host_norm,
        host_side="right",
        left_label="pobbot",
        right_label="host",
        force_shareable_false=True,
    )
    if not ok_3w:
        return _with_asset_outcome(
            _SlugPlan(
                slug=slug,
                status="three_way_conflict",
                origin=origin,
                has_conflict=True,
                conflict_kind="three_way_conflict",
                conflict_details=conflicts_3w,
                conflict_preview=preview_3w,
            )
        )

    merged_priv = ensure_private_frontmatter(
        merged_full,
        preserve_from=pob_norm,
        force_shareable_false=True,
    )
    merged_host = project_for_host(merged_priv, adapter)
    new_origin = "private_override" if core_text is not None else "private"
    return _with_asset_outcome(
        _SlugPlan(
            slug=slug,
            status="three_way_clean",
            origin=new_origin,
            write_private_text=merged_priv,
            write_host_text=merged_host,
            write_base_text=merged_priv,
            write_base_upstream_text=_normalize_newlines(core_text)
            if (core_text is not None and base_up_text is None)
            else write_base_upstream,
        )
    )


def _plan_all_slugs(
    *,
    core_dir: Path | None,
    private_dir: Path,
    host_dir: Path,
    host_assets_dir: Path | None,
    state_dir: Path,
    adapter: HostAdapter,
    slug_filter: str | None = None,
    adopt: str | None = None,
) -> tuple[dict[str, _SlugPlan], dict[str, Path], dict[str, Path], dict[str, Path], dict[str, Any]]:
    if core_dir is not None:
        _check_not_symlink(core_dir, "core-dir")
    _check_not_symlink(private_dir, "private-dir")
    _check_not_symlink(host_dir, "host-dir")
    _check_not_symlink(state_dir, "state-dir")
    if host_assets_dir is not None:
        _validate_host_assets_disjoint(host_dir, host_assets_dir)
        _scan_dir_reject_symlinks(host_assets_dir, "host-assets-dir")

    core_agents = _discover_core_agents(core_dir)
    private_atoms = _discover_private_atoms(private_dir)
    host_agents = _discover_host_agents(host_dir)
    state = _load_state(state_dir, adapter.name)

    all_slugs = sorted(
        set(core_agents) | set(private_atoms) | set(host_agents) | set((state.get("atoms") or {}).keys())
    )
    if slug_filter is not None:
        validate_slug(slug_filter)
        all_slugs = [slug_filter] if slug_filter in all_slugs else [slug_filter]

    plans: dict[str, _SlugPlan] = {}
    for slug in all_slugs:
        plans[slug] = _evaluate_slug(
            slug=slug,
            adapter=adapter,
            core_agents=core_agents,
            private_atoms=private_atoms,
            host_agents=host_agents,
            state=state,
            state_dir=state_dir,
            private_dir=private_dir,
            core_dir=core_dir,
            host_assets_dir=host_assets_dir,
            adopt=adopt,
        )
    return plans, core_agents, private_atoms, host_agents, state


def _build_projected_host_map(
    host_agents: dict[str, Path],
    plans: dict[str, _SlugPlan],
) -> dict[str, str]:
    projected: dict[str, str] = {}
    for slug, path in host_agents.items():
        projected[slug] = _read_utf8_strict(path, f"host:{slug}.md")
    for slug, plan in plans.items():
        if plan.has_conflict:
            continue
        if plan.delete_host:
            projected.pop(slug, None)
        elif plan.write_host_text is not None:
            projected[slug] = plan.write_host_text
    return projected


# ---------------------------------------------------------------------------
# Soft-Archive Helper
# ---------------------------------------------------------------------------


def _soft_archive_file(src: Path, archive_root: Path, rel_dst: str) -> None:
    if not src.exists() or not src.is_file():
        return
    dst = archive_root / rel_dst
    _atomic_write_bytes(dst, src.read_bytes())
    src.unlink()


def _soft_archive_dir(src_dir: Path, archive_root: Path, rel_dst: str) -> None:
    if not src_dir.exists() or not src_dir.is_dir():
        return
    _copy_tree_if_exists(src_dir, archive_root / rel_dst)
    shutil.rmtree(src_dir)


# ---------------------------------------------------------------------------
# Public Subcommands: status, diff, merge, resolve, promote, rollback
# ---------------------------------------------------------------------------


def sync_status(
    *,
    core_dir: Path | None,
    private_dir: Path,
    host: str = "antigravity",
    host_dir: Path | None = None,
    host_assets_dir: Path | None = None,
    state_dir: Path | None = None,
) -> SyncResult:
    try:
        adapter = get_host_adapter(host)
        eff_host_dir = host_dir if host_dir is not None else adapter.default_dir()
        eff_state_dir = state_dir if state_dir is not None else default_state_dir(adapter.name)

        plans, _core, _priv, host_agents, state = _plan_all_slugs(
            core_dir=core_dir,
            private_dir=private_dir,
            host_dir=eff_host_dir,
            host_assets_dir=host_assets_dir,
            state_dir=eff_state_dir,
            adapter=adapter,
        )

        projected = _build_projected_host_map(host_agents, plans)
        budget_ok, budget_info, budget_findings = validate_projected_host(projected, adapter)

        atoms_out: list[dict[str, Any]] = []
        conflicts_out: list[dict[str, Any]] = []
        for slug, plan in sorted(plans.items()):
            entry = {
                "slug": slug,
                "status": plan.status,
                "origin": plan.origin,
                "has_conflict": plan.has_conflict,
                "conflict_kind": plan.conflict_kind or None,
                "asset_actions": [
                    {"op": a["op"], "rel_path": a["rel_path"]} for a in plan.asset_actions
                ],
            }
            atoms_out.append(entry)
            if plan.has_conflict:
                conflicts_out.append(
                    {
                        "slug": slug,
                        "kind": plan.conflict_kind,
                        "details": plan.conflict_details,
                    }
                )

        # Also include any previously persisted unresolved conflicts
        persisted_conflicts = [
            slug
            for slug, info in (state.get("atoms") or {}).items()
            if isinstance(info, dict) and info.get("conflict") and slug not in {c["slug"] for c in conflicts_out}
        ]
        for slug in sorted(persisted_conflicts):
            conflicts_out.append(
                {
                    "slug": slug,
                    "kind": (state["atoms"][slug].get("conflict") or {}).get("kind", "unresolved"),
                    "details": (state["atoms"][slug].get("conflict") or {}).get("details", []),
                }
            )

        has_conflicts = len(conflicts_out) > 0
        ok = (not has_conflicts) and budget_ok
        code = CODE_OK
        if has_conflicts:
            code = CODE_SYNC_CONFLICT
        elif not budget_ok:
            code = CODE_HOST_BUDGET_EXCEEDED

        return SyncResult(
            ok=ok,
            code=code,
            data={
                "adapter": adapter.name,
                "host_dir": str(eff_host_dir),
                "private_dir": str(private_dir),
                "core_dir": str(core_dir) if core_dir else None,
                "state_dir": str(eff_state_dir),
                "atoms": atoms_out,
                "unresolved_conflicts": conflicts_out,
                "conflict_count": len(conflicts_out),
                "budget": budget_info,
            },
            findings=budget_findings,
        )
    except _SyncGateError as err:
        return SyncResult(ok=False, code=err.code, data={}, findings=[err.finding])


def sync_diff(
    *,
    slug: str | None,
    core_dir: Path | None,
    private_dir: Path,
    host: str = "antigravity",
    host_dir: Path | None = None,
    host_assets_dir: Path | None = None,
    state_dir: Path | None = None,
) -> SyncResult:
    try:
        adapter = get_host_adapter(host)
        eff_host_dir = host_dir if host_dir is not None else adapter.default_dir()
        eff_state_dir = state_dir if state_dir is not None else default_state_dir(adapter.name)

        if slug is not None:
            validate_slug(slug)

        plans, core_agents, private_atoms, host_agents, _state = _plan_all_slugs(
            core_dir=core_dir,
            private_dir=private_dir,
            host_dir=eff_host_dir,
            host_assets_dir=host_assets_dir,
            state_dir=eff_state_dir,
            adapter=adapter,
            slug_filter=slug,
        )

        diffs: list[dict[str, Any]] = []
        for s, plan in sorted(plans.items()):
            if slug is None and plan.status == "clean" and not plan.has_conflict:
                continue
            core_path = core_agents.get(s)
            priv_path = private_atoms.get(s)
            host_path = host_agents.get(s)
            base_path = _base_file_path(eff_state_dir, s)

            pob_text = (
                _read_utf8_strict(priv_path, f"private:{s}/ATOM.md")
                if priv_path
                else (_read_utf8_strict(core_path, f"core:{s}.md") if core_path else "")
            )
            pob_proj = project_for_host(pob_text, adapter) if pob_text else ""
            host_text = _read_utf8_strict(host_path, f"host:{s}.md") if host_path else ""
            base_text = _read_utf8_strict(base_path, f"base:{s}.md") if base_path.is_file() else ""
            base_proj = project_for_host(base_text, adapter) if base_text else ""

            if slug is not None and not pob_text and not host_text and not base_text:
                raise _SyncGateError(
                    CODE_SYNC_INVALID_INPUT,
                    "sync-slug-not-found",
                    f"Atom slug '{slug}' not found in core, private, host, or sync state.",
                    "Run 'pob-atoms sync status --json' to list known slugs.",
                    path=slug,
                )

            pob_vs_host = "".join(
                difflib.unified_diff(
                    pob_proj.splitlines(keepends=True),
                    host_text.splitlines(keepends=True),
                    fromfile=f"pobbot-projected/{s}.md",
                    tofile=f"host/{s}.md",
                )
            )
            base_vs_pob = "".join(
                difflib.unified_diff(
                    base_proj.splitlines(keepends=True),
                    pob_proj.splitlines(keepends=True),
                    fromfile=f"base/{s}.md",
                    tofile=f"pobbot-projected/{s}.md",
                )
            )
            base_vs_host = "".join(
                difflib.unified_diff(
                    base_proj.splitlines(keepends=True),
                    host_text.splitlines(keepends=True),
                    fromfile=f"base/{s}.md",
                    tofile=f"host/{s}.md",
                )
            )

            diffs.append(
                {
                    "slug": s,
                    "status": plan.status,
                    "origin": plan.origin,
                    "has_conflict": plan.has_conflict,
                    "conflict_kind": plan.conflict_kind or None,
                    "conflict_details": plan.conflict_details,
                    "pobbot_vs_host": pob_vs_host,
                    "base_vs_pobbot": base_vs_pob,
                    "base_vs_host": base_vs_host,
                    "asset_actions": [
                        {"op": a["op"], "rel_path": a["rel_path"]} for a in plan.asset_actions
                    ],
                }
            )

        return SyncResult(
            ok=True,
            code=CODE_OK,
            data={
                "adapter": adapter.name,
                "diffs": diffs,
            },
            findings=[],
        )
    except _SyncGateError as err:
        return SyncResult(ok=False, code=err.code, data={}, findings=[err.finding])


def _apply_plans(
    *,
    plans: dict[str, _SlugPlan],
    state: dict[str, Any],
    state_dir: Path,
    private_dir: Path,
    host_dir: Path,
    host_assets_dir: Path | None,
    adapter: HostAdapter,
    dry_run: bool,
    host_agents: dict[str, Path],
) -> SyncResult:
    # 1. Pre-write full projected host budget gate
    projected = _build_projected_host_map(host_agents, plans)
    budget_ok, budget_info, budget_findings = validate_projected_host(projected, adapter)
    if not budget_ok:
        return SyncResult(
            ok=False,
            code=CODE_HOST_BUDGET_EXCEEDED,
            data={
                "adapter": adapter.name,
                "dry_run": dry_run,
                "budget": budget_info,
                "applied": [],
                "conflicts": [],
            },
            findings=budget_findings,
        )

    conflicts_out: list[dict[str, Any]] = []
    actions_out: list[dict[str, Any]] = []

    for slug, plan in sorted(plans.items()):
        if plan.has_conflict:
            conflicts_out.append(
                {
                    "slug": slug,
                    "status": plan.status,
                    "kind": plan.conflict_kind,
                    "details": plan.conflict_details,
                }
            )
            continue
        if (
            plan.write_host_text is not None
            or plan.delete_host
            or plan.write_private_text is not None
            or plan.archive_private
            or plan.write_base_text is not None
            or plan.delete_base
            or plan.write_base_upstream_text is not None
            or plan.set_detached_on_host is not None
            or plan.clear_state_entry
            or plan.asset_actions
        ):
            actions_out.append(
                {
                    "slug": slug,
                    "status": plan.status,
                    "origin": plan.origin,
                    "write_host": plan.write_host_text is not None,
                    "delete_host": plan.delete_host,
                    "write_private": plan.write_private_text is not None,
                    "archive_private": plan.archive_private,
                    "detached_on_host": plan.set_detached_on_host,
                    "asset_actions": [
                        {"op": a["op"], "rel_path": a["rel_path"]} for a in plan.asset_actions
                    ],
                }
            )

    if dry_run:
        has_conflicts = len(conflicts_out) > 0
        code = CODE_OK
        if has_conflicts:
            if all(c["kind"] == "adopt_required" for c in conflicts_out):
                code = CODE_SYNC_ADOPT_REQUIRED
            else:
                code = CODE_SYNC_CONFLICT
        return SyncResult(
            ok=not has_conflicts,
            code=code,
            data={
                "adapter": adapter.name,
                "dry_run": True,
                "planned": actions_out,
                "conflicts": conflicts_out,
                "conflict_count": len(conflicts_out),
                "budget": budget_info,
            },
            findings=budget_findings,
        )

    run_id = _new_run_id()
    snapshot_path: Path | None = None

    # Gather all touched live files for pre-apply snapshot
    touched_files: list[tuple[str, str, Path]] = []
    for slug, plan in sorted(plans.items()):
        if plan.has_conflict:
            continue
        if plan.write_host_text is not None or plan.delete_host:
            touched_files.append(("host", f"{slug}.md", host_dir / f"{slug}.md"))
        if plan.write_private_text is not None:
            touched_files.append(("private", f"{slug}/ATOM.md", private_dir / slug / "ATOM.md"))
        if plan.archive_private:
            slug_dir = private_dir / slug
            if slug_dir.is_dir():
                for dirpath, _dn, fns in os.walk(slug_dir, followlinks=False):
                    for fn in sorted(fns):
                        fp = Path(dirpath) / fn
                        if fp.is_file() and not fp.is_symlink():
                            rel = fp.relative_to(private_dir).as_posix()
                            touched_files.append(("private", rel, fp))
        for act in plan.asset_actions:
            dst = act["dst_path"]
            op = act["op"]
            if op in ("binary_ff_pobbot_to_host", "binary_archive_host") and host_assets_dir is not None:
                touched_files.append(("host_assets", f"{slug}/{act['rel_path']}", dst))
            elif op in ("binary_ff_host_to_pobbot", "binary_ff_upstream_to_private", "binary_archive_private"):
                touched_files.append(("private", f"{slug}/{act['rel_path']}", dst))

    if touched_files or actions_out or conflicts_out:
        snapshot_path = _create_pre_apply_snapshot(
            state_dir=state_dir,
            run_id=run_id,
            touched_files=touched_files,
            adapter_name=adapter.name,
        )

    archive_root = state_dir / "_archive" / run_id
    atoms_state = state.setdefault("atoms", {})

    # Apply non-conflicted plans atomically; record conflicts safely in state_dir/conflicts/ ONLY
    for slug, plan in sorted(plans.items()):
        if plan.has_conflict:
            c_entry = dict(atoms_state.get(slug) or {})
            conflict_file: str | None = None
            if plan.conflict_preview:
                cpath = _conflict_file_path(state_dir, slug, upstream=plan.conflict_upstream)
                _atomic_write_text(cpath, plan.conflict_preview)
                conflict_file = str(cpath)
            c_entry["origin"] = plan.origin
            c_entry["conflict"] = {
                "kind": plan.conflict_kind,
                "details": plan.conflict_details,
                "conflict_file": conflict_file,
                "run_id": run_id,
            }
            if plan.next_assets:
                c_entry["assets"] = plan.next_assets
            atoms_state[slug] = c_entry
            continue

        # Cleanly clear any previous conflict file on this slug
        for upstream_flag in (False, True):
            old_cf = _conflict_file_path(state_dir, slug, upstream=upstream_flag)
            if old_cf.exists():
                old_cf.unlink()

        if plan.write_private_text is not None:
            _atomic_write_text(private_dir / slug / "ATOM.md", plan.write_private_text)
        if plan.archive_private:
            priv_slug_dir = private_dir / slug
            if priv_slug_dir.is_dir():
                _soft_archive_dir(priv_slug_dir, private_dir / "_archive" / run_id, slug)

        if plan.write_host_text is not None:
            _atomic_write_text(host_dir / f"{slug}.md", plan.write_host_text)
        if plan.delete_host:
            _soft_archive_file(host_dir / f"{slug}.md", archive_root, f"host/{slug}.md")

        # Apply companion binary asset actions (NEVER touches state_dir/base/ or host_dir agents/)
        for act in plan.asset_actions:
            op = act["op"]
            if op in ("binary_ff_pobbot_to_host", "binary_ff_host_to_pobbot", "binary_ff_upstream_to_private"):
                src_p: Path = act["src_path"]
                dst_p: Path = act["dst_path"]
                _atomic_write_bytes(dst_p, src_p.read_bytes())
            elif op == "binary_archive_host":
                _soft_archive_file(act["dst_path"], archive_root, f"host_assets/{slug}/{act['rel_path']}")
            elif op == "binary_archive_private":
                _soft_archive_file(
                    act["dst_path"],
                    private_dir / "_archive" / run_id,
                    f"{slug}/{act['rel_path']}",
                )

        if plan.write_base_text is not None:
            _atomic_write_text(_base_file_path(state_dir, slug), plan.write_base_text)
        if plan.delete_base:
            bp = _base_file_path(state_dir, slug)
            if bp.exists():
                bp.unlink()

        if plan.write_base_upstream_text is not None:
            _atomic_write_text(_base_upstream_path(state_dir, slug), plan.write_base_upstream_text)

        if plan.clear_state_entry:
            atoms_state.pop(slug, None)
            bup = _base_upstream_path(state_dir, slug)
            if bup.exists():
                bup.unlink()
        else:
            entry = dict(atoms_state.get(slug) or {})
            entry["origin"] = plan.origin
            entry.pop("conflict", None)
            if plan.set_detached_on_host is not None:
                entry["detached_on_host"] = plan.set_detached_on_host
            else:
                entry.setdefault("detached_on_host", False)
            if plan.write_base_text is not None:
                entry["base_sha256"] = sha256_text(plan.write_base_text)
                entry["host_base_sha256"] = sha256_text(project_for_host(plan.write_base_text, adapter))
            if plan.write_base_upstream_text is not None:
                entry["upstream_base_sha256"] = sha256_text(plan.write_base_upstream_text)
            entry["assets"] = plan.next_assets
            atoms_state[slug] = entry

    runs = list(state.get("runs") or [])
    runs.append(
        {
            "run_id": run_id,
            "created_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
            "applied_count": len(actions_out),
            "conflict_count": len(conflicts_out),
        }
    )
    state["runs"] = runs[-20:]
    _save_state(state_dir, state)

    has_conflicts = len(conflicts_out) > 0
    code = CODE_OK
    if has_conflicts:
        if all(c["kind"] == "adopt_required" for c in conflicts_out):
            code = CODE_SYNC_ADOPT_REQUIRED
        else:
            code = CODE_SYNC_CONFLICT

    return SyncResult(
        ok=not has_conflicts,
        code=code,
        data={
            "adapter": adapter.name,
            "dry_run": False,
            "run_id": run_id,
            "snapshot_dir": str(snapshot_path) if snapshot_path else None,
            "applied": actions_out,
            "conflicts": conflicts_out,
            "conflict_count": len(conflicts_out),
            "budget": budget_info,
        },
        findings=budget_findings,
    )


def sync_merge(
    *,
    core_dir: Path | None,
    private_dir: Path,
    host: str = "antigravity",
    host_dir: Path | None = None,
    host_assets_dir: Path | None = None,
    state_dir: Path | None = None,
    dry_run: bool = False,
    adopt: str | None = None,
    slug: str | None = None,
) -> SyncResult:
    try:
        if adopt is not None and adopt not in ("pobbot", "host"):
            raise _SyncGateError(
                CODE_SYNC_INVALID_INPUT,
                "sync-invalid-adopt",
                f"Invalid --adopt value {adopt!r}.",
                "Use '--adopt pobbot' or '--adopt host'.",
            )
        if slug is not None:
            validate_slug(slug)

        adapter = get_host_adapter(host)
        eff_host_dir = host_dir if host_dir is not None else adapter.default_dir()
        eff_state_dir = state_dir if state_dir is not None else default_state_dir(adapter.name)

        with SyncLock(eff_state_dir):
            plans, _core, _priv, host_agents, state = _plan_all_slugs(
                core_dir=core_dir,
                private_dir=private_dir,
                host_dir=eff_host_dir,
                host_assets_dir=host_assets_dir,
                state_dir=eff_state_dir,
                adapter=adapter,
                slug_filter=slug,
                adopt=adopt,
            )
            return _apply_plans(
                plans=plans,
                state=state,
                state_dir=eff_state_dir,
                private_dir=private_dir,
                host_dir=eff_host_dir,
                host_assets_dir=host_assets_dir,
                adapter=adapter,
                dry_run=dry_run,
                host_agents=host_agents,
            )
    except _SyncGateError as err:
        return SyncResult(ok=False, code=err.code, data={}, findings=[err.finding])


def sync_resolve(
    *,
    slug: str,
    keep: str,
    asset: str | None = None,
    core_dir: Path | None,
    private_dir: Path,
    host: str = "antigravity",
    host_dir: Path | None = None,
    host_assets_dir: Path | None = None,
    state_dir: Path | None = None,
) -> SyncResult:
    try:
        validate_slug(slug)
        if keep not in ("pobbot", "host", "upstream", "local"):
            raise _SyncGateError(
                CODE_SYNC_INVALID_INPUT,
                "sync-invalid-keep",
                f"Invalid --keep strategy {keep!r}.",
                "Use one of: pobbot, host, upstream, local.",
            )
        norm_asset = validate_rel_asset_path(asset) if asset is not None else None

        adapter = get_host_adapter(host)
        eff_host_dir = host_dir if host_dir is not None else adapter.default_dir()
        eff_state_dir = state_dir if state_dir is not None else default_state_dir(adapter.name)

        with SyncLock(eff_state_dir):
            if core_dir is not None:
                _check_not_symlink(core_dir, "core-dir")
            _check_not_symlink(private_dir, "private-dir")
            _check_not_symlink(eff_host_dir, "host-dir")
            if host_assets_dir is not None:
                _validate_host_assets_disjoint(eff_host_dir, host_assets_dir)
                _scan_dir_reject_symlinks(host_assets_dir, "host-assets-dir")

            core_agents = _discover_core_agents(core_dir)
            private_atoms = _discover_private_atoms(private_dir)
            host_agents = _discover_host_agents(eff_host_dir)
            state = _load_state(eff_state_dir, adapter.name)
            atoms_state = state.setdefault("atoms", {})
            cur_entry = dict(atoms_state.get(slug) or {})

            # Binary companion asset resolution
            if norm_asset is not None:
                priv_file = private_dir / slug / norm_asset
                host_file = (host_assets_dir / slug / norm_asset) if host_assets_dir is not None else None
                up_file = (core_dir / "core" / "assets" / slug / norm_asset) if core_dir is not None else None
                run_id = _new_run_id()

                touched: list[tuple[str, str, Path]] = []
                if priv_file.exists():
                    touched.append(("private", f"{slug}/{norm_asset}", priv_file))
                if host_file is not None:
                    touched.append(("host_assets", f"{slug}/{norm_asset}", host_file))
                snapshot_dir = _create_pre_apply_snapshot(
                    state_dir=eff_state_dir,
                    run_id=run_id,
                    touched_files=touched,
                    adapter_name=adapter.name,
                )

                assets_map = dict(cur_entry.get("assets") or {})
                if keep == "pobbot":
                    if host_file is None:
                        raise _SyncGateError(
                            CODE_SYNC_INVALID_INPUT,
                            "sync-missing-host-assets-dir",
                            "Resolving binary asset with --keep pobbot requires --host-assets-dir.",
                            "Pass --host-assets-dir <dir>.",
                        )
                    if not priv_file.is_file():
                        _soft_archive_file(host_file, eff_state_dir / "_archive" / run_id, f"host_assets/{slug}/{norm_asset}")
                        assets_map.pop(norm_asset, None)
                    else:
                        raw = priv_file.read_bytes()
                        _atomic_write_bytes(host_file, raw)
                        assets_map[norm_asset] = {
                            "rel_path": norm_asset,
                            "kind": "binary",
                            "base_sha256": sha256_bytes(raw),
                            "byte_len": len(raw),
                        }
                elif keep == "host":
                    if host_file is None or not host_file.is_file():
                        if priv_file.is_file():
                            _soft_archive_file(
                                priv_file,
                                private_dir / "_archive" / run_id,
                                f"{slug}/{norm_asset}",
                            )
                        assets_map.pop(norm_asset, None)
                    else:
                        raw = host_file.read_bytes()
                        _atomic_write_bytes(priv_file, raw)
                        assets_map[norm_asset] = {
                            "rel_path": norm_asset,
                            "kind": "binary",
                            "base_sha256": sha256_bytes(raw),
                            "byte_len": len(raw),
                        }
                elif keep == "upstream":
                    if up_file is None or not up_file.is_file():
                        raise _SyncGateError(
                            CODE_SYNC_INVALID_INPUT,
                            "sync-missing-upstream-asset",
                            f"Upstream asset not found for '{slug}/{norm_asset}'.",
                            "Verify --core and --asset path.",
                        )
                    raw = up_file.read_bytes()
                    _atomic_write_bytes(priv_file, raw)
                    sha = sha256_bytes(raw)
                    assets_map[norm_asset] = {
                        "rel_path": norm_asset,
                        "kind": "binary",
                        "base_sha256": sha,
                        "upstream_base_sha256": sha,
                        "byte_len": len(raw),
                    }
                elif keep == "local":
                    if not priv_file.is_file():
                        raise _SyncGateError(
                            CODE_SYNC_INVALID_INPUT,
                            "sync-missing-local-asset",
                            f"Local private asset not found for '{slug}/{norm_asset}'.",
                            "Verify --private-dir and --asset path.",
                        )
                    raw = priv_file.read_bytes()
                    up_sha = sha256_bytes(up_file.read_bytes()) if (up_file and up_file.is_file()) else None
                    assets_map[norm_asset] = {
                        "rel_path": norm_asset,
                        "kind": "binary",
                        "base_sha256": sha256_bytes(raw),
                        "byte_len": len(raw),
                        **({"upstream_base_sha256": up_sha} if up_sha is not None else {}),
                    }

                cur_entry["assets"] = assets_map
                cur_entry.pop("conflict", None)
                atoms_state[slug] = cur_entry
                _save_state(eff_state_dir, state)
                return SyncResult(
                    ok=True,
                    code=CODE_OK,
                    data={
                        "adapter": adapter.name,
                        "slug": slug,
                        "asset": norm_asset,
                        "keep": keep,
                        "run_id": run_id,
                        "snapshot_dir": str(snapshot_dir),
                    },
                    findings=[],
                )

            # Markdown atom resolution
            core_path = core_agents.get(slug)
            priv_path = private_atoms.get(slug)
            host_path = host_agents.get(slug)

            core_text = _read_utf8_strict(core_path, f"core:{slug}.md") if core_path else None
            priv_text = _read_utf8_strict(priv_path, f"private:{slug}/ATOM.md") if priv_path else None
            host_text = _read_utf8_strict(host_path, f"host:{slug}.md") if host_path else None
            pob_text = priv_text if priv_text is not None else core_text

            plan = _SlugPlan(
                slug=slug,
                status=f"resolved_{keep}",
                origin=str(cur_entry.get("origin") or ("private_override" if (core_text and priv_text) else ("private" if priv_text else "public"))),
                next_assets=dict(cur_entry.get("assets") or {}),
            )

            if keep == "pobbot":
                if pob_text is None:
                    # PobBot deleted it -> soft-archive host
                    plan.delete_host = host_text is not None
                    plan.delete_base = True
                    plan.clear_state_entry = True
                else:
                    plan.write_host_text = project_for_host(pob_text, adapter)
                    plan.write_base_text = _normalize_newlines(pob_text)
                    plan.set_detached_on_host = False
            elif keep == "host":
                if host_text is None:
                    # Host deleted it -> soft-archive private or detach public
                    if core_text is not None:
                        plan.archive_private = priv_text is not None
                        plan.delete_base = True
                        plan.set_detached_on_host = True
                        plan.origin = "public"
                    else:
                        plan.archive_private = priv_text is not None
                        plan.delete_base = True
                        plan.clear_state_entry = True
                else:
                    merged_priv = ensure_private_frontmatter(
                        host_text,
                        preserve_from=pob_text,
                        force_shareable_false=True,
                    )
                    plan.write_private_text = merged_priv
                    plan.write_base_text = merged_priv
                    plan.set_detached_on_host = False
                    plan.origin = "private_override" if core_text is not None else "private"
                    if core_text is not None:
                        plan.write_base_upstream_text = _normalize_newlines(core_text)
            elif keep == "upstream":
                if core_text is None:
                    raise _SyncGateError(
                        CODE_SYNC_INVALID_INPUT,
                        "sync-missing-upstream",
                        f"Cannot resolve '{slug}' with --keep upstream: not found in --core.",
                        "Pass --core pointing to the upstream repository or use --keep pobbot|host.",
                        path=slug,
                    )
                adopted_up = ensure_private_frontmatter(
                    core_text,
                    preserve_from=priv_text,
                    force_shareable_false=True,
                )
                plan.origin = "private_override"
                plan.write_private_text = adopted_up
                plan.write_host_text = project_for_host(adopted_up, adapter)
                plan.write_base_text = adopted_up
                plan.write_base_upstream_text = _normalize_newlines(core_text)
                plan.set_detached_on_host = False
            elif keep == "local":
                if priv_text is None:
                    raise _SyncGateError(
                        CODE_SYNC_INVALID_INPUT,
                        "sync-missing-local",
                        f"Cannot resolve '{slug}' with --keep local: not found in --private-dir.",
                        "Verify --private-dir or use --keep upstream|host.",
                        path=slug,
                    )
                kept_local = ensure_private_frontmatter(priv_text, force_shareable_false=True)
                plan.origin = "private_override" if core_text is not None else "private"
                plan.write_private_text = kept_local
                plan.write_host_text = project_for_host(kept_local, adapter)
                plan.write_base_text = kept_local
                if core_text is not None:
                    plan.write_base_upstream_text = _normalize_newlines(core_text)
                plan.set_detached_on_host = False

            res = _apply_plans(
                plans={slug: plan},
                state=state,
                state_dir=eff_state_dir,
                private_dir=private_dir,
                host_dir=eff_host_dir,
                host_assets_dir=host_assets_dir,
                adapter=adapter,
                dry_run=False,
                host_agents=host_agents,
            )
            res.data["slug"] = slug
            res.data["keep"] = keep
            return res
    except _SyncGateError as err:
        return SyncResult(ok=False, code=err.code, data={}, findings=[err.finding])


def sync_promote(
    *,
    slug: str,
    upstream_repo: Path,
    private_dir: Path,
    dry_run: bool = False,
    deny_terms_path: Path | None = None,
    load_default_deny_terms: bool = True,
) -> SyncResult:
    """Promote a private atom to an upstream OSS repo through strict-oss + binary firewall."""
    try:
        validate_slug(slug)
        _check_not_symlink(private_dir, "private-dir")
        _check_not_symlink(upstream_repo, "upstream-repo")

        if not upstream_repo.is_dir():
            raise _SyncGateError(
                CODE_SYNC_INVALID_INPUT,
                "promote-missing-upstream-repo",
                f"Upstream repository directory does not exist: '{upstream_repo}'.",
                "Pass a valid --upstream-repo directory.",
                path=str(upstream_repo),
            )
        _check_not_symlink(upstream_repo / "core", "upstream-repo/core")
        _check_not_symlink(upstream_repo / "core" / "agents", "upstream-repo/core/agents")

        priv_slug_dir = private_dir / slug
        _check_not_symlink(priv_slug_dir, f"private:{slug}")
        atom_path = priv_slug_dir / "ATOM.md"
        if not atom_path.is_file():
            raise _SyncGateError(
                CODE_SYNC_INVALID_INPUT,
                "promote-missing-private-atom",
                f"Private atom not found at '{atom_path}'.",
                "Ensure the slug exists under --private-dir/<slug>/ATOM.md.",
                path=str(atom_path),
            )
        _scan_dir_reject_symlinks(priv_slug_dir, f"private:{slug}")

        findings: list[dict[str, Any]] = []

        # 1. Load deny terms
        deny_terms: list[str] = []
        if deny_terms_path is not None:
            _check_not_symlink(deny_terms_path, "deny-terms")
            if not deny_terms_path.is_file():
                raise _SyncGateError(
                    CODE_SYNC_INVALID_INPUT,
                    "promote-missing-deny-terms",
                    f"Specified --deny-terms file does not exist: '{deny_terms_path}'.",
                    "Provide a valid deny-terms.txt file or omit --deny-terms.",
                    path=str(deny_terms_path),
                )
            deny_terms.extend(load_deny_terms(deny_terms_path))
        if load_default_deny_terms:
            default_dt = _default_deny_terms_path()
            if default_dt.is_file() and (
                deny_terms_path is None or default_dt.resolve() != deny_terms_path.resolve()
            ):
                deny_terms.extend(load_deny_terms(default_dt))

        # 2. Enforce 9-prefix OSS naming
        prefix = slug.split("-", 1)[0] if "-" in slug else ""
        if prefix not in VALID_9_PREFIXES or "-" not in slug:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="oss-invalid-9prefix",
                    path=f"core/agents/{slug}.md",
                    line=1,
                    message=(
                        f"Promoted agent slug '{slug}' does not follow the 9-prefix grammar "
                        f"{list(VALID_9_PREFIXES)}."
                    ),
                    fix=f"Rename slug to start with one of {', '.join(p + '-*' for p in VALID_9_PREFIXES)}.",
                )
            )

        # 3. Clean candidate Markdown & Antigravity + English + Safety + Strict-OSS checks
        raw_atom = _read_utf8_strict(atom_path, f"private:{slug}/ATOM.md")
        candidate_md = strip_for_public_promote(raw_atom)
        target_rel = f"core/agents/{slug}.md"

        _meta, fm_findings = parse_agent_frontmatter(
            text=candidate_md,
            rel_path=target_rel,
            stem=slug,
        )
        findings.extend(fm_findings)
        findings.extend(check_agent_english_body(text=candidate_md, rel_path=target_rel))
        findings.extend(_scan_invisible_unicode(candidate_md, target_rel))
        findings.extend(_scan_text_safety(candidate_md, target_rel))
        findings.extend(_scan_strict_oss(candidate_md, target_rel, deny_terms=deny_terms))

        # 4. Companion asset binary firewall + strict-oss text scan
        companions = _discover_companion_files(priv_slug_dir, exclude_atom_md=True)
        promoted_companions: list[tuple[str, bytes, Path]] = []

        for rel, fpath in sorted(companions.items()):
            validate_rel_asset_path(rel)
            raw = fpath.read_bytes()
            sfx = fpath.suffix.lower()
            comp_rel = f"{slug}/{rel}"

            # Hard block forbidden office/db/key/archive extensions
            if sfx in PROMOTE_BLOCKED_EXTENSIONS or fpath.name.lower() in (".env", "deny-terms.txt"):
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="promote-binary-blocked",
                        path=comp_rel,
                        line=1,
                        message=(
                            f"Forbidden private/office/database binary '{comp_rel}' "
                            f"('{sfx or fpath.name}') is blocked from OSS promotion."
                        ),
                        fix="Keep proprietary documents, decks, spreadsheets, PDFs, and databases strictly in your private folder.",
                    )
                )
                continue

            is_bin = is_binary_file(fpath, raw)
            if sfx in PROMOTE_ALLOWED_OSS_IMAGE_EXTENSIONS:
                if len(raw) > PROMOTE_MAX_IMAGE_BYTES:
                    findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="promote-binary-too-large",
                            path=comp_rel,
                            line=1,
                            message=(
                                f"OSS image '{comp_rel}' is {len(raw)} bytes, exceeding the "
                                f"1 MiB ({PROMOTE_MAX_IMAGE_BYTES} B) promotion limit."
                            ),
                            fix="Compress or resize the image to <= 1 MiB before promoting to OSS.",
                        )
                    )
                    continue
                if sfx == ".svg":
                    try:
                        svg_text = raw.decode("utf-8")
                    except UnicodeDecodeError:
                        findings.append(
                            _make_finding(
                                severity="ERROR",
                                rule="promote-invalid-svg",
                                path=comp_rel,
                                line=1,
                                message=f"SVG file '{comp_rel}' is not valid UTF-8.",
                                fix="Re-export SVG as clean UTF-8 XML.",
                            )
                        )
                        continue
                    findings.extend(_scan_invisible_unicode(svg_text, comp_rel))
                    findings.extend(_scan_text_safety(svg_text, comp_rel))
                    findings.extend(_scan_strict_oss(svg_text, comp_rel, deny_terms=deny_terms))
            elif is_bin:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="promote-binary-blocked",
                        path=comp_rel,
                        line=1,
                        message=(
                            f"Non-allowlisted binary file '{comp_rel}' is blocked from OSS promotion. "
                            "Only .png/.svg/.webp <= 1 MiB are allowed."
                        ),
                        fix="Remove binary blobs or replace with allowed OSS assets (.png/.svg/.webp <= 1 MiB).",
                    )
                )
                continue
            else:
                text = raw.decode("utf-8")
                findings.extend(_scan_invisible_unicode(text, comp_rel))
                findings.extend(_scan_text_safety(text, comp_rel))
                findings.extend(_scan_strict_oss(text, comp_rel, deny_terms=deny_terms))

            # Determine clean destination inside upstream repo
            if rel.startswith("skills/"):
                dst_path = upstream_repo / "core" / rel
            else:
                dst_path = upstream_repo / "core" / "assets" / slug / rel
            if not is_within_dir(dst_path.parent, upstream_repo.resolve()):
                raise _SyncGateError(
                    CODE_SYNC_INVALID_INPUT,
                    "promote-path-escape",
                    f"Destination path escapes upstream repo: '{rel}'.",
                    "Use clean relative companion paths.",
                    path=rel,
                )
            promoted_companions.append((rel, raw, dst_path))

        # 5. Projected Antigravity budget check on upstream repo
        existing_core = _discover_core_agents(upstream_repo)
        projected_upstream: dict[str, str] = {
            s: _read_utf8_strict(p, f"core:{s}.md") for s, p in existing_core.items()
        }
        projected_upstream[slug] = candidate_md
        budget_ok, budget_info, budget_findings = validate_projected_host(
            projected_upstream,
            HOST_ADAPTERS["antigravity"],
        )
        # Only add total budget error (individual file errors for candidate already reported above)
        for bf in budget_findings:
            if bf["rule"] == "ag-budget-exceeded":
                findings.append(bf)

        error_count = sum(1 for f in findings if f["severity"] == "ERROR")
        if error_count > 0 or not budget_ok:
            return SyncResult(
                ok=False,
                code=CODE_SYNC_PROMOTE_BLOCKED,
                data={
                    "slug": slug,
                    "dry_run": dry_run,
                    "target_agent_path": str(upstream_repo / "core" / "agents" / f"{slug}.md"),
                    "error_count": error_count,
                    "budget": budget_info,
                },
                findings=findings,
            )

        target_agent_path = upstream_repo / "core" / "agents" / f"{slug}.md"
        upstream_resolved = upstream_repo.resolve()
        _check_not_symlink(upstream_repo / "core", "upstream-repo/core")
        _check_not_symlink(upstream_repo / "core" / "agents", "upstream-repo/core/agents")
        _check_not_symlink(target_agent_path, f"upstream-repo/core/agents/{slug}.md")
        if not is_within_dir(target_agent_path.parent, upstream_resolved):
            raise _SyncGateError(
                CODE_SYNC_SYMLINK_REJECTED,
                "promote-target-escape",
                f"Target agent directory escapes upstream repo: '{target_agent_path.parent}'.",
                "Remove escaping symlinks under upstream-repo/core/agents/.",
                path=f"core/agents/{slug}.md",
            )
        written_paths = [str(target_agent_path)] + [str(dst) for _, _, dst in promoted_companions]

        if not dry_run:
            _atomic_write_text(target_agent_path, candidate_md)
            for _rel, raw, dst_path in promoted_companions:
                _atomic_write_bytes(dst_path, raw)

        return SyncResult(
            ok=True,
            code=CODE_OK,
            data={
                "slug": slug,
                "dry_run": dry_run,
                "target_agent_path": str(target_agent_path),
                "written_paths": written_paths,
                "companion_count": len(promoted_companions),
                "error_count": 0,
                "budget": budget_info,
            },
            findings=findings,
        )
    except _SyncGateError as err:
        return SyncResult(ok=False, code=err.code, data={}, findings=[err.finding])


def sync_rollback(
    *,
    run_id: str | None = None,
    private_dir: Path,
    host: str = "antigravity",
    host_dir: Path | None = None,
    host_assets_dir: Path | None = None,
    state_dir: Path | None = None,
) -> SyncResult:
    """Restore byte-for-byte pre-apply state from a snapshot in the 5-run ring buffer."""
    try:
        adapter = get_host_adapter(host)
        eff_host_dir = host_dir if host_dir is not None else adapter.default_dir()
        eff_state_dir = state_dir if state_dir is not None else default_state_dir(adapter.name)

        with SyncLock(eff_state_dir):
            _check_not_symlink(private_dir, "private-dir")
            _check_not_symlink(eff_host_dir, "host-dir")
            _validate_host_assets_disjoint(eff_host_dir, host_assets_dir)
            snapshots_root = eff_state_dir / "snapshots"
            if not snapshots_root.is_dir():
                raise _SyncGateError(
                    CODE_SYNC_ROLLBACK_ERROR,
                    "rollback-no-snapshots",
                    f"No sync snapshots found in '{snapshots_root}'.",
                    "Run 'pob-atoms sync merge' before attempting rollback.",
                    path=str(snapshots_root),
                )

            if run_id is not None:
                if not _RUN_ID_RE.match(run_id) or ".." in run_id:
                    raise _SyncGateError(
                        CODE_SYNC_ROLLBACK_ERROR,
                        "rollback-invalid-run-id",
                        f"Invalid run_id {run_id!r}.",
                        "Provide a valid snapshot run_id.",
                        path=run_id,
                    )
                run_dir = snapshots_root / run_id
            else:
                runs = sorted(
                    [d for d in snapshots_root.iterdir() if d.is_dir() and (d / "manifest.json").is_file()],
                    key=lambda p: p.name,
                )
                if not runs:
                    raise _SyncGateError(
                        CODE_SYNC_ROLLBACK_ERROR,
                        "rollback-no-snapshots",
                        f"No snapshot manifests found in '{snapshots_root}'.",
                        "Run 'pob-atoms sync merge' before attempting rollback.",
                        path=str(snapshots_root),
                    )
                run_dir = runs[-1]
                run_id = run_dir.name

            manifest_path = run_dir / "manifest.json"
            if not manifest_path.is_file():
                raise _SyncGateError(
                    CODE_SYNC_ROLLBACK_ERROR,
                    "rollback-run-not-found",
                    f"Snapshot run '{run_id}' does not exist.",
                    "List available snapshots under <state-dir>/snapshots/.",
                    path=str(manifest_path),
                )

            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            files_dir = run_dir / "files"
            _check_not_symlink(files_dir, "snapshot/files")
            files_dir_resolved = files_dir.resolve()
            restored: list[str] = []
            removed: list[str] = []

            for entry in manifest.get("files", []):
                scope = entry["scope"]
                rel = validate_rel_asset_path(entry["rel_path"])
                if scope == "host":
                    target = eff_host_dir / rel
                elif scope == "private":
                    target = private_dir / rel
                elif scope == "host_assets":
                    if host_assets_dir is None:
                        continue
                    target = host_assets_dir / rel
                else:
                    continue

                if entry.get("existed"):
                    backup_rel = entry.get("backup_rel")
                    if not backup_rel:
                        raise _SyncGateError(
                            CODE_SYNC_ROLLBACK_ERROR,
                            "rollback-missing-backup-file",
                            f"Snapshot manifest missing backup_rel for '{rel}'.",
                            "Snapshot appears incomplete.",
                            path=rel,
                        )
                    norm_backup_rel = validate_rel_asset_path(str(backup_rel))
                    src_file = files_dir / norm_backup_rel
                    cur_check = src_file
                    while cur_check != files_dir:
                        _check_not_symlink(cur_check, f"snapshot:{norm_backup_rel}")
                        cur_check = cur_check.parent
                    if not is_within_dir(src_file, files_dir_resolved) or not src_file.is_file():
                        raise _SyncGateError(
                            CODE_SYNC_ROLLBACK_ERROR,
                            "rollback-backup-escape",
                            f"Snapshot backup path '{norm_backup_rel}' escapes snapshot dir or is missing.",
                            "Refusing to read outside the snapshot directory.",
                            path=norm_backup_rel,
                        )
                    src_bytes = src_file.read_bytes()
                    _atomic_write_bytes(target, src_bytes)
                    restored.append(f"{scope}:{rel}")
                else:
                    if target.exists() and target.is_file() and not target.is_symlink():
                        target.unlink()
                        removed.append(f"{scope}:{rel}")
                        # Clean empty parent slug dir inside private_dir if newly created
                        if scope == "private":
                            parent = target.parent
                            if parent != private_dir and parent.is_dir() and not any(parent.iterdir()):
                                parent.rmdir()

            # Restore state.json, base/, base-upstream/, conflicts/
            state_backup = run_dir / "state_backup"
            if (state_backup / "state.json").is_file():
                _atomic_write_bytes(eff_state_dir / "state.json", (state_backup / "state.json").read_bytes())
            elif (eff_state_dir / "state.json").exists():
                (eff_state_dir / "state.json").unlink()

            for sub in ("base", "base-upstream", "conflicts"):
                _replace_tree_from_backup(state_backup / sub, eff_state_dir / sub)

            return SyncResult(
                ok=True,
                code=CODE_OK,
                data={
                    "adapter": adapter.name,
                    "run_id": run_id,
                    "restored": restored,
                    "removed": removed,
                },
                findings=[],
            )
    except _SyncGateError as err:
        return SyncResult(ok=False, code=err.code, data={}, findings=[err.finding])
