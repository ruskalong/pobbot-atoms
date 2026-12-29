#!/usr/bin/env python3
"""Deterministic vendor-neutral preflight checker for PPTX decks, Feishu/Lark Slides XML, and chart assets."""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FAIL = 1

MAX_ZIP_MEMBERS = 2000
MAX_ZIP_MEMBER_BYTES = 16 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 128 * 1024 * 1024
MAX_PNG_RAW_BYTES = 64 * 1024 * 1024

EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002300-\U000023FF]"
)
CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
CJK_PUNCT_RE = re.compile(r"[\s\u3000-\u303f\uff00-\uffef.,;:!?()\[\]\"'\-_/]+")
RGBA_RE = re.compile(r"rgba\(\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*[0-9.]+\s*\)", re.IGNORECASE)
HEX_COLOR_RE = re.compile(r"#([0-9A-Fa-f]{6})\b")
BORDER_RADIUS_RE = re.compile(r"border-radius:\s*([0-9.]+)px", re.IGNORECASE)
SVG_RX_RE = re.compile(r"<rect\b[^>]*\brx=[\"']([0-9.]+)[\"']", re.IGNORECASE)
SLIDE_XML_NAME_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")

# Default CJK template click-to-add placeholder encoded via escapes to keep Public Core source pure ASCII.
_CJK_DEFAULT_PLACEHOLDER = "\u5355\u51fb\u6b64\u5904\u6dfb\u52a0\u6587\u672c"

SECRET_PATTERNS = (
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9_-])(sk-(?:proj-|live-|test-|ant-)?)[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9_-])(ghp_|github_pat_)[A-Za-z0-9_]{8,}"),
    re.compile(r"(?<![A-Za-z0-9_-])(AKIA|ASIA)[0-9A-Z]{8,}"),
    re.compile(r"(?<![A-Za-z0-9_-])(xox[baprs]-)[A-Za-z0-9-]{8,}"),
    re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"),
    re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passwd)\s*([:=])\s*([^\s,;\"']{4,})"),
)

NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
SLIDES_NS = {"s": "https://www.larkoffice.com/sml/2.0"}


def redact_secrets(text: str, max_len: int = 120) -> str:
    """Mask obvious credentials/tokens before emitting any text snippet."""
    cleaned = " ".join(text.split())
    for idx, pat in enumerate(SECRET_PATTERNS):
        if idx == 6:
            cleaned = pat.sub(r"\1\2[REDACTED]", cleaned)
        elif idx == 5:
            cleaned = pat.sub("[REDACTED_PRIVATE_KEY]", cleaned)
        else:
            cleaned = pat.sub("[REDACTED_SECRET]", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def normalize_rgba(raw: str) -> str:
    nums = re.findall(r"[0-9.]+", raw)
    if len(nums) != 4:
        return raw.strip().lower()
    r, g, b = int(float(nums[0])), int(float(nums[1])), int(float(nums[2]))
    a_val = float(nums[3])
    a_str = "1" if abs(a_val - 1.0) < 1e-6 else ("0" if abs(a_val) < 1e-6 else f"{a_val:g}")
    return f"rgba({r}, {g}, {b}, {a_str})"


def hex_to_rgba(hex_str: str) -> str | None:
    h = hex_str.strip().lstrip("#")
    if len(h) != 6:
        return None
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return None
    return f"rgba({r}, {g}, {b}, 1)"


def has_traversal_segment(raw_path: str) -> bool:
    parts = Path(raw_path).parts
    return ".." in parts


def validate_input_path(
    raw_path: str,
    *,
    expect_dir: bool | None = None,
    label: str = "path",
) -> tuple[Path | None, str | None]:
    """Fail-closed validation against traversal segments, symlinks, and missing paths."""
    if not raw_path or has_traversal_segment(raw_path):
        return None, f"Invalid {label}: path traversal ('..') or empty path rejected."
    p = Path(raw_path).expanduser()
    try:
        st = os.lstat(p)
    except OSError:
        return None, f"Missing {label}: {raw_path}"
    if os.path.islink(p):
        return None, f"Symlink rejected for {label}: {raw_path}"
    is_dir = p.is_dir()
    is_file = p.is_file()
    if expect_dir is True and not is_dir:
        return None, f"Expected directory for {label}: {raw_path}"
    if expect_dir is False and not is_file:
        return None, f"Expected regular file for {label}: {raw_path}"
    if not (is_dir or is_file) or st is None:
        return None, f"Unsupported file type for {label}: {raw_path}"
    return p.resolve(), None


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


def inspect_png(path: Path) -> dict[str, Any]:
    """Pure-stdlib PNG header, DPI (pHYs), and corner-pixel RGBA white-seam inspector."""
    result: dict[str, Any] = {
        "valid": False,
        "width": 0,
        "height": 0,
        "color_type": None,
        "has_alpha": False,
        "dpi_x": None,
        "dpi_y": None,
        "corners_checked": False,
        "all_corners_opaque_white": False,
        "corner_pixels": [],
        "error": None,
    }
    try:
        data = path.read_bytes()
    except OSError as exc:
        result["error"] = f"unreadable PNG: {exc}"
        return result

    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        result["error"] = "invalid PNG signature"
        return result

    pos = 8
    idat_chunks: list[bytes] = []
    bit_depth = 0
    color_type = -1
    interlace = 0
    has_trns = False
    width = 0
    height = 0

    while pos + 12 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata_start = pos + 8
        cdata_end = cdata_start + length
        if cdata_end + 4 > len(data):
            break
        cdata = data[cdata_start:cdata_end]
        pos = cdata_end + 4

        if ctype == b"IHDR" and length >= 13:
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", cdata[:13])
            result["width"] = int(width)
            result["height"] = int(height)
            result["color_type"] = int(color_type)
            result["valid"] = width > 0 and height > 0
        elif ctype == b"pHYs" and length >= 9:
            px_x, px_y, unit = struct.unpack(">IIB", cdata[:9])
            if unit == 1:
                result["dpi_x"] = round(px_x * 0.0254, 1)
                result["dpi_y"] = round(px_y * 0.0254, 1)
        elif ctype == b"tRNS":
            has_trns = True
        elif ctype == b"IDAT":
            idat_chunks.append(cdata)
        elif ctype == b"IEND":
            break

    if not result["valid"]:
        result["error"] = "missing or invalid IHDR chunk"
        return result

    result["has_alpha"] = color_type in (4, 6) or has_trns

    # Optional Pillow fast-path for exotic bit depths / interlaced PNGs
    if interlace != 0 or bit_depth != 8 or color_type not in (2, 6):
        try:
            from PIL import Image  # type: ignore[import-not-found]

            with Image.open(path) as im:
                rgba = im.convert("RGBA")
                w, h = rgba.size
                corners = [
                    rgba.getpixel((0, 0)),
                    rgba.getpixel((w - 1, 0)),
                    rgba.getpixel((0, h - 1)),
                    rgba.getpixel((w - 1, h - 1)),
                ]
                result["corners_checked"] = True
                result["corner_pixels"] = [list(c) for c in corners]
                result["all_corners_opaque_white"] = all(
                    c[3] >= 240 and c[0] >= 245 and c[1] >= 245 and c[2] >= 245 for c in corners
                )
        except Exception:
            pass
        return result

    # Pure-stdlib 8-bit non-interlaced RGB (2) or RGBA (6) scanline decode (bounded zlib decompression)
    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    expected_len = height * (1 + stride)
    if expected_len > MAX_PNG_RAW_BYTES:
        result["valid"] = False
        result["error"] = "png_zlib_bomb_cap_exceeded"
        return result
    try:
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(b"".join(idat_chunks), MAX_PNG_RAW_BYTES)
        if decompressor.unconsumed_tail or not decompressor.eof:
            result["valid"] = False
            result["error"] = "png_zlib_bomb_cap_exceeded"
            return result
    except zlib.error:
        result["valid"] = False
        result["error"] = "corrupt_png_zlib_stream"
        return result
    if len(raw) < expected_len:
        return result

    prev_row = bytearray(stride)
    first_row: bytearray | None = None
    last_row: bytearray | None = None
    offset = 0
    for y in range(height):
        filt = raw[offset]
        offset += 1
        row = bytearray(raw[offset : offset + stride])
        offset += stride
        if filt == 1:  # Sub
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif filt == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif filt == 3:  # Average
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev_row[i]) >> 1)) & 0xFF
        elif filt == 4:  # Paeth
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        elif filt != 0:
            return result
        if y == 0:
            first_row = bytearray(row)
        if y == height - 1:
            last_row = bytearray(row)
        prev_row = row

    if first_row is not None and last_row is not None:
        def _px(buf: bytearray, x: int) -> list[int]:
            base = x * bpp
            if bpp == 4:
                return [buf[base], buf[base + 1], buf[base + 2], buf[base + 3]]
            return [buf[base], buf[base + 1], buf[base + 2], 255]

        corners = [
            _px(first_row, 0),
            _px(first_row, width - 1),
            _px(last_row, 0),
            _px(last_row, width - 1),
        ]
        result["corners_checked"] = True
        result["corner_pixels"] = corners
        result["all_corners_opaque_white"] = all(
            c[3] >= 240 and c[0] >= 245 and c[1] >= 245 and c[2] >= 245 for c in corners
        )
    return result


def inspect_jpeg_size(path: Path) -> tuple[int, int] | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9):
            i += 2
            continue
        if i + 4 > len(data):
            break
        seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
        if marker in (0xC0, 0xC1, 0xC2) and i + 9 <= len(data):
            h, w = struct.unpack(">HH", data[i + 5 : i + 9])
            return int(w), int(h)
        if seg_len < 2:
            break
        i += 2 + seg_len
    return None


def detect_cjk_orphan_lines(lines: list[str], max_orphan_chars: int = 2) -> list[str]:
    """Detect trailing line segments with 1..max_orphan_chars CJK ideographs after a CJK line."""
    orphans: list[str] = []
    cleaned_lines = [ln.strip() for ln in lines if ln.strip()]
    if len(cleaned_lines) < 2:
        return orphans
    for idx in range(1, len(cleaned_lines)):
        prev_ln = cleaned_lines[idx - 1]
        cur_ln = cleaned_lines[idx]
        if not CJK_CHAR_RE.search(prev_ln):
            continue
        # Only flag if the preceding line looks like continuous prose (not a short label/header)
        if len(CJK_CHAR_RE.findall(prev_ln)) < 4:
            continue
        stripped_core = CJK_PUNCT_RE.sub("", cur_ln)
        cjk_chars = CJK_CHAR_RE.findall(stripped_core)
        if 1 <= len(cjk_chars) <= max_orphan_chars and len(stripped_core) == len(cjk_chars):
            orphans.append(cur_ln)
    return orphans


def find_placeholders(text: str, patterns: list[str]) -> list[str]:
    hits: list[str] = []
    for pat in patterns:
        if not pat:
            continue
        if pat.isascii() and pat.isalpha() and len(pat) <= 5:
            if re.search(rf"\b{re.escape(pat)}\b", text, re.IGNORECASE):
                hits.append(pat)
        else:
            if pat.lower() in text.lower():
                hits.append(pat)
    if _CJK_DEFAULT_PLACEHOLDER in text:
        hits.append("default_cjk_click_placeholder")
    return hits


def check_page_number_continuity(page_numbers: list[tuple[int, int]]) -> list[dict[str, Any]]:
    """Verify explicit slide/page numbers are strictly monotonic without gaps or duplicates."""
    issues: list[dict[str, Any]] = []
    if len(page_numbers) < 2:
        return issues
    seen: dict[int, int] = {}
    prev_slide, prev_num = page_numbers[0]
    seen[prev_num] = prev_slide
    for slide_idx, num in page_numbers[1:]:
        if num in seen:
            issues.append(
                {
                    "slide": slide_idx,
                    "rule": "page_number_duplicate",
                    "message": f"Duplicate page number '{num}' on slide {slide_idx} (already on slide {seen[num]}).",
                }
            )
        elif num <= prev_num:
            issues.append(
                {
                    "slide": slide_idx,
                    "rule": "page_number_out_of_order",
                    "message": f"Non-monotonic page number '{num}' on slide {slide_idx} after '{prev_num}' on slide {prev_slide}.",
                }
            )
        elif num - prev_num > (slide_idx - prev_slide):
            issues.append(
                {
                    "slide": slide_idx,
                    "rule": "page_number_gap",
                    "message": f"Page number gap on slide {slide_idx}: jumped from '{prev_num}' (slide {prev_slide}) to '{num}'.",
                }
            )
        seen[num] = slide_idx
        prev_slide, prev_num = slide_idx, num
    return issues


def load_tokens(tokens_raw: str) -> tuple[dict[str, Any] | None, str | None]:
    path, err = validate_input_path(tokens_raw, expect_dir=False, label="tokens file")
    if err or path is None:
        return None, err
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"Invalid tokens JSON: {exc}"
    if not isinstance(data, dict):
        return None, "Tokens JSON root must be an object."
    return data, None


def load_banned_terms(tokens: dict[str, Any], banned_csv: str, banned_file: str) -> tuple[list[str], str | None]:
    terms: list[str] = []
    for t in tokens.get("hygiene", {}).get("default_banned_terms", []):
        if isinstance(t, str) and t.strip() and t.strip() not in terms:
            terms.append(t.strip())
    if banned_csv:
        for raw in banned_csv.split(","):
            t = raw.strip()
            if t and t not in terms:
                terms.append(t)
    if banned_file:
        bf, err = validate_input_path(banned_file, expect_dir=False, label="banned-file")
        if err or bf is None:
            return [], err
        try:
            for line in bf.read_text(encoding="utf-8").splitlines():
                t = line.strip()
                if t and not t.startswith("#") and t not in terms:
                    terms.append(t)
        except OSError as exc:
            return [], f"Unable to read banned-file: {exc}"
    return terms, None


def _read_zip_member_bounded(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    remaining_budget: int,
) -> tuple[bytes | None, int, str | None]:
    """Read a ZIP member incrementally with strict per-member and cumulative caps."""
    if remaining_budget <= 0:
        return None, 0, f"zip_bomb_cap_exceeded: cumulative uncompressed reads exceeded {MAX_ZIP_TOTAL_BYTES} bytes."
    cap = min(MAX_ZIP_MEMBER_BYTES, remaining_budget)
    try:
        with zf.open(info, "r") as fp:
            data = fp.read(cap + 1)
    except (OSError, zipfile.BadZipFile, RuntimeError, zlib.error) as exc:
        return None, remaining_budget, f"Failed to read archive member '{info.filename}': {exc}"
    if len(data) > MAX_ZIP_MEMBER_BYTES:
        return (
            None,
            remaining_budget,
            f"zip_bomb_cap_exceeded: member '{info.filename}' exceeded {MAX_ZIP_MEMBER_BYTES} byte cap.",
        )
    if len(data) > remaining_budget:
        return (
            None,
            0,
            f"zip_bomb_cap_exceeded: cumulative uncompressed reads exceeded {MAX_ZIP_TOTAL_BYTES} byte cap.",
        )
    return data, remaining_budget - len(data), None


def extract_pptx_slides(pptx_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any], str | None]:
    """Pure-stdlib OOXML .pptx extractor with Zip-Slip and Zip-Bomb guards."""
    slides_data: list[dict[str, Any]] = []
    meta: dict[str, Any] = {"media_count": 0, "media_errors": []}
    try:
        zf = zipfile.ZipFile(pptx_path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        return [], meta, f"Invalid PPTX archive: {exc}"

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_MEMBERS:
            return (
                [],
                meta,
                f"zip_bomb_cap_exceeded: archive contains {len(infos)} members (max {MAX_ZIP_MEMBERS}).",
            )

        info_by_name: dict[str, zipfile.ZipInfo] = {}
        declared_total = 0
        for info in infos:
            member = info.filename
            if member.startswith("/") or ".." in Path(member).parts:
                return [], meta, f"Unsafe archive member path (Zip-Slip rejected): {member}"
            if info.file_size > MAX_ZIP_MEMBER_BYTES:
                return (
                    [],
                    meta,
                    f"zip_bomb_cap_exceeded: member '{member}' declares {info.file_size} bytes (max {MAX_ZIP_MEMBER_BYTES}).",
                )
            declared_total += info.file_size
            if declared_total > MAX_ZIP_TOTAL_BYTES:
                return (
                    [],
                    meta,
                    f"zip_bomb_cap_exceeded: archive declares {declared_total} uncompressed bytes (max {MAX_ZIP_TOTAL_BYTES}).",
                )
            info_by_name[member] = info

        names = list(info_by_name.keys())
        remaining_budget = MAX_ZIP_TOTAL_BYTES

        slide_entries: list[tuple[int, str]] = []
        for member in names:
            m = SLIDE_XML_NAME_RE.match(member)
            if m:
                slide_entries.append((int(m.group(1)), member))
            elif member.startswith("ppt/media/") and not member.endswith("/"):
                meta["media_count"] += 1
                info = info_by_name[member]
                if info.file_size == 0:
                    meta["media_errors"].append(f"Zero-byte embedded media: {member}")

        slide_entries.sort(key=lambda pair: pair[0])

        # Load slide notes keyed by slide number if present (bounded reads)
        notes_by_idx: dict[int, str] = {}
        for member in names:
            nm = re.match(r"^ppt/notesSlides/notesSlide(\d+)\.xml$", member)
            if nm:
                raw_notes, remaining_budget, read_err = _read_zip_member_bounded(
                    zf, info_by_name[member], remaining_budget
                )
                if read_err:
                    return [], meta, read_err
                assert raw_notes is not None
                try:
                    nroot = ET.fromstring(raw_notes)
                    ntexts = [el.text or "" for el in nroot.iter(f"{{{NS_A}}}t")]
                    notes_by_idx[int(nm.group(1))] = "\n".join(ntexts)
                except ET.ParseError:
                    pass

        for idx, member in slide_entries:
            raw_bytes, remaining_budget, read_err = _read_zip_member_bounded(
                zf, info_by_name[member], remaining_budget
            )
            if read_err:
                return [], meta, read_err
            assert raw_bytes is not None
            try:
                raw_xml = raw_bytes.decode("utf-8", errors="replace")
                root = ET.fromstring(raw_xml)
            except ET.ParseError as exc:
                return [], meta, f"Malformed slide XML ({member}): {exc}"

            paragraphs: list[list[str]] = []
            all_texts: list[str] = []
            fonts_pt: list[tuple[float, str]] = []
            colors_hex: set[str] = set()
            has_image = False
            explicit_page_num: int | None = None

            if root.find(f".//{{{NS_P}}}pic") is not None or root.find(f".//{{{NS_A}}}blip") is not None:
                has_image = True

            for clr in root.iter(f"{{{NS_A}}}srgbClr"):
                val = clr.attrib.get("val", "").strip().upper()
                if len(val) == 6 and all(c in "0123456789ABCDEF" for c in val):
                    colors_hex.add(f"#{val}")

            for sp in root.iter(f"{{{NS_P}}}sp"):
                # Check if this shape sits near bottom strip (y > 5,400,000 EMU ~ 5.9 in on 7.5 in slide)
                y_emu: int | None = None
                off = sp.find(f".//{{{NS_A}}}off")
                if off is not None and "y" in off.attrib:
                    try:
                        y_emu = int(off.attrib["y"])
                    except ValueError:
                        y_emu = None

                sp_texts: list[str] = []
                for p_el in sp.iter(f"{{{NS_A}}}p"):
                    lines_in_p: list[str] = [""]
                    for child in p_el:
                        tag = child.tag
                        if tag == f"{{{NS_A}}}br":
                            lines_in_p.append("")
                        elif tag == f"{{{NS_A}}}r":
                            rpr = child.find(f"{{{NS_A}}}rPr")
                            t_el = child.find(f"{{{NS_A}}}t")
                            txt = t_el.text if (t_el is not None and t_el.text) else ""
                            if txt:
                                lines_in_p[-1] += txt
                                sp_texts.append(txt)
                                all_texts.append(txt)
                            if rpr is not None and "sz" in rpr.attrib and txt.strip():
                                try:
                                    fonts_pt.append((int(rpr.attrib["sz"]) / 100.0, txt))
                                except ValueError:
                                    pass
                        elif tag == f"{{{NS_A}}}fld":
                            t_el = child.find(f"{{{NS_A}}}t")
                            txt = t_el.text if (t_el is not None and t_el.text) else ""
                            if txt:
                                lines_in_p[-1] += txt
                                sp_texts.append(txt)
                                all_texts.append(txt)
                            if child.attrib.get("type") == "slidenum" and txt.strip().isdigit():
                                explicit_page_num = int(txt.strip())
                    # Expand embedded newlines inside lines_in_p
                    expanded: list[str] = []
                    for seg in lines_in_p:
                        expanded.extend(seg.splitlines() or [seg])
                    if any(s.strip() for s in expanded):
                        paragraphs.append(expanded)

                joined_sp = "".join(sp_texts).strip()
                if (
                    explicit_page_num is None
                    and y_emu is not None
                    and y_emu >= 5_600_000
                    and joined_sp.isdigit()
                    and 1 <= int(joined_sp) <= 999
                ):
                    explicit_page_num = int(joined_sp)

            # Inspect slide relationships for setting.svg references (bounded read)
            rels_member = f"ppt/slides/_rels/slide{idx}.xml.rels"
            rels_raw = ""
            if rels_member in info_by_name:
                rels_bytes, remaining_budget, read_err = _read_zip_member_bounded(
                    zf, info_by_name[rels_member], remaining_budget
                )
                if read_err:
                    return [], meta, read_err
                assert rels_bytes is not None
                rels_raw = rels_bytes.decode("utf-8", errors="replace")

            slides_data.append(
                {
                    "slide": idx,
                    "source": member,
                    "raw_xml": raw_xml + "\n" + rels_raw,
                    "text": "\n".join(all_texts),
                    "notes": notes_by_idx.get(idx, ""),
                    "paragraphs": paragraphs,
                    "fonts_pt": fonts_pt,
                    "colors_hex": sorted(colors_hex),
                    "colors_rgba": [],
                    "icon_names": [],
                    "preset_handlers": [],
                    "has_image": has_image,
                    "page_number": explicit_page_num,
                }
            )

    return slides_data, meta, None


def extract_feishu_xml_slides(xml_path: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Extract slide records from a Feishu/Lark Slides XML file or directory of XML files."""
    files: list[Path] = []
    if xml_path.is_dir():
        for entry in sorted(xml_path.iterdir()):
            if entry.is_symlink():
                return [], f"Symlink rejected inside XML directory: {entry.name}"
            if entry.is_file() and entry.suffix.lower() == ".xml":
                files.append(entry)
        if not files:
            return [], f"No .xml files found in directory: {xml_path}"
    else:
        files = [xml_path]

    slides_data: list[dict[str, Any]] = []
    slide_counter = 0

    for fp in files:
        try:
            raw_text = fp.read_text(encoding="utf-8")
            root = ET.fromstring(raw_text)
        except (OSError, ET.ParseError) as exc:
            return [], f"Malformed XML ({fp.name}): {exc}"

        slide_els = root.findall(".//s:slide", SLIDES_NS)
        if not slide_els:
            slide_els = [el for el in root.iter() if el.tag.endswith("}slide") or el.tag == "slide"]
        if not slide_els:
            slide_els = [root]

        for sl in slide_els:
            slide_counter += 1
            stxt = ET.tostring(sl, encoding="unicode")
            fonts_pt: list[tuple[float, str]] = []
            paragraphs: list[list[str]] = []
            all_texts: list[str] = []
            icon_names: list[str] = []
            preset_handlers: list[dict[str, Any]] = []
            has_image = False
            explicit_page_num: int | None = None

            if "pageNumber" in sl.attrib and sl.attrib["pageNumber"].strip().isdigit():
                explicit_page_num = int(sl.attrib["pageNumber"].strip())

            for el in sl.iter():
                local = el.tag.split("}")[-1]
                if local in ("img", "image"):
                    has_image = True
                if local == "icon":
                    for attr in ("name", "iconName", "type", "src"):
                        if attr in el.attrib and el.attrib[attr].strip():
                            icon_names.append(el.attrib[attr].strip())
                for attr in ("iconName", "icon"):
                    if attr in el.attrib and el.attrib[attr].strip():
                        icon_names.append(el.attrib[attr].strip())

                if local == "shape" and "presetHandlers" in el.attrib:
                    ph = el.attrib["presetHandlers"]
                    try:
                        vals = [float(v) for v in ph.split(",") if v.strip()]
                        preset_handlers.append(
                            {
                                "id": el.attrib.get("id", ""),
                                "type": el.attrib.get("type", ""),
                                "raw": ph,
                                "values": vals,
                            }
                        )
                    except ValueError:
                        pass

                fs_raw = el.attrib.get("fontSize")
                if fs_raw is not None:
                    try:
                        fs = float(fs_raw)
                        fonts_pt.append((fs, (el.text or "").strip()))
                    except ValueError:
                        pass

                if el.text and el.text.strip():
                    txt = el.text.strip()
                    all_texts.append(txt)
                    lines = [ln for ln in el.text.splitlines() if ln.strip()]
                    if lines:
                        paragraphs.append(lines)
                    # Detect explicit footer slide number on bottom strip (y >= 490pt)
                    y_str = el.attrib.get("topLeftY", el.attrib.get("y", ""))
                    if explicit_page_num is None and y_str:
                        try:
                            if float(y_str) >= 490.0 and txt.isdigit() and 1 <= int(txt) <= 999:
                                explicit_page_num = int(txt)
                        except ValueError:
                            pass

            colors_rgba = sorted({normalize_rgba(c) for c in RGBA_RE.findall(stxt)})
            colors_hex = sorted({f"#{m.upper()}" for m in HEX_COLOR_RE.findall(stxt)})

            slides_data.append(
                {
                    "slide": slide_counter,
                    "source": fp.name,
                    "raw_xml": stxt,
                    "text": "\n".join(all_texts),
                    "notes": "",
                    "paragraphs": paragraphs,
                    "fonts_pt": fonts_pt,
                    "colors_hex": colors_hex,
                    "colors_rgba": colors_rgba,
                    "icon_names": icon_names,
                    "preset_handlers": preset_handlers,
                    "has_image": has_image,
                    "page_number": explicit_page_num,
                }
            )

    return slides_data, None


def run_preflight(args: argparse.Namespace) -> dict[str, Any]:
    if not args.xml and not args.pptx and not args.assets:
        return {
            "ok": False,
            "tool": "slides_preflight",
            "error": "missing_input",
            "message": "Provide at least one of --pptx, --xml, or --assets.",
            "p0_count": 1,
            "p1_count": 0,
            "p2_count": 0,
            "checks": {},
            "findings": [],
        }

    tokens, err = load_tokens(args.tokens)
    if err or tokens is None:
        return {
            "ok": False,
            "tool": "slides_preflight",
            "error": "invalid_tokens",
            "message": err or "Unable to load tokens.",
            "p0_count": 1,
            "p1_count": 0,
            "p2_count": 0,
            "checks": {},
            "findings": [],
        }

    banned_terms, err = load_banned_terms(tokens, args.banned, args.banned_file)
    if err:
        return {
            "ok": False,
            "tool": "slides_preflight",
            "error": "invalid_banned_file",
            "message": err,
            "p0_count": 1,
            "p1_count": 0,
            "p2_count": 0,
            "checks": {},
            "findings": [],
        }

    typo = tokens.get("typography", {})
    hard_min_pt = float(typo.get("hard_min_pt", 9.5))
    min_body_pt = float(typo.get("min_body_pt", 10.5))
    max_orphan_chars = int(typo.get("max_cjk_orphan_chars", 2))

    geom = tokens.get("geometry", {})
    max_ph = float(geom.get("max_preset_handlers", 4.0))
    max_rad = float(geom.get("max_chart_border_radius_px", 4.0))
    max_rx = float(geom.get("max_chart_svg_rx", 4.0))
    min_asset_w = int(geom.get("min_asset_width_px", 800))
    min_asset_dpi = float(geom.get("min_asset_dpi", 144))
    req_transparent = bool(geom.get("require_transparent_chart_corners", True))

    hygiene = tokens.get("hygiene", {})
    placeholders = list(hygiene.get("placeholder_patterns", ["TODO", "TBD", "FIXME", "Lorem ipsum"]))
    forbidden_icons = [s.lower() for s in hygiene.get("forbidden_icon_fallbacks", ["setting.svg"])]
    known_fallback_names = {s.lower() for s in hygiene.get("known_fallback_icon_names", [])}

    allowed_hex = {h.upper() for h in tokens.get("allowed_hex", [])}
    allowed_rgba = {normalize_rgba(c) for c in tokens.get("allowed_rgba", [])}
    for hx in allowed_hex:
        conv = hex_to_rgba(hx)
        if conv:
            allowed_rgba.add(conv)

    slides: list[dict[str, Any]] = []
    sources: dict[str, str] = {}
    findings: list[dict[str, Any]] = []

    def add_finding(severity: str, rule: str, message: str, *, slide: int | None = None, source: str = "", snippet: str = "") -> None:
        item: dict[str, Any] = {
            "severity": severity,
            "rule": rule,
            "slide": slide,
            "source": source,
            "message": message,
        }
        if snippet:
            item["snippet"] = redact_secrets(snippet)
        findings.append(item)

    if args.pptx:
        pptx_path, err = validate_input_path(args.pptx, expect_dir=False, label="pptx file")
        if err or pptx_path is None:
            return {
                "ok": False,
                "tool": "slides_preflight",
                "error": "invalid_pptx_path",
                "message": err or "Invalid pptx path.",
                "p0_count": 1,
                "p1_count": 0,
                "p2_count": 0,
                "checks": {},
                "findings": [],
            }
        sources["pptx"] = str(pptx_path)
        extracted, pptx_meta, err = extract_pptx_slides(pptx_path)
        if err:
            err_code = "zip_bomb_cap_exceeded" if err.startswith("zip_bomb_cap_exceeded") else "pptx_parse_error"
            return {
                "ok": False,
                "tool": "slides_preflight",
                "error": err_code,
                "message": err,
                "p0_count": 1,
                "p1_count": 0,
                "p2_count": 0,
                "checks": {},
                "findings": [
                    {
                        "severity": "P0",
                        "rule": err_code,
                        "slide": None,
                        "source": pptx_path.name,
                        "message": err,
                    }
                ],
            }
        slides.extend(extracted)
        for merr in pptx_meta.get("media_errors", []):
            add_finding("P0", "corrupt_embedded_media", merr, source=pptx_path.name)

    if args.xml:
        xml_path, err = validate_input_path(args.xml, expect_dir=None, label="xml path")
        if err or xml_path is None:
            return {
                "ok": False,
                "tool": "slides_preflight",
                "error": "invalid_xml_path",
                "message": err or "Invalid xml path.",
                "p0_count": 1,
                "p1_count": 0,
                "p2_count": 0,
                "checks": {},
                "findings": [],
            }
        sources["xml"] = str(xml_path)
        extracted, err = extract_feishu_xml_slides(xml_path)
        if err:
            return {
                "ok": False,
                "tool": "slides_preflight",
                "error": "xml_parse_error",
                "message": err,
                "p0_count": 1,
                "p1_count": 0,
                "p2_count": 0,
                "checks": {},
                "findings": [],
            }
        slides.extend(extracted)

    checks = {
        "emoji_hits": 0,
        "banned_term_hits": 0,
        "setting_svg_hits": 0,
        "fallback_icon_name_hits": 0,
        "placeholder_hits": 0,
        "font_below_hard_floor": 0,
        "font_below_body_floor": 0,
        "cjk_orphan_lines": 0,
        "page_number_issues": 0,
        "empty_slides": 0,
        "geometry_issues": 0,
        "off_palette_colors": 0,
        "asset_issues": 0,
    }

    explicit_page_nums: list[tuple[int, int]] = []

    for sl in slides:
        snum = int(sl["slide"])
        src = str(sl["source"])
        combined_text = f"{sl['text']}\n{sl['notes']}".strip()
        raw_xml = str(sl["raw_xml"])

        if not combined_text and not sl["has_image"]:
            checks["empty_slides"] += 1
            add_finding("P1", "empty_slide", f"Slide {snum} has no text and no visual content.", slide=snum, source=src)

        if sl["page_number"] is not None:
            explicit_page_nums.append((snum, int(sl["page_number"])))

        # 1. Zero Emoji
        emojis = EMOJI_RE.findall(combined_text)
        if emojis:
            checks["emoji_hits"] += len(emojis)
            add_finding(
                "P0",
                "zero_emoji",
                f"Detected {len(emojis)} emoji character(s) on slide {snum}.",
                slide=snum,
                source=src,
                snippet=combined_text,
            )

        # 2. Banned terms
        low_text = combined_text.lower()
        for term in banned_terms:
            cnt = low_text.count(term.lower())
            if cnt > 0:
                checks["banned_term_hits"] += cnt
                add_finding(
                    "P0",
                    "banned_term",
                    f"Banned confidential term detected {cnt} time(s) on slide {snum}.",
                    slide=snum,
                    source=src,
                    snippet=f"matched_rule=banned_term_len_{len(term)}",
                )

        # 3. setting.svg & fallback icons
        low_raw = raw_xml.lower()
        for fb in forbidden_icons:
            cnt = low_raw.count(fb)
            if cnt > 0:
                checks["setting_svg_hits"] += cnt
                add_finding(
                    "P0",
                    "icon_fallback_setting_svg",
                    f"Forbidden fallback icon reference '{fb}' found {cnt} time(s) on slide {snum}.",
                    slide=snum,
                    source=src,
                )
        for iname in sl["icon_names"]:
            if iname.lower() in known_fallback_names:
                checks["fallback_icon_name_hits"] += 1
                add_finding(
                    "P1",
                    "known_fallback_icon_name",
                    f"Icon name '{iname}' on slide {snum} is known to fall back to setting.svg.",
                    slide=snum,
                    source=src,
                )

        # 4. Placeholders
        ph_hits = find_placeholders(combined_text, placeholders)
        if ph_hits:
            checks["placeholder_hits"] += len(ph_hits)
            add_finding(
                "P0",
                "placeholder_text",
                f"Placeholder text detected on slide {snum}: {', '.join(ph_hits)}.",
                slide=snum,
                source=src,
                snippet=combined_text,
            )

        # 5. Font-size floor
        for fs, sample in sl["fonts_pt"]:
            if fs < hard_min_pt:
                checks["font_below_hard_floor"] += 1
                add_finding(
                    "P0",
                    "font_below_hard_floor",
                    f"Font size {fs:g}pt on slide {snum} is below hard floor ({hard_min_pt:g}pt).",
                    slide=snum,
                    source=src,
                    snippet=sample,
                )
            elif fs < min_body_pt:
                checks["font_below_body_floor"] += 1
                add_finding(
                    "P1",
                    "font_below_body_floor",
                    f"Font size {fs:g}pt on slide {snum} is below body floor ({min_body_pt:g}pt).",
                    slide=snum,
                    source=src,
                    snippet=sample,
                )

        # 6. CJK orphan lines
        for para_lines in sl["paragraphs"]:
            orphans = detect_cjk_orphan_lines(para_lines, max_orphan_chars=max_orphan_chars)
            for orph in orphans:
                checks["cjk_orphan_lines"] += 1
                add_finding(
                    "P1",
                    "cjk_orphan_line",
                    f"Trailing CJK orphan line (<= {max_orphan_chars} chars) on slide {snum}.",
                    slide=snum,
                    source=src,
                    snippet=orph,
                )

        # 7. Geometry (presetHandlers)
        for ph_info in sl["preset_handlers"]:
            vals = ph_info["values"]
            if any(v >= 8.0 for v in vals):
                checks["geometry_issues"] += 1
                add_finding(
                    "P0",
                    "excessive_corner_radius",
                    f"Shape '{ph_info['id']}' on slide {snum} uses presetHandlers={ph_info['raw']} (>= 8).",
                    slide=snum,
                    source=src,
                )
            elif any(v > max_ph for v in vals):
                checks["geometry_issues"] += 1
                add_finding(
                    "P1",
                    "corner_radius_above_limit",
                    f"Shape '{ph_info['id']}' on slide {snum} uses presetHandlers={ph_info['raw']} (> {max_ph:g}).",
                    slide=snum,
                    source=src,
                )

        # 8. Optional palette telemetry
        off_hex = [c for c in sl["colors_hex"] if allowed_hex and c not in allowed_hex]
        off_rgba = [
            c for c in sl["colors_rgba"] if allowed_rgba and c != "rgba(0, 0, 0, 0)" and c not in allowed_rgba
        ]
        if off_hex or off_rgba:
            checks["off_palette_colors"] += len(off_hex) + len(off_rgba)
            sev = "P1" if args.strict_palette else "P2"
            add_finding(
                sev,
                "off_palette_color",
                f"Slide {snum} uses {len(off_hex) + len(off_rgba)} off-palette color(s): {', '.join((off_hex + off_rgba)[:6])}.",
                slide=snum,
                source=src,
            )

    # 9. Page-number continuity
    for p_issue in check_page_number_continuity(explicit_page_nums):
        checks["page_number_issues"] += 1
        add_finding("P1", p_issue["rule"], p_issue["message"], slide=p_issue["slide"])

    # 10. Assets directory inspection (PNG alpha/DPI + HTML/SVG chart hygiene)
    assets_scanned = 0
    if args.assets:
        adir, err = validate_input_path(args.assets, expect_dir=True, label="assets directory")
        if err or adir is None:
            return {
                "ok": False,
                "tool": "slides_preflight",
                "error": "invalid_assets_dir",
                "message": err or "Invalid assets dir.",
                "p0_count": 1,
                "p1_count": 0,
                "p2_count": 0,
                "checks": checks,
                "findings": findings,
            }
        sources["assets"] = str(adir)
        for entry in sorted(adir.iterdir()):
            if entry.is_symlink():
                checks["asset_issues"] += 1
                add_finding("P0", "asset_symlink", f"Symlink asset rejected: {entry.name}", source=entry.name)
                continue
            if not entry.is_file():
                continue
            suf = entry.suffix.lower()
            if suf == ".png":
                assets_scanned += 1
                info = inspect_png(entry)
                if not info["valid"]:
                    checks["asset_issues"] += 1
                    add_finding("P0", "invalid_png", f"Invalid PNG asset '{entry.name}': {info['error']}", source=entry.name)
                    continue
                if info["width"] < min_asset_w:
                    checks["asset_issues"] += 1
                    add_finding(
                        "P1",
                        "asset_low_resolution",
                        f"PNG asset '{entry.name}' width {info['width']}px is below 2x floor ({min_asset_w}px).",
                        source=entry.name,
                    )
                if info["dpi_x"] is not None and info["dpi_x"] < min_asset_dpi:
                    checks["asset_issues"] += 1
                    add_finding(
                        "P1",
                        "asset_low_dpi",
                        f"PNG asset '{entry.name}' DPI ({info['dpi_x']}) is below floor ({min_asset_dpi:g}).",
                        source=entry.name,
                    )
                if req_transparent:
                    if not info["has_alpha"]:
                        checks["asset_issues"] += 1
                        add_finding(
                            "P1",
                            "png_no_alpha_channel",
                            f"PNG asset '{entry.name}' lacks an RGBA alpha channel (white-seam risk on tinted cards).",
                            source=entry.name,
                        )
                    elif info["corners_checked"] and info["all_corners_opaque_white"]:
                        checks["asset_issues"] += 1
                        add_finding(
                            "P1",
                            "png_opaque_white_corners",
                            f"PNG asset '{entry.name}' has opaque near-white corners (white-seam defect).",
                            source=entry.name,
                        )
            elif suf in (".jpg", ".jpeg"):
                assets_scanned += 1
                sz = inspect_jpeg_size(entry)
                if sz is None:
                    checks["asset_issues"] += 1
                    add_finding("P0", "invalid_jpeg", f"Invalid JPEG asset '{entry.name}'.", source=entry.name)
                elif sz[0] < min_asset_w:
                    checks["asset_issues"] += 1
                    add_finding(
                        "P1",
                        "asset_low_resolution",
                        f"JPEG asset '{entry.name}' width {sz[0]}px is below 2x floor ({min_asset_w}px).",
                        source=entry.name,
                    )
            elif suf in (".svg", ".html"):
                assets_scanned += 1
                try:
                    txt = entry.read_text(encoding="utf-8")
                except OSError as exc:
                    checks["asset_issues"] += 1
                    add_finding("P0", "unreadable_asset", f"Unable to read '{entry.name}': {exc}", source=entry.name)
                    continue
                if EMOJI_RE.search(txt):
                    checks["emoji_hits"] += 1
                    add_finding("P0", "zero_emoji", f"Emoji detected in chart asset '{entry.name}'.", source=entry.name)
                for fb in forbidden_icons:
                    if fb in txt.lower():
                        checks["setting_svg_hits"] += 1
                        add_finding("P0", "icon_fallback_setting_svg", f"Forbidden '{fb}' reference in '{entry.name}'.", source=entry.name)
                for term in banned_terms:
                    if term.lower() in txt.lower():
                        checks["banned_term_hits"] += 1
                        add_finding("P0", "banned_term", f"Banned term detected in asset '{entry.name}'.", source=entry.name)
                for m in BORDER_RADIUS_RE.finditer(txt):
                    if float(m.group(1)) > max_rad:
                        checks["geometry_issues"] += 1
                        add_finding(
                            "P1",
                            "chart_border_radius_exceeded",
                            f"Chart asset '{entry.name}' has {m.group(0)} (> {max_rad:g}px).",
                            source=entry.name,
                        )
                for m in SVG_RX_RE.finditer(txt):
                    if float(m.group(1)) > max_rx:
                        checks["geometry_issues"] += 1
                        add_finding(
                            "P1",
                            "chart_svg_rx_exceeded",
                            f"Chart asset '{entry.name}' has SVG rx={m.group(1)} (> {max_rx:g}).",
                            source=entry.name,
                        )

    p0_count = sum(1 for f in findings if f["severity"] == "P0")
    p1_count = sum(1 for f in findings if f["severity"] == "P1")
    p2_count = sum(1 for f in findings if f["severity"] == "P2")
    ok = p0_count == 0 and p1_count == 0

    return {
        "ok": ok,
        "tool": "slides_preflight",
        "theme": tokens.get("theme_name", "ExecutiveSlateBlue"),
        "sources": sources,
        "slide_count": len(slides),
        "assets_scanned": assets_scanned,
        "p0_count": p0_count,
        "p1_count": p1_count,
        "p2_count": p2_count,
        "checks": checks,
        "findings": findings,
    }


def build_parser() -> argparse.ArgumentParser:
    default_tokens = Path(__file__).resolve().parent / "slides_tokens.json"
    parser = argparse.ArgumentParser(
        prog="slides_preflight.py",
        description="Deterministic author preflight CLI for PPTX decks, Feishu Slides XML, and chart assets (--json).",
    )
    parser.add_argument("--pptx", default="", help="Path to standard OOXML .pptx deck (stdlib inspection).")
    parser.add_argument("--xml", default="", help="Path to Feishu/Lark Slides XML file or directory.")
    parser.add_argument("--assets", default="", help="Optional directory of PNG/JPG/SVG/HTML visual assets.")
    parser.add_argument("--tokens", default=str(default_tokens), help="Path to slides_tokens.json baseline.")
    parser.add_argument("--banned", default="", help="Comma-separated confidentiality banned terms.")
    parser.add_argument("--banned-file", default="", help="Path to text file of banned terms (one per line).")
    parser.add_argument(
        "--strict-palette",
        action="store_true",
        help="Escalate off-palette color findings from P2 to blocking P1.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report to stdout.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = run_preflight(args)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        status = "PASS" if report.get("ok") else "FAIL"
        print(
            f"slides_preflight: {status} | slides={report.get('slide_count', 0)} "
            f"p0={report.get('p0_count', 0)} p1={report.get('p1_count', 0)} p2={report.get('p2_count', 0)}"
        )
        if "error" in report:
            print(f"  [ERROR] {report['error']}: {report.get('message', '')}")
        for f in report.get("findings", []):
            sl = f"slide {f['slide']}" if f.get("slide") is not None else (f.get("source") or "global")
            print(f"  [{f['severity']}] ({f['rule']}) {sl}: {f['message']}")
    return EXIT_OK if report.get("ok") else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
