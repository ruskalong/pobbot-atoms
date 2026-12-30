---
name: game-pixel-kit
description: "Deterministic 2D/pixel game visual quality CLI (pixel_audit.py) for WCAG contrast, render layer order, and OG/icon export with --json output."
---

# game-pixel-kit

Deterministic visual quality toolkit for 2D and pixel-art games, backed by a stdlib-first Python 3 CLI (`scripts/pixel_audit.py`) with structured `--json` output and fail-closed exit codes.

- Layer: Public Core (`core/skills/`): product-agnostic, pure English, zero personal paths, zero credentials, zero mandatory third-party dependencies.
- Pitfall Class: `visual` (Low-Contrast UI Text, Inverted Render Layering, Blank/Oversized Share Crops).
- Candidate bindings: `dev-game-pixel`, `review-ui`.

## Subcommands & Usage

```bash
SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/game-pixel-kit/scripts/pixel_audit.py"

# 1. Audit WCAG 2.1 contrast and uncatalogued raw hex literals
python3 "$SCRIPT" palette-contrast --file src/ui/palette.ts --min-ratio 4.5 --fail-on-violation --json
python3 "$SCRIPT" palette-contrast --file palette.json --pairs "fg:bg" --fail-on-violation --json

# 2. Verify strictly monotonic non-negative RENDER_LAYERS and import hygiene
python3 "$SCRIPT" layer-order --file src/render/layers.ts --render-dir src/render --fail-on-violation --json

# 3. Render 1200x630 og-image.png and 180x180 apple-touch-icon.png with blank & KB checks
python3 "$SCRIPT" og-render --src capture.png --out-dir public/ --crop-band lower --og-max-kb 300 --icon-max-kb 40 --fail-on-violation --json
```

### 1. `palette-contrast`
- `--file <palette.ts|json>`: Input palette file (required). Supports JSON (`{"pairs": [{"name", "fg", "bg"}]}` or nested color maps) and TypeScript objects (auto-pairing `*Text`/`*Bg`, `*Label`/`*Bg`, `*Fg`/`*Bg`, `*Ink`/`*Surface`, etc., including `bubbleText`/`bubbleBg`, `bubbleLabel`/`bubbleBg`, `badgeText`/`badgeBg`, `openText`/`openBg`).
- `--min-ratio <float>`: Minimum WCAG 2.1 contrast ratio in `(0, 21]` (default: `4.5`).
- `--pairs <fg:bg|name=fg:bg>`: Explicit pair overrides (repeatable or comma-separated; accepts `#RGB`/`#RRGGBB` or declared palette key names).
- `--fail-on-violation`: Return exit code `2` when any pair falls below `--min-ratio`.
- `--json`: Emit structured JSON report on stdout.

```json
{
  "command": "palette-contrast",
  "status": "pass",
  "file": "palette.ts",
  "min_ratio": 4.5,
  "pairs_checked": 4,
  "passing_count": 4,
  "failing_count": 0,
  "uncatalogued_raw_hex_count": 0,
  "uncatalogued_raw_hexes": [],
  "pairs": [
    {"name": "bubbleText/bubbleBg", "fg": "#111827", "bg": "#F9FAFB", "ratio": 17.04, "min_ratio": 4.5, "pass": true}
  ],
  "violations": [],
  "violations_count": 0,
  "errors": [],
  "errors_count": 0
}
```

### 2. `layer-order`
- `--file <layers.ts>`: File exporting `RENDER_LAYERS` (const object or TypeScript enum; falls back to `*_LAYERS` / `LAYERS`).
- `--render-dir <dir>`: Optional directory scanned for `.ts/.tsx/.js/.jsx/.mjs/.mts` files performing drawing calls without referencing `RENDER_LAYERS` or `renderLayeredScene`. Test files (`*.test.*`, `*.spec.*`, `__tests__/`) are skipped.
- `--fail-on-violation`: Return exit code `2` on negative, duplicate, non-monotonic ranks, or unmanaged render files.
- `--json`: Emit structured JSON report on stdout.

```json
{
  "command": "layer-order",
  "status": "pass",
  "file": "src/render/layers.ts",
  "render_dir": "src/render",
  "symbol": "RENDER_LAYERS",
  "layers": [{"name": "SKY", "rank": 0, "order_index": 0}, {"name": "BUBBLES_HUD", "rank": 40, "order_index": 1}],
  "is_monotonic": true,
  "has_duplicates": false,
  "has_negative": false,
  "duplicate_ranks": [],
  "unmanaged_render_files": [],
  "violations": [],
  "violations_count": 0,
  "errors": [],
  "errors_count": 0
}
```

### 3. `og-render`
- `--src <canvas.png>`: Source PNG canvas capture (required; validated via PNG magic bytes and IHDR header).
- `--out-dir <dir>`: Destination directory for `og-image.png` (`1200x630`) and `apple-touch-icon.png` (`180x180`).
- `--og-max-kb <float>`: Size budget for `og-image.png` in KB (default: `300`).
- `--icon-max-kb <float>`: Size budget for `apple-touch-icon.png` in KB (default: `40`).
- `--crop-band <center|lower>`: Vertical crop anchor band (`center` default; `lower` anchors lower-band focal framing to avoid sky-only crops).
- `--fail-on-violation`: Return exit code `2` on dimension mismatch, blank/flat crop (low luminance stddev or Shannon entropy), or KB budget overflow.
- `--json`: Emit structured JSON report on stdout.

Backend fallback order: `pillow` (`PIL.Image`) -> `ffmpeg` -> macOS `sips` (plus lossless stdlib zlib level-9 PNG metadata stripping). If none are installed, returns exit code `1` with `error.code = "backend_unavailable"`.

```json
{
  "command": "og-render",
  "status": "pass",
  "src": "capture.png",
  "out_dir": "public",
  "backend": "ffmpeg",
  "crop_band": "lower",
  "source_size": {"width": 1600, "height": 900},
  "outputs": {
    "og_image": {
      "path": "public/og-image.png",
      "width": 1200,
      "height": 630,
      "dims_ok": true,
      "size_bytes": 32964,
      "size_kb": 32.19,
      "max_kb": 300.0,
      "within_budget": true,
      "luminance_stddev": 53.2,
      "entropy_bits": 3.65,
      "non_blank": true,
      "crop_rect": {"x": 0, "y": 60, "width": 1600, "height": 840}
    },
    "apple_touch_icon": {
      "path": "public/apple-touch-icon.png",
      "width": 180,
      "height": 180,
      "dims_ok": true,
      "size_bytes": 1587,
      "size_kb": 1.55,
      "max_kb": 40.0,
      "within_budget": true,
      "luminance_stddev": 48.8,
      "entropy_bits": 4.12,
      "non_blank": true,
      "crop_rect": {"x": 350, "y": 0, "width": 900, "height": 900}
    }
  },
  "violations": [],
  "violations_count": 0,
  "errors": [],
  "errors_count": 0
}
```

## Exit Codes

- `0`: All checks passed (or policy violations emitted without `--fail-on-violation`).
- `1`: Fail-closed error (invalid input, missing file/dir, symlink, `..` traversal segment, invalid hex/JSON/PNG, I/O failure, or unavailable image backend).
- `2`: One or more policy violations detected under `--fail-on-violation`.

## Safety Invariants

- Rejects symlink inputs, symlink outputs, symlink entries inside `--render-dir`, and `..` traversal segments fail-closed (`os.lstat` + `O_NOFOLLOW`).
- Zero `shell=True` subprocess calls.
- Redacts API keys, Bearer tokens, PEM headers, and credential key/value pairs from emitted error messages.
