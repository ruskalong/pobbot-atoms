---
name: code-bloat-scan
description: "Scan multi-language repositories for oversized files, functions, HTML inline script/style monoliths, and mixed imports with JSON ratchet baselines."
---

# Code Bloat Scan

Language-agnostic static audit (`.rs`, `.swift`, `.ts`, `.tsx`, `.js`, `.mjs`, `.cjs`, `.html`, `.css`, `.py`, `.go`, `.c`, `.h`, `.kt`, `.java`) using Python 3 stdlib only.

## Usage

```sh
# Scan repository with default thresholds (includes .html/.css/.mjs/.cjs)
python3 scripts/scan_code_bloat.py --root . --json

# Initialize and enforce a zero-growth ratchet baseline for legacy monoliths
python3 scripts/scan_code_bloat.py --root . --hard-file-lines 1500 --write-baseline .bloat-baseline.json --json
python3 scripts/scan_code_bloat.py --root . --hard-file-lines 1500 --baseline .bloat-baseline.json --fail-on-hard --json

# Fast pre-commit check over git-modified and untracked files only
python3 scripts/scan_code_bloat.py --root . --git-diff-only --baseline .bloat-baseline.json --fail-on-hard --json
```

## Checks & Exit Codes

- Oversized files: `soft` above `--max-file-lines` (`400`), `hard` above `--hard-file-lines` (`1500`).
- HTML inline blocks: reports `inline_script_lines`, `inline_style_lines`, and flags oversized blocks (`--max-inline-script-lines`, `--max-inline-style-lines`, default `150`) or mixed HTML+CSS+JS monoliths. Ignores `src=` and JSON/importmap data blocks; scans inline JS functions with HTML line offsets.
- Oversized functions: AST-based for Python; comment/string-aware brace scanner for C-family, Rust, Swift, Go, JS/MJS/CJS/TS, Kotlin, and Java.
- Mixed layer imports: flags files combining UI with IO/DB/network or importing 3+ concern layers.
- Ratchet mode: `--write-baseline` writes sorted `{path: lines}` for hard-oversized files; `--baseline` grandfathers entries `<= baseline` and fails on new hard files or any growth (`ratchet_violation`).
- Exit codes: `0` pass/soft/grandfathered, `1` invalid input/baseline/git error, `2` hard or ratchet violation under `--fail-on-hard`.
