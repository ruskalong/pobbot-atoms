---
name: slides-craft
description: "Vendor-neutral executive slide deck craft & Gate A-D quality CLI (PPTX + Feishu XML preflight, 16:9 builder, read-only auditor) with --json output."
---

# slides-craft

Vendor-neutral, zero-dependency Public Core skill and deterministic `--json` CLI toolbelt for authoring, preflighting, and independently auditing executive slide decks across **standard OOXML `.pptx`** and **Feishu/Lark Slides XML**, with pluggable design tokens (`--tokens <custom.json>`).

- **Layer**: Public Core (`core/skills/slides-craft/`): product-agnostic, pure English, zero personal paths, zero internal company or brand bindings.
- **Pitfall Class**: `visual` (Geometric, Visual, Typography & Coverage Invariants).
- **Orthogonal Role Split**:
  - **Author / Producer (`note-slides`)**: Uses `slides_build_pptx.py` and `slides_preflight.py` to scaffold 16:9 decks and catch defects before handoff.
  - **Independent Auditor (`review-slides`)**: Strictly read-only; runs `slides_audit.py` across Gate A-D and performs 100% HD slide-by-slide visual inspection with zero sampling.

## 1. Executive Deck Craft Discipline

1. **Pyramid Conclusion-First Headlines**: Every content slide leads with a single scannable takeaway (context + conclusion), never a vague label.
2. **16:9 Widescreen Grid & Geometry**: Standard `13.333 in x 7.5 in` (`960 x 540 pt`) canvas with disciplined margins, flat neutral cards (`border-radius <= 4px`, `presetHandlers <= 4`, SVG `rx <= 4`), restrained `1px` neutral hairlines, and zero rainbow borders or pill-badge clutter.
3. **Typography Floors**:
   - Primary body text: `>= 12.0pt` (`min_primary_pt`).
   - Standard body / table text: `>= 10.5pt` (`min_body_pt`; violations are `P1`).
   - Absolute hard floor: `>= 9.5pt` (`hard_min_pt`; anything `< 9.5pt` is a blocking `P0`).
4. **CJK Orphan-Line Guard**: Rejects `<= 2`-character CJK orphan lines dangling at the end of a wrapped or line-broken text block (`P1`).
5. **2x Retina Transparent Assets**: Export charts and diagrams at `>= 2x` resolution (`>= 800px` wide, `>= 144 DPI` when metadata is present) as **RGBA PNGs with transparent corners** so embedded visuals never show white-seam boxes on tinted cards, keeping aspect-ratio drift `<= 1%`.
6. **Strict Hygiene Redlines (`P0`)**:
   - Zero Emoji characters anywhere in slides, notes, or chart sources.
   - Zero placeholder strings (`TODO`, `TBD`, `FIXME`, `Lorem ipsum`, template click-to-add prompts).
   - Zero `setting.svg` silent icon fallbacks (and warn/flag known fallback-prone icon names).
   - Zero banned or confidential terms supplied via `--banned` or `--banned-file`.
7. **100% HD Coverage Lock (Zero Sampling)**: Gate A enforces `exported_shot_count == slide_count` (`M == N`). Missing slide screenshots are an automatic `P0` failure.

## 2. Pluggable Design Tokens (`scripts/slides_tokens.json`)

All three CLIs load `scripts/slides_tokens.json` by default and accept `--tokens <custom.json>` to swap in any brand or project palette without modifying Public Core code.

Default clean-room executive palette (`ExecutiveSlateBlue`):

| Semantic Token | Hex | Typical Usage |
| --- | --- | --- |
| `deep_ink` | `#111827` | Slide titles, primary headings, hero figures |
| `primary_accent` | `#1D4ED8` | Primary highlights, key chart series, accent bars |
| `secondary_accent` | `#0284C7` | Secondary series, connectors, complementary callouts |
| `paper` | `#FFFFFF` | Primary slide background |
| `soft_canvas` | `#F4F6F9` | Borderless flat content cards |
| `accent_tint` | `#EFF6FF` | Highlighted takeaway panels |
| `muted_ink` | `#525B6B` | Secondary copy, captions, page numbers |
| `hairline` | `#DCE2EA` | Subtle `1px` dividers and table borders |
| `warning` | `#B45309` | Cautious risk callout (restrained) |
| `danger` | `#B91C1C` | Critical threshold marker (restrained) |

## 3. Deterministic CLI Tools

All scripts are executable (`chmod +x`), pure Python 3 stdlib by default, fail-closed on missing files/symlinks/path traversal/Zip-Slip, redact secrets in output snippets, and emit structured JSON with `--json`.

### 3.1 `scripts/slides_preflight.py` (Author Preflight — `note-slides`)

Inspects `.pptx` decks (via pure-stdlib `zipfile` + OOXML XML parsing, no `python-pptx` required), Feishu/Lark Slides XML files/directories, and chart/image `--assets` directories.

```bash
# Preflight a standard .pptx deck with custom banned terms and PNG assets
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/slides-craft/scripts/slides_preflight.py" \
  --pptx /path/to/deck.pptx \
  --assets /path/to/charts \
  --tokens "${POBBOT_ATOMS_DIR:-.}/core/skills/slides-craft/scripts/slides_tokens.json" \
  --banned "ConfidentialProject,InternalCodename" \
  --json

# Preflight Feishu/Lark Slides XML export
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/slides-craft/scripts/slides_preflight.py" \
  --xml /path/to/slides.xml \
  --banned-file /path/to/banned.txt \
  --json
```

- **Key Checks**: Zero Emoji (`P0`), zero banned terms (`P0`), zero `setting.svg` icon fallbacks (`P0`), known fallback icon names (`P1`), placeholders (`P0`), font-size floors (`< 9.5pt` `P0`, `< 10.5pt` `P1`), `<= 2`-char CJK orphan lines (`P1`), page-number continuity (`P1`), geometry limits (`presetHandlers`, `border-radius`, SVG `rx`), PNG resolution & RGBA transparent corner white-seam checks (`P1`).
- **Exit Codes**: `0` when `p0_count == 0` and `p1_count == 0`; `1` on any `P0`/`P1` finding or invalid/fail-closed input.

### 3.2 `scripts/slides_build_pptx.py` (16:9 Deck Builder — `note-slides`)

Builds clean 16:9 executive `.pptx` decks from a declarative JSON specification (`--spec`) and design tokens (`--tokens`). Supports six layouts: `cover`, `section`, `metrics`, `two_column`, `visual_insight`, and `summary`.

```bash
# Build a 16:9 .pptx deck (auto-selects python-pptx when installed, or built-in stdlib OOXML engine)
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/slides-craft/scripts/slides_build_pptx.py" \
  --spec /path/to/deck_spec.json \
  --out /path/to/executive_deck.pptx \
  --tokens "${POBBOT_ATOMS_DIR:-.}/core/skills/slides-craft/scripts/slides_tokens.json" \
  --json

# Force python-pptx backend via uv when richer PowerPoint styling is desired
uv run --with python-pptx python3 \
  "${POBBOT_ATOMS_DIR:-.}/core/skills/slides-craft/scripts/slides_build_pptx.py" \
  --spec /path/to/deck_spec.json --out /path/to/executive_deck.pptx --engine python-pptx --json
```

- **Pre-Build Guards**: Rejects Emoji, placeholder text, `setting.svg`, fonts `< hard_min_pt`, symlinks, and missing image references before writing atomically.
- **JSON Payload**: `{ "ok", "engine", "theme", "output_path", "slide_count", "sha256", "bytes_written", "warnings" }`.
- **Exit Codes**: `0` on clean build; `1` on spec validation failure, missing dependency (with actionable remediation when `--engine python-pptx` is forced), or I/O error.

### 3.3 `scripts/slides_audit.py` (Strictly Read-Only Gate A-D Auditor — `review-slides`)

Independent read-only Gate A-D auditor (`mutations: 0`, `read_only: true`).

```bash
# Full Gate A-D audit on a .pptx deck with 100% HD screenshots and optional facts baseline
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/slides-craft/scripts/slides_audit.py" \
  --pptx /path/to/deck.pptx \
  --shots /path/to/exported_shots \
  --assets /path/to/charts \
  --facts /path/to/facts.json \
  --banned "ConfidentialProject" \
  --json

# Gate A-D audit on Feishu/Lark Slides XML with mandatory screenshot coverage
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/slides-craft/scripts/slides_audit.py" \
  --xml /path/to/slides.xml \
  --shots /path/to/exported_shots \
  --require-shots \
  --json
```

- **Gate A (Coverage & Structure)**: Slide count `N`, screenshot count `M`, strict `M == N` lock (`P0` if missing pages), HD screenshot resolution check, page-number continuity, empty-slide guard.
- **Gate B (Redlines & Typography)**: Banned terms (`P0`), Emoji (`P0`), `setting.svg` (`P0`), placeholders (`P0`), font floors (`P0`/`P1`), `<= 2`-char CJK orphan lines (`P1`), optional `--facts` verification.
- **Gate C (Visual Tokens & Assets)**: Off-palette raw colors vs `--tokens`, geometry bounds, PNG resolution and RGBA corner white-seam scan.
- **Gate D (Verdict Synthesis)**: Deterministic `verdict: "PASS" | "REVISE"`, `counts: { "p0", "p1", "p2" }`, per-slide defect table (`findings[]`), `read_only: true`, `mutations: 0`.
- **Exit Codes**: `0` on `PASS`; `1` on `REVISE` or fail-closed input error.
