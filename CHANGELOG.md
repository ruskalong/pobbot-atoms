# Changelog

All notable changes to **[PobBot Subagents](https://github.com/ruskalong/pobbot-subagents)** (`pobbot-subagents`; legacy alias: `pobbot-atoms`) are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), grouped chronologically by release date.

Quick links: [Official Website](https://pobbot.com) &middot; [Subagents Directory](https://pobbot.com/subagents/) &middot; [Documentation](https://pobbot.com/docs/) &middot; [README](./README.md)

---

## [2026-12-30]

Current public fleet snapshot (verified from `index.json`): **66 public subagents** (`50` Core + `16` Pack across `2` packs) and **24 `--json` Core skills** (`27` files under `core/skills/**/scripts/`: 26 executable scripts + 1 `slides_tokens.json`), Antigravity index footprint **`11,254 / 28,000 B`** (`max description_bytes = 160 B`).

### Added — New Orthogonal Agents (`+6`, `60 -> 66`)

- **Core (`+3`, `47 -> 50`)**
  - `review-idea` — Strictly read-only 0-to-1 product feasibility auditor. Stress-tests willingness to pay, competitors, bottlenecks, redlines, and unit economics into a `GO / PIVOT / NO-GO` memo.
  - `design-brand` — Read-only brand marketing-page art director. Upgrades visual clarity, typographic tension, and anti-template craft via specs without editing production code.
  - `design-code` — Strictly read-only Pre-Dev Agent-Native code architect. Designs module DAGs, parallel write slices, semantic comment templates, and self-contained unit-test seams before concurrent coding begins.
- **`packs/game-2d` (`+3`, `9 -> 12`)**
  - `dev-game-web` — Web & Tauri v2 2D game systems engineer. Owns pure-TS `src/sim/**`, routing, zero-cookie telemetry, HUD, `PlatformBridge`, and `<250 KB` gzipped Vite builds.
  - `dev-game-pixel` — Hi-Bit Canvas 2D pixel craft & reusable component engineer. Owns `src/render/**` sprites, declarative `layers.ts`, palettes, and OG/touch icons.
  - `dev-game-audio` — Web Audio & cozy game foley sound engineer. Owns offline `src/audio/**` and `public/sfx/**` with anti-click envelopes, `-16 LUFS` CC0 loudness compliance, and iOS/WeChat unlock.

### Added — New `--json` Core Skills (`+6`, `18 -> 24`)

- `timeline-memory` (`scripts/memory_log.py`) — Pluggable, local-only pure-Markdown timeline dev-log memory CLI with pinned rules, strict `NO_OP` writes, monthly archive rollover, secret blocking, and JSONL pre-filtering. Default-off and excluded from host sync and OSS promotion.
- `tdd-coverage-gate` (`scripts/measure_coverage.py`) — Spec-first 4-phase TDD workflow and cross-language `>=85%` automated coverage gate CLI for all `dev-*` agents.
- `game-pixel-kit` (`scripts/pixel_audit.py`) — Deterministic 2D/pixel visual quality CLI for WCAG contrast ratios, declarative render layer order, and OG/icon export.
- `game-audio-kit` (`scripts/audio_audit.py`) — Web Audio anti-click, range-trap, node-leak, and CDN URL linter plus two-pass `ffmpeg` `-16 LUFS` loudness normalizer.
- `game-web-qa-kit` (`scripts/web_visual_qa.py`) — Static SPA preflight (OG meta, hygiene, `<250 KB` gzip budget) and headless Chromium multi-viewport visual QA CLI.
- `site-freshness-audit` (`scripts/audit_site_freshness.py`) — Stdlib-only, read-only multi-site drift scanner auditing retired terms, stale versions/counts, missing cross-site links, meta tags, and optional live URLs.

### Changed — Upgraded Agents & Sync Isolation

- **Mandatory 4-Phase Spec-Driven TDD + `>=85%` Coverage Gate**: Rolled out across all 9 public `dev-*` builders (`dev-tool` and all 8 `dev-game-*` agents): **Spec-First -> TDD Red -> Minimal Green -> `>=85%` Coverage Gate**.
- `review-ui` — Added Hi-Bit Web Canvas & multi-viewport SPA verification (`game-web-qa-kit` and `game-pixel-kit` checks for static meta, runtime console/MIME zero-errors, pill-height jitter, WCAG contrast, and declarative Z-order).
- `review-truth` — Added Mode B read-only Multi-Site Freshness Sync powered by `site-freshness-audit` (registry-driven, zero hardcoded domains, `read_only: true`).
- `note-vault` — Added the **Verbatim-User-Intent Rule** for dev/work logs and timeline memory entries so concrete user requirements, edge cases, and follow-up hooks are preserved verbatim rather than over-compressed.
- `review-code` — Scoped explicitly to Post-Dev bloat, cohesion, missing Agent semantic anchors, and unit-test isolation regression audits (paired with Pre-Dev `design-code`).
- `design-arch`, `design-web-ia`, `team-lead` — Added handoff hooks for the `design-code` Pre-Dev gate and `design-brand` art direction.
- `pob_atoms/sync.py` — Added `memory.md` and `memory-archive` to `SKIP_NAMES` so local dev-log memory never leaks into host sync or upstream OSS promotion.

### Earlier [2026-12-30] Commits on `main`

- **`2ea0a0f` — CI & OSS Hardening**: Added pinned OSS CI gate, toolbelt audit, skill unit tests, and Dependabot configuration (`.github/workflows/ci.yml`, `.github/dependabot.yml`).
- **`808a4a4` — Core Expansion (`60` Subagents, `18` Skills)**: Added `design-prd`, `note-vault`, and `ops-mac` (`47` Core) alongside `prd-craft`, `markdown-vault-hygiene`, and `macos-hygiene-audit` skills and i18n catalog v4.
- **`49e37df` — Rename & 3-Way Host Sync Protocol**: Renamed repository to `pobbot-subagents` (keeping `pob-atoms` alias), shipped zero-dependency Git-style 3-way sync engine (`pob_atoms/sync.py`, `./bin/pob-subagents`), added `slides-craft` (`15` skills), `core/i18n/subagents-i18n.json`, refreshed hero/sync diagrams, and bilingual READMEs.
- **`e0ff584` — English Body Unification & Skill Bindings**: Unified agent bodies to English, introduced `skill_bindings` in `index.json`, and added `dev-tool`, `ops-ci`, `review-scope` plus 4 core skills (`agent-self-evolution`, `jsonl-session-forensics`, `product-boundary-audit`, `tactile-paper-lint`).

---

## [2026-12-29]

- **`b99e537` — Code Bloat Gate & First 10 Zero-PII Skills**: Promoted `review-code` and shipped 10 deterministic skill scripts: `agent-fleet-audit`, `cf-d1-safe`, `claims-vs-code`, `cleanroom-security`, `code-bloat-scan`, `i18n-parity-audit`, `ios-device-ship`, `ios-store-gate`, `ios-visual-matrix`, and `pii-redact-scan`.

---

## [2026-12-28]

- **`0fc1c74` — Core English Standardization & Pair Additions (`40` Core / `53` Total)**: Standardized core agent bodies to English and added `review-truth`, `team-lead`, `note-slides`, and `review-slides`.
- **`30e5a91` — Why-First Bilingual READMEs & Visuals**: Rewrote `README.md` and `README.zh-CN.md` around the 5-beat narrative arc, added initial architectural diagrams, and introduced `note-readme`.
- **`a9503f2` — Zero-CLI Install & Research Parity**: Documented zero-CLI agent installation, email OTP auth/submit contract, and China/HKEX parity in `packs/industry-research`.
- **`1a26bd1` — Initial Release**: Published `pobbot-atoms` with `35` Core subagents, `game-2d` (`9` agents) and `industry-research` (`4` agents) packs, JSON schemas, `AGENTS.md`, `PRIVACY_BOUNDARY.md`, `llms.txt`, and stdlib Python CLI.
