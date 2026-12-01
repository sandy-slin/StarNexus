# 运行目录、部署与自升级（1.15.0）

StarNexus 只部署**已提交**的代码：本地开发仓库里的某个提交，或 GitHub 上的 `x.y.z` 标签。不用官方安装包。

## 两个地方，各管各的

| 用途 | 位置 | 规则 |
|---|---|---|
| 开发 | `/Users/linsen/work/her/StarNexus-src`（唯一的 git 仓库）及 `…/her/debug/starnexus-<需求>` worktree | 只在这里改代码；运行目录里没有源码仓库 |
| 运行 | `~/.carher-feishu-agent/` | 只放这台 Bot 的配置、状态、日志、venv 和发布版本；不手改代码 |

```
~/.carher-feishu-agent/
├── config.toml  approval.secret  *.json  logs/  venv/  .local-deploy   （配置和状态，部署不碰）
├── releases/
│   ├── 1.14.0-1202912/        每个版本一个目录，部署后不再改
│   │   ├── bridge/  tests/  installers/launch-guard.sh  tools/deploy.py  tools/selfupgrade.py
│   │   └── RELEASE.json       tag、完整提交、来源（local/github/adopted）、部署时间、触发者、机器名
│   └── 1.15.0-xxxxxxx/
├── current -> releases/1.15.0-xxxxxxx       唯一表示「正在跑哪个版本」的地方
├── bridge -> current/bridge                  launchd 照旧 `python -m bridge.app`，plist 不用改
├── launch-guard.sh -> current/installers/launch-guard.sh
└── upgrade/  state.json（自升级记录）  mirror.git（GitHub 标签的本地镜像）  lock
```

看现在跑的是哪个版本：

```bash
ls -l ~/.carher-feishu-agent/current
~/.carher-feishu-agent/venv/bin/python ~/.carher-feishu-agent/current/tools/deploy.py --status
```

## 部署：`tools/deploy.py`

```bash
P=~/.carher-feishu-agent/venv/bin/python
D=~/.carher-feishu-agent/current/tools/deploy.py

# 开发完要在真机上验证：部署开发仓库 / worktree 里的某个提交（默认 HEAD，必须已提交）
$P $D --from local --repo /Users/linsen/work/her/debug/starnexus-<需求> [HEAD|<提交>|<分支>]

# 部署 GitHub 上的某个标签
$P $D --from github 1.15.0

$P $D --status        # 现在跑哪个版本、留着哪些版本
$P $D --rollback      # 切回上一个保留的版本并重启
```

一次部署做什么（任一步失败 ⇒ `current` 不动，或切回原来那个）：

1. 取代码：`local` 用开发仓库里的提交（ref 是 HEAD 且有未提交改动 ⇒ 拒绝）；`github` 把标签 fetch 进 `upgrade/mirror.git`。
2. `git archive` 导出 `bridge/ tests/ installers/launch-guard.sh tools/deploy.py tools/selfupgrade.py` 到 `releases/<tag|dev>-<提交前 7 位>/`，写 `RELEASE.json`。
3. 用服务的 venv 在新目录里跑全部单元测试（去掉会话继承的 `CARHER_HOOK_FLAVOR` / `CARHER_APPROVAL_DIR`）；不过 ⇒ 删掉这个新目录，结束。
4. 切链接（`current`、`bridge`、`launch-guard.sh` 各自原子替换）→ 清启动守卫的连崩计数 → 重启服务。**不等空闲，立刻停服部署**（开发时的规则）。
5. 90 秒内日志出现「桥已启动」和长连接 connected、进程号换新，之后 3 分钟一直 running、没再重启 ⇒ 成功。
6. 第 5 步不满足 ⇒ 切回上一个版本、重启、确认旧版本起来，删掉失败的版本目录。
7. 成功后只保留最近 3 个版本（`current` 永远保留）。

通知：成功、失败、回滚都私聊主人，并发到 `config.toml` 里 `[deploy] notify_chats` 列出的群（按 Bot 配，代码里不写死）。消息第一句写明**哪个 Bot**（从飞书读应用名）、哪台机器、哪个版本，并写明**触发者**（`定时自升级（每 6 小时）`、`开发者 --now 立刻部署`、`--trigger` 指定的人）。机器人不在群里时改用 `lark-cli --as user` 发群。

部署和自升级共用 `upgrade/lock`，同一时刻只跑一个。

## 自升级：`tools/selfupgrade.py`

定时任务 `com.starnexus.selfupgrade`（模板 `tools/com.starnexus.selfupgrade.plist`，把 `@HOME@` 换成主目录）每 6 小时跑一次 `current/tools/selfupgrade.py`，脚本跟着版本走，不用手动复制。

1. `git ls-remote --tags` 取最新 `x.y.z`；不比已装的新、或是坏版本 ⇒ 结束。
2. 服务在干活（`inflight.json` 非空，或最近 3 分钟有会话活动）⇒ 下一次再来；`--now` 跳过这一条。
3. 调 `deploy.py` 的同一套流程部署 `--from github <标签>`。
4. 测试不过或起不来 ⇒ 记坏版本，不再自动重试，直到出现更新的标签；取代码失败 ⇒ 不记坏版本，下一拍再试。

```bash
U=~/.carher-feishu-agent/current/tools/selfupgrade.py
$P $U --dry-run          # 只看有没有新标签
$P $U --now              # 立刻装最新标签，不等空闲
$P $U --tag 1.15.0       # 人工装指定标签（绕过坏版本记录）
launchctl kickstart gui/$(id -u)/com.starnexus.selfupgrade
```

记录在 `~/.carher-feishu-agent/upgrade/state.json`，日志在 `~/.carher-feishu-agent/logs/selfupgrade.log`。

## 多账号（1.17.0）：一台机器接两个飞书应用

两个应用（例如 Her remote · Flash 和 Remote-Air）都能看到、接着聊同一批会话：会话本来就是扫 `~/.claude`、`~/.codex` 得来的，不属于哪个 Bot。

**只有一个账号时什么都不变**：`config.toml` 里没有 `[instance]` 这一节 ⇒ 锁、目录、部署流程和以前一字不差。

| | 主账号 | 第二个账号（名字 `air`） |
|---|---|---|
| 运行目录 | `~/.carher-feishu-agent/` | `~/.carher-feishu-agent-air/`（`config.toml`、状态、日志、`releases/`、`current`；不放 venv，用主账号那份） |
| `config.toml` | 加一行空的 `[instance]` | `[instance]` 下 `name = "air"`，`[feishu]` 填这个应用的 app_id / secret / 主人 open_id |
| 单实例锁 | `~/.feishu-agent-bridge.lock`（不变） | `~/.carher-feishu-agent-air/bridge.lock` |
| 桥自己的 Claude 配置 | `~/.claude-feishu-bridge`（不变） | `~/.claude-feishu-bridge-air` |
| launchd | `com.carher.feishu-agent` | `com.carher.feishu-agent.air` |

- 有 `[instance]` ⇒ 发消息前先拿跨进程的会话锁（`~/.starnexus-locks/sessions/`）：两个 Bot 同时往一个会话发，后到的那个直接回「另一个飞书账号正在给这个会话发消息」，不会分叉。
- `deploy.py` / 自升级只在主账号上跑：主账号装好、起来、稳定后，**同一个提交**装到每个 `~/.carher-feishu-agent-<名字>/`（不重复跑测试），各自重启、各自确认、各自起不来各自切回。`--status` 一起列出。
- 同一个 app_id 只能有一个进程接（飞书长连接随机投递）；第二个账号别和别的机器共用应用。
- 第二个账号的主人 open_id 要用**它自己的**应用查（open_id 按应用分），或者让主人私聊它发配对码。
- 会话群是各 Bot 自己建的；同一个会话在两个 Bot 下各有一个群。
- 🔴 **飞书个人版租户的群里不显示快捷工具栏**（2026-12-01 实测，非官方文档结论）：Remote-Air（个人版 `112c2839…`）和 Flash（企业版）
  两边 `im:chat` 都已授权、5 个按钮配置一致、群上 `toolkit_ids` 都是这 5 个，重新发版 + 重绑后，Flash 群显示、Remote-Air 群不显示。
  私聊的 Bot 菜单个人版正常。个人版群里用 `/h` 卡上的按钮代替（停下、模型、进度都在）。
- 个人版租户的私聊 lark-cli（企业账号）读写不了 ⇒ `live_regression.py` 只能跑企业版那个 Bot；个人版的要在手机上验。

## 坑

- 本网络到 `github.com:22` 常超时：`~/.ssh/config` 里 `Host github.com` 改走 `ssh.github.com:443`。443 偶尔也会在握手阶段卡住约 90 秒，所以访问 GitHub 的 `ls-remote` / `fetch` 每次都有硬超时，失败或卡住隔 10 秒重试，最多 3 次；3 次都不行才算这一轮失败（不记坏版本，下一轮再试）。
- 从挂在 bridge 下面的会话（飞书里让 Claude/Codex 部署）直接跑 `deploy.py`，重启服务时会把部署进程一起杀掉。这种情况用定时任务跑：`launchctl kickstart gui/$(id -u)/com.starnexus.selfupgrade`（装标签），或 `launchctl submit` 一个一次性任务。从 Codex App / 终端起的会话不受影响。
- 首次迁移（只做一次）：`$P tools/deploy.py --adopt <tag>-<提交前 7 位>`，把现有 `bridge/` 原样登记成第一个版本并换成链接，不重启服务；原目录改名为 `bridge.pre-adopt-<时间>`。

## 官方更新与上报

- `~/.carher-feishu-agent/.local-deploy` 存在 ⇒ 桥内置的官方自动更新跳过，诊断里的「服务端最新版」不再查官方源，飞书里发「更新」只报 GitHub 自升级状态。
- 启动守卫 `launch-guard.sh` 在有 `.local-deploy` 时不向官方服务器上报崩溃。
- 不要在这台机器上运行官方安装命令（`curl … install.sh | bash`），它不认 `.local-deploy`，会整体覆盖。

## 验收记录

| 编号 | 用例 | 结果 |
|---|---|---|
| DP-01~DP-18 | 单元测试（`tests/test_deploy.py`，真 git 仓库 + 真文件系统）：迁移不改代码、未迁移拒绝部署、本地提交部署并切 current、只导出运行需要的文件、带标签按标签命名、有未提交改动拒绝、测试不过不切且删目录、测试不继承钩子环境变量、起不来切回、启动后崩溃切回、只留 3 个版本、同一版本不重启、重启前清守卫计数、GitHub 标签进镜像、GitHub 只认 x.y.z、通知写明 Bot/版本/提交/触发者、通知群来自配置、手动回滚 | 通过 |
| DP-19~DP-20、UP-15 | 单元测试：GitHub 取标签卡住 / 超时后重试成功、3 次都失败不切版本并报失败、查标签失败一次后重试装上 | 通过 |
| UP-01~UP-14 | 单元测试：标签排序、已是最新、新标签经部署器装上并登记、测试不过记坏版本、回滚记坏版本、取代码失败不记坏版本、忙时等 / `--now` 照装、只看不装、不向官方上报、「更新」回话 | 通过 |
| 1.2.x~1.14.0 | 旧的 rsync 覆盖式升级（UP-16~UP-25 真机记录见 git 历史 `docs/selfupgrade.md`） | 已被 1.15.0 取代 |
