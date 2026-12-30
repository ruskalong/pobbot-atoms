#!/usr/bin/env python3
"""Zero-dependency static preflight and optional headless visual QA CLI for web game SPAs."""

from __future__ import annotations

import argparse
import gzip
import http.server
import json
import os
import posixpath
import re
import sys
import threading
import urllib.parse
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterator

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_VIOLATION = 2

PLAYWRIGHT_INSTALL_HINT = (
    "Optional dependency Playwright is not installed. "
    "Install with: pip install playwright && python3 -m playwright install chromium"
)

STRICT_MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".wasm": "application/wasm",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
}

EXPECTED_MIME_PREFIXES: dict[str, tuple[str, ...]] = {
    ".js": ("text/javascript", "application/javascript", "application/x-javascript"),
    ".mjs": ("text/javascript", "application/javascript", "application/x-javascript"),
    ".css": ("text/css",),
    ".json": ("application/json", "text/json"),
    ".webmanifest": ("application/manifest+json", "application/json"),
    ".html": ("text/html",),
    ".htm": ("text/html",),
    ".png": ("image/png",),
    ".jpg": ("image/jpeg",),
    ".jpeg": ("image/jpeg",),
    ".webp": ("image/webp",),
    ".gif": ("image/gif",),
    ".svg": ("image/svg+xml",),
    ".ico": ("image/x-icon", "image/vnd.microsoft.icon"),
    ".wasm": ("application/wasm",),
    ".woff2": ("font/woff2", "application/font-woff2"),
}

_BUNDLE_TYPES: dict[str, str] = {
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".js": "js",
    ".mjs": "js",
}

_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__"})

_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----.*?-----END\s+[A-Z0-9 ]*PRIVATE\s+KEY-----", re.DOTALL),
    re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{12,}"),
    re.compile(r"(?<![A-Za-z0-9_-])ghp_[A-Za-z0-9]{12,}"),
    re.compile(r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{12,}"),
    re.compile(r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{12,}"),
    re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(\b(?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?)([^'\"\s,&;]{6,})", re.IGNORECASE),
)

_EVAL_RE = re.compile(r"(?<![A-Za-z0-9_.$])eval\s*\(")
_NEW_FUNC_RE = re.compile(r"\bnew\s+Function\s*\(")
_INNER_HTML_RE = re.compile(r"\.(?:innerHTML|outerHTML)\s*=")
_INLINE_ONCLICK_RE = re.compile(r"\bon[a-z]{2,20}\s*=\s*['\"]", re.IGNORECASE)
_VIEWPORT_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")
_ROUTE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")

DOM_AUDIT_JS = """
() => {
  const scrollWidth = document.documentElement ? document.documentElement.scrollWidth : 0;
  const innerWidth = window.innerWidth || 0;
  const horizontalOverflow = {
    overflow: scrollWidth > innerWidth + 1,
    scroll_width: scrollWidth,
    inner_width: innerWidth,
    delta: Math.max(0, scrollWidth - innerWidth),
  };

  const canvases = Array.from(document.querySelectorAll("canvas"));
  const blankCanvases = [];
  const unreadableCanvases = [];
  canvases.forEach((canvas, index) => {
    const rect = canvas.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) {
      blankCanvases.push({ index, width: rect.width, height: rect.height, reason: "zero_size" });
      return;
    }
    try {
      const sample = document.createElement("canvas");
      sample.width = 16;
      sample.height = 16;
      const ctx = sample.getContext("2d");
      if (!ctx) {
        unreadableCanvases.push({ index, reason: "no_2d_context" });
        return;
      }
      ctx.drawImage(canvas, 0, 0, 16, 16);
      const data = ctx.getImageData(0, 0, 16, 16).data;
      let firstR = data[0], firstG = data[1], firstB = data[2], firstA = data[3];
      let varied = false;
      for (let i = 4; i < data.length; i += 4) {
        if (
          Math.abs(data[i] - firstR) > 2 ||
          Math.abs(data[i + 1] - firstG) > 2 ||
          Math.abs(data[i + 2] - firstB) > 2 ||
          Math.abs(data[i + 3] - firstA) > 2
        ) {
          varied = true;
          break;
        }
      }
      if (!varied) {
        blankCanvases.push({ index, width: rect.width, height: rect.height, reason: "zero_variance" });
      }
    } catch (_err) {
      unreadableCanvases.push({ index, reason: "tainted_or_webgl" });
    }
  });
  const blankCanvas = {
    canvas_count: canvases.length,
    blank_canvases: blankCanvases,
    unreadable_canvases: unreadableCanvases,
    ok: blankCanvases.length === 0,
  };

  const isVisible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  const jitterGroups = [];
  let maxDeltaPx = 0;
  const barSelectors = "header, nav, .top-bar, .topbar, [role='banner']";
  const containers = Array.from(document.querySelectorAll(barSelectors));
  containers.forEach((container) => {
    const controls = Array.from(container.querySelectorAll("button, a, [role='button']"))
      .filter((el) => isVisible(el));
    if (controls.length < 2) return;
    const rows = [];
    controls.forEach((el) => {
      const r = el.getBoundingClientRect();
      const midY = r.top + r.height / 2;
      let row = rows.find((g) => Math.abs(g.midY - midY) <= 12);
      if (!row) {
        row = { midY, heights: [] };
        rows.push(row);
      }
      row.heights.push(r.height);
    });
    rows.forEach((row) => {
      if (row.heights.length < 2) return;
      const minH = Math.min(...row.heights);
      const maxH = Math.max(...row.heights);
      const delta = maxH - minH;
      if (delta > maxDeltaPx) maxDeltaPx = delta;
      if (delta > 2.0) {
        jitterGroups.push({
          container: container.tagName.toLowerCase() + (container.className ? "." + String(container.className).trim().split(/\\s+/)[0] : ""),
          min_h: Number(minH.toFixed(2)),
          max_h: Number(maxH.toFixed(2)),
          delta_px: Number(delta.toFixed(2)),
          count: row.heights.length,
        });
      }
    });
  });
  const siblingPillHeightJitter = {
    ok: jitterGroups.length === 0,
    max_delta_px: Number(maxDeltaPx.toFixed(2)),
    groups: jitterGroups,
  };

  const dock = document.querySelector(".bottom-dock");
  let dockOverflow = { present: false, ok: true, overflowing_items: [] };
  if (dock && isVisible(dock)) {
    const dr = dock.getBoundingClientRect();
    const items = Array.from(dock.querySelectorAll("button, a, [role='button']")).filter((el) => isVisible(el));
    const overflowing = [];
    items.forEach((el) => {
      const r = el.getBoundingClientRect();
      const rightOv = r.right - dr.right;
      const leftOv = dr.left - r.left;
      const bottomOv = r.bottom - dr.bottom;
      const topOv = dr.top - r.top;
      if (rightOv > 1 || leftOv > 1 || bottomOv > 1 || topOv > 1) {
        overflowing.push({
          text: (el.innerText || el.getAttribute("aria-label") || "").trim().slice(0, 40),
          overflow_left_px: Number(Math.max(0, leftOv).toFixed(2)),
          overflow_right_px: Number(Math.max(0, rightOv).toFixed(2)),
          overflow_top_px: Number(Math.max(0, topOv).toFixed(2)),
          overflow_bottom_px: Number(Math.max(0, bottomOv).toFixed(2)),
        });
      }
    });
    dockOverflow = { present: true, ok: overflowing.length === 0, overflowing_items: overflowing };
  }

  const getMeta = (sel) => {
    const el = document.querySelector(sel);
    return !!(el && (el.getAttribute("content") || el.getAttribute("href") || "").trim());
  };
  const ogMeta = {
    viewport: getMeta("meta[name='viewport']"),
    og_title: getMeta("meta[property='og:title']"),
    og_description: getMeta("meta[property='og:description']"),
    og_image: getMeta("meta[property='og:image']"),
    apple_touch_icon: getMeta("link[rel~='apple-touch-icon']"),
  };
  ogMeta.ok = ogMeta.viewport && ogMeta.og_title && ogMeta.og_description && ogMeta.og_image && ogMeta.apple_touch_icon;

  return {
    horizontal_overflow: horizontalOverflow,
    blank_canvas: blankCanvas,
    sibling_pill_height_jitter: siblingPillHeightJitter,
    dock_overflow: dockOverflow,
    og_meta: ogMeta,
  };
}
"""


class QaInputError(ValueError):
    """Raised when CLI inputs fail fail-closed validation (exit code 1)."""


def redact_secrets(text: str) -> str:
    """Redact common API keys, Bearer tokens, PEM headers, and credential pairs."""
    out = text
    for pattern in _REDACT_PATTERNS:
        if pattern.groups >= 2:
            out = pattern.sub(lambda m: f"{m.group(1)}[REDACTED]", out)
        else:
            out = pattern.sub("[REDACTED]", out)
    return out


def _snippet(line: str, limit: int = 120) -> str:
    cleaned = redact_secrets(line.strip())
    if len(cleaned) > limit:
        return cleaned[:limit] + "..."
    return cleaned


def _check_no_traversal(raw_path: str, label: str) -> None:
    if "\x00" in raw_path:
        raise QaInputError(f"{label} contains a null byte.")
    parts = Path(raw_path).parts
    if ".." in parts:
        raise QaInputError(f"{label} must not contain '..' path traversal segments.")


def _validate_dist_dir(raw_dist: str) -> Path:
    if not raw_dist or not raw_dist.strip():
        raise QaInputError("--dist must not be empty.")
    _check_no_traversal(raw_dist, "--dist")
    dist_path = Path(raw_dist)
    if dist_path.is_symlink():
        raise QaInputError(f"--dist must not be a symlink: {raw_dist}")
    if not dist_path.exists():
        raise QaInputError(f"--dist directory does not exist: {raw_dist}")
    if not dist_path.is_dir():
        raise QaInputError(f"--dist is not a directory: {raw_dist}")
    return dist_path


def _validate_out_dir(raw_out: str) -> Path:
    if not raw_out or not raw_out.strip():
        raise QaInputError("--out-dir must not be empty.")
    _check_no_traversal(raw_out, "--out-dir")
    out_path = Path(raw_out)
    if out_path.is_symlink():
        raise QaInputError(f"--out-dir must not be a symlink: {raw_out}")
    if out_path.exists() and not out_path.is_dir():
        raise QaInputError(f"--out-dir exists and is not a directory: {raw_out}")
    return out_path


def _validate_url(raw_url: str) -> str:
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise QaInputError(f"--url must be a valid http(s) URL: {redact_secrets(raw_url)}")
    return raw_url.rstrip("/")


def _parse_routes(raw_routes: str) -> list[str]:
    routes = [part.strip() for part in raw_routes.split(",") if part.strip()]
    if not routes:
        raise QaInputError("--routes must include at least one route.")
    normalized: list[str] = []
    for route in routes:
        if "\x00" in route or "\\" in route:
            raise QaInputError(f"Invalid character in route: {route}")
        decoded = urllib.parse.unquote(route)
        if not route.startswith("/"):
            raise QaInputError(f"Route must start with '/': {route}")
        if ".." in decoded.split("/") or ".." in route.split("/"):
            raise QaInputError(f"Route must not contain '..' traversal segments: {route}")
        normalized.append(route)
    return normalized


def _parse_viewports(raw_viewports: str) -> list[tuple[str, int, int]]:
    items = [part.strip() for part in raw_viewports.split(",") if part.strip()]
    if not items:
        raise QaInputError("--viewports must include at least one WIDTHxHEIGHT entry.")
    parsed: list[tuple[str, int, int]] = []
    for item in items:
        match = _VIEWPORT_RE.match(item)
        if not match:
            raise QaInputError(f"Invalid viewport '{item}'; expected WIDTHxHEIGHT (e.g. 1440x900).")
        width = int(match.group(1))
        height = int(match.group(2))
        if not (100 <= width <= 7680 and 100 <= height <= 4320):
            raise QaInputError(f"Viewport out of supported bounds (100..7680 x 100..4320): {item}")
        parsed.append((f"{width}x{height}", width, height))
    return parsed


def _is_remote_url(ref: str) -> bool:
    lower = ref.strip().lower()
    return lower.startswith(("http://", "https://", "data:"))


def _resolve_local_asset(dist_dir: Path, ref: str, label: str) -> tuple[Path, str]:
    """Validate and resolve a local HTML asset reference strictly inside dist_dir."""
    if "\x00" in ref or "\\" in ref:
        raise QaInputError(f"{label} reference contains invalid characters: {ref}")
    stripped = urllib.parse.urlparse(ref).path
    decoded = urllib.parse.unquote(stripped)
    rel_raw = decoded.lstrip("/")
    rel_parts = [p for p in rel_raw.split("/") if p]
    if ".." in rel_parts:
        raise QaInputError(f"{label} reference escapes dist via '..': {ref}")
    if not rel_parts:
        raise QaInputError(f"{label} reference is empty: {ref}")

    cur = dist_dir
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise QaInputError(f"{label} reference resolves through a symlink: {ref}")

    dist_resolved = dist_dir.resolve()
    candidate_resolved = cur.resolve(strict=False)
    try:
        candidate_resolved.relative_to(dist_resolved)
    except ValueError as exc:
        raise QaInputError(f"{label} reference escapes dist directory: {ref}") from exc

    return cur, posixpath.join(*rel_parts)


class _HtmlMetaAndHygieneParser(HTMLParser):
    """Stdlib HTML parser extracting required meta/link tags, inline handlers, and inline scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta_by_name: dict[str, str] = {}
        self.meta_by_property: dict[str, str] = {}
        self.apple_touch_icons: list[str] = []
        self.inline_handlers: list[tuple[int, str, str]] = []
        self.inline_scripts: list[tuple[int, str]] = []
        self._in_script = False
        self._script_start_line = 1
        self._script_buf: list[str] = []
        self._script_has_src = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        attr_map: dict[str, str] = {}
        line_no = self.getpos()[0]

        for name, val in attrs:
            if not name:
                continue
            lname = name.lower()
            sval = val or ""
            attr_map[lname] = sval
            if lname.startswith("on") and len(lname) > 2:
                self.inline_handlers.append((line_no, lname, sval))

        if lower_tag == "meta":
            content = attr_map.get("content", "").strip()
            meta_name = attr_map.get("name", "").strip().lower()
            meta_prop = attr_map.get("property", "").strip().lower()
            if meta_name and content and meta_name not in self.meta_by_name:
                self.meta_by_name[meta_name] = content
            if meta_prop and content and meta_prop not in self.meta_by_property:
                self.meta_by_property[meta_prop] = content
        elif lower_tag == "link":
            rels = set(attr_map.get("rel", "").lower().split())
            href = attr_map.get("href", "").strip()
            if "apple-touch-icon" in rels and href:
                self.apple_touch_icons.append(href)
        elif lower_tag == "script":
            self._in_script = True
            self._script_start_line = line_no
            self._script_buf = []
            self._script_has_src = bool(attr_map.get("src", "").strip())

    def handle_data(self, data: str) -> None:
        if self._in_script and not self._script_has_src:
            self._script_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_script:
            if not self._script_has_src:
                text = "".join(self._script_buf)
                if text.strip():
                    self.inline_scripts.append((self._script_start_line, text))
            self._in_script = False
            self._script_buf = []
            self._script_has_src = False


def _strip_js_comments_keep_lines(source: str) -> str:
    """Strip // and /* */ JS comments while preserving newlines and string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_str: str | None = None
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if in_str is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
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


def _scan_js_hygiene(source: str, rel_file: str, line_offset: int = 0) -> list[dict[str, Any]]:
    cleaned = _strip_js_comments_keep_lines(source)
    raw_lines = source.splitlines()
    findings: list[dict[str, Any]] = []
    for idx, line in enumerate(cleaned.splitlines(), start=1):
        line_no = idx + line_offset
        preview_src = raw_lines[idx - 1] if idx - 1 < len(raw_lines) else line
        if _EVAL_RE.search(line):
            findings.append(
                {
                    "rule": "eval_call",
                    "severity": "violation",
                    "file": rel_file,
                    "line": line_no,
                    "snippet": _snippet(preview_src),
                }
            )
        if _NEW_FUNC_RE.search(line):
            findings.append(
                {
                    "rule": "new_function",
                    "severity": "violation",
                    "file": rel_file,
                    "line": line_no,
                    "snippet": _snippet(preview_src),
                }
            )
        if _INLINE_ONCLICK_RE.search(line):
            findings.append(
                {
                    "rule": "inline_event_handler",
                    "severity": "violation",
                    "file": rel_file,
                    "line": line_no,
                    "snippet": _snippet(preview_src),
                }
            )
        if _INNER_HTML_RE.search(line):
            findings.append(
                {
                    "rule": "inner_html",
                    "severity": "warning",
                    "file": rel_file,
                    "line": line_no,
                    "snippet": _snippet(preview_src),
                }
            )
    return findings


def _walk_dist_files(dist_dir: Path) -> list[Path]:
    """Walk dist_dir safely and fail closed if any symlink is encountered."""
    files: list[Path] = []
    for root, dirnames, filenames in os.walk(dist_dir, followlinks=False):
        root_path = Path(root)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _SKIP_DIRS:
                continue
            dp = root_path / d
            if dp.is_symlink():
                raise QaInputError(f"Symlink directory rejected inside dist: {dp.relative_to(dist_dir)}")
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            fp = root_path / fname
            if fp.is_symlink():
                raise QaInputError(f"Symlink file rejected inside dist: {fp.relative_to(dist_dir)}")
            if fp.is_file():
                files.append(fp)
    return files


def _check_asset_meta(
    dist_dir: Path,
    value: str | None,
    label: str,
    missing_tag_code: str,
    missing_asset_code: str,
    violations: list[dict[str, str]],
) -> dict[str, Any]:
    if not value:
        violations.append({"code": missing_tag_code, "message": f"Missing or empty {label}.", "file": "index.html"})
        return {"ok": False, "value": None, "remote": False, "local_path": None, "exists": False, "bytes": 0}
    if _is_remote_url(value):
        return {
            "ok": True,
            "value": redact_secrets(value),
            "remote": True,
            "local_path": None,
            "exists": None,
            "bytes": None,
        }
    asset_path, rel_asset = _resolve_local_asset(dist_dir, value, label)
    if not asset_path.is_file():
        violations.append(
            {"code": missing_asset_code, "message": f"Referenced {label} not found: {rel_asset}", "file": rel_asset}
        )
        return {
            "ok": False,
            "value": value,
            "remote": False,
            "local_path": rel_asset,
            "exists": False,
            "bytes": 0,
        }
    size = asset_path.stat().st_size
    if size <= 0:
        violations.append(
            {"code": missing_asset_code, "message": f"Referenced {label} is empty (0 bytes): {rel_asset}", "file": rel_asset}
        )
        return {
            "ok": False,
            "value": value,
            "remote": False,
            "local_path": rel_asset,
            "exists": True,
            "bytes": 0,
        }
    return {
        "ok": True,
        "value": value,
        "remote": False,
        "local_path": rel_asset,
        "exists": True,
        "bytes": size,
    }


def run_check_static_meta(
    dist: str,
    max_gzip_kb: float = 250.0,
    fail_on_violation: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run zero-browser static preflight checks on a built SPA dist directory."""
    if max_gzip_kb <= 0:
        raise QaInputError("--max-gzip-kb must be greater than 0.")
    dist_dir = _validate_dist_dir(dist)
    index_path = dist_dir / "index.html"
    if index_path.is_symlink():
        raise QaInputError("index.html must not be a symlink.")
    if not index_path.is_file():
        raise QaInputError(f"index.html not found in {dist_dir}")

    files = _walk_dist_files(dist_dir)
    index_html = index_path.read_text(encoding="utf-8", errors="replace")

    parser = _HtmlMetaAndHygieneParser()
    parser.feed(index_html)
    parser.close()

    violations: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    def check_simple_meta(key: str, value: str | None, code: str, label: str) -> dict[str, Any]:
        if not value:
            violations.append({"code": code, "message": f"Missing or empty {label}.", "file": "index.html"})
            return {"ok": False, "value": None}
        return {"ok": True, "value": redact_secrets(value)}

    viewport = check_simple_meta(
        "viewport", parser.meta_by_name.get("viewport"), "missing_viewport", '<meta name="viewport">'
    )
    og_title = check_simple_meta(
        "og_title", parser.meta_by_property.get("og:title"), "missing_og_title", '<meta property="og:title">'
    )
    og_desc = check_simple_meta(
        "og_description",
        parser.meta_by_property.get("og:description"),
        "missing_og_description",
        '<meta property="og:description">',
    )
    og_image = _check_asset_meta(
        dist_dir,
        parser.meta_by_property.get("og:image"),
        '<meta property="og:image">',
        "missing_og_image",
        "missing_og_image_asset",
        violations,
    )
    apple_icon = _check_asset_meta(
        dist_dir,
        parser.apple_touch_icons[0] if parser.apple_touch_icons else None,
        '<link rel="apple-touch-icon">',
        "missing_apple_touch_icon",
        "missing_apple_touch_icon_asset",
        violations,
    )

    hygiene_findings: list[dict[str, Any]] = []
    by_type: dict[str, dict[str, int]] = {
        "html": {"files": 0, "raw_bytes": 0, "gzip_bytes": 0},
        "css": {"files": 0, "raw_bytes": 0, "gzip_bytes": 0},
        "js": {"files": 0, "raw_bytes": 0, "gzip_bytes": 0},
    }
    total_raw = 0
    total_gzip = 0
    bundle_file_count = 0

    for fp in files:
        rel = fp.relative_to(dist_dir).as_posix()
        suffix = fp.suffix.lower()
        btype = _BUNDLE_TYPES.get(suffix)
        if btype is not None:
            raw_bytes = fp.read_bytes()
            gz_bytes = len(gzip.compress(raw_bytes, mtime=0))
            total_raw += len(raw_bytes)
            total_gzip += gz_bytes
            bundle_file_count += 1
            by_type[btype]["files"] += 1
            by_type[btype]["raw_bytes"] += len(raw_bytes)
            by_type[btype]["gzip_bytes"] += gz_bytes

        if suffix in (".html", ".htm"):
            if fp == index_path:
                hp = parser
            else:
                hp = _HtmlMetaAndHygieneParser()
                hp.feed(fp.read_text(encoding="utf-8", errors="replace"))
                hp.close()
            for line_no, attr_name, attr_val in hp.inline_handlers:
                hygiene_findings.append(
                    {
                        "rule": "inline_event_handler",
                        "severity": "violation",
                        "file": rel,
                        "line": line_no,
                        "snippet": _snippet(f'{attr_name}="{attr_val}"'),
                    }
                )
            for start_line, script_body in hp.inline_scripts:
                hygiene_findings.extend(_scan_js_hygiene(script_body, rel, line_offset=start_line - 1))
        elif suffix in (".js", ".mjs"):
            js_text = fp.read_text(encoding="utf-8", errors="replace")
            hygiene_findings.extend(_scan_js_hygiene(js_text, rel))

    for finding in hygiene_findings:
        entry = {
            "code": finding["rule"],
            "message": f"{finding['rule']} at {finding['file']}:{finding['line']}: {finding['snippet']}",
            "file": finding["file"],
        }
        if finding["severity"] == "violation":
            violations.append(entry)
        else:
            warnings.append(entry)

    gzip_kb = round(total_gzip / 1024.0, 2)
    max_bytes = max_gzip_kb * 1024.0
    within_budget = total_gzip <= max_bytes
    if not within_budget:
        violations.append(
            {
                "code": "gzip_budget_exceeded",
                "message": f"Total gzipped bundle ({gzip_kb:.2f} KB) exceeds limit ({max_gzip_kb:.2f} KB).",
                "file": ".",
            }
        )

    status = "pass" if not violations else "violation"
    report = {
        "status": status,
        "command": "check-static-meta",
        "dist": str(dist_dir),
        "meta_checks": {
            "viewport": viewport,
            "og_title": og_title,
            "og_description": og_desc,
            "og_image": og_image,
            "apple_touch_icon": apple_icon,
        },
        "hygiene_findings": hygiene_findings,
        "bundle": {
            "raw_bytes": total_raw,
            "gzip_bytes": total_gzip,
            "gzip_kb": gzip_kb,
            "max_gzip_kb": max_gzip_kb,
            "within_budget": within_budget,
            "by_type": by_type,
            "file_count": bundle_file_count,
        },
        "violations": violations,
        "warnings": warnings,
        "violations_count": len(violations),
        "warnings_count": len(warnings),
    }
    rc = EXIT_VIOLATION if (violations and fail_on_violation) else EXIT_OK
    return rc, report


def _make_spa_handler(dist_dir: Path) -> type[http.server.BaseHTTPRequestHandler]:
    dist_resolved = dist_dir.resolve()
    index_path = dist_dir / "index.html"

    class SpaHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_GET(self) -> None:  # noqa: N802
            raw_path = urllib.parse.urlsplit(self.path).path
            if "\x00" in raw_path or "\\" in raw_path:
                self._send_bytes(400, b"Bad Request", "text/plain; charset=utf-8")
                return
            decoded = urllib.parse.unquote(raw_path)
            if "\x00" in decoded or "\\" in decoded:
                self._send_bytes(400, b"Bad Request", "text/plain; charset=utf-8")
                return
            raw_parts = [p for p in decoded.split("/") if p]
            if ".." in raw_parts:
                self._send_bytes(403, b"Forbidden", "text/plain; charset=utf-8")
                return

            if not raw_parts:
                target = index_path
            else:
                cur = dist_dir
                for part in raw_parts:
                    cur = cur / part
                    if cur.is_symlink():
                        self._send_bytes(403, b"Forbidden", "text/plain; charset=utf-8")
                        return
                try:
                    cur.resolve(strict=False).relative_to(dist_resolved)
                except ValueError:
                    self._send_bytes(403, b"Forbidden", "text/plain; charset=utf-8")
                    return
                if cur.is_file():
                    target = cur
                else:
                    last_name = raw_parts[-1]
                    has_ext = "." in last_name and not last_name.startswith(".")
                    if has_ext:
                        self._send_bytes(404, b"Not Found", "text/plain; charset=utf-8")
                        return
                    target = index_path

            if target.is_symlink() or not target.is_file():
                self._send_bytes(404, b"Not Found", "text/plain; charset=utf-8")
                return
            mime = STRICT_MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
            self._send_bytes(200, target.read_bytes(), mime)

    return SpaHandler


@contextmanager
def spa_static_server(dist_dir: Path) -> Iterator[str]:
    """Serve a built SPA dist directory on 127.0.0.1:0 with strict MIME types and route fallback."""
    handler_cls = _make_spa_handler(dist_dir)

    class _ReusableServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = _ReusableServer(("127.0.0.1", 0), handler_cls)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def check_mime_mismatch(url: str, content_type: str) -> str | None:
    """Return a mismatch reason if a response Content-Type disagrees with the URL extension."""
    path = urllib.parse.urlsplit(url).path
    suffix = Path(path).suffix.lower()
    expected = EXPECTED_MIME_PREFIXES.get(suffix)
    if not expected:
        return None
    mime_only = content_type.split(";", 1)[0].strip().lower()
    if any(mime_only == exp for exp in expected):
        return None
    return f"expected {'|'.join(expected)}, got {mime_only or '<empty>'}"


def _import_playwright() -> Any | None:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        return None
    return sync_playwright


def _import_pil_image() -> Any | None:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return None
    return Image


def build_contact_strip(screenshots: list[Path], out_path: Path) -> tuple[str | None, str]:
    """Optionally stitch screenshots into a horizontal contact strip using Pillow."""
    if not screenshots:
        return None, "No screenshots to stitch."
    pil_image = _import_pil_image()
    if pil_image is None:
        return None, "Pillow not installed; skipped optional contact strip."

    thumb_max = (480, 320)
    pad = 12
    thumbs: list[Any] = []
    for shot in screenshots:
        with pil_image.open(shot) as img:
            conv = img.convert("RGB")
            conv.thumbnail(thumb_max)
            thumbs.append(conv)
    total_w = sum(t.width for t in thumbs) + pad * (len(thumbs) + 1)
    total_h = max(t.height for t in thumbs) + pad * 2
    canvas = pil_image.new("RGB", (total_w, total_h), (242, 242, 244))
    x = pad
    for t in thumbs:
        canvas.paste(t, (x, pad))
        x += t.width + pad
    canvas.save(out_path)
    return str(out_path), ""


def _route_slug(route: str) -> str:
    if route == "/":
        return "root"
    slug = _ROUTE_SLUG_RE.sub("_", route.strip("/")).strip("_")
    return slug or "route"


def _evaluate_entry_violations(entry: dict[str, Any]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    loc = f"{entry['route']}@{entry['viewport']}"
    if entry["console_errors"]:
        found.append({"code": "console_errors", "message": f"{len(entry['console_errors'])} console error(s) on {loc}", "target": loc})
    if entry["page_errors"]:
        found.append({"code": "page_errors", "message": f"{len(entry['page_errors'])} page error(s) on {loc}", "target": loc})
    if entry["failed_requests"]:
        found.append({"code": "failed_requests", "message": f"{len(entry['failed_requests'])} failed/mismatched request(s) on {loc}", "target": loc})
    checks = entry["checks"]
    if not checks["blank_canvas"]["ok"]:
        found.append({"code": "blank_canvas", "message": f"Blank canvas detected on {loc}", "target": loc})
    if checks["horizontal_overflow"]["overflow"]:
        delta = checks["horizontal_overflow"]["delta"]
        found.append({"code": "horizontal_overflow", "message": f"Horizontal overflow (+{delta}px) on {loc}", "target": loc})
    if not checks["sibling_pill_height_jitter"]["ok"]:
        delta = checks["sibling_pill_height_jitter"]["max_delta_px"]
        found.append({"code": "sibling_pill_height_jitter", "message": f"Top-bar pill jitter ({delta}px) on {loc}", "target": loc})
    if checks["dock_overflow"]["present"] and not checks["dock_overflow"]["ok"]:
        found.append({"code": "dock_overflow", "message": f"Bottom dock overflow on {loc}", "target": loc})
    if not checks["og_meta"]["ok"]:
        found.append({"code": "og_meta_incomplete", "message": f"Missing OG/viewport/icon metadata on {loc}", "target": loc})
    return found


def _audit_with_playwright(
    sync_playwright_fn: Any,
    base_url: str,
    routes: list[str],
    viewports: list[tuple[str, int, int]],
    out_path: Path,
    timeout_ms: int,
) -> tuple[list[dict[str, Any]], list[Path]]:
    results: list[dict[str, Any]] = []
    screenshots: list[Path] = []
    with sync_playwright_fn() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            for vp_label, width, height in viewports:
                context = browser.new_context(viewport={"width": width, "height": height})
                try:
                    for route in routes:
                        page = context.new_page()
                        console_errors: list[str] = []
                        page_errors: list[str] = []
                        failed_requests: list[dict[str, Any]] = []

                        page.on(
                            "console",
                            lambda msg, _ce=console_errors: _ce.append(redact_secrets(str(msg.text)))
                            if getattr(msg, "type", "") == "error"
                            else None,
                        )
                        page.on(
                            "pageerror",
                            lambda err, _pe=page_errors: _pe.append(redact_secrets(str(err))),
                        )

                        def _on_response(resp: Any, _fr: list[dict[str, Any]] = failed_requests) -> None:
                            status = int(getattr(resp, "status", 0))
                            r_url = redact_secrets(str(getattr(resp, "url", "")))
                            headers = getattr(resp, "headers", {}) or {}
                            ctype = str(headers.get("content-type", ""))
                            if status >= 400:
                                _fr.append({"url": r_url, "status": status, "reason": f"http_{status}"})
                            else:
                                mismatch = check_mime_mismatch(r_url, ctype)
                                if mismatch:
                                    _fr.append({"url": r_url, "status": status, "reason": f"mime_mismatch: {mismatch}"})

                        page.on("response", _on_response)
                        page.on(
                            "requestfailed",
                            lambda req, _fr=failed_requests: _fr.append(
                                {
                                    "url": redact_secrets(str(getattr(req, "url", ""))),
                                    "status": 0,
                                    "reason": str(getattr(req, "failure", "request_failed")),
                                }
                            ),
                        )

                        target_url = f"{base_url}{route}"
                        page.goto(target_url, wait_until="networkidle", timeout=timeout_ms)
                        page.wait_for_timeout(150)

                        shot_path = out_path / f"{_route_slug(route)}_{vp_label}.png"
                        page.screenshot(path=str(shot_path), full_page=True)
                        screenshots.append(shot_path)

                        checks = page.evaluate(DOM_AUDIT_JS)
                        results.append(
                            {
                                "route": route,
                                "viewport": vp_label,
                                "url": target_url,
                                "screenshot": str(shot_path),
                                "console_errors": console_errors,
                                "page_errors": page_errors,
                                "failed_requests": failed_requests,
                                "checks": checks,
                            }
                        )
                finally:
                    context.close()
        finally:
            browser.close()
    return results, screenshots


def run_audit(
    url: str | None,
    dist: str | None,
    routes: list[str],
    viewports: list[str],
    out_dir: str,
    timeout_ms: int = 15000,
    fail_on_violation: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run headless Chromium visual & runtime audit across routes and viewports."""
    if not url and not dist:
        raise QaInputError("Either --url or --dist must be provided.")
    if timeout_ms <= 0:
        raise QaInputError("--timeout-ms must be greater than 0.")
    parsed_routes = _parse_routes(",".join(routes))
    parsed_viewports = _parse_viewports(",".join(viewports))
    out_path = _validate_out_dir(out_dir)
    dist_dir = _validate_dist_dir(dist) if dist else None
    base_url = _validate_url(url) if url else None

    if dist_dir is not None and not (dist_dir / "index.html").is_file():
        raise QaInputError(f"index.html not found in --dist directory: {dist_dir}")

    out_path.mkdir(parents=True, exist_ok=True)

    sync_playwright_fn = _import_playwright()
    if sync_playwright_fn is None:
        return EXIT_ERROR, {
            "status": "error",
            "command": "audit",
            "error_code": "E_TOOL_MISSING",
            "message": "Playwright runtime is not available for headless Chromium audit.",
            "install_hint": PLAYWRIGHT_INSTALL_HINT,
        }

    def _exec(active_url: str) -> tuple[list[dict[str, Any]], list[Path]]:
        return _audit_with_playwright(
            sync_playwright_fn, active_url, parsed_routes, parsed_viewports, out_path, timeout_ms
        )

    if base_url is None and dist_dir is not None:
        with spa_static_server(dist_dir) as served_url:
            results, screenshots = _exec(served_url)
            reported_url = served_url
    else:
        assert base_url is not None
        results, screenshots = _exec(base_url)
        reported_url = base_url

    contact_strip, contact_note = build_contact_strip(screenshots, out_path / "contact_strip.png")
    violations: list[dict[str, str]] = []
    for entry in results:
        violations.extend(_evaluate_entry_violations(entry))

    report = {
        "status": "pass" if not violations else "violation",
        "command": "audit",
        "base_url": reported_url,
        "served_from_dist": str(dist_dir) if (base_url is None and dist_dir is not None) else None,
        "out_dir": str(out_path),
        "contact_strip": contact_strip,
        "contact_strip_note": contact_note,
        "results": results,
        "violations": violations,
        "violations_count": len(violations),
    }
    (out_path / "audit_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    rc = EXIT_VIOLATION if (violations and fail_on_violation) else EXIT_OK
    return rc, report


def _emit_report(report: dict[str, Any], as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return
    status = str(report.get("status", "unknown")).upper()
    cmd = str(report.get("command", "web_visual_qa"))
    if status == "ERROR":
        sys.stdout.write(f"[{status}] {cmd}: {report.get('message', 'unknown error')}\n")
        hint = report.get("install_hint")
        if hint:
            sys.stdout.write(f"Hint: {hint}\n")
        return
    vcount = report.get("violations_count", 0)
    sys.stdout.write(f"[{status}] {cmd}: violations={vcount}\n")
    for v in report.get("violations", []):
        sys.stdout.write(f"  - [{v.get('code')}] {v.get('message')}\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="web_visual_qa.py",
        description="Static SPA preflight and headless Chromium visual QA CLI with --json output.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_meta = sub.add_parser(
        "check-static-meta",
        help="Validate index.html metadata, local OG/icon assets, JS/HTML hygiene, and gzipped bundle budget.",
    )
    p_meta.add_argument("--dist", required=True, help="Path to built static SPA dist/ directory.")
    p_meta.add_argument(
        "--max-gzip-kb",
        type=float,
        default=250.0,
        help="Maximum allowed total gzipped html+css+js bundle size in KB (default: 250).",
    )
    p_meta.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 2 when any policy violation is detected.",
    )
    p_meta.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")

    p_audit = sub.add_parser(
        "audit",
        help="Audit routes across viewports with headless Chromium (or ephemeral SPA server for --dist).",
    )
    p_audit.add_argument("--url", default=None, help="Base http(s) URL to audit.")
    p_audit.add_argument("--dist", default=None, help="Optional dist/ directory to serve if --url is omitted.")
    p_audit.add_argument("--routes", default="/", help="Comma-separated SPA routes to audit (default: /).")
    p_audit.add_argument(
        "--viewports",
        default="1440x900,1024x768,390x844",
        help="Comma-separated WIDTHxHEIGHT viewports (default: 1440x900,1024x768,390x844).",
    )
    p_audit.add_argument("--out-dir", required=True, help="Output directory for PNG screenshots and audit report.")
    p_audit.add_argument("--timeout-ms", type=int, default=15000, help="Navigation timeout in ms (default: 15000).")
    p_audit.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 2 when any audit violation is detected.",
    )
    p_audit.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    try:
        if args.command == "check-static-meta":
            rc, report = run_check_static_meta(
                dist=args.dist,
                max_gzip_kb=args.max_gzip_kb,
                fail_on_violation=bool(args.fail_on_violation),
            )
        elif args.command == "audit":
            routes = [r.strip() for r in args.routes.split(",")]
            viewports = [v.strip() for v in args.viewports.split(",")]
            rc, report = run_audit(
                url=args.url,
                dist=args.dist,
                routes=routes,
                viewports=viewports,
                out_dir=args.out_dir,
                timeout_ms=args.timeout_ms,
                fail_on_violation=bool(args.fail_on_violation),
            )
        else:
            raise QaInputError(f"Unknown command: {args.command}")
    except QaInputError as exc:
        err_report = {
            "status": "error",
            "command": args.command,
            "error_code": "E_INVALID_INPUT",
            "message": redact_secrets(str(exc)),
        }
        _emit_report(err_report, as_json=as_json)
        return EXIT_ERROR
    except OSError as exc:
        err_report = {
            "status": "error",
            "command": args.command,
            "error_code": "E_IO_ERROR",
            "message": redact_secrets(str(exc)),
        }
        _emit_report(err_report, as_json=as_json)
        return EXIT_ERROR

    _emit_report(report, as_json=as_json)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
