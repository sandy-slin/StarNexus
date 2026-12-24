"""董事长模式的飞书卡片（2.0.0 前端）：下任务卡、看板卡、交付卡。

纯函数：输入任务字典，输出卡片 dict（`dumps` 成 JSON 再发）。发送、原地刷新、点击接线都在 app.py。
需求：docs/product/chairman-prd.md CH-20~23；架构 2.4。

按钮回调值统一是 `{"act": "ceo", "op": …, "n": …}`：
- 下任务卡：`n` = 服务端草稿序号（项目路径不在卡上，和新建会话卡同一个思路）
- 看板卡 / 交付卡：`n` = 任务 id
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

ACT = "ceo"
OPS = frozenset({"go", "cancel", "accept", "reject", "status", "stop", "resume"})
BUDGETS = (("fast", "⚡ 快（≤2 个子任务，1 轮）"), ("balanced", "⚖️ 均衡（≤3 个，2 轮）"),
           ("deep", "🔬 深入（≤4 个，3 轮）"))
DEFAULT_BUDGET = "balanced"
TASK_INPUT = "ceo_task"
FORM_NAME = "ceo_form"
PROJ_SELECT = "ceo_proj"
BUDGET_SELECT = "ceo_budget"
# 🔴 2026-12-06 真机：飞书输入框 max_length 超过 1000 整张卡被拒（230099 / 11310「max_length exceed the
# default max」），私聊里只剩一句兜底文字。和新建会话卡（nscard.MAX_PROMPT_CHARS）同一个上限。
MAX_TASK_CHARS = 1000
MAX_PROJECTS = 12
DRAFT_TTL_SEC = 30 * 60
ROW_RESULT_CHARS = 60

STATE_NAMES = {"planning": "拆分中", "running": "执行中", "waiting_human": "等你拍板", "done": "已交付",
               "failed": "失败", "cancelled": "已叫停", "interrupted": "被重启打断"}
STATE_TEMPLATE = {"planning": "wathet", "running": "blue", "waiting_human": "orange", "done": "green",
                  "failed": "red", "cancelled": "grey", "interrupted": "yellow"}
SUB_ICON = {"pending": "⏳", "running": "🔄", "done": "✅", "failed": "❌", "waiting_approval": "🔒"}
SUB_NAMES = {"pending": "排队", "running": "在跑", "done": "完成", "failed": "失败", "waiting_approval": "等你审批"}


def value(op: str, n: str) -> dict:
    if op not in OPS:
        raise ValueError(f"不认识的 CEO 卡 op：{op!r}")
    return {"act": ACT, "op": op, "n": str(n)}


def resolve_click(raw: Any, form: Any = None) -> Optional[dict]:
    """回调 → {"op", "n", "task", "proj", "budget"}；形状不对 ⇒ None。"""
    if not isinstance(raw, dict) or raw.get("act") != ACT or set(raw) != {"act", "op", "n"}:
        return None
    op, n = raw.get("op"), raw.get("n")
    if op not in OPS or not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9]{1,32}", n):
        return None
    form = form if isinstance(form, dict) else {}
    task = form.get(TASK_INPUT)
    task = task.strip()[:MAX_TASK_CHARS] if isinstance(task, str) else ""
    proj = form.get(PROJ_SELECT)
    proj = proj if isinstance(proj, str) and re.fullmatch(r"p\d{1,2}", proj) else ""
    budget = form.get(BUDGET_SELECT)
    budget = budget if budget in dict(BUDGETS) else ""
    return {"op": op, "n": n, "task": task, "proj": proj, "budget": budget}


# ---------- 下任务草稿（服务端记项目路径） ----------

@dataclass
class Draft:
    nonce: str
    scope: str
    projects: list  # [(path, label)]
    created_at: float
    started: bool = False


class DraftStore:
    def __init__(self, now: Callable[[], float] = time.time) -> None:
        self.now = now
        self.lock = threading.Lock()
        self.drafts: dict = {}

    def new(self, scope: str, projects: list) -> Draft:
        with self.lock:
            self._prune()
            d = Draft(secrets.token_hex(6), scope, list(projects)[:MAX_PROJECTS], self.now())
            self.drafts[d.nonce] = d
            return d

    def get(self, scope: str, nonce: str) -> tuple:
        with self.lock:
            self._prune()
            d = self.drafts.get(nonce)
        if d is None:
            return None, "这张卡过期了，再点一次菜单「🧭 CEO」"
        if d.scope != scope:
            return None, "这张卡不是在这个聊天里发的"
        return d, ""

    def finish(self, d: Draft) -> None:
        with self.lock:
            self.drafts.pop(d.nonce, None)

    def _prune(self) -> None:
        cut = self.now() - DRAFT_TTL_SEC
        for k in [k for k, d in self.drafts.items() if d.created_at < cut]:
            self.drafts.pop(k, None)


# ---------- 卡片零件 ----------

def _md(text: str, small: bool = False) -> dict:
    node = {"tag": "markdown", "content": text}
    if small:
        node["text_size"] = "notation"
    return node


def _card(title: str, template: str, elements: list) -> dict:
    return {"schema": "2.0", "config": {"update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            "body": {"elements": elements}}


def _button(label: str, op: str, n: str, kind: str = "default", submit: bool = False) -> dict:
    node = {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": kind,
            "width": "fill", "size": "medium", "behaviors": [{"type": "callback", "value": value(op, n)}]}
    if submit:
        node["form_action_type"] = "submit"
        node["name"] = f"ceo_{op}"
    return node


def _row(*nodes: dict) -> dict:
    return {"tag": "column_set", "horizontal_spacing": "8px", "columns": [
        {"tag": "column", "width": "weighted", "weight": 1, "vertical_align": "center", "elements": [n]}
        for n in nodes]}


def _select(name: str, placeholder: str, options: list, initial: str) -> dict:
    node = {"tag": "select_static", "name": name, "width": "fill",
            "placeholder": {"tag": "plain_text", "content": placeholder},
            "options": [{"text": {"tag": "plain_text", "content": t}, "value": v} for t, v in options]}
    if initial and any(v == initial for _, v in options):
        node["initial_option"] = initial
    return node


def _clip(text: Any, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _plain(text: Any) -> str:
    """去掉会把卡片 markdown 搞乱的符号（结果里可能有 ``` 和标题）。"""
    return re.sub(r"[`*#>|\[\]]", "", str(text or ""))


# ---------- 下任务卡 ----------

def build_task_card(draft: Draft, escape: Callable[[str], str] = lambda s: s, warn: str = "") -> dict:
    """2.0.2（主人 12-06 问「为什么一个新任务要填这些」⇒ 按推荐简化）：卡上只有一句话。
    项目、预算从这句话里推断（`infer_project` / `infer_budget`），推断不出就用默认。"""
    elements: list = []
    if warn:
        elements.append(_md(f"⚠️ {escape(warn)}"))
    form_elems = [
        {"tag": "input", "name": TASK_INPUT, "width": "fill", "max_length": MAX_TASK_CHARS,
         "input_type": "multiline_text", "rows": 3,
         "placeholder": {"tag": "plain_text", "content": "要 CEO 做什么（一句话就行）"}},
        _row(_button("▶ 交给 CEO", "go", draft.nonce, "primary", submit=True)),
    ]
    elements.append({"tag": "form", "name": FORM_NAME, "elements": form_elems})
    names = "、".join(_clip(label, 20) for _path, label in draft.projects[:4])
    elements.append(_md("话里提到项目名就在那个项目里做（最近的项目：" + escape(names or "无") + "）；"
                        "说「快」「简单」就少拆，「深入」「全面」就多拆。CEO 会建任务群派给专职岗位，"
                        "只在要你拍板时 @你。", small=True))
    elements.append(_row(_button("✖️ 不下了", "cancel", draft.nonce)))
    return _card("🧭 交给 CEO", "indigo", elements)


def build_task_started_card(goal: str, group: str = "", escape: Callable[[str], str] = lambda s: s,
                            button: Optional[dict] = None, error: str = "") -> dict:
    if error:
        return _card("🧭 交给 CEO", "red", [_md(f"❌ 没开成：{escape(error)}")])
    lines = [f"✅ 已交给 CEO：{escape(_clip(goal, 80))}"]
    if group:
        lines.append(f"任务群「{escape(group)}」，进展和交付都在群里。")
    elements = [_md("\n".join(lines))]
    if button is not None:
        elements.append(_row(button))
    return _card("🧭 交给 CEO", "green", elements)


def build_cancelled_card() -> dict:
    return _card("🧭 交给 CEO", "grey", [_md("好，不下了。")])


# ---------- 看板卡 ----------

def _first_line(text: Any) -> str:
    """结果的第一句有内容的话（跳过标题、表格、分隔线），给交付卡一行用。"""
    for ln in str(text or "").splitlines():
        s = _plain(ln).strip(" -|—:：")
        if len(s) >= 4 and not set(s) <= set("-|: "):
            return _clip(s, ROW_RESULT_CHARS)
    return ""


def _sub_row(sub: dict, escape: Callable[[str], str]) -> str:
    who = sub.get("role_name") or "通用"  # CH-41
    tool = {"claude": "Claude", "codex": "Codex", "opencode": "opencode"}.get(sub.get("tool"), sub.get("tool", ""))
    model = f" {sub['model']}" if sub.get("model") else ""
    head = f"{SUB_ICON.get(sub.get('state'), '•')} **{sub['n']}. {escape(_clip(sub.get('title'), 30))}**"
    meta = " · ".join(x for x in (who, f"{tool}{model}", SUB_NAMES.get(sub.get("state"), "")) if x)
    line = f"{head}　{escape(meta)}"
    if sub.get("state") == "done" and "evidence" in sub and not sub.get("evidence"):
        line += "　⚠️ 无证据"
    return line


def build_board_card(m: dict, escape: Callable[[str], str] = lambda s: s,
                     links: Optional[dict] = None) -> dict:
    """看板卡：任务、状态、每个子任务一行（岗位、工具、状态、进群）。`links`：子任务号 → 进群链接。"""
    links = links or {}
    state = m.get("state", "")
    subs = m.get("subtasks") or []
    head = [f"**任务**：{escape(_clip(m.get('goal'), 120))}",
            f"**状态**：{STATE_NAMES.get(state, state)} · 第 {m.get('round', 0)} 轮"
            + (f" · 预算 {dict(BUDGETS).get(m.get('budget'), '').split('（')[0]}" if m.get("budget") else "")]
    if m.get("accept"):
        head.append("**验收**：" + escape("；".join(_clip(x, 40) for x in m["accept"][:3])))
    elements = [_md("\n".join(head))]
    if not subs:
        elements.append(_md("CEO 正在拆分任务……" if state == "planning" else "还没有子任务。", small=True))
    for sub in subs:
        url = links.get(sub["n"]) or links.get(str(sub["n"]))
        text = _sub_row(sub, escape)
        if url:
            elements.append({"tag": "column_set", "horizontal_spacing": "8px", "columns": [
                {"tag": "column", "width": "weighted", "weight": 4, "vertical_align": "center",
                 "elements": [_md(text)]},
                {"tag": "column", "width": "weighted", "weight": 1, "vertical_align": "center",
                 "elements": [{"tag": "button", "text": {"tag": "plain_text", "content": "进群"},
                               "type": "default", "size": "small", "width": "fill",
                               "behaviors": [{"type": "open_url", "default_url": url}]}]}]})
        else:
            elements.append(_md(text))
    if state == "waiting_human" and m.get("question"):
        elements.append(_md(f"🙋 **在等你**：{escape(_clip(_plain(m['question']), 300))}\n直接在群里回一句。"))
    mid = m.get("id", "")
    if state in ("planning", "running", "waiting_human"):
        elements.append(_row(_button("⏹ 叫停", "stop", mid)))
    elif state == "interrupted":
        elements.append(_row(_button("▶ 继续", "resume", mid, "primary")))
    return _card(f"🧭 CEO 看板 · {escape(_clip(m.get('goal'), 18))}", STATE_TEMPLATE.get(state, "blue"), elements)


# ---------- 交付卡 ----------

def build_delivery_card(m: dict, escape: Callable[[str], str] = lambda s: s, decided: str = "") -> dict:
    """交付卡：结论、每个子任务一行结果和证据、「通过」「退回」。`decided`：accept / reject 之后原地换成结论。"""
    from . import evidence

    title = escape(_clip(m.get("goal"), 18))
    report = _clip(_plain(m.get("report")), 900)
    elements = [_md(f"**结论**\n{escape(report or '（CEO 没写结论）')}")]
    if m.get("accept"):
        elements.append(_md("**验收句**\n" + "\n".join(f"- {escape(_clip(x, 80))}" for x in m["accept"][:6])))
    rows = []
    for sub in m.get("subtasks") or []:
        ev = evidence.extract(sub.get("result", ""))
        proof = (ev["items"] or ev["auto"] or [""])[0]
        who = f"（{sub.get('role_name') or '通用'}）"  # CH-41：旧任务没有岗位字段 ⇒ 通用
        brief = _first_line(sub.get("result", ""))
        tail = f"\n　结果：{escape(brief)}" if brief else ""  # B5：每个子任务一行结果
        tail += f"\n　证据：{escape(_clip(_plain(proof), 80))}" if proof else (
            "\n　⚠️ 无证据" if "evidence" in sub else "")
        rows.append(f"{SUB_ICON.get(sub.get('state'), '•')} {sub['n']}. {escape(_clip(sub.get('title'), 30))}{who}{tail}")
    if rows:
        elements.append(_md("**各子任务**\n" + "\n".join(rows)))
    bother = m.get("bother") or {}
    if bother:
        elements.append(_md(f"本任务找你 {int(bother.get('asks', 0))} 次。", small=True))
    if decided == "accept":
        elements.append(_md("✅ 你已通过，任务关闭。"))
        return _card(f"🏁 CEO 交付 · {title}", "green", elements)
    if decided == "reject":
        elements.append(_md("↩️ 你退回了。在群里说一句要改什么，CEO 在同一个任务里接着做。"))
        return _card(f"🏁 CEO 交付 · {title}", "orange", elements)
    mid = m.get("id", "")
    elements.append(_row(_button("✅ 通过", "accept", mid, "primary"), _button("↩️ 退回", "reject", mid)))
    # 飞书卡片按钮回调约 15 天后失效（2026-12-24 主人反馈点不动）⇒ 卡上写明文字等价
    elements.append(_md("按钮点不动时，在群里发「/ceo 通过」或「/ceo 退回 要改什么」。", small=True))
    return _card(f"🏁 CEO 交付 · {title}", "green", elements)


def group_name(goal: str, n: int = 0, role: str = "") -> str:
    """CEO 群 `SN·CEO·任务短名`；子任务群 `SN·CEO·任务短名·n·岗位`。飞书群名上限 60 字，这里控制在 40。"""
    base = re.sub(r"[\s·]+", "", str(goal or ""))[:12] or "任务"
    parts = ["SN", "CEO", base] + ([str(n)] if n else []) + ([role] if role else [])
    return "·".join(parts)[:40]


def subtask_title(goal: str, n: int, role: str = "") -> str:
    """子任务会话的标题（chatbind 拼群名时用，它会加 SN·工具·项目 前缀）。"""
    # 群名有长度上限（chatbind 会截断）⇒ 号和岗位放前面，任务短名放最后，被截也只截任务名
    base = re.sub(r"[\s·]+", "", str(goal or "").split("\n")[0])[:10] or "任务"
    return "·".join([f"CEO{n}"] + ([role] if role else []) + [base])


def infer_project(task: str, projects: list) -> Optional[tuple]:
    """话里提到了哪个项目（按目录最后一级名字找）→ 那个 (路径, 短名)；没提到或提到好几个 ⇒ None（交给 CEO 选）。"""
    text = str(task or "").lower()
    hits = []
    for path, label in projects:
        base = str(label or path).rstrip("/").rsplit("/", 1)[-1].lower()
        if len(base) >= 3 and base in text:
            hits.append((path, label))
    # 长名字优先（remote_control 和 remote 都中了 ⇒ 只算 remote_control）
    hits.sort(key=lambda p: -len(str(p[1])))
    if hits and all(str(h[1]).rstrip("/").rsplit("/", 1)[-1].lower() in
                    str(hits[0][1]).rstrip("/").rsplit("/", 1)[-1].lower() for h in hits):
        return hits[0]
    return None


_FAST_WORDS = ("快", "简单", "马上", "就行", "顺手", "fast", "quick")
_DEEP_WORDS = ("深入", "全面", "系统", "仔细", "彻底", "deep", "thorough")


def infer_budget(task: str) -> str:
    text = str(task or "").lower()
    if any(w in text for w in _DEEP_WORDS):
        return "deep"
    if any(w in text for w in _FAST_WORDS):
        return "fast"
    return DEFAULT_BUDGET


def dumps(card: dict) -> str:
    return json.dumps(card, ensure_ascii=False)
