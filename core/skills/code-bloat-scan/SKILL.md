---
name: code-bloat-scan
description: "Scan multi-language repositories for oversized files, oversized functions, and mixed UI/IO/DB/network imports with deterministic JSON split recommendations."
---

# Code Bloat Scan

Language-agnostic static audit (`.rs`, `.swift`, `.ts`, `.tsx`, `.js`, `.py`, `.go`, `.c`, `.h`, `.kt`, `.java`) using Python 3 stdlib only.

## Usage

```sh
# Scan current repository with default thresholds
python3 scripts/scan_code_bloat.py --root . --json

# Fail CI on hard oversized files (> 1500 lines)
python3 scripts/scan_code_bloat.py \
  --root src \
  --max-file-lines 400 \
  --hard-file-lines 1500 \
  --max-fn-lines 80 \
  --fail-on-hard \
  --json
```

## Checks & Exit Codes

- Oversized files: `soft` above `--max-file-lines`, `hard` above `--hard-file-lines`.
- Oversized functions: AST-based for Python; comment/string-aware brace scanner for C-family, Rust, Swift, Go, JS/TS, Kotlin, and Java.
- Mixed layer imports: flags files combining UI with IO/DB/network or importing 3+ distinct concern layers.
- Exits `0` on clean/soft findings, `2` when `--fail-on-hard` is set and hard file violations exist.
