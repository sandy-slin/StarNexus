# 中途插话（steering）：调研结论与实现方案

> 状态：**2.1.0 已实现 Claude（会话群、私聊、新建会话第一轮）、opencode（新建 / 接着聊）和 Codex（新建 / 接着聊、App 或终端占着的会话走共享服务）的中途插话**。验收用例 FC-38~FC-43 见 [`full-control.md`](full-control.md) §8。
>
> 1.7.0 范围：会话群 / 对话模式里，**桥自己起的** Claude 那一轮（`ClaudeAdapter._run_streaming`，stream-json 输入开着）。
> 1.8.0 补上：私聊里桥自己跑的 Claude（`ClaudeRunner`）、Claude 新建会话的第一轮、opencode 接着聊的那一轮。
> 1.9.0 补上：Codex 接着聊的那一轮（发送通道从一次性 `codex exec resume` 换成按轮的 `codex app-server`）。
> 2.1.0 补上：Codex / opencode 新建会话的第一轮；**回执分档**（见下表），不再把「排队」或「传输成功」说成「已经改向」。

> 🔴 **不在范围**：Cursor（桥只能单向发送）；桌面 App 私有 `codex app-server` 占着会话时的跨端插话（见 §8）。

## 0. 当前行为矩阵（2.1.0，先看这张表）

| 入口 | 桥自己起的那一轮 | 电脑终端 / App 里开着的会话 | 回执口径 |
|---|---|---|---|
| Claude 会话群 | 写进它 stdin，同一轮读 | 走会话间信使，进它的输入队列（**不打断当前工具调用**） | 桥自己起的那一轮：「↪️ 已插进正在跑的这一轮的输入流，尚未确认 Claude 已改向。」（写进 stdin 即回）；终端 / 信使那条：「Claude 终端已收到，尚未确认是否在当前轮处理。」 |
| Claude 私聊（桥自己跑的） | 写进它 stdin，同一轮读 | 不适用 | 同上 |
| Claude / Codex / opencode **新建会话的第一轮** | 同上（会话号先定好、先登记） | 不适用 | 同上 |
| Codex 接着聊 | `turn/steer`（同一 turnId） | App / 终端占着 ⇒ 走共享守护进程 `turn/steer`；共享服务没加载这个会话 ⇒ 排队 | 「↪️ 已插进正在跑的这一轮。Codex 已接收，当前工具继续运行。」/ 排队时明说「排在它后面」 |
| opencode 接着聊 | 常驻服务 `delivery: steer` | 终端里的会话连不上 ⇒ 排队 | 「↪️ 已插进正在跑的这一轮。OpenCode 已接收，执行结果以最终回复为准。」 |
| Cursor | 不支持 | 不支持 | 明说「插不进」，不假装 |

**回执分档（群里原话）**：

| 档 | 什么时候 | 群里说什么 |
|---|---|---|
| 已送进输入通道 | Claude 回显 / 信使落地（**还没确认它在当前轮读到**） | 「Claude 终端已收到，尚未确认是否在当前轮处理。」 |
| 已插进本轮 | Codex 回同一 turnId / opencode 回 delivery=steer | 「↪️ 已插进正在跑的这一轮…」 |
| 原生排队 | 工具明确回了 queue | 「当前轮无法插入，Codex 已确认排在它后面…」 |
| 未确认 | 请求可能已写入、但回执丢了 | 「未确认…送达，未自动重发。**请勿重复发送**」 |
| 插不进 | 工具明确拒绝（这一轮已结束 / 不支持 / 共享服务没这个会话） | 「这一轮已经结束或不是从飞书起的，插不进去。」 |
| 最终完成 | 这一轮跑完 | 正常贴回复（只贴一次） |

🔴 **未确认是终态**：不重发、不排队、不改走第二条通道。已经交给信使 / 工具但回执丢了，只能让用户去看一眼会话。

## 0.1 怎么验证（2.1.0）

1. 单测：`~/.carher-feishu-agent/venv/bin/python -m unittest discover -s tests -t .`（791 条，含 `tests/test_steering_coordination.py`）。
2. 真机回归（用林森身份给 **Her remote · Pro** 发命令，读回群消息判定）：
   ```
   SN_DM_CHAT=<私聊 chat_id> python3 -u tests/live/live_regression.py steer_claude steer_dm steer_first_turn steer_opencode steer_codex
   ```
   用例会自己建群、断言「插进同一轮、原任务没做完、只回一次」，结束后解散本轮建的群。
3. 探针（Codex 升级后必跑）：`python3 docs/research/steering-probes/codex_daemon_probe.py`，打印 PASS 才算共享服务可用。
4. 客户端画面（按钮、进度卡、群里那句「已插进」）按 [`../computer-use.md`](../computer-use.md) 在 MacBook Pro2 上复核；服务端回执不等于客户端验收通过。

## 1. 要解决的问题

会话一轮还在跑时，用户在飞书里再说一句话，这句话现在只能**排队**：私聊回「前面还有 N 条在跑，这条排上了」，
会话群回「上一条还在发，等它回来再说」。用户想纠偏（“别改那个文件”“换个思路”），只能等它跑完，或者 `/stop` 后重说。

目标：一轮在跑时，新发的话**插进正在跑的这一轮**，它在下一步就看到并调整方向；不支持的工具明说“这一轮结束后再处理”。

## 2. 调研结论（2026-11-18 本机实测，一次性目录，已清理）

三种工具的 CLI 都支持在一轮进行中插话。实测方法相同：第一句让它逐条执行 10 次 `sleep 3 && date >> log.txt`，
约 20 秒后插一句“立即停止剩下的 sleep，只回复 STEER-OK”。脚本在 [`docs/research/steering-probes/`](../research/steering-probes/)。

| 工具 | 版本 | 接口 | 结果 |
|---|---|---|---|
| Codex | codex-cli 0.167.0 | `codex app-server`（stdio JSON-RPC）：`turn/start` 开一轮，`turn/steer {threadId, expectedTurnId, input}` 插话，`turn/interrupt` 停 | ✅ 插话返回同一个 turnId；只跑了 1 次 sleep 就停，同一轮结束，回 STEER-OK |
| Claude | Claude Code 2.1.327 | 常驻 `claude -p --input-format stream-json --output-format stream-json --replay-user-messages`，往 stdin 再写一条 user 消息 | ✅ 跑了 2 次 sleep 后停，只出 1 个 result，回 STEER-OK；`--replay-user-messages` 在 1 秒内回显插话，可当送达回执 |
| opencode | v2.0.15 | 后台服务 HTTP：`POST /api/session/{id}/prompt`，`delivery: "steer"`（另有 `queue`）；`POST .../interrupt` 停 | ✅ 跑了 2 次 sleep 后停，回 STEER-OK |
| Cursor | — | 桥只能单向发送 | ❌ 不支持，退回排队 |

几点细节：

- **Codex** 的 `expectedTurnId` 必须是当前在跑的那一轮，不匹配直接报错。这正好防止“上一轮已经结束、插话落成新一轮”的误判，失败时退回排队即可。
- **Claude** 插话不会另起一轮，模型在当前工具调用结束后读到新消息。进程要一直开着，stdin 关掉才退出。
- **opencode** 的 `prompt` 本身就是“持久入队 + 调度”，`delivery` 决定插进当前这一轮还是排到下一轮；`inbox` 接口能看还没送达的条目，也能撤回。
- **终端 / App 里开着的会话**：Claude 走会话间信使（能进它的输入队列，但不打断当前工具调用）；Codex 走官方共享守护进程（见 §8）。都不通时排队或提示到电脑上操作。

## 3. 交互定义

- **默认插话**：会话在跑、工具支持、而且这一轮是桥自己起的 ⇒ 新消息直接插进去。先回一句「↪️ 已插进正在跑的这一轮」，收到工具回执（Claude 回显 / Codex 返回 turnId / opencode 返回 delivery=steer）后才算送达。
- **退回排队**：工具不支持、会话在终端里开着、或插话失败（这一轮恰好刚结束）⇒ 照旧排队，并说清楚「这一轮结束后再处理」。
- **不再回“等它回来再说”**：会话群里同一个会话在跑时，第二句不再拒收，按上面两条处理。发给**别的**会话的那条还在跑时仍然拒收（一个私聊同一时间只跟一个会话说话）。
- **`/stop` 不变**：停整轮。Codex 用 `turn/interrupt`，opencode 用 `interrupt`，Claude 关 stdin 并停进程。
- **状态卡**：不另刷消息，也不在进展卡上加「插话 N 条」那一行 —— 每句插话各回一条分档回执（§0），进展卡照旧只写这一轮在做什么。
- **结果**：插话和原任务属于同一轮，最后只贴一次回复。
- **斜杠命令和卡片按钮不当插话**：`/stop`、`/h` 等照旧在拿锁之前处理。

## 4. 实现方案

### 4.1 能力声明

`bridge/fleet/model.py` 的 `CAPS` 给 claude、codex、opencode 加 `"steer"`；cursor 不加。菜单、提示语一律按 `can(tool, "steer")` 判断，不写死工具名。

### 4.2 统一接口

`Adapter` 新增两个方法，默认实现返回“不支持”：

- `steer(session_id, text) -> SteerResult`：`ok / queued / unsupported / failed`，带一句给用户看的说明。
- `is_steerable(session_id) -> bool`：这一轮是桥自己起的、进程还活着、在跑。

桥这边只在两处改分支：私聊的 `_run_locally`（`session.lock` 被占时）和会话群的 `_maybe_send_to_fleet`（`_fleet_inflight` 命中同一个会话时）。先试 `steer`，不是 `ok` 再走原来的排队逻辑。

### 4.3 各工具改造

| 工具 | 现在 | 改成 | 要处理的 |
|---|---|---|---|
| Codex | 每轮 `codex exec` 一次性进程 | 桥内常驻一个 `codex app-server` 子进程（stdio），按 thread 管理；一轮 = `turn/start`，插话 = `turn/steer`，停 = `turn/interrupt` | 审批请求改从 app-server 的 server request 回（和现有审批卡对接）；权限档位映射到 `sandbox` / `approvalPolicy`；app-server 崩了自动重启并 `thread/resume`；它是实验功能，版本升级要跑探针回归 |
| Claude | 每轮 `claude -p --resume` 一次性进程，`--output-format json` | 一轮在跑期间用 stream-json 输入输出，插话写 stdin；收到 `result` 后关 stdin，进程退出（**不做长期常驻**） | 结果解析从单个 json 改成逐行事件；审批钩子、`--setting-sources ""`、allowed/disallowed tools 原样保留；FleetJobs 登记、防分叉锁、`inflight.json` 断点续跑不变 |
| opencode | 每轮 `opencode run --standalone` | 插话时调 `opencode api POST /api/session/{id}/prompt`，`delivery: steer`；一轮的启动方式暂不变 | `--standalone` 起的是私有服务，插话要连到**同一个**服务：改成桥固定起一个私有服务（`--server` 指过去），否则插不进去 |

### 4.4 选择和取舍

- **Claude 只在一轮期间保持进程**，不做会话级常驻。常驻要处理空闲回收、内存、和终端抢同一个会话，收益只是省掉每轮启动的几秒。按轮开关的进程和现在的生命周期一致，防分叉锁不用重写。
- **Codex 改走 app-server**，而不是 `codex queue`。`queue` 是排到下一轮，达不到“插进当前这一轮”；app-server 的 `turn/steer` 实测能插进去。代价是换掉整条 Codex 发送通道，风险最大，所以放最后做、单独回归。
- **插话默认开启**，不加开关。用户在一轮跑着时说话，本意多半是纠偏；如果只想排队，等它回完再说即可。

### 4.5 分步交付

1. `1.7.0`：能力声明 + 桥的分支逻辑 + **Claude** 插话（改动面最小，覆盖默认工具）。
2. `1.8.0`：**opencode** 固定私有服务 + `delivery: steer`。
3. `1.9.0`：**Codex** 发送通道换成 app-server，`turn/steer` / `turn/interrupt`，审批对接。

每一步都按 [`dev-release.md`](../dev-release.md)：开发分支 → 全量单测 → 部署 → 真机回归 → Computer Use 实测 FC-38~FC-43 → 合并打标签。

## 5. 风险

- <span style="color:red">Codex app-server 是实验功能，协议可能随 codex 升级变化。每次 codex 升级要先跑 `docs/research/steering-probes/codex_probe.py`，不通过就把 Codex 的 `steer` 能力关掉，退回排队。</span>
- <span style="color:red">插话会改变正在跑的任务。插错会话的代价比排队大，所以“发给别的会话的还在跑”时仍然拒收，不做跨会话插话。</span>
- 插话的时机由模型决定：Claude 和 opencode 在当前工具调用结束后才读到，长命令（比如跑 10 分钟的测试）中途插话要等这条命令跑完。要立刻停，用 `/stop`。
- 一轮恰好在插话时结束：Codex 会因 `expectedTurnId` 不匹配报错，Claude 的 stdin 已关闭；两种都退回排队，这句作为下一轮发出，不会丢。

## 6. 1.7.0 实现记录

- `ClaudeAdapter._send_locked`：真实进程出口（有 `runner.popen`）走 `_run_streaming`；测试替身没有 `popen` 时照旧一次性运行。
- `_run_streaming`：`_stream_argv` 把一次性参数换成 `--input-format stream-json --output-format stream-json --verbose --replay-user-messages`，其余参数（权限、钩子、白名单、模型）不变；第一句写 stdin；收到 `result` 且回显数 ≥ 写入数才关 stdin；插话撞上收尾时它会再跑一轮，多个 `result` 的文字合并成一次回复。
- `steer()` 只写 `_live` 里登记的那一轮；`FleetControl.steer` 按 `can(tool, "steer")` 分派。
- 桥：`_maybe_send_to_fleet` 发现同一个会话在飞 ⇒ `_try_steer`（先过暂停和审查）⇒ 回「↪️ 已插进正在跑的这一轮」；插不进照旧回「上一条还在发」。
- 顺带修掉一条多余提示：桥自己起的那一轮在扫描里是 `owner=bridge`，原来被当成「电脑上又打开了那个会话」，每次发话都冒「提示：…和刚才不一样。这条照常发过去了」。现在 `owner=bridge` 和 `none` 同一条路；这类提示不需要人处理，改为只记日志。
- 测试：`tests/test_steering.py`（假 stream-json 进程覆盖插进同一轮、撞上收尾不丢、结束后拒收、桥的插话 / 回退 / 暂停 / 去提示）；真机探针（10 次 sleep，20 秒插话）跑 3 次后停、回 STEER-OK；插话后 `/stop` 立即结束。

## 7. 1.8.0 实现记录

- **私聊里桥自己跑的 Claude**：`bridge/runner.py` 的 `ClaudeRunner.run_turn` 带上 `steer_key`（私聊 scope）后改用 stream-json 进程，和 `_run_streaming` 同一套规则：第一句写 stdin，回显数 ≥ 写入数且收到 `result` 才关 stdin，多个 `result` 合并；`try/finally` 保证结束必关 stdin、撤销登记。`_run_locally` 在锁被占时先 `_try_steer_local`，插进就回「↪️ 已插进正在跑的这一轮的输入流，尚未确认 Claude 已改向。」，插不进照旧排队。
- **新建会话第一轮（Claude）**：桥先生成 uuid 写进 `_fleet_inflight`，作为 `session_id` 传给 `control.start` → `claude --session-id`，第一轮一开始就有真实会话号，后面的话可以插进去。第一轮正好收尾时回「新会话第一轮正好在收尾，这句没插进去。等它回来再说一次。」
- **opencode**：接着聊时先 `opencode service status` 判断本机常驻服务在不在；在的话不加 `--standalone`，这一轮跑在常驻服务里。插话先查 `GET /api/session/active` 确认这个会话在跑，再 `POST /api/session/{id}/prompt {delivery: "steer"}`，响应里 `delivery` 是 `steer` 才算插进。常驻服务按会话自己的目录干活（实测写对目录）。
- **opencode 停下**：走常驻服务时 `/stop` 先调 `/interrupt`。实测只杀掉 `opencode run` 客户端，服务里那一轮还会继续跑。
- **opencode 新建会话**仍走 `--standalone`（第一轮没有会话号，连不到同一个服务），所以第一轮不能插话，照旧提示。
- 测试：`tests/test_steering_dm.py`（假 stream-json 进程）、`tests/test_steering_opencode.py`（假 HTTP 服务）；真机回归 `steer_dm`、`steer_first_turn`、`steer_opencode`、`steer_claude` 全过。

## 8. 1.9.0 实现记录（Codex）

- **按轮起 app-server，不做常驻**：`bridge/fleet/codex_appserver.py` 一轮 = 起一个 `codex app-server` → `initialize` → `thread/resume` → `turn/start` → 等 `turn/completed` → 关掉。和 Claude 的按轮 stream-json 同一个生命周期，崩了不用重连：下一轮重新起、重新 resume。
- **插话**：`turn/steer {threadId, expectedTurnId, input}`，返回的 turnId 和当前这一轮一致才算插进；不一致（这一轮刚结束）⇒ 返回不支持，桥退回原来的提示。
- **停下**：`/stop` 先 `turn/interrupt`，再关进程。实测停在插话后，文件行数 10 秒内不再增加。
- **审批钩子**（实测的坑）：顶层 `--dangerously-bypass-hook-trust` 对 app-server **不生效**（`hooks/list` 显示钩子登记了但 `trustStatus=untrusted`，不会跑，`echo hi > file` 照样执行）；必须 `-c hooks.PreToolUse=…` 加上 `thread/resume|start` 的 `config.bypass_hook_trust=true`。改好之后实测同一句话被钩子拦下、文件没有创建。
- **权限档位**：和 `codex exec` 同一张表（`readonly`/`write`/`trusted`）；`trusted` 映射 `danger-full-access` + 钩子，钩子没装上退回 `workspace-write`。模型和强度在 `turn/start` 上带。
- **新会话第一轮**仍走 `codex exec`（`start()` 没换），所以那一段不能插话，和 opencode 一样。
- 测试：`tests/test_steering_codex.py`（假 app-server 覆盖插进同一轮、结束后拒收、停下、超时、失败、钩子参数、模型强度）；真机探针（10 次 sleep 4，18 秒插话）跑 2 次后停、回 CX-STEER-OK；真机回归 `steer_codex`、`stop`、`codex_trusted`、`ns_codex`、`model_effort`、`group_relay`、`long_reply` 全过。


## 1.9.3：插话后提醒 Claude 先看新消息

- 现象：2026-11-18 22:35 Claude Code 自动更新（2.1.327）后，插话照样送进了这一轮（会话记录里有 `queued_command` 和「The user sent a new message」提醒），但模型不理它，继续跑完原计划。真机回归 steer_claude 连续 3 次失败。
- 做法：服务端把插话写进 stdin 后，同时在这一轮的审批目录里放一个 `STEER` 标记（原话先脱敏，最多 300 字）。审批钩子在下一次工具调用前兑换它：这一步 deny，理由是「用户刚插了一句新的话，先读它再决定」。只拦一次，10 分钟过期，一轮结束时清掉。
- 范围：会话群里的 Claude（`fleet/claude.py`）和私聊里桥自己跑的 Claude（`runner.py`）。Codex 用 turn/steer、opencode 用 delivery=steer，不需要这层提醒。
- 代价：插话后，正在排队的下一步工具调用会被拦一次。模型如果判断插话和这一步无关，会重新发起这一步。
- 验证：单测 `tests/test_steer_nudge.py` 8 条；真机回归 steer_claude 连续 3 次通过，steer_dm、steer_first_turn 通过。


## 1.9.4：几个会话群同时聊不再互相挡住

- 现象（2026-11-18 22:38–22:44 两个 multica 群）：一个群在等终端 Claude 回复时，另一个群说话全回「❌ 没发进去：上一句还在送」。
- 根因：进会话聊天（relay）只有一把全局锁，等回复的几分钟里所有会话都被挡住。现在改成每个会话一把锁；共用的信使只在写进去那一下加锁，等回复各读各的会话记录。
- 同一轮还修了两处：会话改绑到新群后，旧群那一轮回来不再把转发目标续上（`Bridge._moved_away`）；Codex App 正在跑这个会话时，排队的那句不再被说成「电脑上没人开着」（`RELAY_QUEUED_BUSY`）。
- 验证：单测 `tests/test_relay_concurrency.py` 9 条；两个真实终端 Claude 会话复现：旧代码 B 12 秒就回「上一句还在送」，新代码 B 在 A 忙的时候回了 RELAY-B-OK；真机回归 13 条全过。

## 1.9.8：电脑上开着的 Codex 会话，插不进就排在后面

- 现象（11-20）：群绑的是 Codex App 里开着的会话，一轮在跑时再说一句，回「上一条还在发，等它回来再说」。
- 根因：那一轮不是桥起的，`turn/steer` 插不进；实测 `codex queue` 排进去的话要等这一轮做完才被取走。官方没有插进 App 当前这一轮的口子，`ipc.sock` 私有协议仍不碰。
- 做法：插不进、且会话被 Codex App 或终端开着 ⇒ 用 `codex queue` 排在这一轮后面，群里说「这句已排在它后面，这一轮做完就处理，不用重发」，回复回来照常贴群里。每个会话最多同时排 3 句；暂停、审查拦下、桥自己在跑或没人开着时不走这条。
- <span style="color:red">这仍然不是真正的插话：要改 App 正在跑的这一步，只能在电脑上说。</span>

## 1.9.9：电脑上开着的会话也能插进当前这一轮

用户原话（11-20）：「群里发出的每一句话都能加入到 steering 中，不能等上一个任务做完才处理……很多时候我可能发出的任务描述并不完整，需要后面持续来修正，如果等上一句话的任务做完，反而不是我希望的结果。」

所以 1.9.8 的「排在这一轮后面」不够用，必须真的插进正在跑的那一轮。现在三种会话都插得进：

| 这一轮在哪跑 | 怎么插进去 | 实测 |
|---|---|---|
| 桥自己起的（飞书开的会话） | 原来那条路：Claude 写 stdin、Codex `turn/steer`、opencode `delivery: "steer"` | ✅ 一直可用 |
| **Codex App 里开着** | App 各窗口之间本来就用 `$CODEX_HOME/ipc/ipc.sock` 互转请求，其中的 `thread-follower-steer-turn` 就是 App 自己插话用的。桥以普通客户端身份连上去发同一个请求，由拥有这个会话的窗口处理（`bridge/fleet/appsteer.py`） | ✅ 11-20 实测插进正在跑的那一轮，turnId 不变 |
| **电脑终端里开着的 Claude** | 会话间消息（`relay.py` 的信使）本来就是「目标正忙也能送、进输入队列、不分叉不打断」，新增 `Relay.deliver()` 只等落地不等回复 | ✅ 单元测试覆盖；真机待核 |

兜底不变：插不进（App 刚好切走、这一轮正好结束）⇒ 退回 1.9.8 的「排在这一轮后面」，再不行才是原来那句提示。话不会丢。

## 2026-11-21：排队兜底对所有能插话的工具开放

主人原话「我们希望整体都是 steering 的方式」。

- 现场：11-20 的 `agent.log` 里，同一个 Claude 会话 22:51 插话成功一次，23:00、23:00、23:01、
  23:07、23:37 五次都是「中途插话 结果=没插进」紧跟「对话模式 拒收：上一条还在发」（`同一个=True`）。
  桥自己起的那一轮已经结束（stream-json 的 stdin 关了），终端又没占着它 ⇒ `steer()` 两条路都不通。
- 为什么兜底也没接住：1.9.8 的 `_try_queue_after` 只对 `codex` 开，并且要求 `owner in (app, terminal)`。
  Claude、以及「桥自己起的那一轮刚结束」这一种，都被挡在外面 ⇒ 只能叫人重发。
- 改法：兜底的门槛从「工具名 + owner」换成 `can(tool, "steer")` —— 凡声明了插话能力的工具
  （claude / codex / opencode）都走这条排队兜底，owner 不再限制。
  没有排队通道的 cursor 照旧走原来那句提示，不假装排上了。
- 测试：`tests/test_steer_fallback_queue.py`（Claude 终端占着 / 桥自己起的两种都排得上、回复要贴回来、
  cursor 仍提示）；`tests/test_codex_queue_after.py` 里 1.9.8 那两条旧约束按新口径改写。

- <span style="color:red">`thread-follower-steer-turn` 是 Codex App 的内部协议，App 升级可能变。失败一律当「这条路不通」并退回排队，不会报错给用户。App 升级后建议跑一次真机回归的 steer 用例。</span>
- 只发插话这一个请求，不碰启动、打断、改设置和改权限。socket 只认当前用户自己的。

## 1.17.1：Codex App 更新后插话失效，改走官方守护进程

### 现象

林森 2026-12-01：手机给「SN·Codex·规划升级 OpenClaw 和 Hermes」群发话，有时插不进，要等上一条做完。

`agent.log`：11:24:12、11:24:24、11:32:51 三次都是 `App 插话 连不上 会话=01a16e18 ConnectionRefusedError`，随后「排在后面」；第一句等满 900 秒才回，排在后面的三句全「未回」。11-30 08:32 那次插话还是成功的。

### 根因

- 11-30 09:50 Codex App 更新（ChatGPT.app 26.1120.50957，app-server 0.171.0-alpha）。新版去掉了各窗口之间的 ipc 转发：`~/.codex/ipc/ipc.sock` 文件还在，但没有任何进程监听（`lsof` 查不到持有者），`thread-follower-steer-turn` 在 App 代码里也搜不到了。
- 1.9.9 的 `appsteer.py` 连上的是这个残留文件 ⇒ `ConnectionRefusedError` ⇒ 退回 `codex queue`。排队只能等这一轮做完才被取走，所以林森看到的是「要等上一条做完」。
- 「有时候」就是以 11-30 09:50 为界：之前插得进，之后插不进。

### 方案取舍

| 方案 | 结论 |
|---|---|
| B：找回 App 的私有插话通道 | ❌ 走不通。跨窗口转发是整块删掉的，不是换了路径。App 另有的 `/tmp/codex-app-tools/*.sock` 只给 App 自己的插件用，校验对端身份，而且没有插话这个动作 |
| C：官方 app-server 守护进程 | ✅ 采用。`codex app-server daemon` 在 `$CODEX_HOME/app-server-control/app-server-control.sock` 上提供 websocket + JSON-RPC，多个客户端连同一个守护进程，**任何一个客户端都能用 `turn/steer` 插进别人开的那一轮** |

C 的实测（12-01，守护进程 0.171.0-alpha.13.2）：客户端 A 开一轮 15 次 sleep 的任务，8 秒后 StarNexus 以客户端 B 身份 `thread/turns/list` 找到 `inProgress` 那一轮，再 `turn/steer`；返回同一个 turnId，模型在**同一轮**里改口回 `STEER-OK`。探针 `docs/research/steering-probes/codex_daemon_probe.py` 打印 PASS。

### 还差一步：App 要连守护进程

App 默认自己起私有的 `codex app-server`（stdio），那一轮跑在它自己进程里，守护进程看不到（实测：守护进程查 App 会话只能看到历史轮次）。App 留了官方开关 `CODEX_APP_SERVER_USE_LOCAL_DAEMON=1`：设了之后 App 不再自己起，改连守护进程（版本要 ≥ 0.141.0）。

- `tools/codex_daemon_mode.py enable`：常驻守护进程（`daemon bootstrap`）+ `launchctl setenv` + 登录时自动 setenv 的 LaunchAgent（`com.starnexus.codex-daemon-mode`）。
- 开关只在 App **启动时**读，所以开完要退出再打开 Codex App 一次。脚本不替人重启 App（里面可能正有任务在跑）。
- `tools/codex_daemon_mode.py status` 看是否生效；`disable` 回退。

### 代码

- `bridge/fleet/appsteer.py` 改连守护进程：websocket 握手 → `initialize` → `thread/turns/list` 找 `inProgress` → `turn/steer`。守护进程不在、没有在跑的轮次、这一轮刚结束、连接中途断开，都安静返回「这条路不通」，调用方照旧排队，话不丢。
- `CodexAdapter.steer`：别人占着（App 或终端）都试守护进程这条路；只有这一轮真的跑在守护进程里才插得进。桥不替 App 拉守护进程（`allow_start=False`）：App 只在启动时认它，现在拉起来也接不住这一轮。
- 门禁：`tests/test_steer_required.py`。能从飞书开会话（声明了 `start`）的工具必须同时声明 `steer`，并且 adapter 要有 `steer()` 和 `steerable()`。以后接新的 harness / coder 不支持插话，测试直接失败。

### 验证

1. 单测：`tests/test_steer_app.py`（假守护进程覆盖插进、挑对轮次、没有在跑的轮次、这一轮已结束、中途断开、握手被拒、残留 socket 文件、拉起失败退避）+ `tests/test_steer_required.py`。
2. 探针：`codex_daemon_probe.py` PASS。
3. 真机（App 重开之后）：在 App 开着的 Codex 会话群里先发一个长任务，再从手机补一句。日志要出现 `插话 插进 会话=…`，群里回「↪️ 已插进正在跑的这一轮」，而且 rollout 里这句 user 回显的 turn_id 和正在跑的那一轮相同。

- <span style="color:red">App 要退出再打开一次才会连守护进程；在这之前，App 开着的会话仍然插不进，会退回排队（和现在一样）。</span>
- <span style="color:red">守护进程模式是官方开关，但仍属实验功能。App 或 codex 升级后先跑 `codex_daemon_probe.py`；不通过就 `tools/codex_daemon_mode.py disable` 回到 App 默认模式，插话退回排队。</span>

### 顺带修的：opencode 常驻服务停了插话静默失效

12-01 真机回归 `steer_opencode` 失败：本机 opencode 常驻服务是 `stopped`，接着聊只好走 `--standalone`（私有服务，外面连不上），插话退回排队。`OpencodeAdapter._service_up()` 现在先 `opencode service start` 拉一次，拉起来就走常驻服务；拉不起来记时间，5 分钟内不再试。单测 `OpencodeServiceStartTest`。

## 9. 2.1.0 实现记录：Steering 与多端会话协同（2026-12-21）

这一轮只解决插话和多端协同，不扩展菜单。改动都在 `codex/steering-coordination` 分支上，回归全过后合回 `main`、打标签再部署。

### 9.1 判定与回执

- **Codex 回执以轮次为准**：共享服务 `turn/steer` / 自己的 `turn/steer` 必须回同一个 `turnId`；没回、回别的轮次、超时、连接中断、进程退出 ⇒ 一律 `uncertain`（未确认），**不再把它当「没插进」去排队或重试**。
- **Claude 信使**：交给信使之后才出错（等落地、读文件、身份查询），以前返回「没送到」⇒ 调用方会退回排队，等于可能发两次。现在交给信使后立刻记 `handed`，之后的任何异常都返回 `uncertain`；等落地超时同样 `uncertain`。
- **Claude 回执分两句**：桥自己起的 stdin 那条，写进去了就是「↪️ 已插进正在跑的这一轮的输入流，尚未确认 Claude 已改向。」；终端里开着的走信使那条，只能说「Claude 终端已收到，尚未确认是否在当前轮处理。」——它在当前工具调用结束后才会读，信使落地不等于这一轮已经改向。
- **排队要等工具确认**：`codex queue` 返回 0 不再立刻说「已排在后面」；等 `_queue_locked` 确认行写进去了才回调 `on_delivery` 通知群里，超时或失败明说没排上。Codex 那条原话「当前轮无法插入，Codex 已确认排在它后面…」。
- **最终回复只认同一轮**：`RelayReply` 按回执 `turn_id` 或该句回显所在的那一轮绑定；只取那一轮的最终 assistant 文本（跳过 `commentary`），只在该轮 `task_complete` 时算完成；`commentary` / 进度 / 旧轮次的完成都不当最终结果。插话 / 排队撞上收尾、或 `task_complete` 没有最终文本 ⇒ 如实说「已收到但没看到最终回复」，不假装成功。
- **等待卡**：`uncertain` 的收尾写「送达状态待确认，未自动重发」，不写「没发进去」。
- **进展卡不加「插话 N 条」**：早期方案想在进展卡上加一行插话摘要，代码从未实现；这一轮按回执分档落地后，每句插话各有一条分档回执，进展卡照旧只写这一轮在做什么，不另刷消息也不加行（§3 已同步改口径）。

### 9.2 时序与竞态

- **准备期**：同一聊天上一句还在准备（现查会话、身份复查、确认权限），`_fleet_inflight` 里还没有它。第二句以前会当自己是第一句去发，被工具的发送锁挡回。现在 `_maybe_send_to_fleet` 外面套了一层：最多等上一句 5 秒（`STEER_PREPARE_WAIT_SEC`），等它登记上「在飞」再按插话走。
- **启动窗口**：第一句刚登记上「在飞」、工具还没登记上「在跑的这一轮」（新起的进程 / 新会话要起会话号），插话会返回「没插进」。现在第一句登记时记下起始时间，`_steer_one` 在这之后 20 秒内、最多重试 8 秒，每 0.3 秒试一次，直到 ok / uncertain / delivered / 该会话已不在飞；**不会在窗口外重试**，早已跑起来的轮次插不进照旧走排队。
- **新建会话**：会话号先定好、先登记（Claude 用预生成的 UUID；Codex 走 app-server 的 `thread/start` 后把真编号登记回来；opencode 先 `POST /api/session` 并核对返回的项目目录）。从第一句结束到建群、摆上待发目标这一段用 `settling` 标记守住：这时私聊里补的话明说「请到新群里说」，**不会悄悄落进桥自己的 claude**（另一个项目、另一套权限）。
- **同一会话多入口**：`_try_steer` 按 `(工具, 会话)` 加锁串行，两个聊天 / 两个入口同时改同一个会话不会并发写；等锁时先核对绑定有没有换、待发目标是不是还指向它，绑定被挪走 / 退出了就明说没发。

### 9.3 三家工具的统一行为

- **Codex**：桥自己起的会话走 `codex app-server` 的 `turn/steer`；App 或终端占着的走共享守护进程（`appsteer`：分页查 `thread/loaded/list`、`thread/turns/list` 只取最新一页倒序第一条，确认 `inProgress` 才 `turn/steer`）。共享服务没加载这个会话（桌面私有进程持有写锁）⇒ 明确未提交，才退回 `codex queue`。
- **opencode**：新建会话也走常驻服务（先 `POST /api/session`，核对 `location.directory` 与项目一致才发任务），所以第一轮就能插话；`GET /api/session/active` 的轮询从 `on_spawn` 回调挪到后台线程，不阻塞进程登记和「停下」。`delivery: queue` ⇒ 如实说已排队；回执缺失 / 其他 ⇒ `uncertain`。
- **Claude**：不变——桥自己起的写 stdin；终端里开着的走信使 `deliver`。

### 9.4 已知限制（🔴 需要林森知道）

- <span style="color:red">**桌面 Codex App 私有 app-server 占着会话时，跨端插不进去**。共享守护进程的 `thread/loaded/list` 里没有这个会话（桌面私有进程持写锁）；桥只能明确退回排队，不会强杀、夺锁或访问已废弃的 ipc。共享服务能插话的前提是：原客户端正常结束并释放写锁，由共享守护进程续接同一会话（探针 PASS 的就是这条）。</span>
- <span style="color:red">**OpenCode 带工具调用时插话会打断当前步骤**：隔离探针里两次 `steer` 都成功，但记录到 `Step interrupted`、可能没有最终结果；不带工具时改向成功，但第一段内容已经生成。不能宣称「立即打断原生成」。真机回归 `steer_opencode` 以最终回复为准。</span>
- <span style="color:red">**App 默认私有 app-server 时，重开 ChatGPT.app 不能让它连共享守护进程**（旧 PID 重启命令已作废，不要再照做）。先 `tools/codex_daemon_mode.py status <会话>` 查清会话到底跑在哪个服务里。</span>
- Claude 终端里开着的会话：信使落地 ≠ 当前轮已改向，要等当前工具调用结束；长命令要等它跑完，立即停用 `/stop`。
- Cursor 仍不支持插话。

### 9.5 测试与验证

- 单测：`tests/test_steering_coordination.py`（Codex 回执、分页与旧轮次、增量读大记录、跨入口身份核对、未确认终态、绑定变更、准备期等待、启动窗口重试与窗口外不重试、新建会话 settling 不落桥 claude、同会话串行）；`tests/test_newsession_model.py` 的 `NewSessionOpeningWindowTest`；`tests/test_steering_opencode.py` 的启动回调不阻塞；`tests/test_steer_app.py` 的回执缺失 / 轮次不一致 / 中途断开。
- 真机：`steer_claude steer_dm steer_first_turn steer_opencode steer_codex`，建群用例自动跑 `group_probe` 并在结束后解散本轮建的群。
