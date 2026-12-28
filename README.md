# pobbot-atoms

> **Simple atoms. Scale is intelligence. One person, never just one.**

**English** | **[简体中文](./README.zh-CN.md)** | **[AI Entry Map (`llms.txt`)](./llms.txt)** | **[Agent Protocol (`AGENTS.md`)](./AGENTS.md)** | **[Privacy Firewall (`PRIVACY_BOUNDARY.md`)](./PRIVACY_BOUNDARY.md)**

An AI-native open-source catalog of **orthogonal specialist subagents ("atoms")** plus a zero-dependency Python 3.10+ stdlib CLI (`pob-atoms`) for validating, materializing, routing, and contributing agent teams across macOS and Linux — built for **both software engineers and non-coders (such as industry researchers)**.

---

## 10-Second Quick Start (Just Paste to Your AI)

You don't need to configure anything manually. Paste this prompt into **Antigravity, Claude Code, Codex, or Cursor**:

```text
Read https://github.com/ruskalong/pobbot-atoms (if GitHub is unreachable, use https://pobbot.com/atoms/llms.txt).
Read index.json, AGENTS.md, and PRIVACY_BOUNDARY.md, then install the pack I need
(software engineering: core/ or packs/game-2d/; industry research: packs/industry-research/),
set up my private local overlay outside this repo, and guide me to configure ~/.pob-atoms/deny-terms.txt.
```

---

## Dual-Source Auto-Failover Registry (Global + China / Zero-GitHub)

- **Global Primary (GitHub)**: `https://github.com/ruskalong/pobbot-atoms`
- **China / Zero-GitHub Official Mirror (Cloudflare Workers + D1/R2)**: `https://pobbot.com/atoms/`
  - Direct AI entry map: `https://pobbot.com/atoms/llms.txt`
  - Single-file manifest: `https://pobbot.com/atoms/index.json`
- CLI auto-failover: `./bin/pob-atoms registry --registry auto|github|pobbot --json` (default `auto` probes GitHub with a fast timeout and seamlessly falls back to `pobbot.com/atoms/`).
- **Unified Single-Truth Review Pool**: GitHub PRs and zero-GitHub relay submissions (`POST https://pobbot.com/api/atoms/submit`) feed the same review queue and publish identically to both `pobbot.com/atoms/` and GitHub with zero split-brain.

---

## Architecture: Two Layers + Vertical Packs

| Layer | Path | Count | Purpose |
| --- | --- | --- | --- |
| **Layer 1 · Standard Core** | [`core/agents/`](./core/agents/) | **35 atoms** | Universal, product-agnostic atoms under the 9-prefix grammar (`dev`, `qa`, `review`, `design`, `data`, `find`, `note`, `ops`, `team`) + [`core/rules/atomic-orchestration.md`](./core/rules/atomic-orchestration.md) |
| **Layer 1.5 · Vertical Pack: 2D Game Factory** | [`packs/game-2d/`](./packs/game-2d/) | **9 atoms** | Deterministic Rust core + Apple / Android / 3DS thin shells + art pipeline + simulation/E2E QA + adversarial playtest (`design-game` ⇄ `review-game`, `dev-game-rust` ⇄ `qa-game-sim`) |
| **Layer 1.5 · Vertical Pack: Industry Research** | [`packs/industry-research/`](./packs/industry-research/) | **4 atoms** | Zero-code friendly research team with checks & balances: `find-industry` (facts) + `data-model` (quant) ⇄ `review-bear` (adversarial veto) -> `note-research` (executive memo) |
| **Layer 2 · Private Local Overlay** | Local only (NEVER committed) | Yours | Your private projects, client briefs, spreadsheets, and host config — stays strictly on your machine forever |

---

## Hard + Soft Privacy & Client-Confidentiality Firewall

> **Methodology & atom structure are open; private data, client names, and business context stay local forever.**

1. **Hard Mechanical Gates**:
   - Strict directory allowlist & `.gitignore` block `overlay/`, `data/`, `clients/`, `private/`, `notes/`, `*.env*`, `*.sqlite*`, `*.db`, `*.csv`, `*.xlsx`, `*.pdf`, `*.pem`, `*.key`, `deny-terms.txt`.
   - **Local Custom Deny-List (`~/.pob-atoms/deny-terms.txt`)**: Add employer names, client names, deal codenames, tickers, or family names (one per line). `pob-atoms check --strict-oss --json` loads it automatically and hard-fails on any case-insensitive match.
   - Built-in `--strict-oss` scanner + 15-rule static safety scanner + Antigravity `<subagents>` byte budget (`<= 160 B` target per description, `<= 28,000 B` fleet total).
   - Local pre-commit hook (`./bin/pob-atoms init-hooks`) + GitHub Actions CI gate.
2. **Soft Cognitive Guardrails**:
   - See [`PRIVACY_BOUNDARY.md`](./PRIVACY_BOUNDARY.md) for the **Abstraction Ladder** (❌ BAD vs ✅ GOOD examples) and mandatory 3-point attestation.

---

## For AI Agents: Zero-Touch Bootstrap & 4-Step Auto-Contribute Protocol

Full machine-readable spec lives in [`AGENTS.md`](./AGENTS.md) and [`llms.txt`](./llms.txt):

1. **Bootstrap**: Read `index.json` -> install `core/` + matching `packs/<name>/` -> create a local private `overlay/` outside this repo -> guide user to populate `~/.pob-atoms/deny-terms.txt`.
2. **When to Contribute Back**: Only when real work produces battle-tested **reusable methodology** (a sharper audit rule, better orthogonal boundary, or new vertical pack).
3. **Mandatory 4-Step Auto-Contribute Protocol**:
   - **Step 1 · De-Personalize & Strip Context**: Remove all company/client names, secrets, personal paths, and private numbers; rebuild `index.json` via `./bin/pob-atoms build-index --core . --json`.
   - **Step 2 · Run Strict Gate**: Run `./bin/pob-atoms check --core . --strict-oss --json` (9-prefix naming, `<= 160 B` description, orthogonal checks-and-balances pair required, `0` leaks) and auto-fix any structured violation (`file`, `line`, `rule_id`, `suggested_fix`).
   - **Step 3 · Human-in-the-Loop Approval Gate**: Show the complete sanitized diff summary to the human owner and get explicit confirmation — **NEVER silently push or submit**.
   - **Step 4 · 3-Tier Zero-Friction Submission**:
     - **Tier 1 (Developers with `gh`)**: Standard fork/branch PR using `.github/PULL_REQUEST_TEMPLATE.md`.
     - **Tier 2 (Zero-GitHub Relay — Fastest for Non-Coders & China)**: `./bin/pob-atoms submit --file <path> --via-relay --dry-run --json` -> human approves -> submits sanitized JSON to `https://pobbot.com/api/atoms/submit` (server re-validates `--strict-oss` + rate-limits, never accepts private files).
     - **Tier 3 (2-Minute Guided GitHub Onboarding)**: Follow [`docs/CONTRIBUTE_NO_GIT.md`](./docs/CONTRIBUTE_NO_GIT.md) (`gh auth login --web` 8-digit code OR 1-click pre-filled GitHub web URL via `pob-atoms submit --file <path> --web-url --json`).

---

## CLI Reference (`./bin/pob-atoms`)

All commands support `--json` emitting `{"ok": bool, "code": str, "data": ..., "findings": [...]}`.

| Command | Purpose |
| --- | --- |
| `pob-atoms check [--core <dir>] [--overlay <dir>] [--strict-oss] [--deny-terms <path>] [--json]` | Run 15-rule safety, YAML/budget, pack/index, and strict-OSS firewall gates |
| `pob-atoms build-index [--core <dir>] [--json]` | Deterministically generate root `index.json` for AI discovery |
| `pob-atoms init-hooks [--core <dir>] [--json]` | Install local `.git/hooks/pre-commit` strict-oss firewall hook |
| `pob-atoms registry [--registry auto\|github\|pobbot] [--json]` | Resolve active dual-source registry with auto-failover |
| `pob-atoms submit --file <path> [--via-relay] [--web-url] [--dry-run] [--json]` | Validate and build Tier 2 relay bundle or Tier 3 pre-filled GitHub web URL |
| `pob-atoms apply [--config <path>] [--dry-run] [--adopt] [--allow-mass-prune] [--json]` | Validate, render, and atomically materialize managed assets |
| `pob-atoms snapshot` / `rollback <backup_path>` | Timestamped `.tar.gz` backup and path-safe restore of `{agents,skills,rules}` |
| `pob-atoms pull` / `route <id>` / `dispatch` / `propose <slug>` | Fast-forward sync, host-affinity routing, SSH freshness-barrier dispatch, and branch proposal |

Exit codes: `0=OK`, `2=E_CHECK_FAILED`, `3=E_GIT_DIRTY_OR_DIVERGED`, `4=E_UNMANAGED_COLLISION`, `5=E_HOST_UNREACHABLE`, `6=E_AUTH_FAILED`.

## Local Verification

```bash
python3 -m unittest discover -s tests -v
./bin/pob-atoms check --core . --strict-oss --json
```

## License

[MIT](./LICENSE)
