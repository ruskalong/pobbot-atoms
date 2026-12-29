---
name: product-boundary-audit
description: "Deterministic product-boundary & anti-overdesign auditor checking sibling coupling, permission creep, heavy ML blobs, nanny layers & non-goals."
---

# product-boundary-audit

Deterministic product-boundary and anti-overdesign audit workflow and zero-dependency Python 3 CLI (`scripts/audit_product_boundary.py`) for catching scope creep before it lands in code or architecture.

- Layer: Public Core (`core/skills/`): domain-agnostic, pure English, zero personal paths or private terms.
- Pitfall Class: `bloat` (Accidental Coupling & Scope Bloat).
- Bound Agent: `review-scope` (Strictly Read-Only).

## 1. Five Deterministic Boundary Checks

1. **Cross-Repo / Sibling Path Coupling (`cross_repo_sibling_coupling`)**:
   - Scans `Cargo.toml`, `Package.swift`, `package.json`, and `pyproject.toml` for local dependency paths (`../`, `../../`, `file:../`, `link:../`, or external absolute paths) that escape the repository root.
   - Internal monorepo paths that stay inside `--root` are allowed; only paths escaping `--root` are flagged.
2. **OS Permission & Entitlement Creep (`os_permission_creep`)**:
   - Scans `Info.plist`, `*-Info.plist`, `project.yml`, `*.entitlements`, and `AndroidManifest.xml` for sensitive OS permissions (microphone, camera, speech recognition, location, contacts, calendars, photos, screen capture, accessibility, external storage, Bluetooth, Apple Events, unsigned executable memory).
   - Flags any sensitive permission not explicitly allowlisted in `allowed_permissions` inside `PRODUCT_BOUNDARY.md` or `.boundary.json`.
3. **Embedded Heavy ML / Model Artifacts (`embedded_heavy_ml_artifact`)**:
   - Detects bundled model files and packages (`.mlmodel`, `.mlpackage`, `.mlmodelc`, `.onnx`, `.gguf`, `.tflite`, `.safetensors`, `.ggml`) and model-like or large `.bin` weight blobs (`>= --min-bin-bytes`, default `1 MiB`) inside the repository tree.
4. **Duplicate Protocol / Host Nanny-Layer Heuristics (`duplicate_protocol_nanny_layer`)**:
   - Activated automatically when `delegate_to_upstream` is declared in the boundary spec, or explicitly via `--check-nanny-layers`.
   - Flags source/config files containing oversized custom shell-command denylists or regex firewalls (`>= --min-nanny-tokens` distinct high-risk shell tokens, or `>= 5` tokens paired with denylist/firewall identifiers) that duplicate upstream host or protocol policy.
5. **Declared Non-Goals / Forbidden Capabilities Enforcement (`declared_non_goal_violation`)**:
   - Parses an optional `PRODUCT_BOUNDARY.md` or `.boundary.json` file and deterministically enforces `forbidden_paths`, `forbidden_dependencies`, `forbidden_keywords`, and backtick-quoted capability tokens declared under `## Non-Goals` or `## Forbidden Capabilities`.

## 2. Boundary Spec Schema (`PRODUCT_BOUNDARY.md` or `.boundary.json`)

Auto-discovered at `<root>/PRODUCT_BOUNDARY.md`, `<root>/docs/PRODUCT_BOUNDARY.md`, or `<root>/.boundary.json` unless overridden with `--boundary-doc <path>`.

### Markdown Example (`PRODUCT_BOUNDARY.md`)

```markdown
---
allowed_permissions: [NSCameraUsageDescription]
delegate_to_upstream: [host-command-policy, protocol-sandbox]
forbidden_dependencies: [whisper-rs, onnxruntime]
forbidden_keywords: [CoreML, local_transcriber]
forbidden_paths: [models, vendor/asr]
---

# Product Boundary

## Non-Goals
- No bundled `whisper` or `silero_vad` inference inside this thin client.
- Delegate shell and tool execution policy to the upstream host protocol.
```

### JSON Example (`.boundary.json`)

```json
{
  "allowed_permissions": ["NSCameraUsageDescription"],
  "delegate_to_upstream": ["host-command-policy", "protocol-sandbox"],
  "forbidden_dependencies": ["whisper-rs", "onnxruntime"],
  "forbidden_keywords": ["CoreML", "local_transcriber"],
  "forbidden_paths": ["models", "vendor/asr"],
  "non_goals": ["No bundled local ASR inference"]
}
```

## 3. CLI Usage

```bash
# Audit current repository with auto-discovered PRODUCT_BOUNDARY.md / .boundary.json
python3 scripts/audit_product_boundary.py --root . --json

# Audit with explicit boundary spec and fail CI on any violation (exit 2)
python3 scripts/audit_product_boundary.py \
  --root /path/to/repo \
  --boundary-doc /path/to/repo/PRODUCT_BOUNDARY.md \
  --fail-on-violation \
  --json

# Force duplicate protocol/host nanny-layer scan even without a boundary spec
python3 scripts/audit_product_boundary.py \
  --root . \
  --check-nanny-layers \
  --fail-on-violation \
  --json
```

## 4. Flags

- `--root <dir>`: Target repository root directory to audit (default: `.`).
- `--boundary-doc <path>`: Optional path to `PRODUCT_BOUNDARY.md` or `.boundary.json`.
- `--check-nanny-layers`: Force duplicate protocol/host nanny-layer scan even when `delegate_to_upstream` is absent.
- `--min-nanny-tokens <int>`: Minimum distinct shell-command denylist tokens per file (default: `8`).
- `--min-bin-bytes <int>`: Minimum `.bin` byte size treated as a heavy model blob (default: `1048576`).
- `--ignore-dir <name>`: Repeatable extra directory name to skip during traversal.
- `--fail-on-violation`: Return exit code `2` when one or more boundary violations are detected.
- `--json`: Emit structured JSON report to stdout.

## 5. Exit Codes

- `0`: Audit completed cleanly (or findings reported without `--fail-on-violation`).
- `1`: Invalid root directory, unreadable path, or rejected symlink root/boundary spec (fail-closed).
- `2`: One or more boundary violations detected while `--fail-on-violation` is enabled.
