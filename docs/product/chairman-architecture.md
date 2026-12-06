# 董事长模式总体架构（2.x）

> 版本：v1 · 2026-12-06。对应需求：[`chairman-prd.md`](chairman-prd.md)。测试：[`chairman-test-plan.md`](chairman-test-plan.md)。
> 原则：**只加不改**。阶段一的模块（会话总控、会话群、插话、审批、群推送、菜单、自升级）保持原样，董事长模式只调用它们公开的方法。

## 1. 分层

```
飞书（董事长）
  │  菜单「🧭 CEO」、CEO 群、岗位群、子任务群、卡片回调
  ▼
控制面  bridge/app.py（已有）
  │  接线见 2.5（5 处）；前端在 bridge/ceo_ui.py（mixin + CeoUI 钩子）
  ▼
编排面  bridge/fleet/ceo.py（已有，扩展）
  │  Orchestrator：拆分 → 派发 → 复核 → 问人 → 交付
  │  新增：roles.py（岗位注册表 + 记忆）、evidence.py（证据门禁）、
  │        ceocards.py（看板卡 / 决策卡 / 交付卡，2.0 起）
  ▼
执行面  bridge/fleet/control.py（已有，不改）
     control.start / send / steer / stop → Claude / Codex / opencode
```

Multica、Orca 不进 2.0。2.3 按验证结论在编排面加一个 `Ledger` 接口（任务台账），默认实现是本地 `ceo_missions.json`，Multica 是可选实现。

## 2. 新增模块

### 2.1 `bridge/fleet/roles.py`：岗位注册表

**定义文件**：`bridge/roles/<id>.md`，随代码发布。格式是 Markdown，开头一段 YAML 风格的头信息（只用 `key: value` 和 `key: [a, b]` 两种写法，自己解析，不引入 PyYAML）：

```markdown
---
id: qa
name: 测试验收官
line: 研发
on_duty: true
tool: claude
model: claude-sonnet-5-5
projects: [remote_control]
can: [test]
asks: []
schedule: ""
---
## 职责
…
## 不接
…
## 交付物与做完标准
…
## 工作方法
…
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | ✅ | 小写字母，和文件名一致 |
| `name` | ✅ | 中文名，看板卡和群名用 |
| `line` | ✅ | 管理 / 研发 / 质量 / 后勤 |
| `on_duty` | | 是否上岗，默认 false |
| `tool` | | claude / codex / opencode，默认 claude |
| `model` | | 默认模型；空 = 工具默认 |
| `projects` | | 项目短名白名单；空 = 不限 |
| `can` | | 能力开关：`deploy`、`read_chats`、`write_docs`、`test`、`code` |
| `asks` | | 会找董事长的 D 类型，如 `[D6, D7]` |
| `schedule` | | 5 段 cron，2.1 用 |

**数据结构**：

```python
@dataclass
class Role:
    id: str; name: str; line: str; on_duty: bool
    tool: str; model: str; projects: tuple; can: tuple; asks: tuple; schedule: str
    body: str          # 头信息之后的正文：职责、不接、交付物、方法

class Roster:
    def __init__(self, defs_dir: str, memory_dir: str): ...
    def load(self) -> list:           # 返回加载问题（文件名 + 原因），不抛
    def all(self) -> list[Role]
    def on_duty(self) -> list[Role]
    def substitute(self, rid: str) -> Optional[Role]   # 不在岗 ⇒ 同线第一个在岗的；没有 ⇒ None
    def get(self, rid: str) -> Optional[Role]
    def memory(self, rid: str, limit_chars: int = 3000) -> str   # MEMORY.md 最后 N 字
    def remember(self, rid: str, lines: list[str]) -> bool        # 追加带日期的条目
    def brief(self, role: Role) -> str  # 交给子任务会话的岗位说明：正文 + 能力约束 + 发送边界 + 记忆
```

**记忆**：`~/.carher-feishu-agent/roles/<id>/MEMORY.md`。`remember` 只追加，每条一行 `- YYYY-MM-DD 内容`，单条最多 300 字，每次最多 5 条。`memory()` 只取最后 3000 字放进指令。

**能力约束文本**（由 `brief()` 生成，岗位作者不用写）：
- 没有 `deploy`：「禁止运行 deploy.py、selfupgrade.py，禁止切换 current、重启服务、打标签、推送 main。」
- 没有 `read_chats`：「不要读取飞书群聊和私聊消息。」
- 所有岗位：「不要以林森身份给任何人或群发消息；需要对外发的内容写成草稿放在交付里。」
- 所有岗位：「交付最后必须有一段『证据』：提交 SHA、测试命令和结果、截图路径或文档链接，至少一项。」
- 所有岗位：「需要记住、下次还用得上的经验，写在交付最后的『记忆』段，每条一行。」

### 2.2 `bridge/fleet/evidence.py`：证据门禁

```python
def extract(text: str) -> dict:
    # 找「证据」段（标题行含「证据」），返回 {"section": str, "items": [str]}
    # 再从全文识别：git SHA（7~40 位十六进制且上下文有 commit/提交/SHA）、
    # 测试结果（"Ran N tests" / "OK" / "passed" / "N 条通过"）、飞书文档链接、截图路径（.png/.jpg）
def has_evidence(text: str) -> bool
def memory_lines(text: str) -> list[str]   # 「记忆」段的条目
```

门禁规则（**只在按岗位派活时生效**：子任务有 `role` 字段；在 `Orchestrator._one` 子任务回来时判断）：
- 结果里 `has_evidence` 为假 ⇒ 子任务状态记 `done`，但加标记 `evidence=False`。
- 复核 prompt 里写明哪些子任务缺证据；如果 CEO 选 `finish` 而还有缺证据的子任务 ⇒ 系统改成 `continue`，给缺证据的子任务追加「补证据」指令。**每个子任务最多补一次（`evidence_asked`），这一轮不受预算轮数限制**（快预算只有 1 轮也照样补，§10 Q7）。
- 补过仍缺 ⇒ 照常交付，交付里标「⚠️ 无证据」。
- 识别（5d770a3 收紧）：认 `Ran N tests` / `N passed` / `FAILED (` / 「N 条用例通过」、带提交上下文的 SHA、飞书文档链接、带目录的截图路径；证据段里的条目要有链接、路径或 `命令`。不认单独的 OK、「2 通过」、裸文件名、只有数字。

### 2.3 `Orchestrator` 的改动（`bridge/fleet/ceo.py`）

| 位置 | 改动 |
|---|---|
| 构造函数 | 新增可选参数 `roster=None`。为 None 或 `on_duty()` 为空 ⇒ 完全走原型逻辑（CH-42） |
| `PLAN_SCHEMA` | 子任务加可选字段 `role`（岗位 id）；有 roster 时 `plan_prompt` 列出上岗岗位（id、名字、职责第一行、默认工具和模型） |
| `_plan` | 每个子任务：`role` 不在上岗列表 ⇒ `roster.substitute()` 选同线第一个上岗岗位，没有则记「通用」并在分工消息里写明（CHA-04）；tool / model 为空时取岗位默认；项目不在岗位白名单（按最后一级目录名比）⇒ 用白名单第一个，**白名单和可用项目没交集 ⇒ 整个任务 fail closed，让董事长换允许的项目**（B2 + 第 2 波开发 f7053e0；不退成通用会话，那等于绕过白名单） |
| 写审分离 | `_plan` 末尾：若同时有 `can` 含 `code` 的子任务和 `id == reviewer` 的子任务，且模型相同 ⇒ 评审改成另一族模型（Claude ↔ Codex 的默认模型）（CH-12） |
| `_one` 第一轮指令 | 前面加 `roster.brief(role)`（CH-04、CH-07） |
| `_one` 回来后 | `evidence.has_evidence` 记到 `sub["evidence"]`；`evidence.memory_lines` 写进 `roster.remember`（CH-08） |
| `review_prompt` | 每个子任务多写「岗位」「证据：有 / 缺」；最后加一句门禁说明 |
| `_run` 复核后 | 证据门禁（见 2.2） |
| `_roster` / 分工消息 | 显示岗位名 |
| 审批（CH-32） | 子任务停在审批钩子上（回复以 `WHY_DEFERRED` 结尾）⇒ 状态 `waiting_approval`，任务挂起成 `waiting_human` 不复核，调 `ui.approval`；`approved(tool, sid, ok, text)` 由 app 在批准后续跑那一轮调用，交回结果后接着复核；重启后 `resume` 把它改回 `pending` 重做那一步 |
| 交付裁决 | `decide(chat, mid, accept/reject)`；退回后群里下一句 `reopen()` 在同一任务开新一轮 |
| 落盘 | 子任务新增 `role`、`role_name`、`evidence`、`evidence_asked`、`group`（子任务群）、`approval_key`；任务新增 `budget`、`cap`、`rounds_cap`、`accept`（验收句，`accept_lines` 按董事长原话切句）、`verdict`、`board_msg`、`delivery_msg`、`bother`（打扰次数）。`limit` 的含义改成「到第几轮必须收尾」（退回 / 补证据会顺延）。旧数据缺这些字段时读成空（CH-41） |

预算（CH-13）：`start(chat_id, goal, budget="")`，`快 = 2`、`均衡 = 3`、`深入 = 4` 个子任务上限，轮数分别 1、2、3。原型的 `/ceo 任务` 没传预算 ⇒ 深入（4 个、3 轮），行为和原来一样。

### 2.4 `bridge/fleet/ceocards.py`：CEO 卡片（2.0 后半）

纯函数，输入任务字典，输出卡片 JSON 字符串，和 `statuscard.build_card` 一个风格：

- `build_task_card(draft)`：下任务卡（任务、项目、预算）。输入框 `max_length` ≤ 1000（飞书上限，超了整卡被拒 230099/11310）。
- `build_board_card(mission, escape, links)`：看板卡，每个子任务一行（岗位、工具·模型、状态、进群），显示验收句。
- `build_delivery_card(mission, escape, decided)`：交付卡，结论、验收句、每个子任务一行结果和证据、「通过」「退回」。
- 决策卡：2.1。

回调值统一 `{"act": "ceo", "op": go|cancel|accept|reject|stop|resume, "n": 草稿序号或任务 id}`。标题和正文都过 `escape`（脱敏）。

发送和原地刷新用 `replier.send_card_id` / `replier.patch_card`（阶段一已有），置顶用 `group_client.pin`。看板卡 message_id 记在任务里 `board_msg`，刷新时 patch，patch 失败重发。

### 2.4.1 `bridge/ceo_ui.py`：前端接线

- `CeoUI`：Orchestrator 的卡片钩子 `board` / `subtask_started` / `subtask_returned` / `approval` / `ask` / `delivered`。都在 CEO 后台线程里同步调用；任何一步抛异常或返回 False，Orchestrator 退回原来的文字消息。
- `CeoUIMixin`（挂在 `Bridge` 上）：下任务卡、`act=ceo` 点击、后台建 CEO 群开任务、`_ceo_subtask_group`（子任务会话群：`ensure_group` + 记确认 + 工具栏 + 状态卡；**建不成不退回主人私聊**）。
- 和 `app.py` 双向引用：`ceo_ui` 在函数里 import `app` 的 `_redact_text` / `_CARD_TOASTS`，`app` 在模块级 import `CeoUIMixin`。

### 2.5 `app.py` 接线

只加不改：

| 位置 | 改动 |
|---|---|
| `class Bridge(CeoUIMixin)` | 挂上前端 mixin |
| `_build_ceo` | 建 `Roster`（`roles.load_default(home/roles)`），问题写日志；`ui=self._build_ceo_ui()`；都起不来 ⇒ None，原型行为 |
| 卡片回调 | `act == "ceo"` ⇒ `_on_ceo_card_click`（闸门：主人 + 白名单形状 + 服务端草稿 / 任务归属） |
| `/ceo` | 私聊里只发 `/ceo`（菜单「🧭 CEO」就发这个）⇒ 下任务卡；群里 / `/ceo 帮助` 照旧给说明 |
| `_maybe_send_to_fleet` | 每一轮回来调 `ceo.approved(tool, sid, ok, text)`：是停在审批上的 CEO 子任务批准后续跑 ⇒ 交回 CEO（CH-32） |
| 菜单 | `botmenu.MENU_TREE`「🖥 会话」加「🧭 CEO」，让出「📂 换项目」（C2，主人 12-06 同意） |

## 3. 数据

| 文件 | 位置 | 内容 | 新 / 旧 |
|---|---|---|---|
| `bridge/roles/*.md` | 代码（Git） | 岗位定义；`_` 开头的文件（`_README.md`）不当岗位读。`tool` 写 opencode 目前会按 claude 派（CEO 只派 claude / codex） | 新 |
| `roles/<id>/MEMORY.md` | 运行目录 | 岗位记忆 | 新 |
| `ceo_missions.json` | 运行目录 | 任务（加字段，兼容旧数据） | 旧 |
| `chat_binds.json` | 运行目录 | 子任务群绑定（复用，和普通会话群同一份记录；任务里的 `group` 字段反查） | 旧 |

## 4. 安全

- 子任务开会话仍走 `control.start` 的目录白名单和权限档位（`_full_access(policy)`）；岗位的 `projects` 只能收窄，不能放宽。
- 能力开关只是写进指令的约束，不是系统级隔离。系统级的保护仍是阶段一已有的：部署要 `deploy.py`、合 main 要回归全过、硬红线（不删家目录）、审批卡。发布官的部署动作仍按 D7 要合入授权。
- 记忆文件只追加；内容进入后续指令前截断到 3000 字，防止记忆膨胀撑爆上下文。
- CEO 大脑仍然没有任何工具，只输出 JSON。

## 5. 失败与降级

| 情况 | 行为 |
|---|---|
| `bridge/roles/` 不存在或全部格式错 | Roster 为空 ⇒ 原型行为；CEO 群在第一次派活时说一次「岗位没加载，按通用会话派活」 |
| 某个岗位格式错 | 跳过该岗位，日志写文件名和原因 |
| 记忆目录写不了 | 记日志，不影响交付 |
| 证据识别误判 | 只影响是否追加一轮「补证据」，最多一次，不会卡死 |
| CEO 给了未上岗岗位 | 换成同线上岗岗位或通用，分工消息写明 |

## 6. 2.0.0 拆成两步

1. **后端（不改阶段一行为，现在就做）**：`roles.py`、`evidence.py`、首批岗位定义、`Orchestrator` 的岗位派活 / 证据门禁 / 写审分离 / 预算 / 兼容。CEO 群里的消息仍是原型的文字格式，只是多了岗位名和证据标记。
2. **前端（改动点 C1~C3 同意后做）**：菜单入口、下任务卡、自动建 CEO 群、看板卡、子任务群、交付卡。

## 7. 和 Multica 的接口（2.3，预留）

```python
class Ledger(Protocol):
    def create(self, mission: dict) -> str        # 返回外部任务 id
    def update(self, mission: dict) -> None
    def attach(self, mission_id: str, evidence: dict) -> None
```

默认实现 `LocalLedger` 就是现在的 `MissionStore`。Multica 两周验证通过后再写 `MulticaLedger`，用它的 CLI / API 同步任务状态和证据；CEO、卡片、岗位都不变。
