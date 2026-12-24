"""CEO 编排：董事长（人）在群里下一个总任务，CEO 拆成子任务、分给不同会话和模型、
仲裁汇总、继续指挥，最后交付总结果；要人拍板时在 CEO 群里问人。

和原有功能的关系：**独立**。只用总控现成的 `control.start` / `control.send` 开会话、发指令；
子任务会话照常出现在「会话」总览里，可以各自绑群（复用 chatbind），群推送照常工作。
app.py 只在两处接线：`/ceo` 命令，和「CEO 群里的话交给 CEO」。

## 一次任务（Mission）的生命周期
planning → running → (waiting_human ⇄ running) → done / failed / cancelled
- planning：CEO 大脑（Claude，结构化输出、不给任何工具）把总任务拆成 1~4 个子任务
- running：并行开子任务会话；都回来后大脑复核：继续追加指令 / 问人 / 收尾
- waiting_human：CEO 群里发「🙋 需要你拍板」；董事长在群里回的下一句就是答复
- 追加指令最多 MAX_ROUNDS 轮，到了就必须收尾或问人
- 服务重启时还在跑的任务记成 interrupted，发「/ceo 继续」接着复核

🔴 安全：子任务和平时手机上新开会话走同一套闸门（control.start：目录白名单；
Claude / Codex 都按当前权限档位和审批钩子）。CEO 大脑本身没有任何工具，只出 JSON。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Optional

from . import evidence
from .newsession import codex_tiers

logger = logging.getLogger("feishu-bridge.ceo")

MAX_SUBTASKS = 4
MAX_ROUNDS = 3
RESULT_CHARS = 8000
REPORT_CHARS = 6000

CLAUDE_MODELS = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5")
CODEX_MODELS = ("gpt-6-sol", "gpt-6-luna")
TOOLS = ("claude", "codex")
LABELS = {"claude": "Claude", "codex": "Codex"}

ACTIVE = ("planning", "running", "waiting_human")
FINAL = ("done", "failed", "cancelled")

# 预算（chairman-prd CH-13）：子任务上限、复核轮数。没传预算 = 原型行为（deep）。
BUDGETS = {"fast": (2, 1), "balanced": (3, 2), "deep": (MAX_SUBTASKS, MAX_ROUNDS)}
BUDGET_ALIASES = {"快": "fast", "均衡": "balanced", "深入": "deep", "fast": "fast", "balanced": "balanced",
                  "deep": "deep"}
GENERIC = "通用"
# 子任务停在审批钩子上时 adapter 回的那句话的结尾（bridge/fleet/claude.py WHY_SEND_DEFERRED）。
# 不 import claude.py：ceo.py 要能单独跑测试，不拖进整个 adapter。test_ceo_approval 盯着两份一致。
WHY_DEFERRED = "它停在一步需要你批准的操作上，还没执行；点审批卡上的同意或拒绝。"
EVIDENCE_FOLLOWUP = ("你的交付里没有可复核的证据。请补一段「## 证据」：提交 SHA、测试命令和结果、截图路径或文档链接，"
                     "至少一项；做不到就写清楚为什么做不到。不要重做已经完成的工作。")

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "subtasks": {
            "type": "array", "minItems": 1, "maxItems": MAX_SUBTASKS,
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "tool": {"type": "string", "enum": list(TOOLS)},
                    "model": {"type": "string"},
                    "project": {"type": "integer"},
                    "brief": {"type": "string"},
                    "role": {"type": "string"},
                },
                "required": ["title", "tool", "brief"],
            },
        },
    },
    "required": ["summary", "subtasks"],
}

REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "decision": {"type": "string", "enum": ["continue", "ask_human", "finish"]},
        "followups": {
            "type": "array",
            "items": {"type": "object",
                      "properties": {"n": {"type": "integer"}, "instruction": {"type": "string"}},
                      "required": ["n", "instruction"]},
        },
        "question": {"type": "string"},
        "report": {"type": "string"},
    },
    "required": ["summary", "decision"],
}

ROLE = (
    "你是一个 AI 团队的 CEO。董事长（人）给你一个总任务，你手下有若干会话（Claude 或 Codex，各用不同模型），"
    "每个会话完成一个子任务。你负责：拆分任务、给每个会话写清楚的指令、汇总进展、仲裁冲突、决定下一步，"
    "最后把总结果交给董事长。只有真正需要人拍板（取舍、授权、缺信息、风险操作）时才问董事长。\n"
    "能力约束：Claude 和 Codex 都按当前权限档位工作；trusted / write 档可按工作区规则改文件和运行命令，readonly 档只读。"
    "需要改代码的子任务可以交给 Claude 或 Codex；评审、分析、调研同样可以交给两者。"
    "可选模型：Claude 用 " + " / ".join(CLAUDE_MODELS) + "。"
    "所有输出用简体中文。"
)


def _clip(text: Any, limit: int) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def short(text: Any, limit: int = 24) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return _clip(text, limit)


def clean_model(tool: str, model: Any, codex_models=CODEX_MODELS) -> str:
    model = str(model or "").strip()
    allowed = CLAUDE_MODELS if tool == "claude" else codex_models
    return model if model in allowed else ""


# ---------- 大脑 ----------

class BrainError(Exception):
    pass


class ClaudeBrain:
    """`claude -p --json-schema …`，不给工具、不留会话、不加载用户设置。"""

    def __init__(self, *, claude_bin: str = "claude", env: Callable[[], dict] = None,
                 settings: Callable[[], dict] = None, model: str = "claude-sonnet-5-5",
                 timeout: float = 300, run: Callable = subprocess.run) -> None:
        self.claude_bin = claude_bin
        self.env = env or (lambda: dict(os.environ))
        self.settings = settings or (lambda: {})
        self.model = model
        self.timeout = timeout
        self.run = run

    def ask(self, prompt: str, schema: dict) -> dict:
        try:
            return self._ask_once(prompt, schema)
        except json.JSONDecodeError as exc:
            if schema not in (PLAN_SCHEMA, REVIEW_SCHEMA):
                raise BrainError('CEO 大脑没按格式回答') from exc
            logger.warning("CEO 大脑没按格式回答，重问一次：%s", _clip(exc.doc or "", 160))
        # 🔴 2026-12-24 真机：复核时大脑偶尔只回一段文字（「我没有工具检查 docs/product」），连 JSON 都没有，
        # 任务就直接失败（48c7c8b5）。复核和规划一样重问一次；大脑不带工具，重问没有副作用。
        what = '任务分工' if schema is PLAN_SCHEMA else '复核结论'
        try:
            return self._ask_once(prompt + f'\n不需要也不能用任何工具，只根据上面的文字判断。仅返回符合指定 JSON Schema 的{what}，不要附带解释或代码围栏。', schema)
        except json.JSONDecodeError as exc:
            raise BrainError('CEO 大脑没按格式回答') from exc

    def _ask_once(self, prompt: str, schema: dict) -> dict:
        argv = [self.claude_bin, "-p", " " + prompt, "--output-format", "json",
                "--json-schema", json.dumps(schema, ensure_ascii=False),
                "--tools", "", "--no-session-persistence", "--setting-sources", "",
                "--strict-mcp-config", "--model", self.model]
        extra = dict(self.settings() or {})
        extra.pop("permissions", None)
        extra.pop("hooks", None)
        if extra:
            argv += ["--settings", json.dumps(extra, ensure_ascii=False)]
        try:
            proc = self.run(argv, capture_output=True, text=True, timeout=self.timeout,
                            stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir(), env=self.env())
        except subprocess.TimeoutExpired as exc:
            raise BrainError("CEO 想得太久，超时了") from exc
        except OSError as exc:
            raise BrainError(f"CEO 大脑起不来：{exc}") from exc
        try:
            data = json.loads(proc.stdout or "")
        except ValueError as exc:
            raise BrainError(f"CEO 大脑输出看不懂（退出码 {proc.returncode}）") from exc
        if data.get("is_error"):
            raise BrainError(_clip(data.get("result") or "CEO 大脑报错", 200))
        out = data.get("structured_output")
        if not isinstance(out, dict):
            raw = data.get('result')
            if not isinstance(raw, str) or proc.returncode:
                logger.warning("CEO 大脑无结构化输出：退出码=%s subtype=%s result=%s", proc.returncode,
                            data.get("subtype"), _clip(str(raw or ""), 160))
                raise BrainError('CEO 大脑没按格式回答')
            out = json_from_text(raw, schema)
        if not isinstance(out, dict):
            raise BrainError("CEO 大脑没按格式回答")
        return out


def json_from_text(raw: str, schema: dict) -> dict:
    """大脑没走结构化输出、把 JSON 写在文字里时，把它取出来。

    🔴 2026-12-24 真机（claude 2.1.358，sonnet-5-5）：同样参数 4 次里约 1 次不调结构化输出，
    改成一段文字「我没有 StructuredOutput 工具……下面直接给出同样内容」+ ```json 代码块。
    规划失败重问那一次也可能再撞上，任务就拆不成。这里先整段按 JSON 解析，不行就取代码块或
    第一个 `{` 到最后一个 `}`；取出来的必须含 schema 的必填字段，否则仍算没按格式（JSONDecodeError，
    交给 ask() 原有的重问逻辑）。
    """
    text = raw.strip()
    candidates = [text]
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if fence:
        candidates.append(fence.group(1))
    lo, hi = text.find("{"), text.rfind("}")
    if 0 <= lo < hi:
        candidates.append(text[lo:hi + 1])
    need = set((schema or {}).get("required") or [])
    for cand in candidates:
        try:
            got = json.loads(cand)
        except ValueError:
            continue
        if isinstance(got, dict) and need <= set(got):
            return got
    raise json.JSONDecodeError("没有找到符合格式的 JSON", text, 0)


def accept_lines(goal: str, limit: int = 6) -> list:
    """CH-11 / A1：验收句。先用董事长原话按句切（不改大脑 schema）；看板卡、交付卡、状态里显示。"""
    # 2026-12-06 真机：下任务卡会在原话后面补一行「（项目：…）」，那是系统加的，不是董事长说的验收标准
    text = re.sub(r"【[^】]*】|（项目：[^）]*）", "", str(goal or ""))
    parts = re.split(r"[。！？!?\n；;]+", text)
    out = []
    for p in parts:
        p = re.sub(r"^\s*(\d+[.、)]|[-*•])\s*", "", p).strip()
        if len(p) >= 4 and p not in out:
            out.append(_clip(p, 80))
        if len(out) >= limit:
            break
    return out


def plan_prompt(goal: str, projects: list, human: list, roles: list = (), cap: int = MAX_SUBTASKS,
                codex_models=CODEX_MODELS) -> str:
    options = ' / '.join(codex_models) or '工具默认（model 留空）'
    lines = [ROLE, f'Codex 用 {options}。', "", "## 总任务", goal, "", "## 可用项目（project 填序号）"]
    for i, (name, _path) in enumerate(projects):
        lines.append(f"{i}. {name}")
    if roles:
        lines += ["", "## 在岗的专职岗位（role 填 id）"]
        for r in roles:
            lines.append(f"- {r.id}：{r.name}（{r.line}线，默认 {LABELS.get(r.tool, r.tool)}"
                         f"{' ' + r.model if r.model else ''}）{r.duty}")
        lines.append("每个子任务必须交给一个最合适的岗位；没有合适的岗位才把 role 留空（通用会话）。"
                     "写代码和评审不要交给同一个岗位。")
    if human:
        lines += ["", "## 董事长补充"] + [f"- {h}" for h in human]
    lines += ["", f"把总任务拆成 1~{cap} 个可以并行的子任务。简单任务就 1~2 个，不要为拆而拆。"
              "每个子任务给：title（短名）、" + ("role、" if roles else "") + "tool、model、project（序号）、"
              "brief（发给那个会话的完整指令，说明目标、范围、交付物，并要求它最后用几句话总结结果）。"
              "summary 用两三句话向董事长说明分工。"]
    return "\n".join(lines)


def review_prompt(mission: dict) -> str:
    # 预算的轮数上限；旧任务 / 没传预算 = MAX_ROUNDS（和原型一字不差）
    limit = int(mission.get("rounds_cap") or MAX_ROUNDS)
    lines = [ROLE, "", "## 总任务", mission["goal"], "",
             f"## 现在是第 {mission['round']} 轮复核（最多追加 {limit} 轮指令）", "", "## 各子任务"]
    gated = any("evidence" in s for s in mission["subtasks"])
    for sub in mission["subtasks"]:
        role = f"岗位 {sub['role_name']}，" if sub.get("role_name") else ""
        ev = ""
        if "evidence" in sub:
            ev = "，证据：有" if sub.get("evidence") else "，证据：缺"
        lines.append(f"### 子任务 {sub['n']}：{sub['title']}（{role}{LABELS.get(sub['tool'], sub['tool'])}"
                     f"{' ' + sub['model'] if sub.get('model') else ''}，状态 {sub['state']}{ev}）")
        lines.append(_clip(sub.get("result") or "（没有结果）", RESULT_CHARS))
    if mission.get("human"):
        lines += ["", "## 董事长说过的话（按时间）"] + [f"- {h}" for h in mission["human"]]
    if gated:
        lines += ["", "交付门禁：证据缺的子任务不算做完。交付报告里每个子任务写一行结果和它的证据。"]
    last = mission["round"] >= limit
    lines += ["", "决定下一步：",
              "- continue：还没达到总任务目标，在 followups 里给某些子任务（n 是子任务编号）追加指令；",
              "- ask_human：需要董事长拍板或补充信息，question 写清楚要他决定什么、有哪些选项、你的建议；",
              "- finish：总任务完成（或做不下去），report 写给董事长的最终交付：结论、各子任务产出、遗留问题。",
              "summary 用两三句话向董事长汇报这一轮的进展。"]
    if last:
        lines.append("🔴 已经到最后一轮：只能选 finish 或 ask_human。")
    return "\n".join(lines)


# ---------- 落盘 ----------

class MissionStore:
    """`ceo_missions.json`：CEO 群列表 + 每个任务。只存任务文字和子任务结果摘要，不存凭据。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.chats: dict = {}  # chat_id → {"name":…, "at":…}
        self.missions: dict = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self.chats = dict(data.get("chats") or {})
            self.missions = {m["id"]: m for m in data.get("missions") or [] if isinstance(m, dict) and m.get("id")}

    def save(self) -> bool:
        with self.lock:
            keep = sorted(self.missions.values(), key=lambda m: m.get("created_at", 0))[-50:]
            self.missions = {m["id"]: m for m in keep}
            data = {"chats": self.chats, "missions": keep}
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path) or ".", prefix=".ceo-")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=1)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
                return True
            except OSError:
                logger.exception("CEO 任务记录存不下来")
                return False

    def latest(self, chat_id: str) -> Optional[dict]:
        with self.lock:
            rows = [m for m in self.missions.values() if m.get("chat_id") == chat_id]
            return max(rows, key=lambda m: m.get("created_at", 0)) if rows else None

    def active(self, chat_id: str) -> Optional[dict]:
        m = self.latest(chat_id)
        return m if m is not None and m.get("state") in ACTIVE else None


# ---------- 编排 ----------

class Orchestrator:
    """CEO 本体。所有对外动作都是注入的：大脑、总控、发消息、档位、项目列表 —— 测试里全换成假的。"""

    def __init__(self, store: MissionStore, brain: Any, control: Any, say: Callable[[str, str], Any], *,
                 policy: Callable[[], Any], projects: Callable[[], list],
                 approval_dir: Callable[[str, str], str] = lambda tool, key: "",
                 timeout: Callable[[], float] = lambda: 600.0,
                 spawn: Optional[Callable[[Callable], Any]] = None,
                 now: Callable[[], float] = time.time,
                 roster: Any = None, ui: Any = None, codex_names: Callable = lambda: CODEX_MODELS) -> None:
        self.codex_names = codex_names
        self.roster = roster  # 岗位注册表（roles.Roster）；None 或没人在岗 ⇒ 原型行为
        # 卡片界面（2.0.0 前端，app.CeoUI）：board(m) / subtask_started(m, sub) / delivered(m)。
        # None ⇒ 全是文字消息（原型行为）。每个钩子都兜住异常：卡片坏了不能拖垮任务。
        self.ui = ui
        self._roster_warned: set = set()
        self.store = store
        self.brain = brain
        self.control = control
        self.say = say
        self.policy = policy
        self.projects = projects
        self.approval_dir = approval_dir
        self.timeout = timeout
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True, name="ceo").start())
        self.now = now

    # --- CEO 群 ---
    def is_ceo_chat(self, chat_id: str) -> bool:
        return bool(chat_id) and chat_id in self.store.chats

    def mark_chat(self, chat_id: str, name: str = "") -> None:
        with self.store.lock:
            self.store.chats[chat_id] = {"name": name, "at": self.now()}
            self.store.save()

    def unmark_chat(self, chat_id: str) -> bool:
        with self.store.lock:
            gone = self.store.chats.pop(chat_id, None) is not None
            self.store.save()
            return gone

    # --- 入口 ---
    def duty_roles(self) -> list:
        try:
            return list(self.roster.on_duty()) if self.roster is not None else []
        except Exception:  # noqa: BLE001 —— 注册表坏了就当没有，退回原型
            logger.warning("岗位注册表读不了，按通用会话派活", exc_info=True)
            return []

    def start(self, chat_id: str, goal: str, budget: str = "", project: tuple = ()) -> tuple:
        """`project`：下任务卡上选的 (短名, 路径)。给了 ⇒ 所有子任务都钉在这个项目（独立评审 12-06），
        不再让 CEO 大脑从全部项目里挑序号。"""
        goal = str(goal or "").strip()
        if not goal:
            return False, "要给 CEO 的任务是空的。发「/ceo 任务内容」。"
        budget = BUDGET_ALIASES.get(str(budget or "").strip(), "deep")
        cap, rounds = BUDGETS[budget]
        with self.store.lock:
            busy = self.store.active(chat_id)
            if busy is not None:
                return False, f"这个群里还有一个任务没结束（{short(busy['goal'])}）。先发「/ceo 停」或等它做完。"
            mid = uuid.uuid4().hex[:8]
            self.store.missions[mid] = {
                "id": mid, "chat_id": chat_id, "goal": goal, "state": "planning", "round": 0,
                "limit": rounds, "subtasks": [], "human": [], "question": "", "report": "",
                "events": [], "created_at": self.now(), "updated_at": self.now(),
                "budget": budget, "cap": cap, "rounds_cap": rounds,
                "accept": accept_lines(goal),
                "project": list(project) if project else [],
            }
            if chat_id not in self.store.chats:
                self.store.chats[chat_id] = {"name": "", "at": self.now()}
            self.store.save()
        self.spawn(lambda: self._safe_run(mid))
        return True, mid

    def handle_text(self, chat_id: str, text: str) -> bool:
        """CEO 群里的一句普通话：在等拍板 ⇒ 当答复；在跑 ⇒ 记下来下一轮带上；没任务 ⇒ 当新任务。"""
        text = str(text or "").strip()
        if not text or not self.is_ceo_chat(chat_id):
            return False
        # 交付卡点了「退回」之后的那一句 = 同一个任务开新一轮（不是新任务）
        if self.reopen(chat_id, text):
            return True
        resume = None
        with self.store.lock:
            m = self.store.active(chat_id)
            if m is None:
                pass
            elif m["state"] == "waiting_human" and any(
                    x.get("state") == "waiting_approval" for x in m["subtasks"]):
                # 卡在审批上：这句话不是「拍板」，记下来，提醒去点审批卡
                m["human"].append(text)
                self.store.save()
                self.say(chat_id, "📝 记下了。现在在等你批准子任务的操作：到它的群里点审批卡，批完 CEO 接着做。")
                return True
            elif m["state"] == "waiting_human":
                m["human"].append(text)
                m["question"] = ""
                m["state"] = "running"
                if m["round"] >= m["limit"]:
                    m["limit"] = m["round"] + MAX_ROUNDS
                self._event(m, "董事长答复")
                self.store.save()
                resume = m["id"]
            else:
                m["human"].append(text)
                self.store.save()
                self.say(chat_id, "📝 记下了，CEO 下一次复核时会带上这句。")
                return True
        if resume is not None:
            self.say(chat_id, "👌 收到你的决定，CEO 接着安排。")
            self.spawn(lambda: self._safe_run(resume))
            return True
        ok, msg = self.start(chat_id, text)
        if not ok:
            self.say(chat_id, msg)
        return True

    def cancel(self, chat_id: str) -> str:
        with self.store.lock:
            m = self.store.active(chat_id) or self._interrupted(chat_id)
            if m is None:
                return "这个群里现在没有在跑的 CEO 任务。"
            m["state"] = "cancelled"
            self._event(m, "董事长叫停")
            self.store.save()
            subs = [dict(s) for s in m["subtasks"] if s.get("state") == "running"]
        for sub in subs:
            try:
                if sub.get("pid") and hasattr(self.control, "signal_spawned"):
                    self.control.signal_spawned(sub["tool"], sub["pid"])
                elif sub.get("session_id"):
                    self.control.stop(sub["tool"], sub["session_id"])
            except Exception:  # noqa: BLE001
                logger.debug("停子任务失败", exc_info=True)
        self._board(m)
        return f"🛑 已叫停：{short(m['goal'], 40)}。正在跑的子任务会尽量停下，之后的结果不再处理。"

    def resume(self, chat_id: str) -> str:
        with self.store.lock:
            m = self._interrupted(chat_id)
            if m is None:
                return "没有被打断的 CEO 任务可以继续。"
            m["state"] = "running" if m["subtasks"] else "planning"
            for sub in m["subtasks"]:
                if sub.get("state") == "running":
                    sub["state"] = "done" if sub.get("result") else "pending"
                elif sub.get("state") == "waiting_approval":
                    # 重启后审批卡的等待记录（app 内存里的 _fleet_awaiting）没了 ⇒ 让它重新提一次要求
                    sub["state"] = "pending"
                    sub["next"] = "刚才停在一步要批准的操作上、服务重启了。重新做那一步（会再出审批卡）。"
            self._event(m, "继续")
            self.store.save()
            mid = m["id"]
        self._board(m)
        self.spawn(lambda: self._safe_run(mid))
        return f"▶️ 接着做：{short(m['goal'], 40)}"

    def recover(self) -> int:
        """服务重启：还在跑的任务记成 interrupted（线程已经没了），等董事长发「/ceo 继续」。"""
        n = 0
        with self.store.lock:
            for m in self.store.missions.values():
                if m.get("state") in ("planning", "running"):
                    m["state"] = "interrupted"
                    n += 1
            if n:
                self.store.save()
            stale = [m for m in self.store.missions.values() if m.get("state") == "interrupted"]
        # CH-40 / B1：置顶看板卡还显示「执行中」⇒ 原地改成「被重启打断」+「继续」按钮
        for m in stale:
            self._board(m)
        return n

    def _interrupted(self, chat_id: str) -> Optional[dict]:
        m = self.store.latest(chat_id)
        return m if m is not None and m.get("state") == "interrupted" else None

    def status_text(self, chat_id: str) -> str:
        m = self.store.latest(chat_id)
        if m is None:
            return ("这个群还没有 CEO 任务。发「/ceo 任务内容」交给 CEO：它会拆成子任务、分给不同的 Claude / Codex 会话，"
                    "汇总进展，要你拍板时在这里问你，最后交总结果。")
        names = {"planning": "拆分中", "running": "执行中", "waiting_human": "等你拍板", "done": "已完成",
                 "failed": "失败", "cancelled": "已叫停", "interrupted": "被重启打断（发「/ceo 继续」）"}
        lines = [f"🧭 **CEO 任务**：{short(m['goal'], 60)}", f"状态：{names.get(m['state'], m['state'])}"
                 f" · 第 {m['round']} 轮"]
        for sub in m["subtasks"]:
            lines.append(f"{self._icon(sub)} {sub['n']}. {sub['title']}（{self._who(sub)}）")
        if m.get("accept"):
            lines.append("验收：" + "；".join(m["accept"][:4]))
        if m["state"] == "waiting_human" and m.get("question"):
            lines.append(f"🙋 在等你：{m['question']}")
        return "\n".join(lines)

    # --- 内部 ---
    @staticmethod
    def _icon(sub: dict) -> str:
        return {"pending": "⏳", "running": "🔄", "done": "✅", "failed": "❌",
                "waiting_approval": "🔒"}.get(sub.get("state"), "•")

    @staticmethod
    def _who(sub: dict) -> str:
        who = LABELS.get(sub["tool"], sub["tool"]) + (f" {sub['model']}" if sub.get("model") else "") + \
            (f" · {sub['project']}" if sub.get("project") else "")
        if sub.get("role_name"):
            who = f"{sub['role_name']} · {who}"
        if sub.get("state") == "done" and "evidence" in sub and not sub.get("evidence"):
            who += " · ⚠️ 无证据"
        return who

    def _event(self, m: dict, what: str) -> None:
        m["updated_at"] = self.now()
        m["events"] = (m.get("events") or [])[-40:] + [[round(self.now()), what]]

    def _ui(self, hook: str, *args: Any) -> bool:
        """调卡片钩子。没有 ui / 钩子返回假 / 抛异常 ⇒ False（调用方退回文字）。"""
        fn = getattr(self.ui, hook, None) if self.ui is not None else None
        if fn is None:
            return False
        try:
            return bool(fn(*args))
        except Exception:  # noqa: BLE001
            logger.warning("CEO 卡片钩子 %s 出错，退回文字", hook, exc_info=True)
            return False

    def _board(self, m: dict) -> bool:
        had = m.get("board_msg")
        ok = self._ui("board", m)
        if m.get("board_msg") != had:
            # 第一次发出（或重发）看板卡 ⇒ 消息 id 要落盘，重启后才能原地刷新那张置顶卡
            with self.store.lock:
                self.store.save()
        return ok

    def _bother(self, m: dict, kind: str) -> None:
        """CH-33：记一次打扰董事长（决策卡 / 问人）。"""
        b = m.setdefault("bother", {"asks": 0})
        b[kind] = int(b.get(kind, 0)) + 1

    def decide_latest(self, chat_id: str, verdict: str, text: str = "") -> str:
        """文字版「通过 / 退回」：作用在这个群最近一个已交付、还没裁决的任务上。退回带了话 ⇒ 直接开新一轮。"""
        with self.store.lock:
            rows = [m for m in self.store.missions.values()
                    if m.get("chat_id") == chat_id and m.get("state") == "done" and not m.get("verdict")]
            m = max(rows, key=lambda x: x.get("created_at", 0)) if rows else None
        if m is None:
            return "这个群里没有等你验收的交付。"
        ok, msg = self.decide(chat_id, m["id"], verdict)
        if not ok:
            return msg
        if verdict == "reject" and text:
            self.reopen(chat_id, text)
            return f"↩️ 已退回「{short(m['goal'], 30)}」，按你说的接着做。"
        if verdict == "accept":
            return f"✅ 已通过「{short(m['goal'], 30)}」，任务关闭。"
        return msg

    def decide(self, chat_id: str, mid: str, verdict: str) -> tuple:
        """交付卡上的「通过」/「退回」→ (成没成, 给董事长的一句话)。"""
        with self.store.lock:
            m = self._get(mid)
            if m is None or m.get("chat_id") != chat_id:
                return False, "这个任务找不到了"
            if m.get("state") != "done":
                return False, "这个任务还没交付"
            if m.get("verdict"):
                return False, "这个任务已经处理过了"
            m["verdict"] = "accept" if verdict == "accept" else "reject"
            self._event(m, "董事长通过" if verdict == "accept" else "董事长退回")
            self.store.save()
        if verdict == "accept":
            return True, "✅ 已通过，任务关闭。"
        return True, "↩️ 已退回。在群里说一句要改什么，CEO 接着做。"

    def _waiting_sub(self, tool: str, sid: str) -> tuple:
        """哪个进行中的任务里、哪个子任务在等这个会话的审批 → (任务, 子任务) 或 (None, None)。"""
        for m in self.store.missions.values():
            if m.get("state") not in ACTIVE:
                continue
            for sub in m.get("subtasks") or []:
                if (sub.get("tool"), sub.get("session_id")) == (tool, sid) and sub.get("state") == "waiting_approval":
                    return m, sub
        return None, None

    def approved(self, tool: str, sid: str, ok: bool, text: str) -> bool:
        """子任务会话批准后续跑回来了（app 在审批续跑那条路上调）。不是 CEO 子任务 ⇒ False。"""
        with self.store.lock:
            m, sub = self._waiting_sub(tool, sid)
            if sub is None:
                return False
            if str(text or "").endswith(WHY_DEFERRED):
                return True  # 又停在下一步审批上：卡已经发了，继续等
            sub["state"] = "done" if ok else "failed"
            sub["result"] = _clip(text, RESULT_CHARS) if ok else "没做成：" + _clip(text, 600)
            if ok and "role" in sub:
                sub["evidence"] = bool(sub.get("evidence")) or evidence.has_evidence(text)
            self._event(m, f"{sub['n']} 号批准后做完")
            resume = ""
            still = any(x.get("state") == "waiting_approval" for x in m["subtasks"])
            if not still and m.get("state") == "waiting_human":
                m["state"] = "running"
                m["question"] = ""
                resume = m["id"]
            self.store.save()
        self._board(m)
        if resume:
            self.spawn(lambda: self._safe_run(resume))
        return True

    def reopen(self, chat_id: str, text: str) -> bool:
        """退回之后，董事长在群里说的下一句：同一个任务开新一轮（CHA-12）。"""
        with self.store.lock:
            m = self.store.latest(chat_id)
            if m is None or m.get("state") != "done" or m.get("verdict") != "reject":
                return False
            m["verdict"] = ""
            m["human"].append(text)
            m["state"] = "running"
            m["report"] = ""
            m["limit"] = m["round"] + int(m.get("rounds_cap") or MAX_ROUNDS)
            for sub in m["subtasks"]:
                if sub.get("state") in ("done", "failed") and sub.get("session_id"):
                    sub["state"] = "pending"
                    sub["next"] = f"董事长退回了，要求：{text}\n按这个要求改，完成后照旧交付（带证据）。"
            self._event(m, "退回后开新一轮")
            self.store.save()
            mid = m["id"]
        self.say(chat_id, "👌 收到，CEO 在这个任务里接着做。")
        self.spawn(lambda: self._safe_run(mid))
        return True

    def _get(self, mid: str) -> Optional[dict]:
        return self.store.missions.get(mid)

    def _alive(self, mid: str) -> bool:
        m = self._get(mid)
        return m is not None and m.get("state") in ("planning", "running")

    def _safe_run(self, mid: str) -> None:
        try:
            self._run(mid)
        except Exception as exc:  # noqa: BLE001 —— 一个任务炸了不能拖垮桥
            logger.exception("CEO 任务出错 id=%s", mid)
            with self.store.lock:
                m = self._get(mid)
                if m is not None and m.get("state") in ("planning", "running"):
                    m["state"] = "failed"
                    self._event(m, f"出错：{short(exc, 80)}")
                    self.store.save()
            if m is not None:
                self.say(m["chat_id"], f"❌ CEO 这个任务做不下去了：{_clip(exc, 200)}\n可以换个说法再发一次「/ceo 任务」。")

    def _run(self, mid: str) -> None:
        m = self._get(mid)
        if m is None:
            return
        chat = m["chat_id"]
        if m["state"] == "planning" and not m["subtasks"]:
            if not self._plan(m):
                return
        while self._alive(mid):
            pending = [s for s in m["subtasks"] if s["state"] == "pending"]
            if pending:
                self._dispatch(m, pending)
                if not self._alive(mid):
                    return
            # CH-32：有子任务停在审批上 ⇒ 这时复核没意义（它那一步还没做）。任务挂起等批准，
            # 董事长在子任务群点了审批卡、那个会话续跑完，app 调 `approved()` 接着往下走。
            blocked = [s for s in m["subtasks"] if s["state"] == "waiting_approval"]
            if blocked:
                with self.store.lock:
                    m["state"] = "waiting_human"
                    m["question"] = "、".join(f"{s['n']} 号" for s in blocked) + "停在要你批准的操作上：到它的群里点审批卡，批完 CEO 接着做。"
                    self._event(m, "等审批")
                    self.store.save()
                self._board(m)
                return
            m["round"] += 1
            try:
                review = self.brain.ask(review_prompt(m), REVIEW_SCHEMA)
            except BrainError as exc:
                with self.store.lock:
                    m["state"] = "failed"
                    self._event(m, f"复核失败：{exc}")
                    self.store.save()
                self.say(chat, f"❌ CEO 复核没做成：{exc}\n发「/ceo 继续」再试一次。")
                return
            if not self._alive(mid):
                return
            decision = review.get("decision")
            summary = _clip(review.get("summary"), 800)
            if decision not in ("continue", "ask_human", "finish"):
                decision = "continue" if review.get("followups") else "finish"
            if decision == "continue" and m["round"] >= m["limit"]:
                decision = "finish" if not review.get("question") else "ask_human"
            # 补证据那一轮不受预算轮数限制（主人 12-06 第 1 波拍板项 2 的推荐：只为补证据多走一轮）；
            # 每个子任务最多补一次（evidence_asked），不会无限循环。
            if decision == "finish":
                lacking = [s for s in m["subtasks"] if s.get("state") == "done" and "evidence" in s
                           and not s.get("evidence") and not s.get("evidence_asked")]
                if lacking:
                    with self.store.lock:
                        for s in lacking:
                            s["evidence_asked"] = True
                            s["next"] = EVIDENCE_FOLLOWUP
                            s["state"] = "pending"
                        self._event(m, f"第 {m['round']} 轮：{len(lacking)} 个子任务补证据")
                        self.store.save()
                    self.say(chat, f"🧭 **CEO 第 {m['round']} 轮复核**\n{summary}\n"
                                   f"{'、'.join(str(s['n']) for s in lacking)} 号的交付没有证据，先让它补上再交付。")
                    continue
            if decision == "ask_human":
                question = _clip(review.get("question") or summary or "需要你拍板下一步怎么做。", 1500)
                with self.store.lock:
                    m["state"] = "waiting_human"
                    m["question"] = question
                    self._bother(m, "asks")
                    self._event(m, "问董事长")
                    self.store.save()
                self._board(m)
                if not self._ui("ask", m, summary, question):
                    self.say(chat, f"🙋 **需要你拍板**（CEO · 第 {m['round']} 轮）\n{summary}\n\n{question}\n\n"
                                   "直接在群里回一句就行；发「/ceo 停」叫停。")
                return
            if decision == "finish":
                report = _clip(review.get("report") or summary, REPORT_CHARS)
                with self.store.lock:
                    m["state"] = "done"
                    m["report"] = report
                    self._event(m, "交付")
                    self.store.save()
                self._deliver(m)
                return
            followups = review.get("followups") or []
            picked = 0
            with self.store.lock:
                for f in followups if isinstance(followups, list) else []:
                    if not isinstance(f, dict):
                        continue
                    try:
                        n = int(f.get("n"))
                    except (TypeError, ValueError):
                        continue
                    sub = next((s for s in m["subtasks"] if s["n"] == n), None)
                    instr = str(f.get("instruction") or "").strip()
                    if sub is None or not instr:
                        continue
                    sub["next"] = instr
                    sub["state"] = "pending"
                    picked += 1
                self._event(m, f"第 {m['round']} 轮追加 {picked} 条指令")
                self.store.save()
            if not picked:
                report = _clip(review.get("report") or summary, REPORT_CHARS)
                with self.store.lock:
                    m["state"] = "done"
                    m["report"] = report
                    self._event(m, "交付")
                    self.store.save()
                self._deliver(m)
                return
            self._board(m)
            self.say(chat, f"🧭 **CEO 第 {m['round']} 轮复核**\n{summary}\n继续给 {picked} 个子任务追加指令。")

    def _plan(self, m: dict) -> bool:
        chat = m["chat_id"]
        projects = list(self.projects() or [])
        pinned = m.get("project") or []
        if len(pinned) == 2:
            # 下任务卡上选定的项目：只给这一个，CEO 返回别的序号也落在它上面
            projects = [(str(pinned[0]), str(pinned[1]))]
        if not projects:
            with self.store.lock:
                m["state"] = "failed"
                self.store.save()
            self.say(chat, "❌ 没有手机能用的项目目录，CEO 没法派活。")
            return False
        self.say(chat, f"🧭 CEO 收到任务，正在拆分：{short(m['goal'], 60)}")
        duty = self.duty_roles()
        cap = int(m.get("cap") or MAX_SUBTASKS)
        if self.roster is not None and not duty and chat not in self._roster_warned:
            self._roster_warned.add(chat)
            self.say(chat, "ℹ️ 专职岗位没加载上，这次按通用会话派活。")
        try:
            models = tuple(codex_tiers(self.codex_names()).values())
            plan = self.brain.ask(plan_prompt(m["goal"], projects, m["human"], duty, cap, models), PLAN_SCHEMA)
        except BrainError as exc:
            with self.store.lock:
                m["state"] = "failed"
                self._event(m, f"拆分失败：{exc}")
                self.store.save()
            self.say(chat, f"❌ CEO 没拆成：{exc}")
            return False
        subs = []
        notes = []
        for i, raw in enumerate((plan.get("subtasks") or [])[:cap], 1):
            role = None
            want = str(raw.get("role") or "").strip()
            if duty and want:
                role = self.roster.substitute(want)
                if role is None or role.id != want:
                    asked = self.roster.get(want)
                    asked_name = asked.name if asked is not None else want
                    notes.append(f"{i} 号想派给「{asked_name}」（未上岗），改派"
                                 f"「{role.name if role else GENERIC}」")
            # Q6（主人授权自主决策，2026-12-06 按推荐定）：按岗位派活时，工具和模型以岗位定义为准，
            # CEO 大脑给的不一样就改回去并写明 —— 否则岗位定义里的工具 / 模型形同虚设。
            # 只有岗位定义里没写模型（空 = 工具默认）时，才用 CEO 给的。通用会话照旧由 CEO 选。
            want_tool = raw.get("tool") if raw.get("tool") in TOOLS else ""
            want_model = clean_model(want_tool or "claude", raw.get("model"), models)
            if role is not None and role.tool in ("claude", "codex"):
                tool = role.tool
                model = clean_model(tool, role.model, models) or (want_model if want_tool == tool else "")
                asked = (want_tool and want_tool != tool) or (want_model and role.model and want_model != model)
                if asked:
                    notes.append(f"{i} 号「{role.name}」按岗位定义用 {LABELS.get(tool, tool)}"
                                 f"{' ' + model if model else ''}（CEO 想用 "
                                 f"{LABELS.get(want_tool, want_tool or '')}{' ' + want_model if want_model else ''}）")
            else:
                tool = want_tool or "claude"
                model = want_model if want_tool else clean_model(tool, raw.get("model"), models)
            try:
                idx = int(raw.get("project", 0))
            except (TypeError, ValueError):
                idx = 0
            name, path = projects[idx] if 0 <= idx < len(projects) else projects[0]
            # 🔴 2026-12-06 真机：项目短名是「~/work/remote_control」这种带路径的，岗位白名单写的是
            # 「remote_control」⇒ 原来按全名比，白名单永远对不上、形同没有。改成按最后一级目录名比。
            def _base(label: str) -> str:
                return str(label or "").rstrip("/").rsplit("/", 1)[-1]

            if role is not None and role.projects and _base(name) not in role.projects:
                allowed = [p for p in projects if _base(p[0]) in role.projects]
                if allowed:
                    name, path = allowed[0]
                else:
                    # B2（第 1 波架构师）+ 第 2 波开发 f7053e0：岗位白名单只能收窄范围，和可用项目没有交集时
                    # 不能退成通用会话照样在这个项目里干活（那等于绕过白名单）⇒ 整个任务 fail closed，
                    # 让董事长换一个允许的项目。两种修法里选了更严的那个。
                    with self.store.lock:
                        m["state"] = "failed"
                        self._event(m, f"{role.name} 没有可用项目")
                        self.store.save()
                    self.say(chat, f"❌ {role.name} 只能在 {'、'.join(role.projects)} 干活，这次的项目是 {name}，"
                                   "不能按该岗位派活。请在任务里选允许的项目。")
                    return False
            brief = str(raw.get("brief") or raw.get("title") or "").strip()
            if not brief:
                continue
            sub = {"n": i, "title": short(raw.get("title") or brief, 30), "tool": tool,
                   "model": model, "project": name, "cwd": path,
                   "brief": brief, "next": brief, "state": "pending", "session_id": "",
                   "result": "", "turns": 0}
            if duty:
                sub["role"] = role.id if role is not None else ""
                sub["role_name"] = role.name if role is not None else GENERIC
            subs.append(sub)
        if duty:
            note = self._separate_review(subs, models)
            if note:
                notes.append(note)
        if not subs:
            with self.store.lock:
                m["state"] = "failed"
                self.store.save()
            self.say(chat, "❌ CEO 没拆出能做的子任务，换个说法再试。")
            return False
        with self.store.lock:
            m["subtasks"] = subs
            m["state"] = "running"
            self._event(m, f"拆成 {len(subs)} 个子任务")
            self.store.save()
        lines = [f"🧭 **CEO 分工**（{len(subs)} 个子任务）", _clip(plan.get("summary"), 800)]
        for sub in subs:
            lines.append(f"{sub['n']}. {sub['title']} → {self._who(sub)}")
        if notes:
            lines.append("调整：" + "；".join(notes))
        if self.ui is not None and self._board(m):
            # 看板卡上已经有每个子任务一行，这里只说分工理由和调整
            self.say(chat, "\n".join(x for x in [f"🧭 **CEO 分工**（{len(subs)} 个子任务）",
                                                 _clip(plan.get("summary"), 800)] +
                                       (["调整：" + "；".join(notes)] if notes else []) if x))
        else:
            self.say(chat, "\n".join(line for line in lines if line))
        return True

    def _separate_review(self, subs: list, codex_models=CODEX_MODELS) -> str:
        """写审分离（CH-12）：同一任务里写代码的和评审的不能是同一个模型。撞了 ⇒ 评审换到另一个工具的默认模型。"""
        coders = [s for s in subs if s.get("role") and "code" in getattr(self.roster.get(s["role"]), "can", ())]
        reviews = [s for s in subs if s.get("role") == "reviewer"]
        if not coders or not reviews:
            return ""
        taken = {(s["tool"], s.get("model") or "") for s in coders}
        moved = []
        for r in reviews:
            if (r["tool"], r.get("model") or "") not in taken:
                continue
            other = "codex" if r["tool"] == "claude" else "claude"
            r["tool"] = other
            r["model"] = next(iter(codex_models), '') if other == "codex" else CLAUDE_MODELS[1]
            moved.append(str(r["n"]))
        return f"评审 {'、'.join(moved)} 号换成 {self._who(reviews[0]).split(' · ')[0]}，和写代码的错开" if moved else ""

    def _dispatch(self, m: dict, subs: list) -> None:
        threads = []
        for sub in subs:
            sub["state"] = "running"
            t = threading.Thread(target=self._one, args=(m, sub), daemon=True, name=f"ceo-{sub['n']}")
            threads.append(t)
        with self.store.lock:
            self.store.save()
        self._board(m)
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        with self.store.lock:
            self.store.save()

    def _one(self, m: dict, sub: dict) -> None:
        instr = sub.get("next") or sub["brief"]
        role = self.roster.get(sub["role"]) if self.roster is not None and sub.get("role") else None
        if sub["turns"] == 0:
            instr = (f"【CEO 派给你的子任务 {sub['n']}：{sub['title']}】\n总任务：{m['goal']}\n\n{instr}\n\n"
                     "做完后用几句话总结：做了什么、结果、还有什么问题。")
            if role is not None:
                try:
                    instr = self.roster.brief(role) + "\n\n" + instr
                except Exception:  # noqa: BLE001
                    logger.warning("岗位说明生成失败 role=%s", sub.get("role"), exc_info=True)
        policy = self.policy()
        timeout = float(self.timeout() or 600)

        def on_pid(pid: int) -> None:
            with self.store.lock:
                sub["pid"] = int(pid)

        try:
            if sub.get("session_id"):
                res = self.control.send(sub["tool"], sub["session_id"], instr, policy=policy,
                                        approval_dir=self.approval_dir(sub["tool"], sub["session_id"]),
                                        timeout=timeout, relay=True)
            else:
                sub["approval_key"] = f"ceo-{m['id']}-{sub['n']}"
                res = self.control.start(sub["tool"], sub["cwd"], instr, policy=policy,
                                         approval_dir=self.approval_dir(sub["tool"], sub["approval_key"]),
                                         timeout=timeout, model=sub.get("model", ""), on_pid=on_pid)
        except Exception as exc:  # noqa: BLE001
            res = None
            err = str(exc)
        else:
            err = ""
        with self.store.lock:
            sub.pop("pid", None)
            sub["turns"] += 1
            sub["next"] = ""
            first_sid = not sub.get("session_id") and res is not None and getattr(res, "session_id", "")
            if res is not None and getattr(res, "session_id", ""):
                sub["session_id"] = res.session_id
            waiting = res is not None and str(getattr(res, "text", "") or "").endswith(WHY_DEFERRED)
            if waiting:
                # CH-32：停在审批钩子上 ⇒ 不是「没做成」，是在等董事长点审批卡（卡由 ui.approval 发到子任务群）
                sub["state"] = "waiting_approval"
                sub["result"] = _clip(res.text, 600)
            elif res is not None and getattr(res, "ok", False):
                sub["state"] = "done"
                sub["result"] = _clip(res.text, RESULT_CHARS)
                if "role" in sub:
                    # 证据门禁（CH-30）：补证据那一轮只要补上了就算有；之前有过也算
                    sub["evidence"] = bool(sub.get("evidence")) or evidence.has_evidence(res.text)
            else:
                sub["state"] = "failed"
                sub["result"] = "没做成：" + _clip(err or getattr(res, "text", "") or "没有回复", 600)
        if role is not None and res is not None and getattr(res, "ok", False):
            lines = evidence.memory_lines(res.text)
            if lines and self.roster.remember(role.id, lines):
                with self.store.lock:
                    self._event(m, f"{role.name} 记下 {len(lines)} 条经验")
        if first_sid:
            # 子任务会话第一次有了编号 ⇒ 给它建会话群（C1），结果贴进群里
            self._ui("subtask_started", m, sub)
        if sub.get("state") == "waiting_approval":
            with self.store.lock:
                self._bother(m, "approvals")
                self._event(m, f"{sub['n']} 号等审批")
            if not self._ui("approval", m, sub):
                self.say(m["chat_id"], f"🔒 {sub['n']} 号「{sub['title']}」停在一步要你批准的操作上，"
                                       "到电脑上处理，或在它的群里重新说一次要求。")
        if self._alive(m["id"]):
            self._board(m)
            if self.ui is not None:
                self._ui("subtask_returned", m, sub) or self.say(
                    m["chat_id"], f"{self._icon(sub)} {sub['n']} 号「{sub['title']}」"
                                  f"{'回来了' if sub['state'] == 'done' else '没做成'}，详情在它的群里。")
            else:
                self.say(m["chat_id"], f"{self._icon(sub)} 子任务 {sub['n']}「{sub['title']}」（{self._who(sub)}）"
                                       f"{'回来了' if sub['state'] == 'done' else '没做成'}：\n{_clip(sub['result'], 600)}")

    def _deliver(self, m: dict) -> None:
        self._board(m)
        delivered = self._ui("delivered", m)
        # 2026-12-06 真机：ui 钩子把 board_msg / delivery_msg 写在任务上，但 store 在钩子之前就存过了 ⇒
        # 重启后丢了消息 id（看板卡没法原地刷新、交付卡找不到）。钩子之后再存一次。
        with self.store.lock:
            self.store.save()
        if not delivered:
            self.say(m["chat_id"], f"🏁 **CEO 交付总结果**：{short(m['goal'], 60)}\n\n{m.get('report', '')}\n\n"
                                   + self._roster(m))

    def _roster(self, m: dict) -> str:
        lines = ["参与的会话（在「会话」总览里都能找到，可以单独点进去接着聊）："]
        for sub in m["subtasks"]:
            lines.append(f"{self._icon(sub)} {sub['n']}. {sub['title']}（{self._who(sub)}）")
        return "\n".join(lines)


CEO_COMMANDS = ("/ceo",)
CEO_HELP = (
    "🧭 **CEO 编排**\n"
    "- `/ceo 任务内容`：把总任务交给 CEO，它拆成子任务、分给不同的 Claude / Codex 会话和模型，"
    "汇总进展、要你拍板时问你，最后交总结果\n"
    "- `/ceo 群`：把当前群设成 CEO 群，之后在群里直接说话就是给 CEO 的\n"
    "- `/ceo 状态`：看当前任务进度\n"
    "- `/ceo 停`：叫停当前任务；`/ceo 继续`：接着做被重启打断的任务\n"
    "- `/ceo 通过` / `/ceo 退回 要改什么`：和交付卡上两个按钮一样（卡片按钮过期点不动时用）\n"
    "- `/ceo 退出`：这个群不再当 CEO 群"
)


def parse_command(text: str) -> tuple:
    """`/ceo …` → (动作, 参数)。动作：help/mark/unmark/status/stop/resume/start。"""
    body = str(text or "").strip()
    if not body.lower().startswith("/ceo"):
        return "", ""
    rest = body[4:].strip()
    if not rest:
        return "help", ""
    word = rest.split()[0]
    if rest in ("群", "开启", "设为CEO群", "设为 CEO 群", "on"):
        return "mark", ""
    if rest in ("退出", "关闭", "off"):
        return "unmark", ""
    if rest in ("状态", "进度", "status"):
        return "status", ""
    if rest in ("停", "停下", "取消", "stop", "cancel"):
        return "stop", ""
    if rest in ("继续", "resume"):
        return "resume", ""
    # 飞书卡片按钮回调过期（发出约 15 天后点不动，2026-12-24 主人反馈）⇒ 每个按钮都要有文字等价：
    # `/ceo 通过`、`/ceo 退回 要改什么`
    if rest in ("通过", "验收通过", "accept", "ok"):
        return "accept", ""
    if word in ("退回", "reject"):
        return "reject", rest[len(word):].strip()
    if word in ("帮助", "help"):
        return "help", ""
    return "start", rest
