"""证据门禁：子任务交付里有没有可复核的证据，以及「记忆」段的条目。

需求：docs/product/chairman-prd.md CH-30、CH-02；架构 2.2。
误判只影响 CEO 会不会追加一轮「补证据」（每个子任务最多一次），不会卡死任务。
"""

from __future__ import annotations

import re

_HEAD = re.compile(r"^\s{0,3}(#{1,6}\s*|\*\*|【)?\s*(证据|evidence)\b", re.I)
_MEM_HEAD = re.compile(r"^\s{0,3}(#{1,6}\s*|\*\*|【)?\s*(记忆|memory)\b", re.I)
_ANY_HEAD = re.compile(r"^\s{0,3}(#{1,6}\s+\S|\*\*[^*]+\*\*\s*$|【[^】]+】\s*$)")

_SHA = re.compile(r"(?:commit|提交|SHA|sha|合入|merged?)\W{0,6}[`(（]?\s*([0-9a-f]{7,40})\b", re.I)
_TESTS = re.compile(
    r"Ran \d+ tests?|\b\d+ passed\b|\bOK\b\s*(\(|$)|全部通过|\d+\s*(条|个)?(用例|测试)?\s*(全部)?通过|FAILED \(", re.M)
_DOC = re.compile(r"https?://[\w.-]*(feishu\.cn|larksuite\.com|feishu\.net)/(docx|wiki|docs|sheets|base)/\w+")
_SHOT = re.compile(r"[\w./~-]+\.(png|jpe?g|gif|webp)\b", re.I)
_LINK = re.compile(r"https?://\S+")


def _section(text: str, head: re.Pattern) -> str:
    out, on = [], False
    for line in str(text or "").splitlines():
        if head.match(line):
            on = True
            rest = head.sub("", line, count=1).strip(" ：:*】-")
            if rest:
                out.append(rest)
            continue
        if on and _ANY_HEAD.match(line):
            break
        if on:
            out.append(line)
    return "\n".join(out).strip()


def _items(block: str) -> list:
    items = []
    for ln in block.splitlines():
        s = ln.strip()
        s = re.sub(r"^([-*•]|\d+[.、)])\s*", "", s).strip()
        if s:
            items.append(s)
    return items


def extract(text: str) -> dict:
    """→ {"section": 证据段原文, "items": [条目], "auto": [从全文认出的证据]}。"""
    text = str(text or "")
    sec = _section(text, _HEAD)
    auto = []
    auto += [f"提交 {m.group(1)}" for m in _SHA.finditer(text)]
    auto += [m.group(0) for m in _TESTS.finditer(text)]
    auto += [m.group(0) for m in _DOC.finditer(text)]
    auto += [m.group(0) for m in _SHOT.finditer(text)]
    return {"section": sec, "items": _items(sec), "auto": auto}


def has_evidence(text: str) -> bool:
    ev = extract(text)
    if ev["auto"]:
        return True
    # 证据段里至少有一条看起来能复核的东西（链接、路径、命令、数字结果）
    for it in ev["items"]:
        if _LINK.search(it) or "/" in it or "`" in it or re.search(r"\d", it):
            return True
    return False


def memory_lines(text: str) -> list:
    return _items(_section(str(text or ""), _MEM_HEAD))[:5]
