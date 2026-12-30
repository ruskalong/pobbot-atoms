# Changelog

All notable changes to **[PobBot Subagents](https://github.com/ruskalong/pobbot-subagents)** (`pobbot-subagents`; legacy alias: `pobbot-atoms`) are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), grouped chronologically by release date.

Quick links: [Official Website](https://pobbot.com) &middot; [Subagents Directory](https://pobbot.com/subagents/) &middot; [Documentation](https://pobbot.com/docs/) &middot; [README](./README.md)

---

## [2026-12-31]

Current public fleet snapshot (verified from `index.json`): **69 public subagents** (`53` Core + `16` Pack across `2` packs) and **29 Core skills on disk** (`28` registered in `core/manifest.json`; `34` files under `core/skills/**/scripts/`: `32` `.py`, `1` `.sh`, and `1` `slides_tokens.json`, plus `2` hook templates under `core/skills/harness-guard-kit/templates/`), Antigravity index footprint **`11,749 / 28,000 B`** (`max description_bytes = 160 B`, `dev-game-rust`).

### Added — Anti-Snowball & Code-Bloat Guardrails

- `harness-guard-kit` (`scripts/subagent_guard.py`, `scripts/context_watermark.py`, `templates/antigravity-hooks.json`, `templates/claude-code-hooks.json`) — Zero-dependency, fail-open cross-host lifecycle hook kit enforcing short-lived subagent limits (`35` turns / `180,000` prompt cutoff) and debounced context watermark reminders (`220,000` warn / `350,000` high with automatic reset below `120,000` after compaction). All four reviewed files are SHA-256 pinned in `atoms.manifest.json` under `reviewed_safety_exceptions`.
- `token-harness-audit` (`scripts/analyze_session_tokens.py`, `scripts/daily_token_report.py`) — Deterministic single-session token, cache-cliff, subagent-tree, dispatch-trace, and harness-waste auditor paired with a cross-host daily token rollup CLI (`auto|antigravity|claude|codex|pobbot`) featuring exact per-host accounting invariants, anti-`sender=` recursive subagent deduplication, timezone-offset filtering, low-cache warnings, and JSON/Markdown output.
- `code-bloat-scan` (`v1.1.0`) — Added `.html`, `.css`, `.mjs`, and `.cjs` scanning, inline `<script>`/`<style>` monolith diagnostics (`--max-inline-script-lines`, `--max-inline-style-lines`, default `150`, ignoring `src=` and JSON/importmap blocks), zero-growth JSON ratchet baselines (`--baseline` / `--write-baseline`), `--git-diff-only` pre-commit mode, `.wrangler` default ignore, security hardening (O(N) regex, symlink and null-byte fail-closed checks, atomic baseline writes), and relocated unit tests in `tests/test_skill_code_bloat_scan.py`.

### Added — New Orthogonal Core Agents (`+3`, `50 -> 53`, total `66 -> 69`)

- `data-token` — Strictly read-only session token, cache, and harness auditor. Runs deterministic JSONL scripts to diagnose token waste, cache drops, and intent alignment without edits.
- `review-runtime` — Strictly read-only runtime reliability and leak gatekeeper. Audits spawn/orphan storms, FD/memory leaks, retry loops, and process/swap snapshot diffs without edits.
- `review-trace` — Strictly read-only milestone trace and dispatch reviewer. Runs JSONL dispatch scripts to audit subagent routing, parallelism, duplicates, and split signals without edits.

### Added — Accompanying Core Skills (`+3`, total `+5` vs `HEAD`: `24 -> 29` on disk)

- `runtime-guard-audit` (`scripts/audit_runtime_guard.py`) — Deterministic static anti-pattern scan (Rust/TS-JS/Python/Go), sanitized live process/swap snapshot, and threshold-based diff CLI with `--json`.
- `telemetry-schema-kit` (`scripts/audit_telemetry_schema.py`) — Read-only telemetry schema validator and JS/TS code-to-schema parity auditor (`--json`) enforcing zero PII, zero cookies, actionable triggers, and leak checks.
- `video-qc-kit` (`scripts/video_qc.py`) — Fast deterministic `ffmpeg`/`ffprobe` video QC CLI (`--json`) implementing a two-stage coarse-to-fine workflow (`inspect` contact sheet + EBU R128 loudness/cut checks, then targeted `zoom-frames` and `slice-audio`).

### Changed — Fleet Audit, i18n SSOT, Agents & Test Coverage

- `agent-fleet-audit` (`scripts/audit_agent_fleet.py`) — Added `--public-i18n` and `--private-i18n` flags to enforce 100% dual-layer `subagents-i18n.json` (`zh.title` & `en.title`) coverage.
- `core/i18n/subagents-i18n.json` — Expanded bilingual catalog entries for the new Core agents and skill bindings.
- Updated Core agent specifications:
  - `design-money` — Added Gate 0 Strategy-First Telemetry Charter backed by `telemetry-schema-kit`.
  - `qa-admin` — Added read-only `telemetry-schema-kit` `check-parity` leak gate.
  - `ops-video` & `review-video` — Adopted `video-qc-kit` two-stage coarse-to-fine QC protocol to replace ad-hoc full-resolution frame loops.
  - `review-ui` — Standardized Web and Desktop visual/geometry audits on the tri-layer evidence rule with `agent-browser` / `agent-desktop`.
  - `team-build` — Required dual-layer `subagents-i18n.json` SSOT registration and `audit_agent_fleet.py` parity check when onboarding agents.
  - `team-lead` — Tightened wording and preserved parallel isolation and independent verification boundaries.
- Tests & CI discovery — Added `tests/test_skill_code_bloat_scan.py`, `tests/test_skill_harness_guard_kit.py`, and `tests/test_skill_token_harness_audit.py` plus expanded `tests/test_skill_scripts_wave2.py` (automatically discovered by the existing `tests/test_skill_*.py` glob in `.github/workflows/ci.yml`).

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
