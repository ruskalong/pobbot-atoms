---
name: prd-craft
description: "Vendor-neutral PRD quality linter & UI screenshot callout annotator CLI (anti-slop, mock/secret leaks, AC sections, pill boxes) with --json."
---

# prd-craft

Vendor-neutral, open-source Public Core skill and deterministic `--json` CLI toolbelt for authoring, linting, and visually annotating Product Requirements Documents (PRDs) across Markdown and Feishu/Lark Docs exports.

- **Layer**: Public Core (`core/skills/prd-craft/`): product-agnostic, pure English, zero personal paths, zero internal company or brand bindings.
- **Pitfall Class**: `contract` (Specification Clarity, Acceptance Criteria & Visual Evidence Invariants).
- **Orthogonal Role Split**:
  - **PRD Author (`design-prd`)**: Uses `prd_lint.py` and `annotate_callout.py` to write testable specs, annotate live UI screenshots with measured callout boxes, and clear all findings before handoff.
  - **Independent PRD Reviewer (`review-prd`)**: Strictly read-only; audits language, testability, trigger completeness, and mock/leak hygiene without mutating the document.

## 1. Verifiable PRD Craft Standards

1. **Problem-First & Testable Language**: Lead with the concrete user problem and measurable goal. Write every requirement as `Actor + Condition/Entry + System Behavior + Return/Constraint` so engineering and QA can verify behavior directly.
2. **Per-Module Acceptance Criteria (`AC-X.Y`)**: Every feature module concludes with numbered, observable acceptance criteria specifying inputs, state changes, error handling, and numeric bounds. Never leave acceptance rules implied or deferred.
3. **Explicit UI Entry & Trigger Paths**: Whenever referencing a modal, drawer, popover, secondary tab, or sub-page, state the exact page, region, and clickable control label that opens it. Avoid floating panels with no trigger path.
4. **Real-UI Callout Screenshots**:
   - Capture live, clean prototype screens across every distinct state, view mode, drawer, and dialog described in the spec.
   - Measure exact bounding boxes before annotating; never blind-guess coordinates.
   - Draw crisp red (`#EF4444`) or slate (`#334155`) rounded callout rectangles with numbered pill badges (`1 / 2 / 3`) and concise label pills placed in whitespace so underlying controls remain legible.
   - Store both raw and annotated captures, strip metadata from exported annotated PNGs, and inspect every annotated image at high resolution before embedding.
5. **Strict Hygiene Redlines**:
   - **Zero Empty Slogans & AI-isms**: Remove buzzwords, marketing spin, and document meta-commentary (such as "seamlessly empowers", "next-gen revolutionary", "world-class synergy", "synergy", "game-changing").
   - **Zero Placeholders**: Eliminate `TBD`, `TODO`, `FIXME`, `XXX`, `Lorem ipsum`, and unresolved open-question stubs before review.
   - **Zero Mock / Stub Leaks**: Never cite `mock data`, `hardcoded demo`, `fake response`, `stub response`, `dummy data`, or local preview query flags (`shot=`, `preview=`, `source=sample`) as live behavior. Explicit prohibitions inside a `Non-Goals` / `Anti-Mock` section are allowed.
   - **Zero Emoji**: Keep headings, tables, bullets, and captions free of Emoji characters.
   - **Zero Secrets & Local Paths**: Never include API keys, tokens, Bearer headers, private keys, credential literals, local user home directories, private RFC1918/CGNAT IPs, or `localhost` URLs.
6. **Markdown & Feishu/Lark Export Parity**:
   - Freeze the published version-history row unless explicitly instructed to bump the version.
   - Keep figure captions strictly sequential (`Figure 1` through `Figure N`) with zero skips or duplicates.
   - Pair every figure with an explicit clickable link whose visible text matches its `href` verbatim.
   - Verify exported document image blocks carry true pixel dimensions (guarding against thumbnail collapse such as `100x100`).

## 2. Deterministic CLI Tools

All scripts are executable (`chmod +x`), fail closed on missing files, directories, symlinks, and `..` path traversal, redact sensitive strings before printing snippets, advertise `--json` in `--help`, and emit valid JSON on stdout.

### 2.1 `scripts/prd_lint.py` (Stdlib-Only PRD Quality Linter)

Scans a Markdown or plain-text PRD file for blocking hygiene defects, missing required sections, character-count caps, and broken local image links.

```bash
# Lint a PRD file with optional extra banned terms and character budget
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/prd-craft/scripts/prd_lint.py" \
  --input /path/to/prd.md \
  --banned "InternalCodename,ConfidentialClient" \
  --max-chars 20000 \
  --json

# Load extra banned terms from a newline-delimited file (# comments ignored)
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/prd-craft/scripts/prd_lint.py" \
  --input /path/to/prd.md \
  --banned-file /path/to/banned_terms.txt \
  --base-dir /path/to/prd_assets \
  --json
```

- **Flags**:
  - `--input <file.md>`: Required path to the PRD Markdown/text file (regular file, no symlinks, no `..`).
  - `--banned <w1,w2>`: Optional comma-separated extra banned terms (`P0`).
  - `--banned-file <file>`: Optional file containing one banned term per line (`P0`).
  - `--max-chars <N>`: Optional maximum character count (`P1` if exceeded).
  - `--max-bytes <N>`: Optional input byte limit (default `10485760`, fail-closed exit `1`).
  - `--base-dir <dir>`: Optional root directory for resolving relative image links (defaults to input parent).
  - `--json`: Emit structured JSON report on stdout.
- **Severity Rules**:
  - **`P0` (Blocking)**: Plaintext secrets (`secret_leak`), local user home paths (`local_path_leak`), private IPs or `localhost` URLs (`private_ip_leak`), mock/stub leaks outside `Non-Goals` or inline negation (`mock_leak`), custom banned terms (`banned_term`), broken/escaping local image links (`broken_image_link`).
  - **`P1` (Blocking)**: Emoji characters (`emoji`), AI-isms / corporate slogans / placeholders (`ai_cliche_slogan`), missing required PRD sections (`missing_required_section`: Goal/Problem, User Flow/Scope, Acceptance Criteria, Non-Goals), `--max-chars` overflow (`max_chars_exceeded`).
  - **`P2` (Advisory)**: Sequential `Figure N` gaps or duplicates (`figure_sequence`), vague untestable qualifiers (`vague_bound`), non-example email addresses (`non_example_email`), mismatched explicit URL link text (`raw_demo_link_mismatch`).
- **JSON Output**: `{ "ok", "input_path", "p0_count", "p1_count", "p2_count", "stats", "findings" }`.
- **Exit Codes**: `0` when `p0_count == 0` and `p1_count == 0`; `1` on any `P0`/`P1` finding or fail-closed input/I/O error.

### 2.2 `scripts/annotate_callout.py` (Clean-Room UI Screenshot Callout Annotator)

Draws crisp red (`#EF4444`) or slate (`#334155`) rounded callout rectangles with numbered pill badges and optional label pills onto UI screenshots for PRDs. Strips image metadata and writes atomically via a temporary file + `os.replace`.

```bash
# Annotate a raw UI screenshot using DOM-measured bounding boxes
uv run --with pillow python3 \
  "${POBBOT_ATOMS_DIR:-.}/core/skills/prd-craft/scripts/annotate_callout.py" \
  --image /path/to/screen_raw.png \
  --boxes /path/to/boxes.json \
  --out /path/to/screen_annotated.png \
  --json

# When Pillow is already installed in the active Python environment
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/prd-craft/scripts/annotate_callout.py" \
  --image /path/to/screen_raw.png \
  --boxes /path/to/boxes.json \
  --out /path/to/screen_annotated.png \
  --palette slate \
  --json
```

- **Box Specification (`boxes.json`)**: JSON array `[...]` or `{"boxes": [...]}` where each object defines:
  - `x`, `y`, `w`, `h`: Required finite numbers inside the PNG bounds (`w > 0`, `h > 0`, `x + w <= width`, `y + h <= height`).
  - `id` or `number`: Optional badge label (defaults to 1-based index).
  - `label`: Optional short callout text rendered beside the pill badge.
  - `color`: Optional `"red"` (`#EF4444`), `"slate"` (`#334155`), `"blue"` (`#1D4ED8`), or `#RRGGBB`.
  - `stroke`: Optional border width (`1..12`, default `3`).
  - `radius`: Optional corner radius (`0..24`, default `6`).
  - `pad`: Optional outer padding clamped to canvas bounds (`0..24`, default `2`).
  - `badge_pos`: Optional `"top-left"`, `"top-right"`, `"bottom-left"`, or `"bottom-right"`.
- **Fallback Behavior**: Validates paths, PNG header dimensions (via stdlib `struct`), and bounding boxes even when `Pillow` is absent. If `Pillow` is unavailable, exits `1` with structured JSON remediation (`uv run --with pillow python3 ...`) and zero unhandled traceback.
- **JSON Output**: `{ "ok", "input_path", "output_path", "image_size", "box_count", "metadata_stripped", "bytes_written", "sha256", "pillow_version", "boxes_rendered" }`.
- **Exit Codes**: `0` on clean atomic export; `1` on invalid path/symlink/traversal, invalid PNG or box bounds, missing `Pillow` dependency, or I/O error.
