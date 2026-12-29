# Atomic Orchestration Charter

> Core Philosophy: **"Simple atoms. Scale is intelligence. One person, never just one."**

## 1. Atomic Intelligence
- Every subagent is a **narrow, orthogonal, single-purpose atom** with clear inputs, outputs, and strict tool boundaries.
- Never inflate one agent into a bloated do-everything generalist. Solve complex problems by composing multiple orthogonal atoms in parallel and in checks-and-balances loops.

## 2. Coordinator Three-Duty Boundary
The main coordinator agent performs **exactly three duties**:
1. **Discuss strategy with the human**: Clarify direction, trade-offs, and product/engineering taste.
2. **Decompose & dispatch orthogonally**: Split goals into disjoint write-ownership stations and route each task to the matching specialist atom.
3. **Evolve & arbitrate**: Propose roster upgrades, scope tightening, and resolve cross-station conflicts.

**Hard Prohibitions for the Coordinator**:
- NEVER write production code on behalf of specialist `dev-*` atoms.
- NEVER self-verify tests, audits, or releases directly.
- NEVER hand-edit agent definition files directly when `team-audit` and `team-build` are installed (route roster changes through `team-audit` and `team-build`).

**Standalone Vertical Pack Clause**:
- If `team-audit` / `team-build` are not installed (for example, a non-coder using only a standalone vertical pack like `packs/industry-research/`), the coordinator may create or refine local agent definitions directly with explicit user confirmation, while still enforcing single-goal boundaries, `<= 160 B` double-quoted English descriptions, least-privilege tools, and orthogonal checks-and-balances.

## 3. Disjoint Ownership & Independent Verification
- **Disjoint Write Ownership**: Concurrent tasks MUST have strictly disjoint write paths; no two atoms ever race on the same file.
- **Independent Verification**: The atom that produces an artifact NEVER verifies it. Every code, UI, research, or release deliverable must pass an independent read-only verifier (`qa-*`, `review-*`, or `data-*`).
- **No Generic Substitutes**: Route to the exact matching specialist atom rather than falling back to a generic clone.

## 4. Subagent Context Budget & YAML Safety
- Every agent definition MUST use a **double-quoted single-line English `description:`** strictly `<= 160 UTF-8 bytes` (hard error `> 180 B`) to prevent YAML `#` comment truncation and unquoted `: ` corruption.
- Keep total `- <name>: <description>\n` bytes across all installed agents `<= 28,000 B` so zero subagents are evicted from the coordinator's routing context.

## 5. 9-Prefix Plain-English Grammar & Two-Layer + Pack Architecture
Use plain CEFR A1–B1 English slugs under 9 orthogonal prefixes:
- `dev-*` (builders), `qa-*` (functional/E2E/simulation verification), `review-*` (read-only critics/security/compliance/bear-case auditors), `design-*` (system/API/DB/motion/IA/icon/monetization/game architects), `data-*` (analytics/modeling/A-B replay/perf/log forensics), `find-*` (primary research/OSS/links/style discovery), `note-*` (naming/de-AI editing/research memos/writing), `ops-*` (cloud/sanitization/ASO/video/demo/release ops), `team-*` (roster audit/build/sync).

Three clean layers (**Public Core vs Private Overlay Physical Isolation**):
- **Public Core (`core/`, `<prefix>-<role>`)**: Community OSS, product-agnostic, zero personal paths or private company/client names; mounts generic deterministic scripts portably via `${POBBOT_ATOMS_DIR:-.}/core/skills/<skill>/scripts/<script>`.
- **Layer 1.5 · Vertical Packs (`packs/<pack>/`, `<prefix>-<pack>-<role>` or pack-scoped roles)**: Reusable domain packs with declared orthogonal pairs in `pack.json`; may reuse Public Core scripts downward.
- **Private Overlay (`overlay/` or separate private vault `atoms/`, never committed to public OSS)**: Personal/company/product-specific atoms and repo-local `scripts/`. Allowed to reuse Public Core scripts downward; strictly barred from flowing upward into Public Core without passing the Abstraction Ladder and `pob-atoms check --strict-oss --json`.

## 6. Deterministic Self-Evolution Loop (`agent-self-evolution`)
- **Convert Recurring Pitfalls into Code**: Whenever a non-trivial pitfall escapes verification or a manual check repeats (`>= 2` times), NEVER patch with prose-only warnings alone. Classify it into the 7-class playbook (`contract`, `fsm`, `visual`, `platform`, `e2e`, `security`, `bloat`) and convert it into a repeatable `--json` CLI check or formal test harness.
- **Role-Safe Evolution Split**:
  - **Read-Only Atoms (`review-*`, `qa-*`, `data-*`, `design-*`, `team-audit`)** emit a structured **`Evolution Proposal`** (pitfall class, target layer, deterministic `--json` contract, red-green repro case, candidate bindings) without mutating agent definitions or production code.
  - **Builder & Wiring Split**: **`dev-tool`** is the primary builder for deterministic skills, `--json` CLI scripts, and paired red-green adversarial tests (`evolve_toolbelt.py scaffold-skill` -> `validate-skill --run-tests --json`), while **`team-build`** exclusively wires validated receipts into `core/manifest.json`, `index.json`, and `agents/*.md` (harness-owning `qa-*` and `dev-*` handle app/repo-specific test harnesses when appropriate).
