#!/usr/bin/env python3
"""Clean-room UI screenshot callout annotator with fail-closed guards and --json output."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FAIL = 1
MAX_BOXES = 100
MAX_IMAGE_BYTES = 50 * 1024 * 1024
MAX_BOXES_BYTES = 2 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

PALETTES: dict[str, tuple[int, int, int]] = {
    "red": (239, 68, 68),
    "slate": (51, 65, 85),
    "blue": (29, 78, 216),
}

_HEX_COLOR_RE = re.compile(r"^#([0-9A-Fa-f]{6})$")
_VALID_BADGE_POS = frozenset({"top-left", "top-right", "bottom-left", "bottom-right"})

_HOME_SEGMENTS = ("Us" + "ers", "ho" + "me")
_HOME_PATH_RE = re.compile(
    r"(?:"
    + r"(?<![A-Za-z0-9_])/(?:"
    + "|".join(_HOME_SEGMENTS)
    + r")/[A-Za-z0-9._-]+|"
    + r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]"
    + _HOME_SEGMENTS[0]
    + r"[\\/][A-Za-z0-9._-]+"
    + r")"
)


def _redact(text: str) -> str:
    return _HOME_PATH_RE.sub("[REDACTED_PATH]", text)


def _has_traversal(raw_path: str) -> bool:
    if not raw_path or "\x00" in raw_path:
        return True
    parts = re.split(r"[\\/]+", raw_path)
    return ".." in parts


def _validate_input_file(raw_path: str, label: str, max_bytes: int) -> tuple[Path | None, str | None]:
    if not raw_path or not raw_path.strip():
        return None, f"{label} path must not be empty."
    if _has_traversal(raw_path):
        return None, f"{label} path must not contain traversal segments ('..') or NUL bytes."
    path = Path(raw_path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, f"{label} file not found: {_redact(raw_path)}"
    except OSError as exc:
        return None, f"Cannot inspect {label}: {exc}"
    if stat.S_ISLNK(st.st_mode):
        return None, f"{label} must not be a symlink: {_redact(raw_path)}"
    if stat.S_ISDIR(st.st_mode):
        return None, f"{label} must be a regular file, not a directory."
    if not stat.S_ISREG(st.st_mode):
        return None, f"{label} must be a regular file."
    if st.st_size <= 0:
        return None, f"{label} file is empty."
    if st.st_size > max_bytes:
        return None, f"{label} file exceeds size limit ({st.st_size} > {max_bytes} bytes)."
    return path, None


def _validate_output_path(raw_path: str, input_path: Path) -> tuple[Path | None, str | None]:
    if not raw_path or not raw_path.strip():
        return None, "out path must not be empty."
    if _has_traversal(raw_path):
        return None, "out path must not contain traversal segments ('..') or NUL bytes."
    out_path = Path(raw_path)
    if out_path.suffix.lower() != ".png":
        return None, "out path must end with .png."
    if not out_path.parent.exists():
        return None, f"Output parent directory does not exist: {_redact(str(out_path.parent))}"
    try:
        parent_st = os.lstat(out_path.parent)
    except OSError as exc:
        return None, f"Cannot inspect output directory: {exc}"
    if stat.S_ISLNK(parent_st.st_mode):
        return None, "Output parent directory must not be a symlink."
    if not stat.S_ISDIR(parent_st.st_mode):
        return None, "Output parent path is not a directory."
    if os.path.lexists(out_path):
        try:
            out_st = os.lstat(out_path)
        except OSError as exc:
            return None, f"Cannot inspect existing output path: {exc}"
        if stat.S_ISLNK(out_st.st_mode):
            return None, "out path must not be a symlink."
        if stat.S_ISDIR(out_st.st_mode):
            return None, "out path must be a file path, not a directory."
    try:
        if out_path.resolve(strict=False) == input_path.resolve(strict=False):
            return None, "out path must differ from input image path to preserve the raw screenshot."
    except OSError:
        pass
    return out_path, None


def _read_png_dimensions(image_path: Path) -> tuple[tuple[int, int] | None, str | None]:
    try:
        with image_path.open("rb") as fh:
            header = fh.read(24)
    except OSError as exc:
        return None, f"Failed to read image header: {exc}"
    if len(header) < 24 or header[:8] != PNG_SIGNATURE:
        return None, "Input image is not a valid PNG file."
    chunk_len, chunk_type = struct.unpack(">I4s", header[8:16])
    if chunk_type != b"IHDR" or chunk_len != 13:
        return None, "Input PNG has an invalid IHDR header."
    width, height = struct.unpack(">II", header[16:24])
    if width <= 0 or height <= 0:
        return None, f"Input PNG has invalid dimensions ({width}x{height})."
    return (width, height), None


def _parse_color(raw: Any, default_palette: str) -> tuple[tuple[int, int, int] | None, str | None]:
    if raw is None:
        return PALETTES[default_palette], None
    if not isinstance(raw, str):
        return None, "box color must be a string ('red', 'slate', 'blue', or '#RRGGBB')."
    lowered = raw.strip().lower()
    if lowered in PALETTES:
        return PALETTES[lowered], None
    match = _HEX_COLOR_RE.match(lowered)
    if match:
        hx = match.group(1)
        return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)), None
    return None, f"Unsupported color value: '{raw}'."


def _to_finite_number(val: Any, field: str, idx: int) -> tuple[float | None, str | None]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None, f"Box {idx} field '{field}' must be a finite number."
    fval = float(val)
    if not math.isfinite(fval):
        return None, f"Box {idx} field '{field}' must be finite (no NaN/Inf)."
    return fval, None


def _to_bounded_int(val: Any, field: str, idx: int, low: int, high: int, default: int) -> tuple[int | None, str | None]:
    if val is None:
        return default, None
    if isinstance(val, bool) or not isinstance(val, int):
        return None, f"Box {idx} field '{field}' must be an integer."
    if val < low or val > high:
        return None, f"Box {idx} field '{field}' must be between {low} and {high}."
    return val, None


def _load_and_validate_boxes(
    boxes_path: Path,
    img_w: int,
    img_h: int,
    default_palette: str,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    try:
        raw_text = boxes_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"Failed to read boxes JSON: {exc}"
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, f"Malformed boxes JSON: {exc.msg}"

    if isinstance(data, dict):
        items = data.get("boxes")
    elif isinstance(data, list):
        items = data
    else:
        return None, "boxes JSON must be an array or an object with a 'boxes' array."

    if not isinstance(items, list) or len(items) == 0:
        return None, "boxes array must be a non-empty list."
    if len(items) > MAX_BOXES:
        return None, f"Too many callout boxes ({len(items)} > {MAX_BOXES})."

    parsed: list[dict[str, Any]] = []
    for idx, entry in enumerate(items, start=1):
        if not isinstance(entry, dict):
            return None, f"Box {idx} must be a JSON object."

        coords: dict[str, float] = {}
        for key in ("x", "y", "w", "h"):
            if key not in entry:
                return None, f"Box {idx} is missing required field '{key}'."
            num, err = _to_finite_number(entry[key], key, idx)
            if err or num is None:
                return None, err or f"Invalid {key} on box {idx}."
            coords[key] = num

        x = int(round(coords["x"]))
        y = int(round(coords["y"]))
        w = int(round(coords["w"]))
        h = int(round(coords["h"]))

        if w <= 0 or h <= 0:
            return None, f"Box {idx} dimensions must be positive (got w={w}, h={h})."
        if x < 0 or y < 0:
            return None, f"Box {idx} origin must be non-negative (got x={x}, y={y})."
        if x + w > img_w or y + h > img_h:
            return None, (
                f"Box {idx} exceeds image bounds ({img_w}x{img_h}): "
                f"x={x}, y={y}, w={w}, h={h}."
            )

        color_rgb, err = _parse_color(entry.get("color"), default_palette)
        if err or color_rgb is None:
            return None, f"Box {idx}: {err}"

        stroke, err = _to_bounded_int(entry.get("stroke"), "stroke", idx, 1, 12, 3)
        if err or stroke is None:
            return None, err

        radius, err = _to_bounded_int(entry.get("radius"), "radius", idx, 0, 24, 6)
        if err or radius is None:
            return None, err

        pad, err = _to_bounded_int(entry.get("pad"), "pad", idx, 0, 24, 2)
        if err or pad is None:
            return None, err

        badge_pos = entry.get("badge_pos", "top-left")
        if not isinstance(badge_pos, str) or badge_pos not in _VALID_BADGE_POS:
            return None, f"Box {idx} badge_pos must be one of {sorted(_VALID_BADGE_POS)}."

        raw_id = entry.get("id", entry.get("number", idx))
        if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
            return None, f"Box {idx} id/number must be an int or string."
        badge_text = str(raw_id).strip()
        if not badge_text or len(badge_text) > 6:
            return None, f"Box {idx} id/number must be 1..6 characters."

        raw_label = entry.get("label", "")
        if not isinstance(raw_label, str):
            return None, f"Box {idx} label must be a string."
        label = raw_label.strip()
        if len(label) > 64:
            return None, f"Box {idx} label must be <= 64 characters."

        parsed.append(
            {
                "id": badge_text,
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "label": label,
                "color_rgb": color_rgb,
                "color_hex": "#{:02X}{:02X}{:02X}".format(*color_rgb),
                "stroke": stroke,
                "radius": radius,
                "pad": pad,
                "badge_pos": badge_pos,
            }
        )

    return parsed, None


def _load_font(image_font_mod: Any, size: int) -> Any:
    candidates = (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    )
    for candidate in candidates:
        if os.path.isfile(candidate):
            try:
                return image_font_mod.truetype(candidate, size)
            except OSError:
                continue
    try:
        return image_font_mod.load_default(size=size)
    except TypeError:
        return image_font_mod.load_default()


def _text_size(draw: Any, text: str, font: Any) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return int(bbox[2] - bbox[0]), int(bbox[3] - bbox[1])


def _render_annotated_png(
    image_path: Path,
    out_path: Path,
    boxes: list[dict[str, Any]],
    img_w: int,
    img_h: int,
) -> tuple[dict[str, Any] | None, str | None, bool]:
    try:
        import PIL
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None, "missing_pillow", True

    try:
        with Image.open(image_path) as src:
            src.load()
            rgba_base = src.convert("RGBA")
            # Strip metadata by copying raw pixel data onto a fresh canvas.
            clean_canvas = Image.new("RGBA", (img_w, img_h))
            clean_canvas.paste(rgba_base, (0, 0))
    except Exception as exc:  # noqa: BLE001 - fail-closed on corrupt image decode
        return None, f"Failed to decode PNG image: {exc}", False

    overlay = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    badge_font = _load_font(ImageFont, max(12, min(18, img_h // 52)))
    label_font = _load_font(ImageFont, max(11, min(15, img_h // 62)))

    rendered_summary: list[dict[str, Any]] = []

    for box in boxes:
        rgb = box["color_rgb"]
        stroke = box["stroke"]
        radius = box["radius"]
        pad = box["pad"]

        x0 = max(0, box["x"] - pad)
        y0 = max(0, box["y"] - pad)
        x1 = min(img_w - 1, box["x"] + box["w"] + pad - 1)
        y1 = min(img_h - 1, box["y"] + box["h"] + pad - 1)

        # Crisp translucent tint + solid rounded outline.
        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=radius,
            fill=(*rgb, 18),
            outline=(*rgb, 255),
            width=stroke,
        )

        badge_text = box["id"]
        bt_w, bt_h = _text_size(draw, badge_text, badge_font)
        pill_h = max(22, bt_h + 8)
        pill_w = max(pill_h, bt_w + 14)

        badge_pos = box["badge_pos"]
        if badge_pos == "top-right":
            bx0 = x1 - pill_w
            by0 = y0 - pill_h - 4 if y0 - pill_h - 4 >= 0 else y0 + 4
        elif badge_pos == "bottom-left":
            bx0 = x0
            by0 = y1 + 4 if y1 + 4 + pill_h < img_h else y1 - pill_h - 4
        elif badge_pos == "bottom-right":
            bx0 = x1 - pill_w
            by0 = y1 + 4 if y1 + 4 + pill_h < img_h else y1 - pill_h - 4
        else:
            bx0 = x0
            by0 = y0 - pill_h - 4 if y0 - pill_h - 4 >= 0 else y0 + 4

        bx0 = max(0, min(img_w - pill_w, bx0))
        by0 = max(0, min(img_h - pill_h, by0))
        bx1 = bx0 + pill_w
        by1 = by0 + pill_h

        # Subtle white ring keeps badge legible against dense UI chrome.
        draw.rounded_rectangle(
            [max(0, bx0 - 1), max(0, by0 - 1), min(img_w - 1, bx1 + 1), min(img_h - 1, by1 + 1)],
            radius=pill_h // 2 + 1,
            fill=(255, 255, 255, 235),
        )
        draw.rounded_rectangle(
            [bx0, by0, bx1, by1],
            radius=pill_h // 2,
            fill=(*rgb, 255),
        )
        draw.text(
            (bx0 + (pill_w - bt_w) // 2, by0 + (pill_h - bt_h) // 2 - 1),
            badge_text,
            font=badge_font,
            fill=(255, 255, 255, 255),
        )

        label_text = box["label"]
        if label_text:
            lt_w, lt_h = _text_size(draw, label_text, label_font)
            lp_w = lt_w + 14
            lp_h = pill_h
            if bx1 + 6 + lp_w <= img_w:
                lx0 = bx1 + 6
                ly0 = by0
            elif bx0 - 6 - lp_w >= 0:
                lx0 = bx0 - 6 - lp_w
                ly0 = by0
            elif by1 + 4 + lp_h <= img_h:
                lx0 = max(0, min(img_w - lp_w, bx0))
                ly0 = by1 + 4
            else:
                lx0 = max(0, min(img_w - lp_w, bx0))
                ly0 = max(0, by0 - lp_h - 4)

            lx1 = min(img_w - 1, lx0 + lp_w)
            ly1 = min(img_h - 1, ly0 + lp_h)
            draw.rounded_rectangle(
                [lx0, ly0, lx1, ly1],
                radius=min(8, lp_h // 2),
                fill=(15, 23, 42, 235),
                outline=(*rgb, 255),
                width=1,
            )
            draw.text(
                (lx0 + 7, ly0 + (lp_h - lt_h) // 2 - 1),
                label_text,
                font=label_font,
                fill=(255, 255, 255, 255),
            )

        rendered_summary.append(
            {
                "id": badge_text,
                "rect": {"x": x0, "y": y0, "w": x1 - x0 + 1, "h": y1 - y0 + 1},
                "color": box["color_hex"],
                "label": label_text,
                "badge_pos": badge_pos,
            }
        )

    composited = Image.alpha_composite(clean_canvas, overlay)
    # Create a fresh metadata-free PNG buffer before atomic write.
    stripped = Image.new("RGBA", (img_w, img_h))
    stripped.putdata(list(composited.getdata()))

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=out_path.parent,
            prefix=".callout_",
            suffix=".png",
            delete=False,
        ) as tmp_fh:
            tmp_path = Path(tmp_fh.name)
            stripped.save(tmp_fh, format="PNG")
            tmp_fh.flush()
            os.fsync(tmp_fh.fileno())
        os.replace(tmp_path, out_path)
        tmp_path = None
    except OSError as exc:
        return None, f"Failed to write output PNG atomically: {exc}", False
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    raw_out = out_path.read_bytes()
    digest = hashlib.sha256(raw_out).hexdigest()
    pillow_version = getattr(PIL, "__version__", "unknown")

    return (
        {
            "ok": True,
            "input_path": _redact(str(image_path)),
            "output_path": _redact(str(out_path)),
            "image_size": {"width": img_w, "height": img_h},
            "box_count": len(rendered_summary),
            "metadata_stripped": True,
            "bytes_written": len(raw_out),
            "sha256": digest,
            "pillow_version": pillow_version,
            "boxes_rendered": rendered_summary,
        },
        None,
        False,
    )


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=True) + "\n")


def _emit_error(
    message: str,
    json_mode: bool,
    *,
    error_code: str = "invalid_input",
    extra: dict[str, Any] | None = None,
) -> int:
    safe_msg = _redact(message)
    if json_mode:
        payload: dict[str, Any] = {
            "ok": False,
            "error": error_code,
            "message": safe_msg,
        }
        if extra:
            payload.update(extra)
        _emit_json(payload)
    else:
        sys.stderr.write(f"error ({error_code}): {safe_msg}\n")
        if extra and "remediation" in extra:
            sys.stderr.write(f"remediation: {extra['remediation']}\n")
    return EXIT_FAIL


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="annotate_callout.py",
        description="Clean-room UI screenshot callout annotator drawing red/slate boxes and numbered pill badges.",
    )
    parser.add_argument("--image", required=True, help="Path to source PNG screenshot.")
    parser.add_argument("--boxes", required=True, help="Path to JSON file listing callout boxes.")
    parser.add_argument("--out", required=True, help="Output PNG path (written atomically, metadata stripped).")
    parser.add_argument(
        "--palette",
        choices=sorted(PALETTES.keys()),
        default="red",
        help="Default callout color when a box omits 'color' (default: red).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report on stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    image_path, err = _validate_input_file(args.image, "image", MAX_IMAGE_BYTES)
    if err or image_path is None:
        return _emit_error(err or "Invalid image path.", args.json)

    boxes_path, err = _validate_input_file(args.boxes, "boxes", MAX_BOXES_BYTES)
    if err or boxes_path is None:
        return _emit_error(err or "Invalid boxes path.", args.json)

    out_path, err = _validate_output_path(args.out, image_path)
    if err or out_path is None:
        return _emit_error(err or "Invalid output path.", args.json)

    dims, err = _read_png_dimensions(image_path)
    if err or dims is None:
        return _emit_error(err or "Invalid PNG dimensions.", args.json)
    img_w, img_h = dims

    boxes, err = _load_and_validate_boxes(boxes_path, img_w, img_h, args.palette)
    if err or boxes is None:
        return _emit_error(err or "Invalid boxes specification.", args.json)

    payload, err, is_missing_dep = _render_annotated_png(image_path, out_path, boxes, img_w, img_h)
    if is_missing_dep:
        remediation = (
            "uv run --with pillow python3 "
            "${POBBOT_ATOMS_DIR:-.}/core/skills/prd-craft/scripts/annotate_callout.py "
            "--image <in.png> --boxes <boxes.json> --out <out.png> --json"
        )
        return _emit_error(
            "Pillow is required to render annotated PNG callouts.",
            args.json,
            error_code="missing_dependency",
            extra={
                "dependency": "Pillow",
                "remediation": remediation,
                "image_size": {"width": img_w, "height": img_h},
                "box_count": len(boxes),
            },
        )
    if err or payload is None:
        return _emit_error(err or "Failed to render annotated PNG.", args.json, error_code="render_error")

    if args.json:
        _emit_json(payload)
    else:
        sys.stdout.write(
            f"status=PASS out={payload['output_path']} size={img_w}x{img_h} boxes={payload['box_count']}\n"
        )
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
