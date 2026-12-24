"""一轮结束时「等你定」的那一步 ⇒ 飞书按钮（选择 + 确认，一处认、一处出按钮）。

## 三种来源，按可靠程度排
1. **桌面 App 的「下一步」框**：Claude 桌面 App（Code 页）每轮收尾调 `mcp__ccd_turn__wrap_up`，
   参数里有 `ask`（一句问题）和 `actions`（1~2 个按钮）。2026-12-24 本机 jsonl 实测形状：
   `{"ask": "按「本机 → 普通搜索 → 知识搜索」三层来改？",
     "actions": [{"label": "按三层改"}, {"label": "只做本机优先"}], "recap": "…"}`
   工具当场返回（"Shown in the next-step box"），会话**不阻塞**：App 里点按钮 = 把按钮上的字当成
   下一句话发回去。所以飞书上点按钮 = 把同一句话发回同一个会话，效果一样。
   `actions[i].action` 是 App 自己的动作（commit / create_pr …），没有 label；换成一句等价的话发回去。
   🔴 问题文字只在工具参数里，回复正文里**没有**（模型被要求别重复问）⇒ 按钮卡上要把问题写出来。
2. **回复结尾的编号选项**（`choices.extract_choices`，FC-07）。
3. **回复结尾的是非题**（「要我现在提交吗？」「Want me to …?」）⇒「好，做吧 / 先不用」两个按钮。
   宁少不多：只看最后一段、必须以问号结尾、必须命中「要不要 / 要我 / 是否 / 可以吗 …」这类请示句式。

`Offer.options` 就是点了以后发回会话的原话。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

WRAP_UP_TOOL = "mcp__ccd_turn__wrap_up"
MAX_OPTIONS = 6
LABEL_CHARS = 40
QUESTION_CHARS = 200

# App 动作按钮没有 label ⇒ 换成一句人话发回去（App 里点它也是让这个会话去做这件事）。
# archive / new_session 是 App 自己的界面动作，会话做不了 ⇒ 不出按钮。
APP_ACTIONS = {
    "commit": "提交改动",
    "create_pr": "开 PR",
    "merge": "合并 PR",
    "fix_ci": "修 CI",
    "address_comments": "处理评审意见",
    "resolve_conflicts": "解决冲突",
    "verify": "验证一下",
}

CONFIRM_YES = "好，做吧"
CONFIRM_NO = "先不用"

_CONFIRM_ASK = re.compile(
    r"要不要|要我|需要我|我来|我去|是否|可以吗|行吗|好吗|可不可以|能不能|确认|继续吗|开始吗|现在就|"
    r"\b(?:want me to|shall i|should i|do you want|would you like|ok to|okay to|go ahead|proceed)\b",
    re.I,
)


@dataclass(frozen=True)
class Offer:
    question: str  # 卡上那句问题（原文，没脱敏）；回复正文里已经有了就留空
    options: tuple  # 按钮文字 = 点了发回去的原话
    source: str  # wrap_up | numbered | confirm


def _label(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:LABEL_CHARS]


def offer_from_wrap_up(inp: Any) -> Optional[Offer]:
    """wrap_up 的 input → Offer；没有问题或一个按钮都出不来 ⇒ None（只有 recap 的那种不出按钮）。"""
    if not isinstance(inp, dict):
        return None
    raw = inp.get("ask")
    ask = re.sub(r"\s+", " ", raw).strip()[:QUESTION_CHARS] if isinstance(raw, str) else ""
    actions = inp.get("actions")
    if not ask or not isinstance(actions, list):
        return None
    options: list = []
    for item in actions:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "").strip()
        label = APP_ACTIONS.get(action, "") if action else _label(item.get("label"))
        if label and label not in options:
            options.append(label)
    if not options:
        return None
    return Offer(question=ask, options=tuple(options[:MAX_OPTIONS]), source="wrap_up")


def wrap_up_offer(records: list, is_human_text) -> Optional[Offer]:
    """jsonl 记录（旧 → 新）→ **最近这一轮**的 wrap_up 问题；之后人又说过话 ⇒ None（答过了 / 过期了）。

    `is_human_text(content) -> bool`：这条 user 记录是不是人说的话（不是 tool_result / meta）。
    由调用方给，免得这里和 claude.py 的清洗规则各写一份。
    """
    found: Optional[Offer] = None
    for rec in records or ():
        kind = rec.get("type") if isinstance(rec, dict) else None
        if kind not in ("user", "assistant") or rec.get("isSidechain"):
            continue
        message = rec.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if kind == "assistant":
            for block in content if isinstance(content, list) else ():
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == WRAP_UP_TOOL:
                    found = offer_from_wrap_up(block.get("input"))
            continue
        if rec.get("isMeta"):
            continue
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            continue
        if is_human_text(content):
            found = None
    return found


def _last_paragraph(text: str) -> str:
    body = re.sub(r"```.*?```", "", str(text or ""), flags=re.S).strip()
    parts = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    return parts[-1] if parts else ""


def confirm_offer(text: str) -> Optional[Offer]:
    """回复最后一段是请示句（以问号结尾）⇒「好，做吧 / 先不用」；否则 None。"""
    last = _last_paragraph(text)
    if not last or len(last) > 300:
        return None
    line = last.splitlines()[-1].strip().strip("*_ ")
    if not line.endswith(("?", "？")):
        return None
    if not _CONFIRM_ASK.search(line):
        return None
    return Offer(question="", options=(CONFIRM_YES, CONFIRM_NO), source="confirm")


def offer_for(text: str, wrap_up: Optional[Offer] = None) -> Optional[Offer]:
    """这一轮该挂什么按钮：App 的下一步框 > 编号选项 > 是非题。都没有 ⇒ None。"""
    if wrap_up is not None and wrap_up.options:
        return wrap_up
    from .choices import extract_choices

    options = extract_choices(text)
    if options:
        return Offer(question="", options=tuple(options), source="numbered")
    return confirm_offer(text)
