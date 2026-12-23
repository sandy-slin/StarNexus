# 后台同步、回归与 Git 交付

## 代码变更后的顺序

1. 先跑针对性测试、语法检查和 `git diff --check`。
2. 用项目虚拟环境跑完整测试；依赖缺失时记录环境阻塞，不把部分通过写成全量通过。
3. 将代码、测试、文档等交付物加入 Git，提交并记录完整 SHA。
4. 部署这个提交：`~/.carher-feishu-agent/venv/bin/python ~/.carher-feishu-agent/current/tools/deploy.py --from local --repo <工作区>`。它导出到 `releases/`、跑测试、切 `current`、重启、确认连上飞书，起不来自动切回（见 [`selfupgrade.md`](selfupgrade.md)）。
5. `deploy.py --status` 核对 `current` 指向刚才的提交。
6. 确认 launchd 为 `running`，日志出现飞书连接成功（第 4 步已自动检查，这里人工再看一眼）。
7. 按 [`computer-use.md`](computer-use.md) 做真实验收，按 [`menu-update.md`](menu-update.md) 做菜单验收。
8. 跑真机回归 `SN_DM_CHAT=<林森和 Her remote · Pro 的私聊 chat_id> python3 -u tests/live/live_regression.py`：以林森身份经 lark-cli 发命令、读回群消息判定，覆盖新建 Claude / Codex 会话、群里接着聊、/find。要在前台跑（后台跑会随 shell 退出被杀掉）；它只证明服务端结果，卡片点按和客户端画面仍按第 7 步用 Computer Use 复核。

## 测试群收尾

- 群绑定是持久路由，不是最近使用缓存。新建群不能按数量淘汰旧群（包括关闭转发的记录）。回归前后对比业务群的群号、工具、会话和启用状态，确认未丢失；只有已确认解散的临时群可清理其本机绑定。

- 直接建群回包 `2200` 不代表没建成。预检和 CEO 测试用随机群名，按精确群名、时间、Pro 可读、群主、私有内群和人数核实后登记回收；无法确认时停止，不能换名重建或按前缀解散。

- 需要建群的用例先自动跑 `group_probe`，也可单独指定此用例。确认目标私聊与服务应用一致，由服务建一个随机命名的临时群，再用 CLI 用户身份解散并回读；未通过就停止，先解决权限或调用方式。仅查总览无需建群。
- 真实测试（含 Computer Use）必须放在 `test_group_scope()` 内，建群前用 `expect_group` 指定工具与测试项目；直接创建的临时群用 `register_test_group(chat, name)` 登记。CEO 子群按测试主群、任务、会话和新增绑定关联。不按前缀清理并行群、旧群或业务群。
- 用例结束无论成功或失败都在 `finally` 中核对登记的精确名称、普通内群、仅一名用户且本人是群主。解散后聊天记录不保留。成功回读 `dissolved` / `dissolved_save` 或明确错误码 232009 才算通过，不能把无权访问当已解散。
- 运行时独占锁；`~/.carher-feishu-agent/test-groups-pending.json` 原子保存已登记的 ID 和群名，重跑先处理未完成记录。无法核验立即停止，不覆盖运行中的绑定文件。CEO 本地 E2E 不建飞书群。

## 不让安装包覆盖仓库代码

本机运行目录只装仓库里已提交的版本（`releases/` + `current`），不走安装包。`~/.carher-feishu-agent/.local-deploy` 存在时，自动更新一律跳过（`bridge/selfupdate.py`）。2026-11-17 04:43 发生过一次：自动更新装回 20261116 的旧包，覆盖了已修好的 `codex queue` 参数等改动，群里发给 Codex 的消息全部失败。这个标记文件不要删；每次同步后核对一次关键文件里的新函数还在。升级只走 GitHub 标签，见 [`selfupgrade.md`](selfupgrade.md)。

## Git 交付门禁

- 所有交付文件必须在仓库中，不能只存在于 `/tmp`、运行目录或聊天附件。
- 交付前检查 `git status --short --branch`：交付文件不能是 `??`，也不能有未说明的修改。
- 最终说明必须给出提交 SHA、交付文件路径、测试结果、部署状态和遗留问题。
- 临时日志、密钥、access token、app secret 和完整授权链接不得提交。

## 推送到 GitHub

- 远端：`origin` = `git@github.com:sandy-slin/StarNexus.git`。开发在 `codex/` 或 `claude/` 分支上进行，合回 `main` 和打标签按 [`dev-release.md`](dev-release.md)；下面的同步规则对开发分支和 `main` 都适用。
- 核心更新提交后立即推送：功能代码、测试、产品定义、操作手册、菜单变更。不要攒到最后一起推。
- 每次推送前先把远端同步到本地，顺序固定：
  1. `git fetch origin`，再 `git pull --rebase origin main`。Codex 和 Claude 都可能推送过，不能假设本地是最新的。
  2. 有冲突就在本地解决，保留双方的有效修改；不能用丢弃对方修改的方式解决。
  3. 同步进来新提交时，重跑完整测试；代码有变化还要按本文“代码变更后的顺序”同步运行目录并重启服务。
  4. 用 `git diff origin/main..main` 扫一遍密钥、access token、app secret、私钥；有命中就先移除，不推送。
  5. 最后 `git push origin main`。
- 只用普通推送；不强推、不改写已推送的历史。推送仍被拒时，回到第 1 步重新同步。
- 推送后 `git status -sb` 应显示与 `origin/main` 一致，交付说明里写明已推送的 SHA。

## 结果记录

项目记录写根因、决策、提交、测试、同步、重启、飞书版本和客户端证据。需要林森事后关注的事项用红色字体标注。项目记录不替代 Git 交付。

## 手工改 chat_binds.json（清理测试群绑定）

- 服务是 `KeepAlive`：`launchctl stop` 之后会马上被拉起来，改完的文件会被正在运行的服务写回去（2026-11-19 清理的 11 个测试群绑定就是这样又回来了）。
- 正确做法：`launchctl bootout gui/$(id -u)/com.carher.feishu-agent` 卸载 → 备份并改 `chat_binds.json` → `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.carher.feishu-agent.plist` 重新加载 → 重启后再读一次文件，确认条数没变。
