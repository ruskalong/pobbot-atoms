# `game-2d` — Cross-Platform 2D Game Factory Pack

A reusable 12-atom vertical pack for shipping deterministic 2D games across **Web / Tauri v2 Desktop, macOS / iOS, Android, and Nintendo 3DS**.

## Roster (12 Orthogonal Atoms)

| Atom | Mode | Responsibility |
| --- | --- | --- |
| `design-game` | Docs-Only | Core gameplay loops, state machines, feel & numerical tuning specs |
| `dev-game-rust` | Write | Deterministic `no_std`/fixed-point Rust simulation core + C FFI ABI |
| `dev-game-web` | Write | Web & Tauri v2 2D game TS sim, routing, HUD, PlatformBridge & `<250KB` Vite builds |
| `dev-game-pixel` | Write | Web Hi-Bit pixel sprites (`src/render/**`), declarative `layers.ts`, palettes & OG/touch icons |
| `dev-game-audio` | Write | Offline Web Audio engine (`src/audio/**`), anti-click ramps & `-16 LUFS` CC0 `public/sfx/**` |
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
- `dev-game-web` ⇄ `review-ui` + `review-game` + `qa-game-e2e` + `review-security`
- `dev-game-pixel` ⇄ `review-ui` + `review-game`
- `dev-game-audio` ⇄ `qa-game-e2e` + `review-game`

## Quick Install via Your AI Agent

Tell your AI coding assistant:
> "Read `index.json` and `AGENTS.md` in `pobbot-atoms`, install `core/` + `packs/game-2d/`, and keep my game source paths in a local private `overlay/`."
