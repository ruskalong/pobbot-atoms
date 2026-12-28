<p align="center">
  <img src="./docs/assets/hero-orthogonal-atoms.png" alt="pobbot-atoms — 简单的原子，规模本身就是智能。边界清晰、彼此制衡的专职原子标准库。" width="100%" />
</p>

<p align="center">
  <a href="./README.md">English</a> · <strong>简体中文</strong>
  &nbsp;&nbsp;|&nbsp;&nbsp;
  <a href="https://pobbot.com/atoms/">pobbot.com/atoms/</a> · <a href="./llms.txt">llms.txt</a> · <a href="./AGENTS.md">AGENTS.md</a> · <a href="./LICENSE">MIT</a>
</p>

---

## 为什么需要它

单一通用助手应对轻任务很轻松，进入真实工作却会接连撞上三道结构性瓶颈：

1. **注意力被拉散** — 让同一个对话同时负责规划、执行、测试、审校与写作，任务越复杂、对话越长，每一项判断的锐度都会随之下降。
2. **自查天然偏向自己** — 让同一位助手同时承担产出与自查——无论是修改代码还是起草研报——它往往会顺着原有思路为自己辩护，而难以主动推翻隐含假设与盲点。
3. **复用与保密两难** — 实战沉淀出的工作方法，要么长期封存在个人目录里难以迭代，要么一共享提示词就不慎将客户名称、数据表格与本机路径带出本地。

## 第一性原理：简单的原子，规模本身就是智能。

拆分子智能体并非角色扮演，而是**目标分离与独立制衡**——为 AI 建立可靠的协作制度。

`dev` 原子以交付高质量代码为目标，只读的 `qa` 与 `review` 原子则以在发布前找出缺陷为目标；在行业研究场景里，`find-industry` 与 `data-model` 负责一手事实与量化模型，而 `review-bear` 握有独立的空头否决权，未通过审校前 `note-research` 不得定稿。**产出者绝不自行验收。**

| 对比维度 | 单一通用助手 | `pobbot-atoms` |
| --- | --- | --- |
| **职责焦点** | 一个对话同时兼顾产出、校验与批评 | 9 大前缀下边界清晰、职责单一的专职原子 |
| **质量把关** | 让同一位助手同时承担产出与自查，盲点易被合理化 | 独立只读验收原子彼此制衡（`dev ⇄ qa · review`、`data-model ⇄ review-bear`） |
| **隐私边界** | 通用工作方法与客户、个人资料混杂在同一处 | 通用方法论开源共享；私有 overlay 与客户文件永远留在本地 |
| **使用门槛** | 通常默认熟悉 Git、终端与工程配置 | 零 CLI、零 GitHub 一句话上手（`llms.txt`），同时提供可选标准库 CLI |

### 四项核心价值

- **开源方法论 × 本地私有数据** — 角色边界、检查清单与审校规范采用 MIT 开源；你的私有项目、客户资料、财务表格与密钥永远只留在你自己的电脑上。
- **GitHub 全球主源 × 国内直连镜像** — `github.com/ruskalong/pobbot-atoms` 与 `pobbot.com/atoms/`（Cloudflare Workers + D1/R2）双源自动容灾，共用同一套统一审核队列，零漂移。
- **同时服务开发者与非技术人员** — 同一套制衡架构，既服务软件研发与 2D 游戏工坊（`core/`、`packs/game-2d/`），也开箱服务零代码背景的行业研究员与分析师（`packs/industry-research/`）。
- **AI 原生自进化协议** — 通过 `llms.txt`、`index.json` 与 `AGENTS.md`，AI 可一句话完成安装与 SHA-256 校验，并在实战沉淀出通用方法论时，经你明确确认后脱敏反哺社区。

---

## 1 分钟上手

### 路径 A · 零 CLI / 零 GitHub（所有人可用，国内直连）

不需要懂 Git、不需要配置终端环境，也不需要先注册 GitHub 账号。把下面这一句话复制给 **Antigravity / Claude Code / Codex / Cursor** 即可：

```text
请读取 https://pobbot.com/atoms/llms.txt（或 GitHub 主源 https://github.com/ruskalong/pobbot-atoms），
依次阅读 index.json、AGENTS.md 和 PRIVACY_BOUNDARY.md。
按我的工作场景安装对应原子包（行业研究选 packs/industry-research/；
软件研发选 core/ 或 packs/game-2d/），在公开仓库外为我建好本地私有 overlay 目录，
并引导我配置 ~/.pob-atoms/deny-terms.txt。
```

你的 AI 会自动为你配置好：
- **行业研究包（`packs/industry-research/` · 4 个原子）**：`find-industry`（一手事实台账）+ `data-model`（量化与单位经济模型）⇄ `review-bear`（对抗式空头否决）→ `note-research`（高管研报执笔）。
- **标准核心（`core/` · 41 个原子 + 10 个确定性技能）** 与 **2D 游戏工坊包（`packs/game-2d/` · 9 个原子）**：覆盖研发、测试、审校、设计、数据、调研、写作、运维与跨平台 2D 游戏全链路，附带 10 个零 PII 可复现 CLI 脚本（`core/skills/`），并对照 `index.json` 完成 SHA-256 完整性校验。

### 路径 B · 可选 CLI（进阶用户与 CI 自动化）

零第三方依赖，基于 Python 3.10+ 标准库运行（支持 macOS / Linux）。全部命令支持 `--json`，统一返回 `{"ok": bool, "code": str, "data": ..., "findings": [...]}`：

```bash
# 1. 运行 15 条安全规则、字节预算、索引一致性与零泄露防火墙检查
./bin/pob-atoms check --core . --strict-oss --json

# 2. 编辑原子或垂类包后，确定性重建根目录 index.json
./bin/pob-atoms build-index --core . --json

# 3. 安装本地 Git pre-commit 严格脱敏防泄露钩子
./bin/pob-atoms init-hooks --core . --json
```

其余常用子命令：`registry --registry auto|github|pobbot`、`submit --file <path> --via-relay|--web-url --dry-run`、`apply`、`snapshot`、`rollback`、`pull`、`route`、`dispatch`、`propose`。
退出码：`0=OK`、`2=E_CHECK_FAILED`、`3=E_GIT_DIRTY_OR_DIVERGED`、`4=E_UNMANAGED_COLLISION`、`5=E_HOST_UNREACHABLE`、`6=E_AUTH_FAILED`。

---

## 分层架构与隐私防火墙

<p align="center">
  <img src="./docs/assets/architecture-dual-layer.png" alt="双层架构图：公开方法论层（core、packs、GitHub 与 pobbot.com 双源镜像）通过硬软双层隐私防火墙与本地私有层彻底隔离" width="100%" />
</p>

### 双层资产 + 旗舰垂类包（共 54 个公开原子）

| 层级 | 目录 | 规模 | 定位 |
| --- | --- | --- | --- |
| **Layer 1 · 标准核心** | [`core/agents/`](./core/agents/) | **41 个原子** | 跨项目通用的 9 大前缀标准库 + [`core/rules/atomic-orchestration.md`](./core/rules/atomic-orchestration.md) + **10 个确定性零 PII 技能脚本**（[`core/skills/`](./core/skills/)） |
| **Layer 1.5 · 2D 游戏工坊包** | [`packs/game-2d/`](./packs/game-2d/) | **9 个原子** | 确定性 Rust 核心 + Apple / Android / 3DS 薄壳 + 美术管线 + 仿真/E2E 测试 + 对抗试玩批评 |
| **Layer 1.5 · 行业研究包** | [`packs/industry-research/`](./packs/industry-research/) | **4 个原子** | 零代码旗舰研究团队：`find-industry` + `data-model` ⇄ `review-bear` → `note-research` |
| **Layer 2 · 本地私有 Overlay** | 仅存本机（永不入公库） | 你的专属 | 私有项目规则、客户资料、财务表格与本机路由环境 |

### 9 大正交前缀体系

为什么恰好是 **9 个前缀**——既不是模糊的两个标签（「执行」与「检查」），也不是五十个彼此重叠的岗位头衔？因为真实的专业协作可以自然拆解为 **4 个职责象限**，各自拥有清晰的优化目标与写入权限：

- **取证与定型（`find · data · design`）** — 先采集一手证据、用数据与模型验证，再锁定最小边界，避免未经推敲就仓促开工。
- **构建与交付（`dev · note · ops`）** — 在窄而互斥的写入范围内专注落地：工程代码、清晰文稿与研报，或部署与发布运维。
- **独立把关（`qa · review`）** — 严格只读的制衡搭档：`qa` 用真实测试与仿真证明行为；`review` 对安全、视觉质感、文案或投资逻辑握有对抗式否决权。
- **编制自治理（`team`）** — 持续巡检职责重叠、裁剪范围膨胀并守住上下文预算，让原子队列越用越精炼而非越堆越重。

| 前缀 | 权限模式 | 单一目标 | 制衡搭档（`⇄`） | 真实示例（研发 & 行研） |
| --- | --- | --- | --- | --- |
| **`find`** | 只读 | 在形成结论前采集一手事实、开源参照与原始信号 | `data · note` | `find-github`、`find-industry` |
| **`data`** | 只读 | 度量业务与性能指标、排障归因并搭建量化模型 | `design · find · review` | `data-perf`、`data-model` |
| **`design`** | 限定写入（方案） | 在动工前确定架构、接口、数据结构与体验边界 | `review · data` | `design-arch`、`design-game` |
| **`dev`** | 限定写入（代码） | 严格在指定写路径内编写与修改生产代码 | `qa · review` | `dev-game-rust`、`dev-game-apple` |
| **`note`** | 限定写入（文稿） | 将核实后的事实提炼为高管研报、README 与命名 | `find · review` | `note-readme`、`note-research` |
| **`ops`** | 限定写入（运维） | 负责部署、打包、清理与外部平台发布运维 | `qa · review` | `ops-cf`、`ops-clean` |
| **`qa`** | 只读（生产代码） | 通过单测、仿真与端到端实测证明真实运行表现 | `dev · ops` | `qa-game-sim`、`qa-game-e2e` |
| **`review`** | 只读 | 对安全、视觉、文案或研究逻辑行使独立对抗式否决 | `dev · design · data` | `review-security`、`review-bear` |
| **`team`** | 编制治理 | 审计原子重叠、裁剪越界职责并守护上下文预算 | `其余 8 大前缀` | `team-audit`、`team-build` |

#### 朴素英文命名律与上下文预算纪律

- **严格 `<prefix>-<role>` 语法**：通用标准核心采用清晰的两段式命名（如 `review-security`、`data-perf`、`note-readme`），垂类包按需增加场景段（如 `dev-game-rust`）。
- **朴素日常英文词**：用最直观的基础词锚定立场与权限，无论全球人类读者还是 AI 调度器，看一眼名字就能在 1 秒内判断它该做什么、能改什么，杜绝生僻缩写与内部黑话。
- **上下文预算铁律**：单条原子描述严格控制在 `<= 160 B`，整支队列路由清单总计 `<= 28 KB`，从机制上避免队列扩充后被宿主系统静默裁切。

### 硬 + 软双层隐私防火墙

> **方法论与原子结构开源；个人隐私、客户名称与真实业务数据永远只留在本地。**

- **本地自定义敏感词库（`~/.pob-atoms/deny-terms.txt`）**：每行写一个公司名、客户名、项目代号或个人标识（`chmod 600`，永不提交到任何仓库）。`--strict-oss` 会自动加载并对大小写不敏感匹配执行硬拦截。
- **机械门禁**：顶层目录白名单、`.gitignore` 锁死 `overlay/`、`data/`、`clients/`、`private/`、`notes/` 及原始数据/密钥文件（`*.env*`、`*.sqlite*`、`*.csv`、`*.xlsx`、`*.pdf`、`*.pem`、`*.key`）、15 条静态安全扫描、隐私泄露检测与 Antigravity `<subagents>` 字节预算（单条描述 `<= 160 B`，总计 `<= 28,000 B`）。
- **人工确认闸门**：任何反哺提交前，AI 必须先按抽象阶梯（[`PRIVACY_BOUNDARY.md`](./PRIVACY_BOUNDARY.md)）剥离业务上下文、向你展示完整脱敏 Diff，并等待你明确批准。

### 三档零门槛反哺通道

实战中沉淀出更锐利的审校规则或新垂类包？按最顺手的方式反哺社区：

| 档位 | 适用人群 | 提交方式 |
| --- | --- | --- |
| **Tier 1 · GitHub PR** | 习惯使用 `gh` 的开发者 | 按 `.github/PULL_REQUEST_TEMPLATE.md` 提交标准 Fork/分支 PR |
| **Tier 2 · 免 GitHub 中转通道** | 零代码用户与国内直连场景 | 人工确认脱敏 JSON 后提交至 `POST https://pobbot.com/api/atoms/submit`（服务端二次校验，审核通过后同步发布至镜像与 GitHub） |
| **Tier 3 · 2 分钟引导配置** | 希望获得个人 GitHub 主页署名 | 见 [`docs/CONTRIBUTE_NO_GIT.md`](./docs/CONTRIBUTE_NO_GIT.md)：用 `gh auth login --web` 8 位验证码或 `pob-atoms submit --web-url` 预填网页链接一键提交 |

---

## 核心文档与本地校验

- **AI 入口与索引**：[`llms.txt`](./llms.txt) · [`index.json`](./index.json) · [`AGENTS.md`](./AGENTS.md)
- **安全与贡献规范**：[`PRIVACY_BOUNDARY.md`](./PRIVACY_BOUNDARY.md) · [`docs/CONTRIBUTE_NO_GIT.md`](./docs/CONTRIBUTE_NO_GIT.md) · [`schemas/`](./schemas/)

```bash
python3 -m unittest discover -s tests -q
./bin/pob-atoms check --core . --strict-oss --json
```

## 开源协议

[MIT](./LICENSE)
