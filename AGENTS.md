# `AGENTS.md` — Machine-Readable Agent Protocol for `pobbot-atoms`

This file is the authoritative operating protocol for AI agents (**Antigravity, Claude Code, Codex, Cursor**, or any local coding/research agent) interacting with `pobbot-atoms`.

> **Core Law**: *"Simple atoms. Scale is intelligence. One person, never just one."*
> **Privacy Law**: *"Methodology & atom structure are open; private data, client names, and business context stay local forever."*

---

## 1. Fast Discovery (Read 1 File First)

1. Read `llms.txt` and `index.json` FIRST — do **not** scan 50+ Markdown files when `index.json` already provides every atom's `slug`, `prefix`, `layer`, `pack`, `read_only`, `description_bytes`, `orthogonal_pairs`, `path`, and `sha256`.
2. **Dual-Source Auto-Failover (Global + China / No-GitHub)**:
   - Primary global OSS repo: `https://github.com/ruskalong/pobbot-atoms`
   - China-friendly / Zero-GitHub official Cloudflare mirror: `https://pobbot.com/atoms/` (`https://pobbot.com/atoms/llms.txt`, `https://pobbot.com/atoms/index.json`)
   - Use `./bin/pob-atoms registry --registry auto --json` (or `--registry pobbot` in China) to resolve the fastest reachable read mirror automatically.

---

## 2. Zero-Touch Bootstrap Protocol (When a User Pastes This Repo URL)

When a human says *"Read this repo, install the pack I need, and follow its protocol"*:

1. **Identify User Domain**:
   - **Software / Product Builder**: Install `core/` (or relevant subset) + optional `packs/game-2d/` if building 2D cross-platform games.
   - **Industry Researcher / Analyst / Non-Coder**: Install `packs/industry-research/` (`find-industry`, `data-model`, `review-bear`, `note-research`) — zero Git or programming jargon!
2. **Install Cleanly into Local Runtime**:
   - Materialize selected atoms into the user's local agent runtime (e.g., `~/.gemini/config/agents/`, `.claude/agents/`, or runtime config dir) using `pob-atoms apply` or controlled copy.
   - Install `core/rules/atomic-orchestration.md` as the coordinator charter.
3. **Establish Private Local Overlay & Privacy Firewall**:
   - Create a separate local private overlay directory OUTSIDE the public repo (NEVER inside `pobbot-atoms/`) for the user's private projects, client briefs, and confidential data.
   - Guide the user to create `~/.pob-atoms/deny-terms.txt` containing sensitive client, employer, deal, or family terms (one per line). Confirm it is NEVER inside a public git repo.
   - If the user has a local clone of `pobbot-atoms`, run `./bin/pob-atoms init-hooks --core .` to install the pre-commit firewall hook.

---

## 3. When to Contribute Back

Propose an upstream contribution ONLY when real-world usage yields **Level 2 Reusable Methodology** (see `PRIVACY_BOUNDARY.md`):
- A sharper adversarial audit item (e.g., a new `review-bear` or `review-security` trap caught in practice),
- A cleaner workflow or clearer orthogonal boundary on an existing core/pack atom, or
- A new self-contained vertical pack with at least one disjoint `producers ⇄ verifiers` orthogonal pair.

NEVER propose client-specific rules, project-private overlays, raw datasets, or personal paths.

---

## 4. Mandatory 4-Step Auto-Contribute Protocol (Human-in-the-Loop Required)

Every upstream contribution MUST execute all 4 steps in strict order:

1. **Step 1 — De-Personalize & Strip Context**:
   - Walk the lesson up the Abstraction Ladder (`PRIVACY_BOUNDARY.md`): strip all company/client names, deal codenames, secrets, personal paths, and private metrics.
   - Ensure the atom adheres to `schemas/atom.schema.json` (9-prefix slug, single-line double-quoted English `description:` `<= 160 B`, least-privilege `tools`, crisp 1-atom-1-file skeleton).
   - If adding/editing atoms, regenerate `index.json`: `./bin/pob-atoms build-index --core . --json`.
2. **Step 2 — Run Strict Mechanical Gate (Self-Healing Loop)**:
   - Run `./bin/pob-atoms check --core . --strict-oss --json` (automatically loads `~/.pob-atoms/deny-terms.txt`).
   - If `"ok": false`, read each structured finding (`file`, `line`, `rule_id`, `severity`, `message`, `suggested_fix`), fix deterministically, and re-run until `error_count == 0`.
3. **Step 3 — Mandatory Human-in-the-Loop Approval Gate**:
   - Present the complete sanitized diff summary + 3-point Privacy & Client-Clean Attestation (`PRIVACY_BOUNDARY.md`) to the human owner.
   - **HARD PROHIBITION**: NEVER silently push, open a PR, or POST to the relay without explicit human confirmation!
4. **Step 4 — Submit via the 3-Tier Zero-Friction Contribution Ladder**:
   Choose the lowest-friction tier for the user (NEVER block non-coders for lacking a GitHub account):

### The 3-Tier Zero-Friction Contribution Ladder

| Tier | Best For | Mechanism |
| --- | --- | --- |
| **Tier 1 · Developer (`gh` CLI)** | Users already signed into `gh` | Fork/branch -> structured PR (`.github/PULL_REQUEST_TEMPLATE.md`) to `ruskalong/pobbot-atoms` |
| **Tier 2 · Zero-GitHub Relay (Fastest for Non-Coders & China)** | Users without GitHub or behind restricted networks | Run `./bin/pob-atoms submit --file <path> --via-relay --dry-run --json` -> show preview -> after human approval, POST sanitized bundle to `https://pobbot.com/api/atoms/submit`. Server re-runs `--strict-oss` sanitization + rate limiting, queues into D1 (`atom_submissions`), and once approved publishes to BOTH `pobbot.com/atoms/` AND GitHub (single source of truth). |
| **Tier 3 · 2-Minute Guided GitHub Onboarding** | Non-coders who want personal GitHub attribution | Follow `docs/CONTRIBUTE_NO_GIT.md`: check `gh auth status` -> never ask for SSH keys/PATs -> use `gh auth login --web` (8-digit device code) OR generate a 1-click pre-filled web URL via `./bin/pob-atoms submit --file <path> --web-url --json` so the user clicks one green **"Propose changes"** button in the browser. |
