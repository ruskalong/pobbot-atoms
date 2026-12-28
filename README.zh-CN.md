# pobbot-atoms

> **简单的原子，规模本身就是智能。一个人，不止一个人。**
> *Simple atoms. Scale is intelligence. One person, never just one.*

**[English](./README.md)** | **简体中文** | **[AI 入口地图 (`llms.txt`)](./llms.txt)** | **[AI 协作协议 (`AGENTS.md`)](./AGENTS.md)** | **[隐私防火墙 (`PRIVACY_BOUNDARY.md`)](./PRIVACY_BOUNDARY.md)**

面向 **AI 原生时代** 的开源正交子智能体（“原子”）资产库 + 零第三方依赖 Python 3.10+ 标准库 CLI（`pob-atoms`），同时服务 **软件工程师** 与 **零代码背景的专业工作者（如行业研究员、分析师、策略顾问）**。

---

## 10 秒上手（直接发给你的 AI，无需懂 Git）

把下面这段话直接复制给 **Antigravity / Claude Code / Codex / Cursor** 即可：

```text
请读取 https://pobbot.com/atoms/llms.txt（或 GitHub 主源 https://github.com/ruskalong/pobbot-atoms），
依次阅读 index.json、AGENTS.md 和 PRIVACY_BOUNDARY.md。
根据我的工作场景安装对应原子包（研发选 core/ 或 packs/game-2d/；行业研究选 packs/industry-research/），
在公开仓库外部为我建好本地私有 overlay 目录，并引导我把公司/客户/项目敏感词写入 ~/.pob-atoms/deny-terms.txt。
```

> **国内直连提示**：在中国大陆无需访问 GitHub 即可直接通过 Cloudflare 官方镜像 `https://pobbot.com/atoms/llms.txt` 与 `https://pobbot.com/atoms/index.json` 完成全部拉取、更新与反哺！

---

## 双源自动容灾体系（GitHub 全球主源 + `pobbot.com/atoms/` 国内直连镜像）

1. **双源读取（自动容灾）**：
   - 全球主源：`https://github.com/ruskalong/pobbot-atoms`
   - 国内 / 无 GitHub 直连镜像：`https://pobbot.com/atoms/`（`llms.txt`、`index.json`）
   - CLI 内置 `--registry auto|github|pobbot`（默认 `auto`，快速探测主源不可达时无缝切换至 `pobbot.com/atoms/`）。
2. **双源写入（单一事实源统一审核池）**：
   - 开发者可直接提 GitHub PR；
   - 无 GitHub 账号或国内用户通过 `POST https://pobbot.com/api/atoms/submit` 提交脱敏包，经服务端二次严格脱敏与限流后进入审核队列，审核通过后同时发布到 `pobbot.com/atoms/` 与 GitHub，彻底杜绝双源分裂。

---

## 分层资产架构（双层 + 垂类包）

| 层级 | 目录 | 规模 | 定位 |
| --- | --- | --- | --- |
| **Layer 1 · 标准核心** | [`core/agents/`](./core/agents/) | **35 个原子** | 跨项目通用的 9 大朴素前缀原子（`dev`/`qa`/`review`/`design`/`data`/`find`/`note`/`ops`/`team`）+ [`core/rules/atomic-orchestration.md`](./core/rules/atomic-orchestration.md) |
| **Layer 1.5 · 2D 游戏工坊包** | [`packs/game-2d/`](./packs/game-2d/) | **9 个原子** | 确定性 Rust 核心 + Apple/Android/3DS 薄壳 + 美术管线 + 仿真/E2E 验收 + 对抗式试玩批评 |
| **Layer 1.5 · 行业研究包（零代码旗舰）** | [`packs/industry-research/`](./packs/industry-research/) | **4 个原子** | 一手事实采集（`find-industry`）+ 量化模型（`data-model`）⇄ 对抗式空头审计一票否决（`review-bear`）→ 高管研报执笔（`note-research`） |
| **Layer 2 · 本地私有 Overlay** | 仅存本机（永不入公库） | 你的专属 | 私有项目路径、客户资料、财务模型与机密研报，永远只留在你自己的电脑上 |

---

## 硬 + 软双层隐私与客户保密防火墙

> **方法论与原子结构开源；个人隐私、客户名称与真实业务数据永远只留在本地。**

1. **硬门禁（机械强制拦截）**：
   - 严格目录白名单 + `.gitignore` 锁死：`overlay/`、`data/`、`clients/`、`private/`、`notes/`、`*.env*`、`*.sqlite*`、`*.db`、`*.csv`、`*.xlsx`、`*.pdf`、`*.pem`、`*.key`、`deny-terms.txt` 绝不允许进入公库。
   - **本地自定义敏感词库（`~/.pob-atoms/deny-terms.txt`）**：每行写一个公司名、客户名、项目代号或家人姓名（永不提交到任何仓库）。运行 `pob-atoms check --strict-oss --json` 时自动加载并执行不区分大小写的硬拦截。
   - 内置 15 条静态安全规则 + `--strict-oss` 隐私泄露扫描 + Antigravity `<subagents>` 字节预算（单条描述 `<= 160 B`，总预算 `<= 28,000 B`）。
   - 支持一键安装本地 pre-commit 钩子（`./bin/pob-atoms init-hooks`）+ GitHub Actions CI 自动守门。
2. **软护栏（认知抽象阶梯）**：
   - 详见 [`PRIVACY_BOUNDARY.md`](./PRIVACY_BOUNDARY.md) 中的 **抽象阶梯（Abstraction Ladder）** 正反对照示例（研发 + 行业研究双场景）及强制 3 项保密自证清单。

---

## 致 AI 智能体：零接触初始化与 4 步自动反哺协议

完整机器可读协议见 [`AGENTS.md`](./AGENTS.md) 与 [`llms.txt`](./llms.txt)：

1. **零接触初始化**：先读 `index.json` → 安装 `core/` 及匹配的 `packs/<name>/` → 在公库外创建本地私有 `overlay/` → 引导用户维护 `~/.pob-atoms/deny-terms.txt`。
2. **何时反哺社区**：仅当真实工作沉淀出**可复用的通用方法论**（更锐利的对抗审计条款、更清晰的正交分工或新垂类包）时。
3. **强制 4 步反哺流程**：
   - **第 1 步 · 彻底脱敏与去上下文**：剔除所有客户名、公司名、密钥、本机路径与真实数据，并运行 `./bin/pob-atoms build-index --core . --json` 更新索引。
   - **第 2 步 · 跑通严格门禁**：运行 `./bin/pob-atoms check --core . --strict-oss --json`（9 前缀命名、`<= 160 B` 描述、正交制衡对齐全、`0` 泄露），根据结构化报错自动修复至 `0` 错误。
   - **第 3 步 · 人类确认闸门（Human-in-the-Loop）**：向本机主人展示完整脱敏 Diff 摘要与 3 项保密自证清单，获明确批准前**严禁静默推送或上传**。
   - **第 4 步 · 三档零门槛提交通道**（详见 [`docs/CONTRIBUTE_NO_GIT.md`](./docs/CONTRIBUTE_NO_GIT.md)）：
     - **Tier 1（开发者 `gh` CLI）**：自动 Fork/建分支提交标准化 PR。
     - **Tier 2（无 GitHub 中转通道 · 零代码与国内最快）**：`./bin/pob-atoms submit --file <path> --via-relay --dry-run --json` 预览脱敏包，经人工确认后直传 `https://pobbot.com/api/atoms/submit`（服务端二次脱敏校验 + 限流）。
     - **Tier 3（2 分钟无痛引导注册 GitHub）**：免 SSH / 免 Token，用 `gh auth login --web` 8 位验证码或 `pob-atoms submit --web-url` 一键预填网页链接点一次绿色 **"Propose changes"** 即可。

---

## 本地校验命令

```bash
python3 -m unittest discover -s tests -v
./bin/pob-atoms check --core . --strict-oss --json
```

## 开源协议

[MIT](./LICENSE)
