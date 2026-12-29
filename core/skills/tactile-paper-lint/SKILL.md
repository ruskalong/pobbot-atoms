---
name: tactile-paper-lint
description: "Deterministic ast-grep (Rust/Tree-sitter) AST lint rules for SwiftUI and Web (JS/HTML/CSS) Tactile Paper UI discipline, CSP safety, and Reduce Motion checks."
---

# tactile-paper-lint

Reusable, zero-dependency YAML rule pack for [`ast-grep`](https://ast-grep.github.io/) enforcing Tactile Paper UI boundaries (*Calm Paper, Machined Controls*), strict CSP hygiene, zero native browser dialogs, and `accessibilityReduceMotion` checks.

## Usage

```bash
# Install ast-grep (~10 MB binary)
brew install ast-grep

# 1) Read-only AST scan (safe for reviewers and CI)
ast-grep scan -c ./sgconfig.yml ./path/to/src

# 2) Targeted rewrite (always preview without -U first)
ast-grep run -l swift -p '<pattern>' -r '<replacement>' ./path/to/file.swift
```

> Note: On `ast-grep 0.51+`, the legacy `sg` alias emits a deprecation warning. Prefer calling `ast-grep` directly.

## Supported Extensions

- `.swift` — `rules/swift-tactile-paper.yml`
- `.js` / `.html` / `.css` — `rules/web-tactile-paper.yml`

See [README.md](README.md) for bilingual usage notes and contribution guidelines.
