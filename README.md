<p align="center">
  <img src="./docs/assets/hero-orthogonal-atoms.png" alt="pobbot-atoms — Simple atoms. Scale is intelligence. Small, focused atoms with independent checks and balances." width="100%" />
</p>

<p align="center">
  <strong>English</strong> · <a href="./README.zh-CN.md">简体中文</a>
  &nbsp;&nbsp;|&nbsp;&nbsp;
  <a href="https://pobbot.com/atoms/">pobbot.com/atoms/</a> · <a href="./llms.txt">llms.txt</a> · <a href="./AGENTS.md">AGENTS.md</a> · <a href="./LICENSE">MIT</a>
</p>

---

## Why This Exists

One general-purpose assistant handles short prompts effortlessly, then hits three structural walls on real work:

1. **Divided attention** — Asking a single conversation to plan, build, verify, critique, and write spreads focus thin. As the thread grows, every judgment softens.
2. **Self-review bias** — When the same assistant is responsible for both producing and reviewing its own work—whether a code patch or an investment memo—it tends to defend its own assumptions instead of surfacing what is missing.
3. **The privacy dilemma** — Teams either lock useful working habits inside private folders or accidentally expose client names, spreadsheets, and local paths the moment they share prompts publicly.

## First Principles: Simple Atoms. Scale Is Intelligence.

Splitting work across specialist atoms is not roleplay. It is **separation of objectives and independent checks and balances**—the institutional structure of reliable AI work.

A `dev` atom succeeds by shipping clean code; read-only `qa` and `review` atoms succeed by finding flaws before release. In industry research, `find-industry` and `data-model` assemble primary facts and unit economics, while `review-bear` holds an independent veto before `note-research` can publish. **No atom reviews its own work.**

| Dimension | One General-Purpose Assistant | `pobbot-atoms` |
| --- | --- | --- |
| **Scope of focus** | One conversation juggling creation, verification, and critique | Small, focused atoms with narrow boundaries under 9 clear prefixes |
| **Quality control** | Both producing and reviewing its own work; blind spots go unchallenged | Independent read-only verifiers (`dev ⇄ qa · review`, `data-model ⇄ review-bear`) |
| **Privacy boundary** | Reusable workflows and private client material mixed together | Shared methodology in public OSS; private overlays and client files stay local forever |
| **Ease of adoption** | Often assumes Git fluency, terminal setup, and engineering habits | Zero-CLI, zero-GitHub entry via `llms.txt` + optional stdlib Python CLI |

### Four Core Values

- **Open Methodology × Local Private Data** — Reusable role definitions, checklists, and audit rules live in public MIT files; your private projects, client briefs, spreadsheets, and credentials never leave your machine.
- **Global GitHub × China-Direct Mirror** — Dual-source auto-failover across `github.com/ruskalong/pobbot-atoms` and `pobbot.com/atoms/` (Cloudflare Workers + D1/R2), backed by one unified review queue with zero drift.
- **Built for Both Developers & Non-Coders** — The same checks-and-balances architecture serves software engineers (`core/`, `packs/game-2d/`) and non-technical analysts or industry researchers (`packs/industry-research/`).
- **AI-Native Self-Evolving Protocol** — `llms.txt`, `index.json`, and `AGENTS.md` let your AI install the right pack in one prompt, verify SHA-256 integrity, and propose sanitized improvements only after your explicit approval.

---

## 1-Minute Quickstart

### Path A · Zero-CLI & Zero-GitHub (For Anyone, Direct Access in China)

No Git, no terminal configuration, and no GitHub account required. Paste one sentence into **Antigravity, Claude Code, Codex, or Cursor**:

```text
Read https://pobbot.com/atoms/llms.txt (or https://github.com/ruskalong/pobbot-atoms),
then read index.json, AGENTS.md, and PRIVACY_BOUNDARY.md.
Install the pack I need (industry research: packs/industry-research/;
software engineering: core/ or packs/game-2d/), create my private local overlay
outside this repo, and guide me to set up ~/.pob-atoms/deny-terms.txt.
```

What your AI sets up for you:
- **Industry Research (`packs/industry-research/` · 4 atoms)**: `find-industry` (primary-source facts) + `data-model` (quantitative & unit-economics model) ⇄ `review-bear` (adversarial bear-case veto) → `note-research` (executive memo).
- **Standard Core (`core/` · 41 atoms + 10 deterministic skills)** & **2D Game Factory (`packs/game-2d/` · 9 atoms)**: Software engineering, design, QA, review, data, research, writing, ops, and cross-platform 2D game atoms—plus 10 zero-PII CLI scripts under `core/skills/`—all verified against `index.json` SHA-256 hashes.

### Path B · Optional CLI (Power Users & CI)

Zero third-party dependencies—runs on standard Python 3.10+ across macOS and Linux. Every command supports `--json`, returning `{"ok": bool, "code": str, "data": ..., "findings": [...]}`.

```bash
# 1. Run 15-rule safety, byte-budget, index consistency & zero-leak firewall checks
./bin/pob-atoms check --core . --strict-oss --json

# 2. Deterministically rebuild root index.json after editing atoms or packs
./bin/pob-atoms build-index --core . --json

# 3. Install the local Git pre-commit strict-oss firewall hook
./bin/pob-atoms init-hooks --core . --json
```

Additional CLI commands: `registry --registry auto|github|pobbot`, `submit --file <path> --via-relay|--web-url --dry-run`, `apply`, `snapshot`, `rollback`, `pull`, `route`, `dispatch`, `propose`.
Exit codes: `0=OK`, `2=E_CHECK_FAILED`, `3=E_GIT_DIRTY_OR_DIVERGED`, `4=E_UNMANAGED_COLLISION`, `5=E_HOST_UNREACHABLE`, `6=E_AUTH_FAILED`.

---

## Architecture & Privacy Firewall

<p align="center">
  <img src="./docs/assets/architecture-dual-layer.png" alt="Dual-Layer Architecture: Public Open Layer (core, packs, GitHub and pobbot.com mirror) separated by Hard and Soft Privacy Firewall from Private Local Layer" width="100%" />
</p>

### Two Layers + Flagship Packs (54 Public Atoms)

| Layer | Path | Scale | Role |
| --- | --- | --- | --- |
| **Layer 1 · Standard Core** | [`core/agents/`](./core/agents/) | **41 atoms** | Product-agnostic standard library across 9 clear prefixes + [`core/rules/atomic-orchestration.md`](./core/rules/atomic-orchestration.md) + **10 deterministic skills** ([`core/skills/`](./core/skills/)) |
| **Layer 1.5 · 2D Game Factory** | [`packs/game-2d/`](./packs/game-2d/) | **9 atoms** | Deterministic Rust core + Apple / Android / 3DS thin shells + art + simulation/E2E QA + playtest critique |
| **Layer 1.5 · Industry Research** | [`packs/industry-research/`](./packs/industry-research/) | **4 atoms** | Zero-code research fleet: `find-industry` + `data-model` ⇄ `review-bear` → `note-research` |
| **Layer 2 · Private Local Overlay** | Local only (never committed) | Yours | Private project rules, client briefs, spreadsheets, and local host configuration |

### The 9-Prefix Orthogonal System

Why exactly **9 prefixes**—neither 2 vague labels ("helper" / "reviewer") nor 50 overlapping job titles? Because real knowledge work splits cleanly into **4 functional quadrants** with distinct incentives and write permissions:

- **Discover & Shape (`find · data · design`)** — Gather primary evidence, verify with quantitative models, and lock minimal boundaries before anyone starts building.
- **Build & Deliver (`dev · note · ops`)** — Execute inside narrow, non-overlapping write scopes: production code, clear writing and memos, or operational releases.
- **Independent Checks (`qa · review`)** — Strictly read-only counterparts: `qa` proves real behavior through tests and simulation; `review` holds adversarial veto power over security, visual craft, copy, or investment theses.
- **Self-Governance (`team`)** — Audits overlap, trims scope creep, and enforces context-budget discipline so the roster stays lean as it grows.

| Prefix | Access Mode | Single Objective | Counterbalance (`⇄`) | Real Examples (Engineering & Research) |
| --- | --- | --- | --- | --- |
| **`find`** | Read-Only | Gather primary evidence, prior art, and raw signals before conclusions form | `data · note` | `find-github`, `find-industry` |
| **`data`** | Read-Only | Measure metrics, profile bottlenecks, and build quantitative models | `design · find · review` | `data-perf`, `data-model` |
| **`design`** | Scoped Write *(Specs)* | Define architecture, APIs, schemas, and boundaries before implementation | `review · data` | `design-arch`, `design-game` |
| **`dev`** | Scoped Write *(Code)* | Build and modify code strictly within an assigned write path | `qa · review` | `dev-game-rust`, `dev-game-apple` |
| **`note`** | Scoped Write *(Prose)* | Distill verified facts into crisp memos, READMEs, and naming | `find · review` | `note-readme`, `note-research` |
| **`ops`** | Scoped Write *(Ops)* | Deploy, package, clean, and operate infrastructure or releases | `qa · review` | `ops-cf`, `ops-clean` |
| **`qa`** | Read-Only *(Prod)* | Prove actual runtime behavior through tests, simulation, and E2E checks | `dev · ops` | `qa-game-sim`, `qa-game-e2e` |
| **`review`** | Read-Only | Exercise independent adversarial veto on security, UI, copy, or thesis | `dev · design · data` | `review-security`, `review-bear` |
| **`team`** | Governance | Audit role overlap, prune scope creep, and enforce routing budgets | `All 8 prefixes` | `team-audit`, `team-build` |

#### Plain-English Naming Law & Context-Budget Discipline

- **Strict `<prefix>-<role>` Grammar**: Universal Core atoms use a crisp two-segment name (`review-security`, `data-perf`, `note-readme`), while domain packs optionally add a pack segment (`dev-game-rust`).
- **Plain Everyday English**: Simple, ordinary verbs and nouns let both global readers and AI coordinators grasp an atom's role and write boundary in under a second—no opaque job titles or internal shorthand.
- **Context-Budget Law**: Every atom's description is capped at `<= 160 bytes` (and the full routing index at `<= 28 KB`), preventing host agent lists from silently evicting specialists as a fleet scales.

### Hard + Soft Privacy Firewall

> **Methodology and atom structure are open; private data, client names, and business context stay local forever.**

- **Local Custom Deny-List (`~/.pob-atoms/deny-terms.txt`)**: List employer names, client names, deal codenames, or personal identifiers (one per line, `chmod 600`, never committed). `--strict-oss` loads it automatically and blocks any case-insensitive match.
- **Mechanical Gates**: Top-level directory allowlist, `.gitignore` lock on `overlay/`, `data/`, `clients/`, `private/`, `notes/`, and raw data/key files (`*.env*`, `*.sqlite*`, `*.csv`, `*.xlsx`, `*.pdf`, `*.pem`, `*.key`), 15 static safety rules, leak scanning, and Antigravity `<subagents>` byte budgets (`<= 160 B` per description, `<= 28,000 B` total).
- **Human Approval Gate**: Before any upstream contribution, your AI strips private context along the Abstraction Ladder ([`PRIVACY_BOUNDARY.md`](./PRIVACY_BOUNDARY.md)), presents the full sanitized diff, and waits for your explicit confirmation.

### 3-Tier Zero-Friction Contribution Ladder

Discovered a sharper verification rule or built a domain pack? Contribute back without Git friction:

| Tier | Best For | How It Works |
| --- | --- | --- |
| **Tier 1 · GitHub PR** | Developers using `gh` | Standard fork/branch PR using `.github/PULL_REQUEST_TEMPLATE.md` |
| **Tier 2 · Zero-GitHub Relay** | Non-coders & China users | Human-approved sanitized JSON submitted to `POST https://pobbot.com/api/atoms/submit` (re-validated server-side; published to both `pobbot.com/atoms/` and GitHub) |
| **Tier 3 · 2-Minute Guided Setup** | Non-coders wanting GitHub credit | Follow [`docs/CONTRIBUTE_NO_GIT.md`](./docs/CONTRIBUTE_NO_GIT.md): `gh auth login --web` 8-digit code or 1-click pre-filled GitHub web URL via `pob-atoms submit --web-url` |

---

## Key Files & Local Verification

- **AI Entry & Catalog**: [`llms.txt`](./llms.txt) · [`index.json`](./index.json) · [`AGENTS.md`](./AGENTS.md)
- **Safety & Contribution**: [`PRIVACY_BOUNDARY.md`](./PRIVACY_BOUNDARY.md) · [`docs/CONTRIBUTE_NO_GIT.md`](./docs/CONTRIBUTE_NO_GIT.md) · [`schemas/`](./schemas/)

```bash
python3 -m unittest discover -s tests -q
./bin/pob-atoms check --core . --strict-oss --json
```

## License

[MIT](./LICENSE)
