# Zero-Git Contribution Guide / 零 Git 贡献指南 (`CONTRIBUTE_NO_GIT.md`)

**English** | **中文**

You do **NOT** need to know Git, SSH keys, or even own a GitHub account to improve `pobbot-atoms`. Your local AI handles all formatting, privacy scrubbing, and verification for you.

你完全**不需要**懂 Git、不需要配置 SSH 密钥，甚至不需要先注册 GitHub 账号，就能把实战沉淀的好方法论反哺给社区。所有脱敏、校验与打包都由你的本地 AI 自动完成。

---

## Option A · Fastest: Zero-GitHub Account Relay (Tier 2 · 30 Seconds)

**Best for**: Industry researchers, analysts, non-coders, and users in China where GitHub may be slow or unreachable.

1. Tell your AI: *"De-personalize this improvement, run `--strict-oss`, show me the clean preview, and prepare a Tier 2 relay submission under my handle `<your-handle>`."*
2. Your AI runs:
   ```bash
   ./bin/pob-atoms submit \
     --file packs/industry-research/agents/review-bear.md \
     --via-relay \
     --handle "<your-handle>" \
     --title "feat(research): add cyclicality check to review-bear" \
     --rationale "Caught peak-cycle margin extrapolation during sector review" \
     --counterpart "data-model" \
     --dry-run --json
   ```
3. You inspect the sanitized preview and explicitly confirm: **"Approved, send via relay."**
4. Your AI submits the JSON bundle to `https://pobbot.com/api/atoms/submit`.
   - The relay server runs strict server-side sanitization + rate limiting and **never accepts private/overlay files**.
   - Once approved, the change publishes to **both** `https://pobbot.com/atoms/` and GitHub (`ruskalong/pobbot-atoms`) with your chosen handle attributed.

### 选项 A · 最快方式：免 GitHub 账号中转提交（Tier 2 · 30 秒完成）

1. 告诉你的 AI：「把刚才这套可复用的方法论脱敏，跑 `--strict-oss` 检查，给我看脱敏预览，并准备用署名 `<你的昵称>` 走 Tier 2 中转提交。」
2. AI 会自动先脱敏、再运行本地隐私防火墙，并展示完整预览。
3. 你肉眼确认不含任何客户名/公司名/隐私数据后，明确回复：**「确认脱敏无误，提交」**。
4. AI 将脱敏后的 JSON 包提交至 `https://pobbot.com/api/atoms/submit`（服务端会再次执行严格隐私扫描与限流，绝不接收任何私有文件）。审核通过后会同时发布到 `pobbot.com/atoms/` 国内镜像与 GitHub 主仓库，并署你的名字。

---

## Option B · 2-Minute Guided GitHub Onboarding (Tier 3 · Personal GitHub Attribution)

**Best for**: Non-coders who want their own GitHub profile credited on the PR, with zero SSH/PAT complexity.

### Playbook for Your Local AI
1. **Check silently first**: Run `gh auth status`. Never ask the user to generate SSH keys or Personal Access Tokens (PATs).
2. **If no GitHub account yet**: Guide the user to create a free GitHub account in a browser (takes ~2 minutes: email + username + password only).
3. **One-time 8-digit browser sign-in (if `gh` is installed)**:
   - Run `gh auth login --web` -> display the 8-digit code -> user pastes it in the browser and clicks **Authorize**. Done!
4. **Zero-CLI Browser Fallback (No `gh`, No `git` installed)**:
   - Run:
     ```bash
     ./bin/pob-atoms submit \
       --file packs/industry-research/agents/review-bear.md \
       --web-url \
       --title "feat(research): add cyclicality check to review-bear" \
       --json
     ```
   - Give the generated pre-filled `https://github.com/ruskalong/pobbot-atoms/new/main?...` link to the user.
   - The user opens the link in their browser and clicks one green **"Propose changes"** button!

### 选项 B · 2 分钟无痛引导注册 GitHub（Tier 3 · 个人 GitHub 主页署名）

1. AI 会先静默检查本机 `gh auth status`，**绝不**让你折腾 SSH 密钥或 Token。
2. 如还没有 GitHub 账号，在浏览器 2 分钟免费注册（仅需邮箱 + 用户名 + 密码）。
3. 若本机装有 `gh`：AI 运行 `gh auth login --web`，你在浏览器输入 8 位一次性验证码点授权即可。
4. 若本机完全没装 `git`/`gh`：AI 运行 `pob-atoms submit --web-url` 生成预填好的 GitHub 网页链接，你点开链接后只需在网页上点一次绿色的 **「Propose changes」** 按钮即可完成提交！
