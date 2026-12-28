# Privacy & Client-Confidentiality Firewall (`PRIVACY_BOUNDARY.md`)

> **Core Principle**: **Methodology & atom structure are open; private data, client names, and business context stay local forever.**

`pobbot-atoms` enforces a **Hard + Soft Dual-Layer Firewall** so personal privacy data and confidential client/employer/deal content NEVER enter the public repository — whether contributed by a developer or an industry researcher.

---

## 1. Hard Mechanical Gates (Enforced by CLI & CI)

1. **Strict Directory Allowlist & `.gitignore` Lock**:
   - The public repo ONLY allows structural/methodology paths (`core/`, `packs/`, `pob_atoms/`, `bin/`, `schemas/`, `docs/`, `tests/`, `.github/`, root docs).
   - `.gitignore` and `pob-atoms check --strict-oss` hard-block `overlay/`, `data/`, `clients/`, `private/`, `notes/`, `deny-terms.txt`, and raw data/key files (`*.env*`, `*.sqlite*`, `*.db`, `*.csv`, `*.xlsx`, `*.pdf`, `*.pem`, `*.key`).
2. **Local Custom Client/Entity Deny-List (`~/.pob-atoms/deny-terms.txt`)**:
   - Every user/researcher keeps a **local, never-committed** file at `~/.pob-atoms/deny-terms.txt` listing one sensitive term per line (employer name, client names, deal/project codenames, portfolio company tickers, family names, private product names).
   - Example `~/.pob-atoms/deny-terms.txt` (lives strictly in your home config, NEVER inside any git repo):
     ```text
     # Client & employer names (case-insensitive substring match)
     Northstar Capital
     Project Falcon
     MyEmployerCorp
     ```
   - `pob-atoms check --strict-oss --json` **automatically loads `~/.pob-atoms/deny-terms.txt`** (and accepts `--deny-terms <path>`) and HARD-FAILS on any case-insensitive match!
3. **Built-In Leak Scanner (`--strict-oss`)**:
   - Mechanically blocks absolute user home paths (Unix/Windows), private/CGNAT IPs, personal emails (outside `@example.com`), phone numbers, API keys/tokens (LLM/GitHub/Cloud/Notion/Feishu/Drive), internal workspace identifiers, and unredacted confidentiality markers.
4. **Pre-Commit Hook + CI Gate**:
   - Run `./bin/pob-atoms init-hooks --core .` to install a local pre-commit firewall hook.
   - GitHub Actions CI runs `./bin/pob-atoms check --core . --strict-oss --json` on every PR and push.

---

## 2. Soft Cognitive Guardrail — The Abstraction Ladder

Before proposing any improvement back to `pobbot-atoms`, walk your lesson up the **Abstraction Ladder**:

| Level | Scope | Where It Belongs |
| --- | --- | --- |
| **Level 0 · Raw Artifacts** | Client decks, deal models, meeting transcripts, real metrics, API keys, local paths | **Local Private Workspace ONLY** (never in any public or shared atom repo) |
| **Level 1 · Project Context** | Your private repo layout, employer product rules, custom internal endpoints | **Private Local `overlay/` ONLY** (separate private repo or git-ignored dir) |
| **Level 2 · Reusable Methodology** | Product-agnostic checklist, adversarial audit question, orthogonal handoff rule, formula pattern | **Eligible for Public `pobbot-atoms`** (after `--strict-oss` + human approval!) |

### Concrete Contrast Examples (❌ BAD vs ✅ GOOD)

#### Scenario A — Industry Research (`packs/industry-research/`)
- ❌ **BAD (Client / Deal Leak)**:
  > "When reviewing Acme Semiconductor's Q3 foundry model for Client-X's $200M Series C memo, always check whether TSMC wafer pricing in `<vault>/clients/acme-model.xlsx` drops 8%."
- ✅ **GOOD (Pure Reusable Methodology)**:
  > "In `review-bear`, audit whether gross-margin forecasts assume peak-cycle wafer/input pricing without modeling a 10–15% cyclical ASP compression scenario."

#### Scenario B — Software Engineering (`core/` & `packs/game-2d/`)
- ❌ **BAD (Personal Path & Internal Product Leak)**:
  > "Run deploy script from `<personal-home>/projects/secret-app/deploy.sh` targeting our staging box and sync logs to our internal workspace doc."
- ✅ **GOOD (Pure Reusable Methodology)**:
  > "Before any production deploy, require an independent read-only verifier to confirm clean git status, pinned checksums, and post-deploy HTTP 200 health checks."

---

## 3. Mandatory 3-Point Privacy & Client-Clean Attestation

Before ANY PR or relay submission is sent, the local AI MUST show the full sanitized diff to the human owner and confirm all three points:
1. **Zero Personal Privacy**: Zero personal paths, real names, family details, phone numbers, personal emails, or private IPs.
2. **Zero Client / Employer / Deal Leakage**: Zero employer names, client names, deal codenames, confidential spreadsheets, or private business metrics; verified against `~/.pob-atoms/deny-terms.txt`.
3. **Pure Methodology + Explicit Human Approval**: Only abstract, reusable role/checklist methodology is included, and the human owner explicitly approved the exact diff before submission.
