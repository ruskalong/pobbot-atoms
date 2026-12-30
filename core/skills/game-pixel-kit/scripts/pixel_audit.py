#!/usr/bin/env python3
"""Deterministic 2D/pixel game visual quality CLI (game-pixel-kit).

Subcommands:
  palette-contrast  WCAG 2.1 contrast & raw hex hygiene audit for JSON/TS palettes.
  layer-order       Monotonic render layer rank & render-dir import guard audit.
  og-render         Deterministic 1200x630 OG & 180x180 icon crop/export & checks.

Exit codes:
  0  Pass (or violation reported without --fail-on-violation)
  1  Fail-closed error (invalid input, symlink, traversal, I/O, missing backend)
  2  Policy violation detected under --fail-on-violation
"""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from collections import Counter
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_VIOLATION = 2

OG_WIDTH = 1200
OG_HEIGHT = 630
ICON_WIDTH = 180
ICON_HEIGHT = 180

MIN_STDDEV_NON_BLANK = 8.0
MIN_ENTROPY_NON_BLANK = 0.5
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_HEX_ANY_RE = re.compile(r"(?<![A-Za-z0-9_])#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})(?![0-9a-fA-F])")
_KV_HEX_RE = re.compile(
    r"""(?:["']?([A-Za-z_$][A-Za-z0-9_$-]*)["']?)\s*:\s*["'](#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6})["']"""
)
_OBJ_PAIR_RE = re.compile(
    r"""\{\s*(?:name\s*:\s*["']([^"']+)["']\s*,\s*)?fg\s*:\s*["'](#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6})["']\s*,\s*bg\s*:\s*["'](#[0-9a-fA-F]{3}|#[0-9a-fA-F]{6})["']\s*,?\s*\}"""
)
_CONST_OBJ_RE = re.compile(
    r"""(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^=]+)?=\s*\{([^{}]*)\}\s*(?:as\s+const)?""",
    re.DOTALL,
)
_ENUM_RE = re.compile(
    r"""(?:export\s+)?(?:const\s+)?enum\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\{([^{}]*)\}""",
    re.DOTALL,
)
_LAYER_ENTRY_RE = re.compile(
    r"""^\s*(?:["']?([A-Za-z_$][A-Za-z0-9_$]*)["']?)\s*[:=]\s*([-+]?(?:0x[0-9a-fA-F]+|\d+))\s*$"""
)
_DRAW_CALL_RE = re.compile(
    r"""\b(?:fillRect|strokeRect|drawImage|fillText|strokeText|beginPath|putImageData|drawActor|drawSprite|drawEntity|renderScene)\s*\(|\bctx\.[A-Za-z_][A-Za-z0-9_]*"""
)
_LAYER_GUARD_RE = re.compile(r"""\b(?:RENDER_LAYERS|renderLayeredScene)\b""")
_CODE_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".mts"}
_TEST_FILE_RE = re.compile(r"""(?:\.test\.|\.spec\.|_test\.)""", re.IGNORECASE)

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{8,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*[\"']?)([^\s\"',;}]{4,})"),
    re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----"),
)

_PAIR_SUFFIX_GROUPS = (
    ("Text", "Bg"),
    ("Label", "Bg"),
    ("Fg", "Bg"),
    ("Foreground", "Background"),
    ("Ink", "Bg"),
    ("Ink", "Surface"),
    ("Text", "Surface"),
    ("Label", "Surface"),
)


class AuditInputError(ValueError):
    """Fail-closed error for invalid user input, paths, symlinks, or I/O."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def redact_secrets(text: str) -> str:
    """Redact common API key, token, Bearer, PEM, and credential patterns."""
    out = text
    out = _SECRET_PATTERNS[0].sub("[REDACTED]", out)
    out = _SECRET_PATTERNS[1].sub("[REDACTED]", out)
    out = _SECRET_PATTERNS[2].sub("[REDACTED]", out)
    out = _SECRET_PATTERNS[3].sub(r"\1[REDACTED]", out)
    out = _SECRET_PATTERNS[4].sub(r"\1[REDACTED]", out)
    out = _SECRET_PATTERNS[5].sub("[REDACTED_PEM]", out)
    return out


def _err_entry(code: str, message: str, path: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": redact_secrets(message)}
    if path is not None:
        item["path"] = redact_secrets(path)
    return item


def _validate_no_traversal(raw_path: str, label: str = "path") -> Path:
    if not raw_path or "\x00" in raw_path:
        raise AuditInputError("invalid_path", f"Invalid {label}: empty or contains null byte.")
    p = Path(raw_path)
    if ".." in p.parts:
        raise AuditInputError("path_traversal", f"Path traversal ('..') is rejected for {label}: {raw_path}")
    return p


def _read_regular_file_bytes(raw_path: str, label: str = "file") -> tuple[Path, bytes]:
    p = _validate_no_traversal(raw_path, label=label)
    try:
        st = os.lstat(p)
    except OSError as exc:
        raise AuditInputError("missing_file", f"Unable to access {label} '{raw_path}': {exc}") from exc
    if os.path.islink(p) or (st.st_mode & 0o170000) == 0o120000:
        raise AuditInputError("symlink_rejected", f"Symlink rejected for {label}: {raw_path}")
    if (st.st_mode & 0o170000) != 0o100000:
        raise AuditInputError("not_regular_file", f"Target {label} must be a regular file: {raw_path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(p, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AuditInputError("symlink_rejected", f"Symlink rejected for {label}: {raw_path}") from exc
        raise AuditInputError("io_error", f"Unable to open {label} '{raw_path}': {exc}") from exc
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return p, b"".join(chunks)
    except OSError as exc:
        raise AuditInputError("io_error", f"Unable to read {label} '{raw_path}': {exc}") from exc
    finally:
        os.close(fd)


def _read_regular_file_text(raw_path: str, label: str = "file") -> tuple[Path, str]:
    p, data = _read_regular_file_bytes(raw_path, label=label)
    try:
        return p, data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuditInputError("invalid_encoding", f"File '{raw_path}' is not valid UTF-8: {exc}") from exc


def _strip_ts_comments(source: str) -> str:
    """Strip // and /* */ comments while preserving string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    quote: str | None = None
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# Subcommand 1: palette-contrast
# ---------------------------------------------------------------------------

def normalize_hex(value: str) -> str:
    """Normalize #RGB or #RRGGBB to uppercase #RRGGBB, failing closed on invalid input."""
    if not isinstance(value, str):
        raise AuditInputError("invalid_hex", f"Color must be a string, got {type(value).__name__}.")
    raw = value.strip()
    if not _HEX_RE.match(raw):
        raise AuditInputError("invalid_hex", f"Invalid hex color: '{redact_secrets(raw)}'.")
    if len(raw) == 4:
        return f"#{raw[1]*2}{raw[2]*2}{raw[3]*2}".upper()
    return raw.upper()


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    norm = normalize_hex(hex_color)
    return int(norm[1:3], 16), int(norm[3:5], 16), int(norm[5:7], 16)


def relative_luminance(hex_color: str) -> float:
    """Compute WCAG 2.1 relative luminance for a hex color."""
    r, g, b = _hex_to_rgb(hex_color)

    def chan(v: int) -> float:
        c = v / 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b)


def contrast_ratio(fg: str, bg: str) -> float:
    """Compute exact WCAG 2.1 contrast ratio between two hex colors."""
    l1 = relative_luminance(fg)
    l2 = relative_luminance(bg)
    lighter = max(l1, l2)
    darker = min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def _auto_extract_pairs_from_map(colors: dict[str, str]) -> list[dict[str, str]]:
    """Auto-pair declared fg/bg keys (e.g., bubbleText/bubbleBg, ui.fg/ui.bg)."""
    by_lower = {k.lower(): (k, v) for k, v in colors.items()}
    pairs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for key, fg_val in colors.items():
        for fg_suf, bg_suf in _PAIR_SUFFIX_GROUPS:
            if key.lower() == fg_suf.lower() or (key.endswith(fg_suf) and len(key) > len(fg_suf)):
                prefix = "" if key.lower() == fg_suf.lower() else key[: -len(fg_suf)]
                candidate_bg_key = f"{prefix}{bg_suf}"
                match = by_lower.get(candidate_bg_key.lower())
                if match is not None:
                    bg_key, bg_val = match
                    sig = (key, bg_key)
                    if sig not in seen:
                        seen.add(sig)
                        pairs.append({"name": f"{key}/{bg_key}", "fg": fg_val, "bg": bg_val})
                    break
    return pairs


def _collect_nested_colors(obj: Any, prefix: str, out: dict[str, str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            full_key = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, str) and _HEX_RE.match(v.strip()):
                out[str(k)] = normalize_hex(v)
                if prefix:
                    out[full_key] = normalize_hex(v)
            elif isinstance(v, dict):
                _collect_nested_colors(v, full_key, out)


def _parse_json_palette(text: str) -> tuple[dict[str, str], list[dict[str, str]], list[str]]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AuditInputError("invalid_json", f"Invalid JSON palette: {exc}") from exc
    if not isinstance(data, dict):
        raise AuditInputError("invalid_json", "JSON palette root must be an object.")

    colors: dict[str, str] = {}
    for bucket in ("colors", "palette"):
        if bucket in data and isinstance(data[bucket], dict):
            _collect_nested_colors(data[bucket], "", colors)
    for k, v in data.items():
        if k in ("pairs", "colors", "palette"):
            continue
        if isinstance(v, str) and _HEX_RE.match(v.strip()):
            colors[str(k)] = normalize_hex(v)
        elif isinstance(v, dict):
            _collect_nested_colors(v, str(k), colors)

    pairs: list[dict[str, str]] = []
    if "pairs" in data:
        raw_pairs = data["pairs"]
        if not isinstance(raw_pairs, list):
            raise AuditInputError("invalid_json", "'pairs' field must be an array.")
        for idx, item in enumerate(raw_pairs):
            if not isinstance(item, dict) or "fg" not in item or "bg" not in item:
                raise AuditInputError("invalid_json", f"pairs[{idx}] must contain 'fg' and 'bg'.")
            fg = normalize_hex(str(item["fg"]))
            bg = normalize_hex(str(item["bg"]))
            name = str(item.get("name") or f"pair_{idx}")
            pairs.append({"name": name, "fg": fg, "bg": bg})
    else:
        pairs = _auto_extract_pairs_from_map(colors)

    return colors, pairs, []


def _parse_ts_palette(text: str) -> tuple[dict[str, str], list[dict[str, str]], list[str]]:
    stripped = _strip_ts_comments(text)
    colors: dict[str, str] = {}
    catalogued_spans: list[tuple[int, int]] = []

    for m in _CONST_OBJ_RE.finditer(stripped):
        body = m.group(2)
        body_start = m.start(2)
        for kv in _KV_HEX_RE.finditer(body):
            key = kv.group(1)
            val = normalize_hex(kv.group(2))
            colors[key] = val
            # Record exact span of the catalogued hex literal
            catalogued_spans.append((body_start + kv.start(2), body_start + kv.end(2)))

    pairs: list[dict[str, str]] = []
    for pm in _OBJ_PAIR_RE.finditer(stripped):
        name = pm.group(1) or f"{pm.group(2)}/{pm.group(3)}"
        fg = normalize_hex(pm.group(2))
        bg = normalize_hex(pm.group(3))
        pairs.append({"name": name, "fg": fg, "bg": bg})
        catalogued_spans.append((pm.start(2), pm.end(2)))
        catalogued_spans.append((pm.start(3), pm.end(3)))

    if not pairs:
        pairs = _auto_extract_pairs_from_map(colors)

    # Identify raw hex literals outside catalogued key: "#hex" entries
    uncatalogued: list[str] = []
    for hm in _HEX_ANY_RE.finditer(stripped):
        pos = hm.start()
        if not any(s <= pos < e for s, e in catalogued_spans):
            uncatalogued.append(normalize_hex(hm.group(0)))

    return colors, pairs, uncatalogued


def _resolve_color_ref(ref: str, colors: dict[str, str]) -> str:
    r = ref.strip()
    if r.startswith("#"):
        return normalize_hex(r)
    if r in colors:
        return colors[r]
    lower_map = {k.lower(): v for k, v in colors.items()}
    if r.lower() in lower_map:
        return lower_map[r.lower()]
    raise AuditInputError("unknown_color_ref", f"Unknown color reference '{redact_secrets(r)}'.")


def _parse_explicit_pairs(raw_specs: list[str], colors: dict[str, str]) -> list[dict[str, str]]:
    pairs: list[dict[str, str]] = []
    for spec in raw_specs:
        for token in spec.split(","):
            entry = token.strip()
            if not entry:
                continue
            name: str | None = None
            body = entry
            if "=" in entry:
                name, body = entry.split("=", 1)
                name = name.strip()
            if ":" not in body:
                raise AuditInputError("invalid_pair_spec", f"Invalid --pairs entry '{entry}'; expected fg:bg.")
            fg_ref, bg_ref = body.split(":", 1)
            fg = _resolve_color_ref(fg_ref, colors)
            bg = _resolve_color_ref(bg_ref, colors)
            pairs.append({"name": name or f"{fg_ref.strip()}/{bg_ref.strip()}", "fg": fg, "bg": bg})
    return pairs


def run_palette_contrast(
    file_path: str,
    min_ratio: float = 4.5,
    explicit_pairs: list[str] | None = None,
    fail_on_violation: bool = False,
) -> tuple[int, dict[str, Any]]:
    base: dict[str, Any] = {
        "command": "palette-contrast",
        "status": "error",
        "file": redact_secrets(file_path),
        "min_ratio": min_ratio,
        "pairs_checked": 0,
        "passing_count": 0,
        "failing_count": 0,
        "uncatalogued_raw_hex_count": 0,
        "uncatalogued_raw_hexes": [],
        "pairs": [],
        "violations": [],
        "violations_count": 0,
        "errors": [],
        "errors_count": 0,
    }
    try:
        if not math.isfinite(min_ratio) or min_ratio <= 0.0 or min_ratio > 21.0:
            raise AuditInputError("invalid_min_ratio", "--min-ratio must be within (0, 21].")
        p, text = _read_regular_file_text(file_path, label="palette file")
        is_json = p.suffix.lower() == ".json" or (p.suffix.lower() not in _CODE_EXTS and text.lstrip().startswith("{"))
        if is_json:
            colors, auto_pairs, uncatalogued = _parse_json_palette(text)
        else:
            colors, auto_pairs, uncatalogued = _parse_ts_palette(text)

        pairs = _parse_explicit_pairs(explicit_pairs, colors) if explicit_pairs else auto_pairs
        if not pairs:
            raise AuditInputError("no_pairs_found", "No color contrast pairs found; declare pairs or pass --pairs.")

        checked: list[dict[str, Any]] = []
        violations: list[dict[str, Any]] = []
        passing = 0
        failing = 0
        for item in pairs:
            ratio = round(contrast_ratio(item["fg"], item["bg"]), 4)
            ok = ratio >= min_ratio
            if ok:
                passing += 1
            else:
                failing += 1
                violations.append(
                    {
                        "rule": "wcag_contrast_below_min",
                        "name": item["name"],
                        "fg": item["fg"],
                        "bg": item["bg"],
                        "ratio": ratio,
                        "min_ratio": min_ratio,
                        "message": f"Pair '{item['name']}' ratio {ratio:.2f}:1 is below minimum {min_ratio:.2f}:1.",
                    }
                )
            checked.append(
                {
                    "name": item["name"],
                    "fg": item["fg"],
                    "bg": item["bg"],
                    "ratio": ratio,
                    "min_ratio": min_ratio,
                    "pass": ok,
                }
            )

        status = "violation" if violations else "pass"
        base.update(
            {
                "status": status,
                "pairs_checked": len(checked),
                "passing_count": passing,
                "failing_count": failing,
                "uncatalogued_raw_hex_count": len(uncatalogued),
                "uncatalogued_raw_hexes": uncatalogued[:25],
                "pairs": checked,
                "violations": violations,
                "violations_count": len(violations),
            }
        )
        code = EXIT_VIOLATION if (violations and fail_on_violation) else EXIT_OK
        return code, base
    except AuditInputError as exc:
        base["errors"] = [_err_entry(exc.code, exc.message, file_path)]
        base["errors_count"] = 1
        return EXIT_ERROR, base


# ---------------------------------------------------------------------------
# Subcommand 2: layer-order
# ---------------------------------------------------------------------------

def _parse_layers_definition(text: str) -> tuple[str, list[dict[str, Any]]]:
    stripped = _strip_ts_comments(text)
    candidates: list[tuple[str, str]] = []
    for m in _CONST_OBJ_RE.finditer(stripped):
        candidates.append((m.group(1), m.group(2)))
    for m in _ENUM_RE.finditer(stripped):
        candidates.append((m.group(1), m.group(2)))

    chosen: tuple[str, str] | None = None
    for name, body in candidates:
        if name == "RENDER_LAYERS":
            chosen = (name, body)
            break
    if chosen is None:
        for name, body in candidates:
            if name.endswith("_LAYERS") or name == "LAYERS":
                chosen = (name, body)
                break
    if chosen is None:
        raise AuditInputError("missing_render_layers", "No RENDER_LAYERS object or enum found.")

    symbol, body = chosen
    layers: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(re.split(r"[,;\n]+", body)):
        entry = raw_line.strip()
        if not entry:
            continue
        em = _LAYER_ENTRY_RE.match(entry)
        if not em:
            raise AuditInputError("invalid_layer_entry", f"Unparseable layer entry: '{redact_secrets(entry)}'.")
        rank_str = em.group(2)
        rank = int(rank_str, 16) if rank_str.lower().startswith(("0x", "-0x", "+0x")) else int(rank_str, 10)
        layers.append({"name": em.group(1), "rank": rank, "order_index": len(layers)})
    if len(layers) < 2:
        raise AuditInputError("too_few_layers", f"{symbol} must declare at least 2 layers, found {len(layers)}.")
    return symbol, layers


def _scan_render_dir(render_dir_raw: str, layers_file: Path) -> list[str]:
    render_dir = _validate_no_traversal(render_dir_raw, label="render-dir")
    try:
        st = os.lstat(render_dir)
    except OSError as exc:
        raise AuditInputError("missing_dir", f"Unable to access render-dir '{render_dir_raw}': {exc}") from exc
    if os.path.islink(render_dir) or (st.st_mode & 0o170000) == 0o120000:
        raise AuditInputError("symlink_rejected", f"Symlink rejected for render-dir: {render_dir_raw}")
    if (st.st_mode & 0o170000) != 0o040000:
        raise AuditInputError("not_directory", f"render-dir must be a directory: {render_dir_raw}")

    layers_resolved = layers_file.resolve()
    unmanaged: list[str] = []
    for root, dirs, files in os.walk(render_dir, followlinks=False):
        root_path = Path(root)
        # Skip test directories and detect symlink subdirectories
        dirs[:] = sorted(d for d in dirs if d not in ("__tests__", "node_modules", ".git"))
        for d in dirs:
            dp = root_path / d
            if dp.is_symlink():
                raise AuditInputError("symlink_rejected", f"Symlink directory inside render-dir: {dp.relative_to(render_dir)}")
        for fname in sorted(files):
            fp = root_path / fname
            if fp.is_symlink():
                raise AuditInputError("symlink_rejected", f"Symlink file inside render-dir: {fp.relative_to(render_dir)}")
            if fp.suffix.lower() not in _CODE_EXTS:
                continue
            if _TEST_FILE_RE.search(fname):
                continue
            if fp.resolve() == layers_resolved:
                continue
            _, src = _read_regular_file_text(str(fp), label="render source file")
            clean = _strip_ts_comments(src)
            if _DRAW_CALL_RE.search(clean) and not _LAYER_GUARD_RE.search(clean):
                unmanaged.append(fp.relative_to(render_dir).as_posix())
    return unmanaged


def run_layer_order(
    file_path: str,
    render_dir: str | None = None,
    fail_on_violation: bool = False,
) -> tuple[int, dict[str, Any]]:
    base: dict[str, Any] = {
        "command": "layer-order",
        "status": "error",
        "file": redact_secrets(file_path),
        "render_dir": redact_secrets(render_dir) if render_dir else None,
        "symbol": None,
        "layers": [],
        "is_monotonic": False,
        "has_duplicates": False,
        "has_negative": False,
        "duplicate_ranks": [],
        "unmanaged_render_files": [],
        "violations": [],
        "violations_count": 0,
        "errors": [],
        "errors_count": 0,
    }
    try:
        layers_path, text = _read_regular_file_text(file_path, label="layers file")
        symbol, layers = _parse_layers_definition(text)

        violations: list[dict[str, Any]] = []
        negative_layers = [l for l in layers if l["rank"] < 0]
        has_negative = len(negative_layers) > 0
        for nl in negative_layers:
            violations.append(
                {
                    "rule": "negative_layer_rank",
                    "layer": nl["name"],
                    "rank": nl["rank"],
                    "message": f"Layer '{nl['name']}' has negative rank {nl['rank']}.",
                }
            )

        rank_counts = Counter(l["rank"] for l in layers)
        dup_ranks = sorted(r for r, c in rank_counts.items() if c > 1)
        has_duplicates = len(dup_ranks) > 0
        if has_duplicates:
            violations.append(
                {
                    "rule": "duplicate_layer_rank",
                    "duplicate_ranks": dup_ranks,
                    "message": f"Duplicate layer rank(s) detected: {dup_ranks}.",
                }
            )

        is_monotonic = True
        for i in range(1, len(layers)):
            prev = layers[i - 1]
            curr = layers[i]
            if curr["rank"] <= prev["rank"]:
                is_monotonic = False
                violations.append(
                    {
                        "rule": "non_monotonic_layer_order",
                        "prev_layer": prev["name"],
                        "prev_rank": prev["rank"],
                        "layer": curr["name"],
                        "rank": curr["rank"],
                        "message": (
                            f"Layer '{curr['name']}' (rank {curr['rank']}) must be strictly greater than "
                            f"'{prev['name']}' (rank {prev['rank']})."
                        ),
                    }
                )

        unmanaged: list[str] = []
        if render_dir is not None:
            unmanaged = _scan_render_dir(render_dir, layers_path)
            for rel in unmanaged:
                violations.append(
                    {
                        "rule": "missing_layer_import",
                        "file": rel,
                        "message": f"Render file '{rel}' draws scene/actors without referencing RENDER_LAYERS or renderLayeredScene.",
                    }
                )

        status = "violation" if violations else "pass"
        base.update(
            {
                "status": status,
                "symbol": symbol,
                "layers": layers,
                "is_monotonic": is_monotonic,
                "has_duplicates": has_duplicates,
                "has_negative": has_negative,
                "duplicate_ranks": dup_ranks,
                "unmanaged_render_files": unmanaged,
                "violations": violations,
                "violations_count": len(violations),
            }
        )
        code = EXIT_VIOLATION if (violations and fail_on_violation) else EXIT_OK
        return code, base
    except AuditInputError as exc:
        base["errors"] = [_err_entry(exc.code, exc.message, file_path)]
        base["errors_count"] = 1
        return EXIT_ERROR, base


# ---------------------------------------------------------------------------
# Subcommand 3: og-render (stdlib PNG parser + Pillow/sips/ffmpeg backends)
# ---------------------------------------------------------------------------

def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def parse_png_info(data: bytes) -> tuple[int, int, int, int, bytes | None, bytes]:
    """Parse PNG chunks via stdlib; return (width, height, bit_depth, color_type, palette, idat)."""
    if len(data) < 33 or data[:8] != PNG_SIGNATURE:
        raise AuditInputError("invalid_png", "Input file is not a valid PNG (bad signature or truncated header).")
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    saw_ihdr = False
    palette: bytes | None = None
    idat = bytearray()
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk_start = pos + 8
        chunk_end = chunk_start + length
        if chunk_end + 4 > len(data):
            raise AuditInputError("invalid_png", "Truncated PNG chunk.")
        chunk = data[chunk_start:chunk_end]
        if ctype == b"IHDR":
            if length != 13:
                raise AuditInputError("invalid_png", "Invalid IHDR chunk length.")
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk)
            saw_ihdr = True
        elif ctype == b"PLTE":
            palette = chunk
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
        pos = chunk_end + 4
    if not saw_ihdr or width <= 0 or height <= 0:
        raise AuditInputError("invalid_png", "PNG missing valid IHDR dimensions.")
    if interlace != 0:
        raise AuditInputError("unsupported_png", "Interlaced PNG is not supported by the stdlib verifier.")
    return width, height, bit_depth, color_type, palette, bytes(idat)


def _decode_png_luminance_stats(data: bytes) -> tuple[int, int, float, float]:
    """Compute exact (width, height, luminance_stddev, shannon_entropy_bits) via stdlib."""
    width, height, bit_depth, color_type, palette, idat = parse_png_info(data)
    if bit_depth != 8:
        raise AuditInputError("unsupported_png", f"Unsupported PNG bit depth {bit_depth} (expected 8).")

    bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
    if color_type not in bpp_map:
        raise AuditInputError("unsupported_png", f"Unsupported PNG color type {color_type}.")
    bpp = bpp_map[color_type]
    stride = width * bpp
    try:
        raw = zlib.decompress(idat)
    except zlib.error as exc:
        raise AuditInputError("invalid_png", f"Corrupt PNG IDAT stream: {exc}") from exc

    expected_len = height * (stride + 1)
    if len(raw) < expected_len:
        raise AuditInputError("invalid_png", "Truncated decompressed PNG scanlines.")

    prev = bytearray(stride)
    # Sample evenly across rows/cols for large outputs while remaining deterministic
    row_step = max(1, height // 180)
    col_step = max(1, width // 240)
    hist = [0] * 256
    total = 0
    sum_l = 0.0
    sum_l2 = 0.0

    for y in range(height):
        row_start = y * (stride + 1)
        ftype = raw[row_start]
        src = raw[row_start + 1 : row_start + 1 + stride]
        curr = bytearray(stride)
        if ftype == 0:
            curr[:] = src
        elif ftype == 1:
            for i in range(stride):
                left = curr[i - bpp] if i >= bpp else 0
                curr[i] = (src[i] + left) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                curr[i] = (src[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                left = curr[i - bpp] if i >= bpp else 0
                curr[i] = (src[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                left = curr[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                curr[i] = (src[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise AuditInputError("invalid_png", f"Invalid PNG filter type {ftype} at row {y}.")

        if y % row_step == 0:
            for x in range(0, width, col_step):
                off = x * bpp
                if color_type == 0:
                    lum_val = curr[off]
                elif color_type == 4:
                    lum_val = curr[off]
                elif color_type == 2 or color_type == 6:
                    r, g, b = curr[off], curr[off + 1], curr[off + 2]
                    lum_val = int(round(0.2126 * r + 0.7152 * g + 0.0722 * b))
                else:  # color_type == 3 (indexed palette)
                    if palette is None:
                        raise AuditInputError("invalid_png", "Indexed PNG missing PLTE chunk.")
                    idx = curr[off] * 3
                    if idx + 2 >= len(palette):
                        raise AuditInputError("invalid_png", "PNG palette index out of range.")
                    r, g, b = palette[idx], palette[idx + 1], palette[idx + 2]
                    lum_val = int(round(0.2126 * r + 0.7152 * g + 0.0722 * b))
                lum_val = max(0, min(255, lum_val))
                hist[lum_val] += 1
                total += 1
                sum_l += lum_val
                sum_l2 += lum_val * lum_val
        prev = curr

    if total == 0:
        return width, height, 0.0, 0.0
    mean = sum_l / total
    variance = max(0.0, (sum_l2 / total) - (mean * mean))
    stddev = math.sqrt(variance)
    entropy = 0.0
    for count in hist:
        if count > 0:
            prob = count / total
            entropy -= prob * math.log2(prob)
    return width, height, round(stddev, 4), round(entropy, 4)


def compute_crop_rect(src_w: int, src_h: int, target_w: int, target_h: int, crop_band: str) -> tuple[int, int, int, int]:
    """Compute (x, y, crop_w, crop_h) preserving target aspect ratio."""
    target_ratio = target_w / target_h
    src_ratio = src_w / src_h
    if src_ratio > target_ratio:
        crop_h = src_h
        crop_w = max(1, min(src_w, int(round(src_h * target_ratio))))
    else:
        crop_w = src_w
        crop_h = max(1, min(src_h, int(round(src_w / target_ratio))))
    x = max(0, (src_w - crop_w) // 2)
    if crop_band == "lower":
        desired_center_y = int(round(src_h * 0.72))
        y = desired_center_y - (crop_h // 2)
    else:
        y = (src_h - crop_h) // 2
    y = max(0, min(src_h - crop_h, y))
    return x, y, crop_w, crop_h


def detect_image_backend() -> str | None:
    """Detect best available image processing backend: pillow -> ffmpeg -> sips."""
    try:
        import PIL.Image  # noqa: F401
        return "pillow"
    except Exception:
        pass
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    if shutil.which("sips"):
        return "sips"
    return None


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _optimize_png_lossless(data: bytes) -> bytes:
    """Strip non-essential metadata chunks and re-deflate IDAT at zlib level 9 losslessly."""
    if len(data) < 33 or data[:8] != PNG_SIGNATURE:
        return data
    pos = 8
    kept_before_idat: list[bytes] = []
    idat = bytearray()
    saw_ihdr = False
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk_start = pos + 8
        chunk_end = chunk_start + length
        if chunk_end + 4 > len(data):
            return data
        chunk = data[chunk_start:chunk_end]
        if ctype == b"IHDR":
            saw_ihdr = True
            kept_before_idat.append(_png_chunk(ctype, chunk))
        elif ctype in (b"PLTE", b"tRNS"):
            kept_before_idat.append(_png_chunk(ctype, chunk))
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
        pos = chunk_end + 4
    if not saw_ihdr or not idat:
        return data
    try:
        raw = zlib.decompress(bytes(idat))
        recompressed = zlib.compress(raw, level=9)
    except zlib.error:
        return data
    candidate = PNG_SIGNATURE + b"".join(kept_before_idat) + _png_chunk(b"IDAT", recompressed) + _png_chunk(b"IEND", b"")
    return candidate if len(candidate) < len(data) else data


def _render_crop_resize(
    backend: str,
    src_path: Path,
    out_path: Path,
    crop_rect: tuple[int, int, int, int],
    target_size: tuple[int, int],
) -> None:
    x, y, cw, ch = crop_rect
    tw, th = target_size
    if backend == "pillow":
        from PIL import Image

        with Image.open(src_path) as img:
            cropped = img.crop((x, y, x + cw, y + ch)).resize((tw, th), Image.Resampling.LANCZOS)
            cropped.save(out_path, format="PNG", optimize=True)
        return
    if backend == "sips":
        sips_bin = shutil.which("sips")
        if not sips_bin:
            raise AuditInputError("backend_unavailable", "macOS sips binary not found.")
        with tempfile.TemporaryDirectory() as tmp:
            cropped_tmp = Path(tmp) / "cropped.png"
            cmd_crop = [
                sips_bin,
                "--cropToHeightWidth",
                str(ch),
                str(cw),
                "--cropOffset",
                str(y),
                str(x),
                str(src_path),
                "--out",
                str(cropped_tmp),
            ]
            p1 = subprocess.run(cmd_crop, capture_output=True, text=True, timeout=30, check=False)
            if p1.returncode != 0 or not cropped_tmp.is_file():
                raise AuditInputError("render_failed", f"sips crop failed: {p1.stderr.strip() or p1.stdout.strip()}")
            cmd_resize = [
                sips_bin,
                "--resampleHeightWidth",
                str(th),
                str(tw),
                str(cropped_tmp),
                "--out",
                str(out_path),
            ]
            p2 = subprocess.run(cmd_resize, capture_output=True, text=True, timeout=30, check=False)
            if p2.returncode != 0 or not out_path.is_file():
                raise AuditInputError("render_failed", f"sips resize failed: {p2.stderr.strip() or p2.stdout.strip()}")
        return
    if backend == "ffmpeg":
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise AuditInputError("backend_unavailable", "ffmpeg binary not found.")
        vf = f"crop={cw}:{ch}:{x}:{y},scale={tw}:{th}:flags=lanczos"
        cmd = [ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(src_path), "-vf", vf, "-frames:v", "1", str(out_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode != 0 or not out_path.is_file():
            raise AuditInputError("render_failed", f"ffmpeg render failed: {proc.stderr.strip()}")
        return
    raise AuditInputError("backend_unavailable", f"Unsupported backend: {backend}")


def _validate_out_dir(raw_out_dir: str) -> Path:
    out_dir = _validate_no_traversal(raw_out_dir, label="out-dir")
    if out_dir.exists() or os.path.islink(out_dir):
        if os.path.islink(out_dir):
            raise AuditInputError("symlink_rejected", f"Symlink rejected for out-dir: {raw_out_dir}")
        if not out_dir.is_dir():
            raise AuditInputError("not_directory", f"out-dir must be a directory: {raw_out_dir}")
    else:
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AuditInputError("io_error", f"Cannot create out-dir '{raw_out_dir}': {exc}") from exc
    return out_dir


def run_og_render(
    src: str | Path,
    out_dir: str | Path,
    og_max_kb: float = 300.0,
    icon_max_kb: float = 40.0,
    crop_band: str = "center",
    fail_on_violation: bool = False,
) -> tuple[int, dict[str, Any]]:
    src_str = str(src)
    out_str = str(out_dir)
    base: dict[str, Any] = {
        "command": "og-render",
        "status": "error",
        "src": redact_secrets(src_str),
        "out_dir": redact_secrets(out_str),
        "backend": None,
        "crop_band": crop_band,
        "source_size": None,
        "outputs": {},
        "violations": [],
        "violations_count": 0,
        "errors": [],
        "errors_count": 0,
    }
    try:
        if crop_band not in ("center", "lower"):
            raise AuditInputError("invalid_crop_band", f"Invalid --crop-band '{crop_band}' (expected center or lower).")
        if og_max_kb <= 0 or icon_max_kb <= 0:
            raise AuditInputError("invalid_budget", "--og-max-kb and --icon-max-kb must be positive numbers.")

        src_path, src_bytes = _read_regular_file_bytes(src_str, label="source PNG")
        src_w, src_h, _bd, _ct, _plte, _idat = parse_png_info(src_bytes)
        base["source_size"] = {"width": src_w, "height": src_h}

        out_path_dir = _validate_out_dir(out_str)
        backend = detect_image_backend()
        if backend is None:
            raise AuditInputError(
                "backend_unavailable",
                "No image backend available. Install Pillow, macOS sips, or ffmpeg.",
            )
        base["backend"] = backend

        targets = [
            ("og_image", out_path_dir / "og-image.png", OG_WIDTH, OG_HEIGHT, float(og_max_kb)),
            ("apple_touch_icon", out_path_dir / "apple-touch-icon.png", ICON_WIDTH, ICON_HEIGHT, float(icon_max_kb)),
        ]
        violations: list[dict[str, Any]] = []
        outputs: dict[str, Any] = {}
        for key, dest, tw, th, max_kb in targets:
            if os.path.islink(dest):
                raise AuditInputError("symlink_rejected", f"Refusing to overwrite symlink output: {dest}")
            crop_rect = compute_crop_rect(src_w, src_h, tw, th, crop_band)
            _render_crop_resize(backend, src_path, dest, crop_rect, (tw, th))
            _, out_bytes = _read_regular_file_bytes(str(dest), label=f"output {key}")
            optimized = _optimize_png_lossless(out_bytes)
            if len(optimized) < len(out_bytes):
                dest.write_bytes(optimized)
                out_bytes = optimized
            ow, oh, stddev, entropy = _decode_png_luminance_stats(out_bytes)
            size_bytes = len(out_bytes)
            size_kb = round(size_bytes / 1024.0, 2)
            within_budget = size_bytes <= max_kb * 1024.0
            dims_ok = (ow == tw and oh == th)
            non_blank = (stddev >= MIN_STDDEV_NON_BLANK and entropy >= MIN_ENTROPY_NON_BLANK)

            if not dims_ok:
                violations.append(
                    {
                        "rule": "output_dimension_mismatch",
                        "target": key,
                        "expected": f"{tw}x{th}",
                        "actual": f"{ow}x{oh}",
                        "message": f"{key} dimensions {ow}x{oh} do not match expected {tw}x{th}.",
                    }
                )
            if not non_blank:
                violations.append(
                    {
                        "rule": "blank_or_flat_crop",
                        "target": key,
                        "luminance_stddev": stddev,
                        "entropy_bits": entropy,
                        "message": (
                            f"{key} appears blank or flat (stddev={stddev:.2f}, entropy={entropy:.2f} bits)."
                        ),
                    }
                )
            if not within_budget:
                violations.append(
                    {
                        "rule": "asset_size_budget_exceeded",
                        "target": key,
                        "size_kb": size_kb,
                        "max_kb": max_kb,
                        "message": f"{key} size {size_kb:.2f} KB exceeds budget {max_kb:.2f} KB.",
                    }
                )

            outputs[key] = {
                "path": str(dest),
                "width": ow,
                "height": oh,
                "dims_ok": dims_ok,
                "size_bytes": size_bytes,
                "size_kb": size_kb,
                "max_kb": max_kb,
                "within_budget": within_budget,
                "luminance_stddev": stddev,
                "entropy_bits": entropy,
                "non_blank": non_blank,
                "crop_rect": {
                    "x": crop_rect[0],
                    "y": crop_rect[1],
                    "width": crop_rect[2],
                    "height": crop_rect[3],
                },
            }

        status = "violation" if violations else "pass"
        base.update(
            {
                "status": status,
                "outputs": outputs,
                "violations": violations,
                "violations_count": len(violations),
            }
        )
        code = EXIT_VIOLATION if (violations and fail_on_violation) else EXIT_OK
        return code, base
    except AuditInputError as exc:
        base["errors"] = [_err_entry(exc.code, exc.message, src_str)]
        base["errors_count"] = 1
        return EXIT_ERROR, base


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def _emit(report: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(report, indent=2))
        return
    print(
        f"command={report['command']} status={report['status']} "
        f"violations={report['violations_count']} errors={report['errors_count']}"
    )
    for err in report.get("errors", []):
        print(f"  [ERROR] {err['code']}: {err['message']}", file=sys.stderr)
    for v in report.get("violations", []):
        print(f"  [VIOLATION] {v['rule']}: {v['message']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pixel_audit.py",
        description="Deterministic 2D/pixel game visual quality CLI with --json output.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report to stdout.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_pal = sub.add_parser(
        "palette-contrast",
        help="Audit WCAG 2.1 contrast ratios and uncatalogued raw hex counts with --json.",
    )
    p_pal.add_argument("--file", required=True, help="Path to palette .json or .ts file.")
    p_pal.add_argument("--min-ratio", type=float, default=4.5, help="Minimum WCAG contrast ratio (default: 4.5).")
    p_pal.add_argument(
        "--pairs",
        action="append",
        default=None,
        help="Explicit pair override 'fg:bg' or 'name=fg:bg' (repeatable or comma-separated).",
    )
    p_pal.add_argument("--fail-on-violation", action="store_true", help="Exit 2 when contrast violations exist.")
    p_pal.add_argument("--json", action="store_true", help="Emit structured JSON report to stdout.")

    p_lay = sub.add_parser(
        "layer-order",
        help="Verify strictly monotonic non-negative RENDER_LAYERS ranks and imports with --json.",
    )
    p_lay.add_argument("--file", required=True, help="Path to layers definition (.ts/.js).")
    p_lay.add_argument("--render-dir", default=None, help="Optional render directory to scan for missing imports.")
    p_lay.add_argument("--fail-on-violation", action="store_true", help="Exit 2 when layer violations exist.")
    p_lay.add_argument("--json", action="store_true", help="Emit structured JSON report to stdout.")

    p_og = sub.add_parser(
        "og-render",
        help="Render 1200x630 og-image.png and 180x180 apple-touch-icon.png with --json.",
    )
    p_og.add_argument("--src", required=True, help="Source PNG canvas capture.")
    p_og.add_argument("--out-dir", required=True, help="Output directory for og-image.png and apple-touch-icon.png.")
    p_og.add_argument("--og-max-kb", type=float, default=300.0, help="Max size budget for og-image.png in KB.")
    p_og.add_argument("--icon-max-kb", type=float, default=40.0, help="Max size budget for apple-touch-icon.png in KB.")
    p_og.add_argument(
        "--crop-band",
        choices=("center", "lower"),
        default="center",
        help="Vertical crop anchor band (center or lower).",
    )
    p_og.add_argument("--fail-on-violation", action="store_true", help="Exit 2 when budget or blank checks fail.")
    p_og.add_argument("--json", action="store_true", help="Emit structured JSON report to stdout.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(args.json)
    if args.command == "palette-contrast":
        code, report = run_palette_contrast(
            file_path=args.file,
            min_ratio=args.min_ratio,
            explicit_pairs=args.pairs,
            fail_on_violation=args.fail_on_violation,
        )
    elif args.command == "layer-order":
        code, report = run_layer_order(
            file_path=args.file,
            render_dir=args.render_dir,
            fail_on_violation=args.fail_on_violation,
        )
    elif args.command == "og-render":
        code, report = run_og_render(
            src=args.src,
            out_dir=args.out_dir,
            og_max_kb=args.og_max_kb,
            icon_max_kb=args.icon_max_kb,
            crop_band=args.crop_band,
            fail_on_violation=args.fail_on_violation,
        )
    else:  # pragma: no cover
        return EXIT_ERROR
    _emit(report, as_json=as_json)
    return code


if __name__ == "__main__":
    sys.exit(main())
