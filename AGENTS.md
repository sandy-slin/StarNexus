# Remote Control 协作入口

本仓库由 Codex 和 Claude 共同开发。两者必须遵循同一份规则：本文件是项目级入口，具体操作细节按下面的索引读取，不在这里复制完整流程。

## 开始任务

- 先检查 `git status`，保留已有修改，不覆盖用户改动。
- 每个需求从最新 `main` 建独立工作区和 `codex/` 或 `claude/` 开发分支；**合回 `main` 的前提是 `main` 的最新变更已经合入开发分支、且回归在开发分支上全过**，合回后第一件事打 `x.y.z` 标签，详见 [`docs/dev-release.md`](docs/dev-release.md)。
- 开发代码和运行代码分开放：只在 `StarNexus-src` 和 `debug/starnexus-*` worktree 里改代码；`~/.carher-feishu-agent` 只放配置、状态和 `releases/` 版本，`current` 链接表示正在跑的版本，不手改。
- 开发中要部署新版本 ⇒ 提交后 `deploy.py --from local`：**立刻停服部署，不等空闲**；新版本起不来 ⇒ **自动切回**上一版并重启。定时自升级那一拍仍然让着人用，忙就等下一次。
- 先读与当前任务相关的细节文档，再修改代码。
- 代码逻辑发生变化时，必须完成仓库测试、同步本机运行目录、重启后台服务，并核对运行状态。
- 只在目标 bot `Her remote · Pro` 和目标 MacBook Pro2 上做真实飞书验收；不要误操作“林森的her”。
- 所有真实飞书回归中新建的**临时测试群**必须在用例结束后自动解散；先登记本轮创建的 chat_id，`finally` 中确认测试命名、普通群类型和当前测试用户是群主后再解散并核实结果。校验不明 / 解散失败则保留群、让回归失败并记录 chat_id；不得按名字搜索或清理基线已有群、真实会话群。产品正常归档不自动解散群。操作细节见 [`docs/runtime-delivery.md`](docs/runtime-delivery.md)。
- 所有交付物必须放在本仓库并由 Git 管理；交付前不得留下未跟踪的交付文件，必须提交并记录提交 SHA。
- 每次向 GitHub 推送前，必须先把远端同步到本地（`git fetch origin` + `git pull --rebase origin main`），再推送；禁止强推。步骤见 [`docs/runtime-delivery.md`](docs/runtime-delivery.md)。
- 临时文件、日志和运行时备份不得混入交付；最终说明必须明确交付文件路径、提交 SHA 和验证结果。

## 细节文档索引

| 任务 | 必读文档 | 关键要求 |
|---|---|---|
| 开发分支、合并、版本标签 | [`docs/dev-release.md`](docs/dev-release.md) | 基于最新 main、回归全过才合并；合并后先打 `x.y.z` 标签 |
| 选择操作手册和交付规则 | [`docs/operations.md`](docs/operations.md) | 先按任务类型读取对应细节；所有交付必须有 Git 提交 |
| Computer Use、飞书真实验收 | [`docs/computer-use.md`](docs/computer-use.md) | 按目标确认、操作、结果三段验收；客户端画面未确认时不能宣布完成 |
| 常驻菜单更新和发布 | [`docs/menu-update.md`](docs/menu-update.md) | 源码、能力、版本、客户端四层分别验收 |
| 运行目录、部署、自升级、官方更新屏蔽 | [`docs/selfupgrade.md`](docs/selfupgrade.md) | 只部署已提交的代码；`deploy.py` 测试不过不切、起不来切回；自升级只认 `x.y.z` 标签；通知写明 Bot 和触发者 |
| 后台同步、回归和交付 | [`docs/runtime-delivery.md`](docs/runtime-delivery.md) | 同步运行目录、重启服务、跑回归、提交并推送 GitHub，记录 SHA |
| 常驻菜单结构、节点限制、事件订阅和版本发布 | [`bridge/botmenu.py`](bridge/botmenu.py)、[`bridge/menu_heal.py`](bridge/menu_heal.py) | 先跑 `validate_tree()`；菜单形状变化必须发布新版本 |
| 菜单版本号回归 | [`tests/test_menu_version.py`](tests/test_menu_version.py) | 覆盖整点前十分钟等前导零场景 |
| 新建会话、建群、模型和权限 | [`bridge/fleet/nscard.py`](bridge/fleet/nscard.py)（一张卡）、[`bridge/fleet/newsession.py`](bridge/fleet/newsession.py)、[`bridge/fleet/chatbind.py`](bridge/fleet/chatbind.py)、[`bridge/fleet/model.py`](bridge/fleet/model.py) | 以代码和测试为准，真实群聊必须在目标 bot 上核对 |
| 群进展通知 | [`bridge/fleet/grouppush.py`](bridge/fleet/grouppush.py) | 需要人介入必须推送；普通过程更新不刷屏 |
| CEO 编排 | [`bridge/fleet/ceo.py`](bridge/fleet/ceo.py) | CEO 负责拆分、派发、汇总、仲裁和向人请求决策 |
| 产品定义：完全控制 Claude / Codex | [`docs/product/full-control.md`](docs/product/full-control.md) | 新功能先对照能力矩阵和验收用例 FC-01~FC-20 |
| 用户操作梳理（1.9.4） | [`docs/product/ux-review-1.9.4.md`](docs/product/ux-review-1.9.4.md) | 改菜单 / 卡片前先对照，入口要收敛不堆砌 |
| 阶段二：董事长 / CEO | [`docs/product/ceo-design.md`](docs/product/ceo-design.md) | 只复用阶段一能力；按 2.0.0~2.3.0 拆版，验收 CEO-01~12 |
| 董事长模式 2.x：专职岗位、证据门禁、CEO 卡片 | [`chairman-prd.md`](docs/product/chairman-prd.md)、[`chairman-architecture.md`](docs/product/chairman-architecture.md)、[`chairman-test-plan.md`](docs/product/chairman-test-plan.md)、[`bridge/roles/`](bridge/roles) | 改阶段一行为先进 PRD §9 改动点清单；岗位只改 md；交付要有证据；验收 CHA-01~16 |
| 中途插话（一轮在跑时插一句） | [`docs/product/steering.md`](docs/product/steering.md) | **新接入的工具必须支持插话**（`tests/test_steer_required.py` 把关）；不支持就退回排队并明说；Codex App / codex 升级后先跑 `docs/research/steering-probes/codex_daemon_probe.py` |

## 代码变更后的最低门禁

1. 运行针对性测试和 Python 语法检查。
2. 运行完整测试；依赖缺失时记录为环境阻塞，不能把部分通过写成全量通过。
3. 将交付文件加入 Git，提交并记录提交 SHA；不能以本地未提交文件作为交付结果。
4. 核心更新提交后立即推送到 GitHub（`origin main`）。每次推送前必须先把远端同步到本地（`git fetch` + `git pull --rebase origin main`），有新提交时重跑测试，再扫描密钥并推送；细节见 [`docs/runtime-delivery.md`](docs/runtime-delivery.md)。
5. 用 `deploy.py --from local` 部署这个提交（自动测试、切 `current`、重启、确认连上飞书、失败切回）。
6. `deploy.py --status` 核对 `current` 指向该提交，确认服务 `running`。
7. 对飞书功能做 Computer Use 实测；只看到服务端回执不算客户端验收通过。

## 结果记录

关键过程、根因、提交、测试、部署状态和遗留问题写入项目记录。需要林森事后关注的事项使用红色字体标注；不要记录密钥、access token、app secret 或完整授权链接。项目记录本身不替代代码仓库交付，代码、测试和操作文档必须先在 Git 中提交。
