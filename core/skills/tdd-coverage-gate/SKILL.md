---
name: tdd-coverage-gate
description: "Spec-first 4-phase TDD workflow and cross-language >=85% coverage gate CLI (measure_coverage.py) with --json output for dev agents."
---

# tdd-coverage-gate

Mandatory **Spec-First, Red-Green TDD, and >= 85% Automated Coverage Gate** for all `dev-*` subagents, backed by a zero-dependency Python 3 stdlib CLI (`scripts/measure_coverage.py`).

- Layer: Public Core (`core/skills/`): product-agnostic, pure English, zero personal paths, zero credentials, zero third-party dependencies.
- Pitfall Class: `contract` (Spec Drift, Unverified Edge Cases & Coverage Gaps).

## 1. Mandatory 4-Phase Spec-Driven TDD Workflow

Every feature, refactor, or bugfix executed by a `dev-*` subagent follows these four phases in strict order:

### Phase 1 — Written Spec First (Anti-Drift Anchor)
Before editing production code, lock a concise written specification so implementation never drifts:
- For multi-file or feature work, write a short Markdown spec in docs/scratch before coding.
- For tiny single-file fixes, write an explicit compact contract block in your working plan/handoff.
- Required Spec sections:
  1. **Scope & Non-Goals**: exact behaviors included and explicitly excluded.
  2. **Data / API / Wire Contracts**: input/output types, schemas, CLI flags, exit codes, and error codes.
  3. **State Transitions & Invariants**: legal transitions, monotonicity, concurrency, and boundary rules.
  4. **Failure Modes**: invalid inputs, missing files, symlinks, timeouts, partial writes, and fail-closed behavior.
  5. **Disjoint File Ownership**: exact files owned by this task (zero overlap with other active agents).

Implementation MUST trace strictly back to this Spec. Any scope change updates the Spec first.

### Phase 2 — TDD Red Phase
Translate every Spec invariant, contract rule, and failure mode into automated unit or integration tests **before** writing production logic:
- Cover happy paths, error paths, malformed/empty/unicode/boundary inputs, and concurrency or state-transition invariants.
- Execute the tests immediately to prove a meaningful **RED** failure (not a syntax error or skipped test).

### Phase 3 — Minimal Green Implementation
Write the smallest, cleanest production code strictly aligned with the Spec to turn all tests **GREEN** with zero compiler/linter warnings:
- Do not add speculative abstractions, dead fallbacks, or unrequested behavior outside the Spec.
- Refactor only after tests are green, keeping every test green after each edit.

### Phase 4 — Automated `>= 85%` Coverage Gate
Run `scripts/measure_coverage.py` against the touched modules or packages before reporting completion:

```bash
SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/tdd-coverage-gate/scripts/measure_coverage.py"
python3 "$SCRIPT" --lang auto --repo . --target <path> --threshold 85 --json
```

Inspect `files`, `line_coverage_pct`, `function_coverage_pct`, and `uncovered_functions`. Add targeted tests for uncovered branches/functions and remove dead code until `"ok": true` and `"passed": true` (`line_coverage_pct >= 85.0`) with exit code `0`.

## 2. Thin-Shell / UI Exemption Rule

- **Core logic MUST hit `>= 85%`**: domain models, state machines, parsers, serializers, API handlers, CLI engines, crypto/security checks, and business rules are never exempt.
- **Pragmatic UI / platform-glue exemption**: pure UI view-layout files (e.g., declarative SwiftUI/Compose/React view shells) or thin OS bootstrap glue may be excluded via `--exclude <glob>` when unit testing yields little signal.
- Every `--exclude` pattern MUST be explicitly justified in the completion receipt (and verified by an independent `qa-*` / `review-*` agent where applicable). Never exclude business logic or state handlers.

## 3. CLI Usage (`scripts/measure_coverage.py`)

Both measurement mode and standalone artifact `parse` mode support `--json` and advertise it in `--help`.

```bash
SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/tdd-coverage-gate/scripts/measure_coverage.py"

# Auto-detect language and run tests with >= 85% gate
python3 "$SCRIPT" --lang auto --repo <repo_dir> --target <path> --threshold 85 --json

# Python (zero-dep stdlib AST + sys.settrace; works with no pip packages)
python3 "$SCRIPT" --lang python --repo <repo_dir> --target pkg/core.py --threshold 85 --json

# Python with custom test command (e.g., unittest or custom script)
python3 "$SCRIPT" --lang python --repo <repo_dir> --target pkg/ --test-cmd "python3 -m unittest discover -s tests" --json

# Rust (uses cargo-llvm-cov -> cargo-tarpaulin -> rustc instrument-coverage + llvm-cov)
python3 "$SCRIPT" --lang rust --repo <repo_dir> --target src/parser.rs --threshold 85 --json

# Swift (swift test --enable-code-coverage + codecov JSON / xcrun llvm-cov)
python3 "$SCRIPT" --lang swift --repo <repo_dir> --target Sources/Core --threshold 85 --json

# Go (go test -coverprofile + go tool cover -func)
python3 "$SCRIPT" --lang go --repo <repo_dir> --target ./internal/core --threshold 85 --json

# Node.js (node --test --experimental-test-coverage or coverage/coverage-summary.json)
python3 "$SCRIPT" --lang node --repo <repo_dir> --target src/ --threshold 85 --json

# Exclude pure UI/view-layout glue (document every exclusion in receipt)
python3 "$SCRIPT" --lang swift --repo <repo_dir> --target Sources/ --exclude "*View.swift" --threshold 85 --json

# Scope to files changed since a git ref
python3 "$SCRIPT" --lang auto --repo <repo_dir> --changed-since main --threshold 85 --json

# Standalone CI artifact parsing (llvm-cov | go-cover | lcov | istanbul)
python3 "$SCRIPT" parse --format llvm-cov --input cov.json --threshold 85 --json
python3 "$SCRIPT" parse --format go-cover --input cover.txt --threshold 85 --json
python3 "$SCRIPT" parse --format lcov --input lcov.info --threshold 85 --json
python3 "$SCRIPT" parse --format istanbul --input coverage-summary.json --threshold 85 --json
```

## 4. Output Schema & Exit Codes

Every invocation emits valid JSON on stdout when `--json` is passed:

```json
{
  "ok": true,
  "passed": true,
  "language": "python",
  "threshold_pct": 85.0,
  "line_coverage_pct": 92.5,
  "function_coverage_pct": 95.0,
  "files": [
    {
      "path": "pkg/mod.py",
      "line_coverage_pct": 92.5,
      "lines_covered": 37,
      "lines_total": 40,
      "function_coverage_pct": 95.0,
      "functions_covered": 19,
      "functions_total": 20,
      "uncovered_lines": [12, 18, 25]
    }
  ],
  "uncovered_functions": [
    {
      "path": "pkg/mod.py",
      "name": "handle_edge_case",
      "line": 12
    }
  ],
  "error_code": null
}
```

### Exit Codes
- `0`: Measurement/parse succeeded (`ok: true`) AND coverage met the threshold (`passed: true`).
- `1`: Fail-closed on coverage below threshold (`E_COVERAGE_BELOW_THRESHOLD`), failing tests (`E_TEST_FAILED`), missing toolchain (`E_TOOL_MISSING` with `install_hint`), parse errors (`E_PARSE_ERROR`), invalid paths/symlinks/traversal (`E_INVALID_PATH`), or missing coverage data (`E_NO_COVERAGE_DATA`).

## 5. Safety Invariants

- Never executes commands with `shell=True`.
- Rejects missing targets, symlink inputs, and `..` path traversal segments fail-closed.
- Never fakes a passing coverage number when a language toolchain (e.g., `cargo-llvm-cov`) is missing.
- Redacts user home prefixes and obvious secret tokens before emitting JSON or human output.
- Writes all temporary coverage profiles inside an auto-cleaned temporary directory.
