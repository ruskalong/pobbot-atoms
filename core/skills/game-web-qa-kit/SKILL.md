---
name: game-web-qa-kit
description: "Static SPA preflight (OG meta, hygiene, gzip budget) and headless Chromium visual QA CLI (web_visual_qa.py) with --json output for web games."
---

# game-web-qa-kit

Zero-dependency Python 3 preflight and optional headless Chromium visual QA bundle for built browser game SPAs (`scripts/web_visual_qa.py`).

- **Layer**: Public Core (`core/skills/`): product-agnostic, pure English, zero personal paths, zero credentials, zero mandatory third-party packages.
- **Pitfall Class**: `visual` (blank canvases, horizontal overflow, top-bar pill height jitter, bottom-dock clipping, missing OG assets, MIME mismatches, and bundle bloat).
- **Candidate Bindings** (for `team-build`): `review-ui`, `qa-game-e2e`, `dev-game-web`.

## 1. CLI Usage

Both subcommands support `--json` and advertise it in `--help`. Use portable path resolution from the repository root or `POBBOT_ATOMS_DIR`.

```bash
SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/game-web-qa-kit/scripts/web_visual_qa.py"

# 1) Zero-browser static preflight on built dist/
python3 "$SCRIPT" check-static-meta \
  --dist ./dist \
  --max-gzip-kb 250 \
  --fail-on-violation \
  --json

# 2) Headless Chromium visual & runtime audit against a live URL
python3 "$SCRIPT" audit \
  --url http://127.0.0.1:4173 \
  --routes /,/play \
  --viewports 1440x900,1024x768,390x844 \
  --out-dir /tmp/web-qa \
  --fail-on-violation \
  --json

# 3) Serve a local dist/ via ephemeral stdlib SPA HTTP server (127.0.0.1:0)
python3 "$SCRIPT" audit \
  --dist ./dist \
  --routes /,/settings \
  --viewports 1440x900,390x844 \
  --out-dir /tmp/web-qa \
  --fail-on-violation \
  --json
```

### Optional Runtime Dependencies (for `audit` only)
- **Playwright + Chromium** (headless, zero focus theft): `pip install playwright && python3 -m playwright install chromium`. If absent, `audit` fails closed with exit code `1` and `error_code: "E_TOOL_MISSING"`.
- **Pillow** (optional contact strip): `pip install pillow`. If absent, individual PNG screenshots are still saved and `contact_strip` is set to `null`.

## 2. Subcommand Checks

### `check-static-meta`
- Validates `<meta name="viewport">`, `<meta property="og:title">`, `<meta property="og:description">`, `<meta property="og:image">`, and `<link rel="apple-touch-icon">` inside `dist/index.html`.
- Confirms local referenced image assets (e.g. `/og-*.png`, `/apple-touch-icon*.png`) stay inside `dist/`, are not symlinks, exist, and are non-empty (`> 0` bytes).
- Scans HTML and JS/MJS files (stripping JS comments before regex scan) for:
  - Violations: inline `on*=` event handlers (including `onclick=`), `eval(`, `new Function(`.
  - Warnings: `.innerHTML =` / `.outerHTML =` assignments.
- Computes deterministic total gzipped bundle size (`html + css + js/mjs`, `mtime=0`) and verifies it is `<= --max-gzip-kb`.

### `audit`
- When `--dist` is supplied without `--url`, starts an ephemeral `ThreadingHTTPServer` bound to `127.0.0.1:0` with strict MIME headers (`.js`/`.mjs`, `.css`, `.png`, `.svg`, `.webmanifest`, `.wasm`, etc.), `index.html` fallback for extensionless SPA routes, `404` for missing asset extensions, symlink/traversal rejection, and guaranteed shutdown in `finally`.
- Evaluates every `(route, viewport)` pair and captures full-page PNG screenshots plus `audit_report.json` in `--out-dir` (and `contact_strip.png` when Pillow is installed).
- Emits structured checks for:
  - `console_errors` (secret-redacted)
  - `page_errors` (secret-redacted)
  - `failed_requests` (HTTP `>= 400`, failed requests, or extension-to-MIME mismatches)
  - `blank_canvas` (zero bounding box or zero pixel variance)
  - `horizontal_overflow` (`scrollWidth > innerWidth`)
  - `sibling_pill_height_jitter` (`> 2px` height delta among visible top-bar controls on the same row)
  - `dock_overflow` (visible controls extending outside `.bottom-dock`)
  - `og_meta` (live DOM presence of viewport, OG tags, and `apple-touch-icon`)

## 3. JSON Output Schemas

### `check-static-meta --json`

```json
{
  "status": "pass",
  "command": "check-static-meta",
  "dist": "dist",
  "meta_checks": {
    "viewport": { "ok": true, "value": "width=device-width, initial-scale=1.0" },
    "og_title": { "ok": true, "value": "Sample Game" },
    "og_description": { "ok": true, "value": "Browser game description." },
    "og_image": { "ok": true, "value": "/og-cover.png", "remote": false, "local_path": "og-cover.png", "exists": true, "bytes": 1024 },
    "apple_touch_icon": { "ok": true, "value": "/apple-touch-icon.png", "remote": false, "local_path": "apple-touch-icon.png", "exists": true, "bytes": 512 }
  },
  "hygiene_findings": [],
  "bundle": {
    "raw_bytes": 4096,
    "gzip_bytes": 1820,
    "gzip_kb": 1.78,
    "max_gzip_kb": 250.0,
    "within_budget": true,
    "by_type": {
      "html": { "files": 1, "raw_bytes": 512, "gzip_bytes": 310 },
      "css": { "files": 1, "raw_bytes": 1024, "gzip_bytes": 420 },
      "js": { "files": 1, "raw_bytes": 2560, "gzip_bytes": 1090 }
    },
    "file_count": 3
  },
  "violations": [],
  "warnings": [],
  "violations_count": 0,
  "warnings_count": 0
}
```

### `audit --json`

```json
{
  "status": "pass",
  "command": "audit",
  "base_url": "http://127.0.0.1:4173",
  "served_from_dist": null,
  "out_dir": "out",
  "contact_strip": null,
  "contact_strip_note": "Pillow not installed; skipped optional contact strip.",
  "results": [
    {
      "route": "/",
      "viewport": "1440x900",
      "url": "http://127.0.0.1:4173/",
      "screenshot": "out/root_1440x900.png",
      "console_errors": [],
      "page_errors": [],
      "failed_requests": [],
      "checks": {
        "horizontal_overflow": { "overflow": false, "scroll_width": 1440, "inner_width": 1440, "delta": 0 },
        "blank_canvas": { "canvas_count": 1, "blank_canvases": [], "unreadable_canvases": [], "ok": true },
        "sibling_pill_height_jitter": { "ok": true, "max_delta_px": 0, "groups": [] },
        "dock_overflow": { "present": false, "ok": true, "overflowing_items": [] },
        "og_meta": { "viewport": true, "og_title": true, "og_description": true, "og_image": true, "apple_touch_icon": true, "ok": true }
      }
    }
  ],
  "violations": [],
  "violations_count": 0
}
```

## 4. Exit Codes & Safety Invariants

- `0`: Pass (or violations reported without `--fail-on-violation`).
- `1`: Fail-closed input error, missing file/directory, symlink, `..` traversal, I/O error, or missing optional Playwright runtime.
- `2`: Policy violation detected with `--fail-on-violation`.
- Rejects symlinks and `..` path traversal segments on `--dist`, `--out-dir`, `--routes`, local metadata assets, and static HTTP requests.
- Redacts Bearer tokens, API keys, PEM headers, and credential key/value pairs before printing any snippet or error message.
