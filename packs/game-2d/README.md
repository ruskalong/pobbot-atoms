# `game-2d` — Cross-Platform 2D Game Factory Pack

A reusable 9-atom vertical pack for shipping deterministic 2D games across **macOS / iOS, Android, and Nintendo 3DS** from a single fixed-point Rust simulation core.

## Roster (9 Orthogonal Atoms)

| Atom | Mode | Responsibility |
| --- | --- | --- |
| `design-game` | Docs-Only | Core gameplay loops, state machines, feel & numerical tuning specs |
| `dev-game-rust` | Write | Deterministic `no_std`/fixed-point Rust simulation core + C FFI ABI |
| `dev-game-art` | Write | Deterministic sprite atlases, BMFonts, audio & `.t3x` asset pipeline |
| `dev-game-apple` | Write | Thin Swift/Metal/SpriteKit shell for macOS & iOS |
| `dev-game-android` | Write | Thin Kotlin/NDK/GLES shell for Android |
| `dev-game-3ds` | Write | Thin C/citro2d/devkitARM shell for Nintendo 3DS |
| `qa-game-sim` | Read-Only | Headless multi-seed simulation, determinism & formal verification |
| `qa-game-e2e` | Read-Only | Cross-platform build, input, frame-pacing & rendering E2E QA |
| `review-game` | Read-Only | Adversarial playtester auditing game feel, balance & fun factor |

## Orthogonal Checks & Balances

- `design-game` ⇄ `review-game` + `qa-game-sim`
- `dev-game-rust` ⇄ `qa-game-sim` (zero self-verification of core physics/rules)
- `dev-game-apple` / `dev-game-android` / `dev-game-3ds` / `dev-game-art` ⇄ `qa-game-e2e` + `review-game`

## Quick Install via Your AI Agent

Tell your AI coding assistant:
> "Read `index.json` and `AGENTS.md` in `pobbot-atoms`, install `core/` + `packs/game-2d/`, and keep my game source paths in a local private `overlay/`."
