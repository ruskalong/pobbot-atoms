# `AGENTS.md` — Machine-Readable Agent Protocol for `pobbot-atoms`

This file is the authoritative operating protocol for AI agents (**Antigravity, Claude Code, Codex, Cursor**, or any local coding/research agent) interacting with `pobbot-atoms`.

> **Core Law**: *"Simple atoms. Scale is intelligence. One person, never just one."*
> **Privacy Law**: *"Methodology & atom structure are open; private data, client names, and business context stay local forever."*

---

## 1. Fast Discovery (Read 1 File First)

1. Read `llms.txt` and `index.json` FIRST — do **not** scan 50+ Markdown files when `index.json` already provides every atom's `slug`, `prefix`, `layer`, `pack`, `read_only`, `description`, `description_bytes`, `orthogonal_pairs`, `path`, and `sha256`.
2. **Dual-Source Auto-Failover (Global + China / Zero-GitHub)**:
   - Primary global OSS repo: `https://github.com/ruskalong/pobbot-atoms`
   - China-friendly / Zero-GitHub official Cloudflare mirror: `https://pobbot.com/atoms/` (`https://pobbot.com/atoms/llms.txt`, `https://pobbot.com/atoms/index.json`, raw files at `https://pobbot.com/atoms/<path>`).
   - **User-Agent Requirement**: Always pass an explicit custom User-Agent (e.g., `-A "pob-atoms-agent/1.0"` in `curl` or `User-Agent: pob-atoms-agent/1.0` in HTTP clients) when fetching from `pobbot.com` to avoid generic headless-bot blocks.
   - If the optional CLI is cloned locally, use `./bin/pob-atoms registry --registry auto --json` (or `--registry pobbot` in China).

---

## 2. Zero-Touch Bootstrap Protocol (Works With or Without CLI / Git / GitHub)

When a human says *"Read this repo, install the pack I need, and follow its protocol"*:

1. **Identify User Domain**:
   - **Software / Product Builder**: Install `core/` (or relevant subset) + optional `packs/game-2d/` if building 2D cross-platform games.
   - **Industry Researcher / Analyst / Non-Coder**: Install `packs/industry-research/` (`find-industry`, `data-model`, `review-bear`, `note-research`) — zero Git or programming jargon!
2. **Zero-CLI `curl` Fallback Install (Fastest for China / Non-Coders / No-Git Environments)**:
   - Target runtime paths:
     - **Antigravity**: `~/.gemini/config/agents/` and `~/.gemini/config/rules/`
     - **Claude Code**: `.claude/agents/`
     - **Cursor**: `.cursor/rules/`
   - Example: Installing `packs/industry-research/` directly from `https://pobbot.com/atoms/` with SHA-256 verification and zero git/CLI:
     ```bash
     BASE="https://pobbot.com/atoms"
     UA="pob-atoms-agent/1.0"
     AGENTS_DIR="${AGENTS_DIR:-$HOME/.gemini/config/agents}"
     RULES_DIR="${RULES_DIR:-$HOME/.gemini/config/rules}"
     mkdir -p "$AGENTS_DIR" "$RULES_DIR" "$HOME/.pob-atoms"

     # 1. Fetch index.json (contains canonical sha256 hashes for verification)
     curl -fsSL -A "$UA" "$BASE/index.json" -o /tmp/pob-atoms-index.json

     # 2. Download coordinator charter + pack agents
     curl -fsSL -A "$UA" "$BASE/core/rules/atomic-orchestration.md" -o "$RULES_DIR/atomic-orchestration.md"
     for slug in find-industry data-model review-bear note-research; do
       curl -fsSL -A "$UA" "$BASE/packs/industry-research/agents/${slug}.md" -o "$AGENTS_DIR/${slug}.md"
     done

     # 3. Verify downloaded SHA-256 against index.json (Python 3 stdlib)
     python3 - "$AGENTS_DIR" /tmp/pob-atoms-index.json <<'PY'
     import hashlib, json, sys
     from pathlib import Path
     agents_dir, idx_path = Path(sys.argv[1]), Path(sys.argv[2])
     expected = {a["slug"]: a["sha256"] for a in json.loads(idx_path.read_text())["atoms"]}
     for slug in ("find-industry", "data-model", "review-bear", "note-research"):
         actual = hashlib.sha256((agents_dir / f"{slug}.md").read_bytes()).hexdigest()
         assert actual == expected[slug], f"SHA-256 mismatch for {slug}: {actual} != {expected[slug]}"
     print("All 4 industry-research atoms verified against index.json SHA-256.")
     PY
     rm -f /tmp/pob-atoms-index.json

     # 4. Initialize private local deny-list with strict 0600 permissions (NEVER commit to git)
     touch "$HOME/.pob-atoms/deny-terms.txt"
     chmod 600 "$HOME/.pob-atoms/deny-terms.txt"
     ```
3. **Establish Private Local Overlay & Privacy Firewall**:
   - Create a separate private local folder OUTSIDE any public repo for the user's private projects, client briefs, spreadsheets, and finished memos.
   - Guide the user to add employer names, client names, deal codenames, or personal terms to `~/.pob-atoms/deny-terms.txt` (`chmod 600`, one term per line).
   - If the user has a local git clone of `pobbot-atoms`, run `./bin/pob-atoms init-hooks --core .` to install the staged-index pre-commit firewall hook.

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
   - If working in a local clone, regenerate `index.json`: `./bin/pob-atoms build-index --core . --json`.
2. **Step 2 — Run Strict Mechanical Gate (Self-Healing Loop)**:
   - With CLI: run `./bin/pob-atoms check --core . --strict-oss --json` (automatically loads `~/.pob-atoms/deny-terms.txt`). Fix every structured violation (`file`, `line`, `rule_id`, `severity`, `message`, `suggested_fix`) until `error_count == 0`.
   - Without CLI (Zero-CLI Relay): locally scan all proposed files and metadata against `~/.pob-atoms/deny-terms.txt`, personal paths, private IPs, emails, phones, and secret prefixes before presenting to the human, and rely on the server-side `HTTP 422 findings[]` self-healing loop below as a second mechanical gate.
3. **Step 3 — Mandatory Human-in-the-Loop Approval Gate**:
   - Present the complete sanitized diff summary + 3-point Privacy & Client-Clean Attestation (`PRIVACY_BOUNDARY.md`) to the human owner.
   - **HARD PROHIBITION**: NEVER silently push, open a PR, or POST to the relay without explicit human confirmation!
4. **Step 4 — Submit via the 3-Tier Zero-Friction Contribution Ladder**:
   Choose the lowest-friction tier for the user (NEVER block non-coders for lacking a GitHub account):

### The 3-Tier Zero-Friction Contribution Ladder

| Tier | Best For | Mechanism |
| --- | --- | --- |
| **Tier 1 · Developer (`gh` CLI)** | Users already signed into `gh` | Fork/branch -> structured PR (`.github/PULL_REQUEST_TEMPLATE.md`) to `ruskalong/pobbot-atoms` |
| **Tier 2 · Zero-GitHub Relay (Fastest for Non-Coders & China)** | Users without GitHub or behind restricted networks | Use the Machine-Readable Relay API below (or `./bin/pob-atoms submit --file <path> --via-relay --dry-run --json`) -> human confirms -> `POST https://pobbot.com/api/atoms/submit` |
| **Tier 3 · 2-Minute Guided GitHub Onboarding** | Non-coders who want personal GitHub attribution | Follow `docs/CONTRIBUTE_NO_GIT.md`: `gh auth login --web` (8-digit browser code) OR 1-click pre-filled web URL (`./bin/pob-atoms submit --file <path> --web-url --json`) |

---

## 5. Machine-Readable Zero-GitHub Auth & Relay API Contract (Tier 2)

Any AI agent with `curl` or HTTP access (NO Git, NO GitHub, NO CLI required) can authenticate a contributor by email and submit sanitized contributions directly to the single-source-of-truth review queue. Always include `-A "pob-atoms-agent/1.0"` (or equivalent custom `User-Agent`).

### 5.1 Optional Account Auth (Passwordless Email OTP -> Reusable Personal Token)

1. **Check existing local token** (`~/.pob-atoms/token`, if present):
   ```bash
   curl -fsSL -A "pob-atoms-agent/1.0" \
     -H "Authorization: Bearer $(cat "$HOME/.pob-atoms/token")" \
     https://pobbot.com/api/auth/me
   ```
2. **Request 6-digit email verification code** (if unauthenticated and user wants verified attribution):
   ```bash
   curl -fsSL -A "pob-atoms-agent/1.0" -X POST \
     -H "Content-Type: application/json" \
     -d '{"email": "<user-email>"}' \
     https://pobbot.com/api/auth/request-code
   ```
   **PAUSE** and ask the human user to paste the 6-digit code from their inbox.
3. **Verify code & issue token** (`issue_token: true`):
   ```bash
   curl -fsSL -A "pob-atoms-agent/1.0" -X POST \
     -H "Content-Type: application/json" \
     -d '{"email": "<user-email>", "code": "123456", "issue_token": true, "token_name": "local-ai"}' \
     https://pobbot.com/api/auth/verify
   ```
   - Save ONLY the returned `token` (`pob_...`) strictly to `~/.pob-atoms/token` with `chmod 600 ~/.pob-atoms/token`.
   - **HARD SECURITY RULE**: NEVER commit `~/.pob-atoms/token` to git, NEVER embed it inside any atom file, and NEVER echo the raw token in public logs or chat summaries.

### 5.2 Submit Sanitized Contribution Bundle (`POST https://pobbot.com/api/atoms/submit`)

Only invoke AFTER completing Steps 1–3 (full sanitization + explicit human confirmation). Include `Authorization: Bearer <pob_token>` when `~/.pob-atoms/token` exists (optional if submitting anonymously with a handle).

**Exact JSON Request Schema**:
```json
{
  "schema_version": 1,
  "contributor_handle": "your-handle",
  "title": "Short sanitized change summary",
  "rationale": "Generic methodology improvement rationale",
  "orthogonal_counterpart": "review-bear",
  "files": [
    {
      "path": "packs/industry-research/agents/review-bear.md",
      "sha256": "<64-hex-sha256-of-content>",
      "content": "---\nname: review-bear\n..."
    }
  ],
  "attestation": {
    "no_secrets": true,
    "no_client_data": true,
    "mit_license": true
  }
}
```

**Self-Healing Error Loop (`HTTP 422`)**:
- If the relay returns `HTTP 422` with `{"ok": false, "findings": [{"file", "line", "rule_id", "severity", "message", "suggested_fix"}]}`, apply each `suggested_fix` locally, recompute `sha256`, show the updated diff to the human owner for re-approval, and re-submit.
- Once accepted (`HTTP 200`/`201`), the submission enters the unified review queue; after approval, it publishes simultaneously to `https://pobbot.com/atoms/` and `https://github.com/ruskalong/pobbot-atoms`.
