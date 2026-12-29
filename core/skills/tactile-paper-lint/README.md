# tactile-paper-lint

Generic, open-source [`ast-grep`](https://ast-grep.github.io/) (Rust / Tree-sitter) AST rule pack for **Tactile Paper** UI discipline across **SwiftUI** (`.swift`) and **Web** (`.js`, `.html`, `.css`).

## English

### Install

```bash
brew install ast-grep
ast-grep --version
```

*(Note: `ast-grep 0.51+` deprecates the short `sg` alias; prefer `ast-grep` in scripts and CI.)*

### Quick Start

```bash
# Read-only scan (recommended before visual screenshot review)
ast-grep scan -c sgconfig.yml ./src

# Machine-readable output for CI
ast-grep scan -c sgconfig.yml ./src --json=stream

# Dry-run single-pattern rewrite (add -U only after inspecting diff)
ast-grep run -l swift -p '.buttonStyle(.plain)' -r '.buttonStyle(MyKeycapStyle())' ./MyView.swift
```

### Core Corner-Radius Law: Sharp Paper, Rounded Keys

- **Reading Paper / Editorial Spreads** (document sheets, Markdown paper, two-page book spreads): strictly **`2px`** sharp editorial corner (mobile full-bleed edge-to-edge without awkward narrow gray side gutters).
- **Machined Controls / Floating Chrome** (buttons, segmented grooves, inputs, popovers, modal shells): strictly concentric **`10px`** (outer card/modal shell) → **`8px`** (controls/groove/standalone buttons) → **`6px`** (inner sliding keycap/small chips); `Capsule`/`999px` reserved exclusively for toggle switches, floating jump pills, and compact 3-tab dock.
- **No Chaotic Mixed Radii**: never scatter `0px / 3px / 4px / 12px` inside the same surface.

### Included Rule Sets

- **`rules/swift-tactile-paper.yml`**
  - `tp-swift-plain-button-style` (`hint`): `.buttonStyle(.plain)` manual tactile check.
  - `tp-swift-scale-effect-without-reduce-motion` (`info`): `.scaleEffect(...)` in files without `accessibilityReduceMotion`.
  - `tp-swift-animation-opacity-review` (`hint`): animated opacity/alpha changes inside `withAnimation`.
  - `tp-swift-native-alert-review` (`hint`): `.alert` / `.confirmationDialog` modal check.
- **`rules/web-tactile-paper.yml`**
  - `tp-web-js-inline-style-assign` / `tp-web-js-set-attribute-style*` (`error`): DOM inline style mutations under `style-src 'self'`.
  - `tp-web-html-inline-style` (`error`): HTML `style="..."` attributes under `style-src 'self'`.
  - `tp-web-js-native-dialog-*` (`error`): `window.alert/confirm/prompt` and bare calls.
  - `tp-web-css-inline-box-shadow-inset-review` (`hint`): non-token `inset` `box-shadow` check (machined controls only, never flat paper).

### Contributing

1. Add one focused rule per concern in `rules/*.yml` with clear `severity` (`hint` / `info` / `warning` / `error`).
2. Keep rules generic — no private paths, tokens, or product-specific internal symbol names.
3. Verify zero YAML/AST errors with `ast-grep scan -c sgconfig.yml` on both valid and violating snippets before opening a PR.

---

## 中文说明

基于 Rust / Tree-sitter 工具 [`ast-grep`](https://ast-grep.github.io/) 的通用 **Tactile Paper** UI 静态检查规则包，覆盖 `.swift`、`.js`、`.html`、`.css`。

### 安装与使用

```bash
# 安装（约 10 MB；0.51+ 推荐直接用 ast-grep，sg 已提示弃用）
brew install ast-grep

# 只读扫描（审校与 CI 推荐，绝不修改源码）
ast-grep scan -c sgconfig.yml ./src

# 定向替换（先预览 diff，确认无误再追加 -U）
ast-grep run -l swift -p '<旧模式>' -r '<新模式>' ./MyView.swift
```

### 核心圆角铁律：方纸圆键（Sharp Paper, Rounded Keys）

- **纸页与跨页书页（Reading Paper / Editorial Spreads）**：MD 纸面与双页书页严格使用 **`2px`** 利落微直角（移动端全宽贴边铺满，不留尴尬的窄灰边缝）。
- **实体控件与浮层外壳（Machined Controls / Floating Chrome）**：按钮、分段槽、输入框、浮层、弹窗壳严格遵循同心圆角 **`10px`（外层卡片/弹窗壳）→ `8px`（控件/凹槽/独立按钮）→ `6px`（内嵌滑块按键帽/小芯片）**；`Capsule` / `999px` 仅限开关（toggle switches）、悬浮跳转药丸（floating jump pills）与紧凑 3-tab 底座（compact 3-tab dock）。
- **严禁散乱混用圆角**：禁止在同一表面混用 `0px / 3px / 4px / 12px`。

### 社区贡献

- 每条规则保持职责单一、零误报噪音，并在 PR 前用真实正反例完成 `ast-grep scan` 实测。
- 严禁提交任何个人路径、密钥或私有业务标识符。
