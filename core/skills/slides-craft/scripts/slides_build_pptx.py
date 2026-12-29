#!/usr/bin/env python3
"""Clean-room 16:9 executive .pptx deck builder for slides-craft with --json contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

EXIT_OK = 0
EXIT_FAIL = 1

EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002300-\U000023FF]"
)
_CJK_DEFAULT_PLACEHOLDER = "\u5355\u51fb\u6b64\u5904\u6dfb\u52a0\u6587\u672c"

EMU_PER_INCH = 914400
SLIDE_W_EMU = int(round(13.333 * EMU_PER_INCH))
SLIDE_H_EMU = int(round(7.5 * EMU_PER_INCH))

LAYOUT_ALIASES = {
    "cover": "cover",
    "section": "section",
    "metrics": "metrics",
    "executive_summary": "metrics",
    "two_column": "two_column",
    "comparison": "two_column",
    "visual_insight": "visual_insight",
    "chart": "visual_insight",
    "summary": "summary",
    "next_steps": "summary",
}


def has_traversal_segment(raw_path: str) -> bool:
    return ".." in Path(raw_path).parts


def validate_existing_file(raw_path: str, label: str) -> tuple[Path | None, str | None]:
    if not raw_path or has_traversal_segment(raw_path):
        return None, f"Invalid {label}: empty path or path traversal ('..') rejected."
    p = Path(raw_path).expanduser()
    try:
        os.lstat(p)
    except OSError:
        return None, f"Missing {label}: {raw_path}"
    if os.path.islink(p):
        return None, f"Symlink rejected for {label}: {raw_path}"
    if not p.is_file():
        return None, f"Expected regular file for {label}: {raw_path}"
    return p.resolve(), None


def validate_output_pptx(raw_path: str) -> tuple[Path | None, str | None]:
    if not raw_path or has_traversal_segment(raw_path):
        return None, "Invalid --out path: empty path or path traversal ('..') rejected."
    p = Path(raw_path).expanduser()
    if p.suffix.lower() != ".pptx":
        return None, f"Output file must end with '.pptx': {raw_path}"
    if os.path.islink(p):
        return None, f"Refusing to write through symlink --out: {raw_path}"
    if p.exists() and p.is_dir():
        return None, f"Output path is an existing directory: {raw_path}"
    parent = p.parent
    if os.path.islink(parent):
        return None, f"Refusing to write inside symlink parent directory: {parent}"
    if not parent.exists():
        return None, f"Output parent directory does not exist: {parent}"
    return parent.resolve() / p.name, None


def strip_hex(raw: str, fallback: str = "111827") -> str:
    h = raw.strip().lstrip("#").upper()
    if len(h) == 6 and all(c in "0123456789ABCDEF" for c in h):
        return h
    return fallback


def image_dimensions(path: Path) -> tuple[int, int, str] | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        if w > 0 and h > 0:
            return int(w), int(h), "png"
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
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
                if w > 0 and h > 0:
                    return int(w), int(h), "jpeg"
            if seg_len < 2:
                break
            i += 2 + seg_len
    return None


def _collect_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_collect_strings(item))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("image", "layout"):
                continue
            out.extend(_collect_strings(v))
    return out


def validate_spec(
    spec: Any,
    tokens: dict[str, Any],
    spec_dir: Path,
) -> tuple[list[str], list[str]]:
    """Validate declarative deck spec against slides-craft discipline before building."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(spec, dict):
        return ["Deck spec root must be a JSON object."], warnings

    slides = spec.get("slides")
    if not isinstance(slides, list) or len(slides) == 0:
        return ["Deck spec must include a non-empty 'slides' array."], warnings

    typo = tokens.get("typography", {})
    hard_min_pt = float(typo.get("hard_min_pt", 9.5))
    min_body_pt = float(typo.get("min_body_pt", 10.5))
    hygiene = tokens.get("hygiene", {})
    placeholders = list(hygiene.get("placeholder_patterns", ["TODO", "TBD", "FIXME", "Lorem ipsum"]))
    forbidden_icons = [s.lower() for s in hygiene.get("forbidden_icon_fallbacks", ["setting.svg"])]

    for idx, sl in enumerate(slides, start=1):
        if not isinstance(sl, dict):
            errors.append(f"Slide {idx}: entry must be a JSON object.")
            continue
        raw_layout = str(sl.get("layout", "summary")).strip().lower()
        if raw_layout not in LAYOUT_ALIASES:
            errors.append(
                f"Slide {idx}: unsupported layout '{raw_layout}' (supported: {', '.join(sorted(LAYOUT_ALIASES))})."
            )

        if "font_size_pt" in sl:
            try:
                fs = float(sl["font_size_pt"])
            except (TypeError, ValueError):
                errors.append(f"Slide {idx}: invalid font_size_pt '{sl['font_size_pt']}'.")
            else:
                if fs < hard_min_pt:
                    errors.append(
                        f"Slide {idx}: font_size_pt {fs:g}pt violates hard minimum ({hard_min_pt:g}pt)."
                    )
                elif fs < min_body_pt:
                    warnings.append(
                        f"Slide {idx}: font_size_pt {fs:g}pt is below recommended body floor ({min_body_pt:g}pt)."
                    )

        for txt in _collect_strings(sl):
            if EMOJI_RE.search(txt):
                errors.append(f"Slide {idx}: Emoji characters are forbidden in executive decks.")
                break
            low = txt.lower()
            for fb in forbidden_icons:
                if fb in low:
                    errors.append(f"Slide {idx}: forbidden fallback icon reference '{fb}'.")
            if _CJK_DEFAULT_PLACEHOLDER in txt:
                errors.append(f"Slide {idx}: default template click-to-add placeholder found.")
            for pat in placeholders:
                if pat.isascii() and pat.isalpha() and len(pat) <= 5:
                    if re.search(rf"\b{re.escape(pat)}\b", txt, re.IGNORECASE):
                        errors.append(f"Slide {idx}: placeholder token '{pat}' detected.")
                elif pat.lower() in low:
                    errors.append(f"Slide {idx}: placeholder text '{pat}' detected.")

        if "image" in sl and sl["image"]:
            img_raw = str(sl["image"])
            if has_traversal_segment(img_raw):
                errors.append(f"Slide {idx}: image path contains disallowed '..' traversal.")
            else:
                cand = Path(img_raw)
                if not cand.is_absolute():
                    cand = spec_dir / cand
                if os.path.islink(cand):
                    errors.append(f"Slide {idx}: image path must not be a symlink.")
                elif not cand.is_file():
                    errors.append(f"Slide {idx}: image file not found: {img_raw}")
                elif image_dimensions(cand) is None:
                    errors.append(f"Slide {idx}: image must be a valid PNG or JPEG: {img_raw}")

    return errors, warnings


# ---------------------------------------------------------------------------
# Pure-Stdlib ECMA-376 OOXML 16:9 Builder (Zero External Dependencies)
# ---------------------------------------------------------------------------

def _in_to_emu(inches: float) -> int:
    return int(round(inches * EMU_PER_INCH))


def _xml_shape_rect(
    shape_id: int,
    name: str,
    x_in: float,
    y_in: float,
    w_in: float,
    h_in: float,
    fill_hex: str | None,
    *,
    line_hex: str | None = None,
    paragraphs: list[dict[str, Any]] | None = None,
    font_name: str = "Arial",
    valign: str = "t",
    rounded: bool = False,
) -> str:
    x, y, w, h = _in_to_emu(x_in), _in_to_emu(y_in), _in_to_emu(w_in), _in_to_emu(h_in)
    prst = "roundRect" if rounded else "rect"
    av_lst = '<a:avLst><a:gd name="adj" fmla="val 3000"/></a:avLst>' if rounded else "<a:avLst/>"
    fill_xml = f'<a:solidFill><a:srgbClr val="{fill_hex}"/></a:solidFill>' if fill_hex else "<a:noFill/>"
    line_xml = (
        f'<a:ln w="9525"><a:solidFill><a:srgbClr val="{line_hex}"/></a:solidFill></a:ln>'
        if line_hex
        else '<a:ln><a:noFill/></a:ln>'
    )

    tx_parts: list[str] = []
    for p in paragraphs or []:
        text = str(p.get("text", ""))
        size_pt = float(p.get("size_pt", 12.0))
        sz = int(round(size_pt * 100))
        color = strip_hex(str(p.get("color", "111827")))
        bold = "1" if p.get("bold", False) else "0"
        align = str(p.get("align", "l"))
        sp_after = int(round(float(p.get("space_after_pt", 4.0)) * 100))
        tx_parts.append(
            f'<a:p><a:pPr algn="{align}"><a:spcAft><a:spcPts val="{sp_after}"/></a:spcAft></a:pPr>'
            f'<a:r><a:rPr lang="en-US" sz="{sz}" b="{bold}" dirty="0">'
            f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'
            f'<a:latin typeface="{escape(font_name)}"/><a:ea typeface="{escape(font_name)}"/>'
            f"</a:rPr><a:t>{escape(text)}</a:t></a:r></a:p>"
        )
    if not tx_parts:
        tx_parts.append("<a:p><a:endParaRPr lang=\"en-US\"/></a:p>")

    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{escape(name)}"/>'
        f"<p:cNvSpPr/><p:nvPr/></p:nvSpPr>"
        f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
        f'<a:prstGeom prst="{prst}">{av_lst}</a:prstGeom>{fill_xml}{line_xml}</p:spPr>'
        f'<p:txBody><a:bodyPr wrap="square" lIns="91440" tIns="68580" rIns="91440" bIns="68580" anchor="{valign}"/>'
        f'<a:lstStyle/>{"".join(tx_parts)}</p:txBody></p:sp>'
    )


def _xml_picture(shape_id: int, name: str, rel_id: str, x_in: float, y_in: float, w_in: float, h_in: float) -> str:
    x, y, w, h = _in_to_emu(x_in), _in_to_emu(y_in), _in_to_emu(w_in), _in_to_emu(h_in)
    return (
        f'<p:pic><p:nvPicPr><p:cNvPr id="{shape_id}" name="{escape(name)}"/>'
        f'<p:cNvPicPr><a:picLocks noChangeAspect="1"/></p:cNvPicPr><p:nvPr/></p:nvPicPr>'
        f'<p:blipFill><a:blip r:embed="{rel_id}"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>'
        f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>'
    )


def _build_slide_xml_stdlib(
    slide_idx: int,
    total_slides: int,
    sl: dict[str, Any],
    tokens: dict[str, Any],
    spec_dir: Path,
    media_collector: list[tuple[str, bytes, str]],
) -> tuple[str, list[tuple[str, str, str]]]:
    pal = tokens.get("palette", {})
    deep_ink = strip_hex(pal.get("deep_ink", "#111827"), "111827")
    primary = strip_hex(pal.get("primary_accent", "#1D4ED8"), "1D4ED8")
    secondary = strip_hex(pal.get("secondary_accent", "#0284C7"), "0284C7")
    paper = strip_hex(pal.get("paper", "#FFFFFF"), "FFFFFF")
    soft_canvas = strip_hex(pal.get("soft_canvas", "#F4F6F9"), "F4F6F9")
    accent_tint = strip_hex(pal.get("accent_tint", "#EFF6FF"), "EFF6FF")
    muted_ink = strip_hex(pal.get("muted_ink", "#525B6B"), "525B6B")
    hairline = strip_hex(pal.get("hairline", "#DCE2EA"), "DCE2EA")

    typo = tokens.get("typography", {})
    body_font = str(typo.get("body_font", "Arial"))
    heading_font = str(typo.get("heading_font", "Helvetica Neue"))
    base_body_pt = float(sl.get("font_size_pt", typo.get("min_primary_pt", 12.0)))

    layout = LAYOUT_ALIASES[str(sl.get("layout", "summary")).strip().lower()]
    title = str(sl.get("title", f"Slide {slide_idx}"))
    subtitle = str(sl.get("subtitle", ""))
    kicker = str(sl.get("kicker", ""))
    shapes: list[str] = []
    rels: list[tuple[str, str, str]] = [
        (
            "rId1",
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout",
            "../slideLayouts/slideLayout1.xml",
        )
    ]
    sid = 2

    def next_id() -> int:
        nonlocal sid
        cur = sid
        sid += 1
        return cur

    bg_hex = deep_ink if layout == "cover" else paper

    if layout == "cover":
        # Left vertical primary accent bar
        shapes.append(_xml_shape_rect(next_id(), "AccentBar", 0.0, 0.0, 0.28, 7.5, primary))
        if kicker:
            shapes.append(
                _xml_shape_rect(
                    next_id(),
                    "Kicker",
                    0.95,
                    1.65,
                    10.5,
                    0.45,
                    None,
                    paragraphs=[{"text": kicker.upper(), "size_pt": 12.0, "color": secondary, "bold": True}],
                    font_name=heading_font,
                )
            )
        shapes.append(
            _xml_shape_rect(
                next_id(),
                "CoverTitle",
                0.95,
                2.25,
                11.2,
                1.9,
                None,
                paragraphs=[{"text": title, "size_pt": 36.0, "color": paper, "bold": True}],
                font_name=heading_font,
            )
        )
        if subtitle:
            shapes.append(
                _xml_shape_rect(
                    next_id(),
                    "CoverSubtitle",
                    0.95,
                    4.25,
                    10.5,
                    1.0,
                    None,
                    paragraphs=[{"text": subtitle, "size_pt": 16.0, "color": hairline}],
                    font_name=body_font,
                )
            )
        meta_line = str(sl.get("meta", sl.get("footer", "")))
        if meta_line:
            shapes.append(
                _xml_shape_rect(
                    next_id(),
                    "CoverMeta",
                    0.95,
                    6.35,
                    10.5,
                    0.45,
                    None,
                    paragraphs=[{"text": meta_line, "size_pt": 11.0, "color": muted_ink}],
                    font_name=body_font,
                )
            )
    elif layout == "section":
        shapes.append(_xml_shape_rect(next_id(), "SectionBand", 0.0, 0.0, 0.35, 7.5, primary))
        shapes.append(
            _xml_shape_rect(
                next_id(),
                "SectionNumber",
                1.0,
                1.8,
                3.0,
                0.9,
                None,
                paragraphs=[{"text": kicker or f"{slide_idx:02d}", "size_pt": 40.0, "color": primary, "bold": True}],
                font_name=heading_font,
            )
        )
        shapes.append(
            _xml_shape_rect(
                next_id(),
                "SectionTitle",
                1.0,
                2.8,
                11.0,
                1.3,
                None,
                paragraphs=[{"text": title, "size_pt": 30.0, "color": deep_ink, "bold": True}],
                font_name=heading_font,
            )
        )
        if subtitle:
            shapes.append(
                _xml_shape_rect(
                    next_id(),
                    "SectionSubtitle",
                    1.0,
                    4.2,
                    10.5,
                    0.9,
                    None,
                    paragraphs=[{"text": subtitle, "size_pt": 15.0, "color": muted_ink}],
                    font_name=body_font,
                )
            )
    else:
        # Shared executive content header (accent bar + pyramid headline + hairline)
        shapes.append(_xml_shape_rect(next_id(), "HeaderBar", 0.0, 0.38, 0.30, 0.42, primary))
        shapes.append(
            _xml_shape_rect(
                next_id(),
                "SlideTitle",
                0.55,
                0.28,
                11.8,
                0.65,
                None,
                paragraphs=[{"text": title, "size_pt": 22.0, "color": deep_ink, "bold": True}],
                font_name=heading_font,
            )
        )
        if subtitle:
            shapes.append(
                _xml_shape_rect(
                    next_id(),
                    "SlideSubtitle",
                    0.55,
                    0.92,
                    11.8,
                    0.42,
                    None,
                    paragraphs=[{"text": subtitle, "size_pt": 12.0, "color": muted_ink}],
                    font_name=body_font,
                )
            )
        shapes.append(_xml_shape_rect(next_id(), "HeaderRule", 0.55, 1.38, 12.2, 0.02, hairline))

        if layout == "metrics":
            cards = sl.get("cards", [])
            if not isinstance(cards, list) or not cards:
                cards = [{"label": "Metric", "value": "--", "detail": ""}]
            n_cards = min(len(cards), 4)
            gap = 0.28
            total_w = 12.2
            card_w = (total_w - gap * (n_cards - 1)) / n_cards
            for i, card in enumerate(cards[:4]):
                cx = 0.55 + i * (card_w + gap)
                c_bg = accent_tint if i == 0 else soft_canvas
                c_val = str(card.get("value", ""))
                c_lbl = str(card.get("label", ""))
                c_det = str(card.get("detail", ""))
                paras = [
                    {"text": c_lbl, "size_pt": 11.5, "color": muted_ink, "bold": True, "space_after_pt": 6.0},
                    {"text": c_val, "size_pt": 28.0, "color": primary if i == 0 else deep_ink, "bold": True, "space_after_pt": 6.0},
                ]
                if c_det:
                    paras.append({"text": c_det, "size_pt": max(base_body_pt, 10.5), "color": muted_ink})
                shapes.append(
                    _xml_shape_rect(
                        next_id(),
                        f"MetricCard{i + 1}",
                        cx,
                        1.65,
                        card_w,
                        2.25,
                        c_bg,
                        line_hex=hairline,
                        paragraphs=paras,
                        font_name=body_font,
                        rounded=True,
                    )
                )
            bullets = sl.get("bullets", [])
            if isinstance(bullets, list) and bullets:
                b_paras = [
                    {"text": f"- {b}", "size_pt": max(base_body_pt, 12.0), "color": deep_ink, "space_after_pt": 8.0}
                    for b in bullets
                ]
                shapes.append(
                    _xml_shape_rect(
                        next_id(),
                        "TakeawaysPanel",
                        0.55,
                        4.2,
                        12.2,
                        2.55,
                        soft_canvas,
                        paragraphs=b_paras,
                        font_name=body_font,
                    )
                )
        elif layout == "two_column":
            left = sl.get("left", {}) if isinstance(sl.get("left"), dict) else {}
            right = sl.get("right", {}) if isinstance(sl.get("right"), dict) else {}
            for idx_col, (col, cx, bg) in enumerate(
                ((left, 0.55, soft_canvas), (right, 6.82, accent_tint)), start=1
            ):
                paras: list[dict[str, Any]] = []
                if col.get("heading"):
                    paras.append(
                        {
                            "text": str(col["heading"]),
                            "size_pt": 15.0,
                            "color": primary if idx_col == 2 else deep_ink,
                            "bold": True,
                            "space_after_pt": 10.0,
                        }
                    )
                for b in col.get("bullets", []):
                    paras.append(
                        {
                            "text": f"- {b}",
                            "size_pt": max(base_body_pt, 12.0),
                            "color": deep_ink,
                            "space_after_pt": 8.0,
                        }
                    )
                shapes.append(
                    _xml_shape_rect(
                        next_id(),
                        f"Column{idx_col}",
                        cx,
                        1.65,
                        5.93,
                        5.1,
                        bg,
                        line_hex=hairline,
                        paragraphs=paras,
                        font_name=body_font,
                    )
                )
        elif layout == "visual_insight":
            img_raw = sl.get("image", "")
            box_x, box_y, box_w, box_h = 0.55, 1.65, 7.6, 5.1
            if img_raw:
                cand = Path(str(img_raw))
                if not cand.is_absolute():
                    cand = spec_dir / cand
                dims = image_dimensions(cand)
                if dims is not None:
                    iw, ih, ext = dims
                    # Preserve exact aspect ratio inside bounding box
                    scale = min(box_w / iw, box_h / ih)
                    dw = iw * scale
                    dh = ih * scale
                    dx = box_x + (box_w - dw) / 2.0
                    dy = box_y + (box_h - dh) / 2.0
                    m_idx = len(media_collector) + 1
                    m_name = f"image{m_idx}.{ext}"
                    media_collector.append((m_name, cand.read_bytes(), ext))
                    rel_id = f"rId{len(rels) + 1}"
                    rels.append(
                        (
                            rel_id,
                            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image",
                            f"../media/{m_name}",
                        )
                    )
                    shapes.append(_xml_picture(next_id(), f"Visual{m_idx}", rel_id, dx, dy, dw, dh))
            else:
                shapes.append(
                    _xml_shape_rect(
                        next_id(),
                        "VisualFrame",
                        box_x,
                        box_y,
                        box_w,
                        box_h,
                        soft_canvas,
                        line_hex=hairline,
                        paragraphs=[
                            {
                                "text": str(sl.get("visual_caption", "Visual exhibit area")),
                                "size_pt": 13.0,
                                "color": muted_ink,
                                "align": "ctr",
                            }
                        ],
                        font_name=body_font,
                        valign="ctr",
                    )
                )
            insight_paras: list[dict[str, Any]] = [
                {
                    "text": str(sl.get("insight_heading", "Key Insights")),
                    "size_pt": 15.0,
                    "color": primary,
                    "bold": True,
                    "space_after_pt": 10.0,
                }
            ]
            for b in sl.get("bullets", []):
                insight_paras.append(
                    {"text": f"- {b}", "size_pt": max(base_body_pt, 12.0), "color": deep_ink, "space_after_pt": 8.0}
                )
            shapes.append(
                _xml_shape_rect(
                    next_id(),
                    "InsightPanel",
                    8.42,
                    1.65,
                    4.33,
                    5.1,
                    accent_tint,
                    line_hex=hairline,
                    paragraphs=insight_paras,
                    font_name=body_font,
                )
            )
        else:  # summary / next_steps
            items = sl.get("items", sl.get("bullets", []))
            if not isinstance(items, list):
                items = []
            y_cur = 1.65
            row_h = min(1.05, 4.4 / max(1, len(items))) if items else 1.2
            for idx_item, it in enumerate(items[:5], start=1):
                if isinstance(it, dict):
                    label = str(it.get("title", f"Action {idx_item}"))
                    detail = str(it.get("detail", ""))
                    owner = str(it.get("owner", ""))
                    line_txt = f"{idx_item:02d}  {label}" + (f" — {detail}" if detail else "") + (f" [{owner}]" if owner else "")
                else:
                    line_txt = f"{idx_item:02d}  {it}"
                shapes.append(
                    _xml_shape_rect(
                        next_id(),
                        f"StepRow{idx_item}",
                        0.55,
                        y_cur,
                        12.2,
                        row_h - 0.12,
                        soft_canvas if idx_item % 2 == 1 else accent_tint,
                        line_hex=hairline,
                        paragraphs=[{"text": line_txt, "size_pt": max(base_body_pt, 12.0), "color": deep_ink}],
                        font_name=body_font,
                        valign="ctr",
                    )
                )
                y_cur += row_h
            takeaway = str(sl.get("takeaway", ""))
            if takeaway:
                shapes.append(
                    _xml_shape_rect(
                        next_id(),
                        "ClosingBanner",
                        0.55,
                        6.15,
                        12.2,
                        0.62,
                        primary,
                        paragraphs=[{"text": takeaway, "size_pt": 13.0, "color": paper, "bold": True}],
                        font_name=heading_font,
                        valign="ctr",
                    )
                )

        # Crisp bottom-right slide number on non-cover slides
        shapes.append(
            _xml_shape_rect(
                next_id(),
                "PageNumber",
                12.1,
                6.98,
                0.7,
                0.35,
                None,
                paragraphs=[{"text": str(slide_idx), "size_pt": 10.5, "color": muted_ink, "align": "r"}],
                font_name=body_font,
            )
        )

    slide_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        f'<p:cSld><p:bg><p:bgPr><a:solidFill><a:srgbClr val="{bg_hex}"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
        '<p:spTree>'
        '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        f'{"".join(shapes)}'
        "</p:spTree></p:cSld>"
        '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>'
    )
    return slide_xml, rels


def build_with_stdlib_ooxml(
    spec: dict[str, Any],
    tokens: dict[str, Any],
    out_path: Path,
    spec_dir: Path,
) -> int:
    slides = spec["slides"]
    total = len(slides)
    media_collector: list[tuple[str, bytes, str]] = []
    slide_xmls: list[tuple[int, str, list[tuple[str, str, str]]]] = []

    for idx, sl in enumerate(slides, start=1):
        sxml, rels = _build_slide_xml_stdlib(idx, total, sl, tokens, spec_dir, media_collector)
        slide_xmls.append((idx, sxml, rels))

    has_png = any(ext == "png" for _, _, ext in media_collector)
    has_jpeg = any(ext == "jpeg" for _, _, ext in media_collector)
    extra_defaults = ""
    if has_png:
        extra_defaults += '<Default Extension="png" ContentType="image/png"/>'
    if has_jpeg:
        extra_defaults += '<Default Extension="jpeg" ContentType="image/jpeg"/>'

    slide_overrides = "".join(
        f'<Override PartName="/ppt/slides/slide{idx}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        for idx, _, _ in slide_xmls
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f"{extra_defaults}"
        '<Override PartName="/ppt/presentation.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
        '<Override PartName="/ppt/slideMasters/slideMaster1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>'
        '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>'
        '<Override PartName="/ppt/theme/theme1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>'
        f"{slide_overrides}</Types>"
    )

    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="ppt/presentation.xml"/></Relationships>'
    )

    sld_id_lst = "".join(
        f'<p:sldId id="{255 + idx}" r:id="rId{idx + 2}"/>' for idx, _, _ in slide_xmls
    )
    pres_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f"<p:sldIdLst>{sld_id_lst}</p:sldIdLst>"
        f'<p:sldSz cx="{SLIDE_W_EMU}" cy="{SLIDE_H_EMU}" type="screen16x9"/>'
        '<p:notesSz cx="6858000" cy="9144000"/></p:presentation>'
    )

    pres_rels_items = [
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>',
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="theme/theme1.xml"/>',
    ]
    for idx, _, _ in slide_xmls:
        pres_rels_items.append(
            f'<Relationship Id="rId{idx + 2}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{idx}.xml"/>'
        )
    pres_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(pres_rels_items)}</Relationships>'
    )

    slide_master_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        '<p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld>'
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
        'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
        '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst></p:sldMaster>'
    )
    slide_master_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>'
        "</Relationships>"
    )
    slide_layout_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank">'
        '<p:cSld name="Blank"><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        '<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr></p:spTree></p:cSld>'
        '<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>'
    )
    slide_layout_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>'
        "</Relationships>"
    )

    pal = tokens.get("palette", {})
    theme_name = escape(str(tokens.get("theme_name", "ExecutiveSlateBlue")))
    theme_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="{theme_name}">'
        '<a:themeElements><a:clrScheme name="Executive">'
        f'<a:dk1><a:srgbClr val="{strip_hex(pal.get("deep_ink", "#111827"))}"/></a:dk1>'
        f'<a:lt1><a:srgbClr val="{strip_hex(pal.get("paper", "#FFFFFF"), "FFFFFF")}"/></a:lt1>'
        f'<a:dk2><a:srgbClr val="{strip_hex(pal.get("muted_ink", "#525B6B"), "525B6B")}"/></a:dk2>'
        f'<a:lt2><a:srgbClr val="{strip_hex(pal.get("soft_canvas", "#F4F6F9"), "F4F6F9")}"/></a:lt2>'
        f'<a:accent1><a:srgbClr val="{strip_hex(pal.get("primary_accent", "#1D4ED8"), "1D4ED8")}"/></a:accent1>'
        f'<a:accent2><a:srgbClr val="{strip_hex(pal.get("secondary_accent", "#0284C7"), "0284C7")}"/></a:accent2>'
        f'<a:accent3><a:srgbClr val="{strip_hex(pal.get("warning", "#B45309"), "B45309")}"/></a:accent3>'
        f'<a:accent4><a:srgbClr val="{strip_hex(pal.get("danger", "#B91C1C"), "B91C1C")}"/></a:accent4>'
        f'<a:accent5><a:srgbClr val="{strip_hex(pal.get("hairline", "#DCE2EA"), "DCE2EA")}"/></a:accent5>'
        f'<a:accent6><a:srgbClr val="{strip_hex(pal.get("accent_tint", "#EFF6FF"), "EFF6FF")}"/></a:accent6>'
        f'<a:hlink><a:srgbClr val="{strip_hex(pal.get("primary_accent", "#1D4ED8"), "1D4ED8")}"/></a:hlink>'
        f'<a:folHlink><a:srgbClr val="{strip_hex(pal.get("muted_ink", "#525B6B"), "525B6B")}"/></a:folHlink>'
        "</a:clrScheme>"
        '<a:fontScheme name="Executive"><a:majorFont><a:latin typeface="Helvetica Neue"/><a:ea typeface=""/><a:cs typeface=""/></a:majorFont>'
        '<a:minorFont><a:latin typeface="Arial"/><a:ea typeface=""/><a:cs typeface=""/></a:minorFont></a:fontScheme>'
        '<a:fmtScheme name="Executive"><a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>'
        '<a:lnStyleLst><a:ln w="9525"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>'
        '<a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>'
        '<a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst></a:fmtScheme>'
        "</a:themeElements></a:theme>"
    )

    fd, tmp_name = tempfile.mkstemp(prefix=".slides_build_", suffix=".pptx", dir=str(out_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("ppt/presentation.xml", pres_xml)
            zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels)
            zf.writestr("ppt/slideMasters/slideMaster1.xml", slide_master_xml)
            zf.writestr("ppt/slideMasters/_rels/slideMaster1.xml.rels", slide_master_rels)
            zf.writestr("ppt/slideLayouts/slideLayout1.xml", slide_layout_xml)
            zf.writestr("ppt/slideLayouts/_rels/slideLayout1.xml.rels", slide_layout_rels)
            zf.writestr("ppt/theme/theme1.xml", theme_xml)
            for m_name, m_bytes, _ext in media_collector:
                zf.writestr(f"ppt/media/{m_name}", m_bytes)
            for idx, sxml, rels in slide_xmls:
                zf.writestr(f"ppt/slides/slide{idx}.xml", sxml)
                rel_xml = (
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    + "".join(
                        f'<Relationship Id="{rid}" Type="{rtype}" Target="{target}"/>'
                        for rid, rtype, target in rels
                    )
                    + "</Relationships>"
                )
                zf.writestr(f"ppt/slides/_rels/slide{idx}.xml.rels", rel_xml)
        os.replace(tmp_path, out_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return total


def build_with_python_pptx(
    spec: dict[str, Any],
    tokens: dict[str, Any],
    out_path: Path,
    spec_dir: Path,
) -> int:
    from pptx import Presentation  # type: ignore[import-not-found]
    from pptx.dml.color import RGBColor  # type: ignore[import-not-found]
    from pptx.enum.shapes import MSO_SHAPE  # type: ignore[import-not-found]
    from pptx.util import Inches, Pt  # type: ignore[import-not-found]

    def rgb(hex_str: str, fallback: str = "111827") -> Any:
        h = strip_hex(hex_str, fallback)
        return RGBColor(int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))

    pal = tokens.get("palette", {})
    c_ink = rgb(pal.get("deep_ink", "#111827"), "111827")
    c_primary = rgb(pal.get("primary_accent", "#1D4ED8"), "1D4ED8")
    c_secondary = rgb(pal.get("secondary_accent", "#0284C7"), "0284C7")
    c_paper = rgb(pal.get("paper", "#FFFFFF"), "FFFFFF")
    c_soft = rgb(pal.get("soft_canvas", "#F4F6F9"), "F4F6F9")
    c_tint = rgb(pal.get("accent_tint", "#EFF6FF"), "EFF6FF")
    c_muted = rgb(pal.get("muted_ink", "#525B6B"), "525B6B")
    c_hairline = rgb(pal.get("hairline", "#DCE2EA"), "DCE2EA")

    typo = tokens.get("typography", {})
    body_font = str(typo.get("body_font", "Arial"))
    heading_font = str(typo.get("heading_font", "Helvetica Neue"))

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6]

    def add_box(slide: Any, x: float, y: float, w: float, h: float, fill: Any | None = None, line: Any | None = None) -> Any:
        sh = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
        if fill is not None:
            sh.fill.solid()
            sh.fill.fore_color.rgb = fill
        else:
            sh.fill.background()
        if line is not None:
            sh.line.color.rgb = line
            sh.line.width = Pt(0.75)
        else:
            sh.line.fill.background()
        return sh

    slides = spec["slides"]
    for idx, sl in enumerate(slides, start=1):
        slide = prs.slides.add_slide(blank_layout)
        layout = LAYOUT_ALIASES[str(sl.get("layout", "summary")).strip().lower()]
        title = str(sl.get("title", f"Slide {idx}"))
        subtitle = str(sl.get("subtitle", ""))
        kicker = str(sl.get("kicker", ""))
        base_body_pt = max(float(sl.get("font_size_pt", typo.get("min_primary_pt", 12.0))), 10.5)

        bg = slide.background
        bg.fill.solid()
        bg.fill.fore_color.rgb = c_ink if layout == "cover" else c_paper

        if layout == "cover":
            add_box(slide, 0.0, 0.0, 0.28, 7.5, fill=c_primary)
            tb = slide.shapes.add_textbox(Inches(0.95), Inches(2.0), Inches(11.2), Inches(3.4))
            tf = tb.text_frame
            tf.word_wrap = True
            if kicker:
                p0 = tf.paragraphs[0]
                r0 = p0.add_run()
                r0.text = kicker.upper()
                r0.font.name = heading_font
                r0.font.size = Pt(12)
                r0.font.bold = True
                r0.font.color.rgb = c_secondary
                p1 = tf.add_paragraph()
            else:
                p1 = tf.paragraphs[0]
            r1 = p1.add_run()
            r1.text = title
            r1.font.name = heading_font
            r1.font.size = Pt(36)
            r1.font.bold = True
            r1.font.color.rgb = c_paper
            if subtitle:
                p2 = tf.add_paragraph()
                r2 = p2.add_run()
                r2.text = subtitle
                r2.font.name = body_font
                r2.font.size = Pt(16)
                r2.font.color.rgb = c_hairline
        elif layout == "section":
            add_box(slide, 0.0, 0.0, 0.35, 7.5, fill=c_primary)
            tb = slide.shapes.add_textbox(Inches(1.0), Inches(2.0), Inches(11.0), Inches(3.2))
            tf = tb.text_frame
            tf.word_wrap = True
            p0 = tf.paragraphs[0]
            r0 = p0.add_run()
            r0.text = kicker or f"{idx:02d}"
            r0.font.name = heading_font
            r0.font.size = Pt(40)
            r0.font.bold = True
            r0.font.color.rgb = c_primary
            p1 = tf.add_paragraph()
            r1 = p1.add_run()
            r1.text = title
            r1.font.name = heading_font
            r1.font.size = Pt(30)
            r1.font.bold = True
            r1.font.color.rgb = c_ink
            if subtitle:
                p2 = tf.add_paragraph()
                r2 = p2.add_run()
                r2.text = subtitle
                r2.font.name = body_font
                r2.font.size = Pt(15)
                r2.font.color.rgb = c_muted
        else:
            add_box(slide, 0.0, 0.38, 0.30, 0.42, fill=c_primary)
            htb = slide.shapes.add_textbox(Inches(0.55), Inches(0.28), Inches(11.8), Inches(0.95))
            htf = htb.text_frame
            htf.word_wrap = True
            hp = htf.paragraphs[0]
            hr = hp.add_run()
            hr.text = title
            hr.font.name = heading_font
            hr.font.size = Pt(22)
            hr.font.bold = True
            hr.font.color.rgb = c_ink
            if subtitle:
                sp = htf.add_paragraph()
                sr = sp.add_run()
                sr.text = subtitle
                sr.font.name = body_font
                sr.font.size = Pt(12)
                sr.font.color.rgb = c_muted
            add_box(slide, 0.55, 1.38, 12.2, 0.02, fill=c_hairline)

            if layout == "metrics":
                cards = sl.get("cards", []) or [{"label": "Metric", "value": "--", "detail": ""}]
                n_cards = min(len(cards), 4)
                gap = 0.28
                card_w = (12.2 - gap * (n_cards - 1)) / n_cards
                for i, card in enumerate(cards[:4]):
                    cx = 0.55 + i * (card_w + gap)
                    box = add_box(slide, cx, 1.65, card_w, 2.25, fill=c_tint if i == 0 else c_soft, line=c_hairline)
                    tf = box.text_frame
                    tf.word_wrap = True
                    p0 = tf.paragraphs[0]
                    r0 = p0.add_run()
                    r0.text = str(card.get("label", ""))
                    r0.font.name = body_font
                    r0.font.size = Pt(11.5)
                    r0.font.bold = True
                    r0.font.color.rgb = c_muted
                    p1 = tf.add_paragraph()
                    r1 = p1.add_run()
                    r1.text = str(card.get("value", ""))
                    r1.font.name = heading_font
                    r1.font.size = Pt(28)
                    r1.font.bold = True
                    r1.font.color.rgb = c_primary if i == 0 else c_ink
                    if card.get("detail"):
                        p2 = tf.add_paragraph()
                        r2 = p2.add_run()
                        r2.text = str(card["detail"])
                        r2.font.name = body_font
                        r2.font.size = Pt(base_body_pt)
                        r2.font.color.rgb = c_muted
                bullets = sl.get("bullets", [])
                if bullets:
                    panel = add_box(slide, 0.55, 4.2, 12.2, 2.55, fill=c_soft)
                    ptf = panel.text_frame
                    ptf.word_wrap = True
                    for bi, b in enumerate(bullets):
                        p = ptf.paragraphs[0] if bi == 0 else ptf.add_paragraph()
                        r = p.add_run()
                        r.text = f"- {b}"
                        r.font.name = body_font
                        r.font.size = Pt(max(base_body_pt, 12.0))
                        r.font.color.rgb = c_ink
            elif layout == "two_column":
                left = sl.get("left", {}) if isinstance(sl.get("left"), dict) else {}
                right = sl.get("right", {}) if isinstance(sl.get("right"), dict) else {}
                for ci, (col, cx, fill) in enumerate(((left, 0.55, c_soft), (right, 6.82, c_tint)), start=1):
                    box = add_box(slide, cx, 1.65, 5.93, 5.1, fill=fill, line=c_hairline)
                    tf = box.text_frame
                    tf.word_wrap = True
                    first = True
                    if col.get("heading"):
                        p = tf.paragraphs[0]
                        first = False
                        r = p.add_run()
                        r.text = str(col["heading"])
                        r.font.name = heading_font
                        r.font.size = Pt(15)
                        r.font.bold = True
                        r.font.color.rgb = c_primary if ci == 2 else c_ink
                    for b in col.get("bullets", []):
                        p = tf.paragraphs[0] if first else tf.add_paragraph()
                        first = False
                        r = p.add_run()
                        r.text = f"- {b}"
                        r.font.name = body_font
                        r.font.size = Pt(max(base_body_pt, 12.0))
                        r.font.color.rgb = c_ink
            elif layout == "visual_insight":
                img_raw = sl.get("image", "")
                if img_raw:
                    cand = Path(str(img_raw))
                    if not cand.is_absolute():
                        cand = spec_dir / cand
                    dims = image_dimensions(cand)
                    if dims is not None:
                        iw, ih, _ = dims
                        scale = min(7.6 / iw, 5.1 / ih)
                        dw, dh = iw * scale, ih * scale
                        dx = 0.55 + (7.6 - dw) / 2.0
                        dy = 1.65 + (5.1 - dh) / 2.0
                        slide.shapes.add_picture(str(cand), Inches(dx), Inches(dy), width=Inches(dw), height=Inches(dh))
                else:
                    add_box(slide, 0.55, 1.65, 7.6, 5.1, fill=c_soft, line=c_hairline)
                box = add_box(slide, 8.42, 1.65, 4.33, 5.1, fill=c_tint, line=c_hairline)
                tf = box.text_frame
                tf.word_wrap = True
                p0 = tf.paragraphs[0]
                r0 = p0.add_run()
                r0.text = str(sl.get("insight_heading", "Key Insights"))
                r0.font.name = heading_font
                r0.font.size = Pt(15)
                r0.font.bold = True
                r0.font.color.rgb = c_primary
                for b in sl.get("bullets", []):
                    p = tf.add_paragraph()
                    r = p.add_run()
                    r.text = f"- {b}"
                    r.font.name = body_font
                    r.font.size = Pt(max(base_body_pt, 12.0))
                    r.font.color.rgb = c_ink
            else:
                items = sl.get("items", sl.get("bullets", [])) or []
                y_cur = 1.65
                row_h = min(1.05, 4.4 / max(1, len(items))) if items else 1.2
                for ii, it in enumerate(items[:5], start=1):
                    if isinstance(it, dict):
                        txt = f"{ii:02d}  {it.get('title', '')} — {it.get('detail', '')}".strip(" —")
                    else:
                        txt = f"{ii:02d}  {it}"
                    box = add_box(slide, 0.55, y_cur, 12.2, row_h - 0.12, fill=c_soft if ii % 2 == 1 else c_tint, line=c_hairline)
                    p = box.text_frame.paragraphs[0]
                    r = p.add_run()
                    r.text = txt
                    r.font.name = body_font
                    r.font.size = Pt(max(base_body_pt, 12.0))
                    r.font.color.rgb = c_ink
                    y_cur += row_h

            ptb = slide.shapes.add_textbox(Inches(12.1), Inches(6.98), Inches(0.7), Inches(0.35))
            pp = ptb.text_frame.paragraphs[0]
            pr = pp.add_run()
            pr.text = str(idx)
            pr.font.name = body_font
            pr.font.size = Pt(10.5)
            pr.font.color.rgb = c_muted

    fd, tmp_name = tempfile.mkstemp(prefix=".slides_build_", suffix=".pptx", dir=str(out_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        prs.save(str(tmp_path))
        os.replace(tmp_path, out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return len(slides)


def run_build(args: argparse.Namespace) -> dict[str, Any]:
    spec_path, err = validate_existing_file(args.spec, "spec file")
    if err or spec_path is None:
        return {"ok": False, "tool": "slides_build_pptx", "error": "invalid_spec_path", "message": err, "warnings": []}

    tokens_path, err = validate_existing_file(args.tokens, "tokens file")
    if err or tokens_path is None:
        return {"ok": False, "tool": "slides_build_pptx", "error": "invalid_tokens_path", "message": err, "warnings": []}

    out_path, err = validate_output_pptx(args.out)
    if err or out_path is None:
        return {"ok": False, "tool": "slides_build_pptx", "error": "invalid_output_path", "message": err, "warnings": []}

    try:
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "tool": "slides_build_pptx",
            "error": "invalid_spec_json",
            "message": f"Failed to parse spec JSON: {exc}",
            "warnings": [],
        }

    try:
        tokens = json.loads(tokens_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "tool": "slides_build_pptx",
            "error": "invalid_tokens_json",
            "message": f"Failed to parse tokens JSON: {exc}",
            "warnings": [],
        }

    errors, warnings = validate_spec(spec, tokens, spec_path.parent)
    if errors:
        return {
            "ok": False,
            "tool": "slides_build_pptx",
            "error": "spec_validation_failed",
            "errors": errors,
            "warnings": warnings,
        }

    has_python_pptx = False
    try:
        import pptx as _pptx  # noqa: F401  # type: ignore[import-not-found]

        has_python_pptx = True
    except ImportError:
        has_python_pptx = False

    engine = args.engine
    if engine == "python-pptx" and not has_python_pptx:
        return {
            "ok": False,
            "tool": "slides_build_pptx",
            "error": "missing_dependency",
            "dependency": "python-pptx",
            "message": "python-pptx is not installed in the current Python environment.",
            "remediation": (
                f"Run with uv: uv run --with python-pptx python3 {Path(__file__).name} "
                f"--spec {args.spec} --out {args.out} --json "
                "or omit --engine python-pptx to use the built-in zero-dependency stdlib OOXML engine."
            ),
            "warnings": warnings,
        }

    use_pptx_lib = (engine == "python-pptx") or (engine == "auto" and has_python_pptx)
    if engine == "auto" and not has_python_pptx:
        warnings.append(
            "python-pptx not installed; built valid 16:9 deck with zero-dependency stdlib OOXML engine "
            "(optional: run via 'uv run --with python-pptx python3 ...')."
        )

    try:
        if use_pptx_lib:
            slide_count = build_with_python_pptx(spec, tokens, out_path, spec_path.parent)
            used_engine = "python-pptx"
        else:
            slide_count = build_with_stdlib_ooxml(spec, tokens, out_path, spec_path.parent)
            used_engine = "stdlib-ooxml"
        data = out_path.read_bytes()
        sha256 = hashlib.sha256(data).hexdigest()
    except Exception as exc:
        return {
            "ok": False,
            "tool": "slides_build_pptx",
            "error": "build_failed",
            "message": str(exc),
            "warnings": warnings,
        }

    return {
        "ok": True,
        "tool": "slides_build_pptx",
        "engine": used_engine,
        "theme": tokens.get("theme_name", "ExecutiveSlateBlue"),
        "output_path": str(out_path),
        "slide_count": slide_count,
        "sha256": sha256,
        "bytes_written": len(data),
        "warnings": warnings,
    }


def build_parser() -> argparse.ArgumentParser:
    default_tokens = Path(__file__).resolve().parent / "slides_tokens.json"
    parser = argparse.ArgumentParser(
        prog="slides_build_pptx.py",
        description="Clean-room 16:9 executive .pptx deck builder from JSON spec and tokens (--json).",
    )
    parser.add_argument("--spec", required=True, help="Path to deck JSON specification.")
    parser.add_argument("--out", required=True, help="Output .pptx file path.")
    parser.add_argument("--tokens", default=str(default_tokens), help="Path to slides_tokens.json baseline.")
    parser.add_argument(
        "--engine",
        default="auto",
        choices=("auto", "python-pptx", "stdlib"),
        help="PPTX generation backend (default: auto).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output to stdout.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    report = run_build(args)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        if report.get("ok"):
            print(
                f"slides_build_pptx: OK | engine={report['engine']} slides={report['slide_count']} "
                f"bytes={report['bytes_written']} out={report['output_path']}"
            )
            for w in report.get("warnings", []):
                print(f"  [WARN] {w}")
        else:
            print(f"slides_build_pptx: FAIL | error={report.get('error')}")
            if report.get("message"):
                print(f"  {report['message']}")
            for e in report.get("errors", []):
                print(f"  [ERROR] {e}")
            if report.get("remediation"):
                print(f"  [HINT] {report['remediation']}")
    return EXIT_OK if report.get("ok") else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
