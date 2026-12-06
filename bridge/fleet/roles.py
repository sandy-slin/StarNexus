"""董事长模式的专职岗位：定义、记忆、交给子任务会话的岗位说明。

- 定义：`bridge/roles/<id>.md`，随代码发布（部署只导出 bridge/）。开头一段 `---` 包起来的头信息，
  只认 `key: value` 和 `key: [a, b]` 两种写法；之后是正文（职责、不接、交付物、方法）。
- 记忆：运行目录 `roles/<id>/MEMORY.md`，只追加，派活时取最后一段放进指令。
- 能力开关（`can`）只是写进指令的约束；系统级的保护仍是阶段一的闸门（目录白名单、权限档位、
  审批卡、deploy.py 的回归门禁）。

需求：docs/product/chairman-prd.md CH-01~06；架构：docs/product/chairman-architecture.md 2.1。
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger("feishu-bridge.roles")

DEFS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "roles")
LINES = ("管理", "研发", "质量", "后勤")
TOOLS = ("claude", "codex", "opencode")
CAPS = ("deploy", "read_chats", "write_docs", "test", "code")
REQUIRED = ("id", "name", "line")
MEMORY_CHARS = 3000
MEMORY_ITEM_CHARS = 300
MEMORY_ITEMS_PER_TURN = 5
ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")

# 允许岗位直接发消息的地方（其余一律写成草稿交给董事长）
SEND_OK = "CEO 群、本子任务所在的群、「个人任务管理」群、名字以 SN· 开头的会话群"
# 岗位写草稿的地方：在全授权工作区（家目录）内、不在任何仓库里（不会把 worktree 弄脏）
DRAFTS_DIR = "~/work/AI_native/ceo-drafts"


@dataclass(frozen=True)
class Role:
    id: str
    name: str
    line: str
    on_duty: bool = False
    tool: str = "claude"
    model: str = ""
    projects: tuple = ()
    can: tuple = ()
    asks: tuple = ()
    schedule: str = ""
    body: str = ""

    @property
    def duty(self) -> str:
        """职责的第一句（给 CEO 大脑看的一行）。"""
        sec = section(self.body, "职责")
        first = next((ln.strip(" -*\t") for ln in sec.splitlines() if ln.strip(" -*\t")), "")
        return first[:80]


def section(body: str, title: str) -> str:
    """正文里 `## 标题` 下面那一段（到下一个 `## ` 为止）。"""
    out, on = [], False
    for line in str(body or "").splitlines():
        if line.startswith("## "):
            on = title in line[3:]
            continue
        if on:
            out.append(line)
    return "\n".join(out).strip()


def _value(raw: str):
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        return tuple(x.strip().strip("'\"") for x in inner.split(",") if x.strip().strip("'\""))
    low = raw.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    return raw.strip("'\"")


def parse(text: str, filename: str = "") -> tuple:
    """岗位文件 → (Role, "") 或 (None, 原因)。不抛。"""
    text = str(text or "").lstrip("﻿")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, "开头没有 --- 头信息"
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return None, "头信息没有结束的 ---"
    meta: dict = {}
    for ln in lines[1:end]:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        if ":" not in ln:
            return None, f"头信息这行看不懂：{ln.strip()[:40]}"
        k, v = ln.split(":", 1)
        meta[k.strip()] = _value(v)
    missing = [k for k in REQUIRED if not meta.get(k)]
    if missing:
        return None, "缺必填字段：" + "、".join(missing)
    rid = str(meta["id"])
    if not ID_RE.match(rid):
        return None, f"id 只能是小写字母开头的字母数字下划线：{rid}"
    if filename:
        stem = os.path.splitext(os.path.basename(filename))[0]
        if stem != rid:
            return None, f"文件名 {stem} 和 id {rid} 不一致"
    line = str(meta["line"])
    if line not in LINES:
        return None, f"line 只能是 {'/'.join(LINES)}：{line}"
    tool = str(meta.get("tool") or "claude")
    if tool not in TOOLS:
        return None, f"tool 只能是 {'/'.join(TOOLS)}：{tool}"

    def tup(key: str) -> tuple:
        v = meta.get(key, ())
        if isinstance(v, tuple):
            return v
        if isinstance(v, bool) or v in ("", None):
            return ()
        return (str(v),)

    can = tup("can")
    bad = [c for c in can if c not in CAPS]
    if bad:
        return None, "不认识的能力开关：" + "、".join(bad)
    on = meta.get("on_duty", False)
    return Role(
        id=rid, name=str(meta["name"]), line=line, on_duty=on is True,
        tool=tool, model=str(meta.get("model") or "") if not isinstance(meta.get("model"), tuple) else "",
        projects=tup("projects"), can=can, asks=tup("asks"),
        schedule=str(meta.get("schedule") or "") if isinstance(meta.get("schedule"), str) else "",
        body="\n".join(lines[end + 1:]).strip(),
    ), ""


class Roster:
    """岗位注册表 + 记忆。线程安全；任何读写失败都不抛，只记日志。"""

    def __init__(self, defs_dir: str = DEFS_DIR, memory_dir: str = "", *,
                 today: Callable[[], str] = lambda: time.strftime("%Y-%m-%d")) -> None:
        self.defs_dir = defs_dir
        self.memory_dir = memory_dir
        self.today = today
        self.lock = threading.Lock()
        self.roles: dict = {}

    def load(self) -> list:
        """读全部岗位定义 → 加载问题列表 [(文件名, 原因)]。目录不在 ⇒ 空注册表。"""
        roles, problems = {}, []
        try:
            names = sorted(n for n in os.listdir(self.defs_dir) if n.endswith(".md") and not n.startswith("_"))
        except OSError as exc:
            self.roles = {}
            return [(self.defs_dir, f"岗位目录读不了：{exc.__class__.__name__}")]
        for name in names:
            path = os.path.join(self.defs_dir, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError as exc:
                problems.append((name, f"读不了：{exc.__class__.__name__}"))
                continue
            role, why = parse(text, name)
            if role is None:
                problems.append((name, why))
                continue
            if role.id in roles:
                problems.append((name, f"id {role.id} 重复"))
                continue
            roles[role.id] = role
        with self.lock:
            self.roles = roles
        return problems

    def all(self) -> list:
        with self.lock:
            return list(self.roles.values())

    def on_duty(self) -> list:
        return [r for r in self.all() if r.on_duty]

    def get(self, rid: str) -> Optional[Role]:
        with self.lock:
            return self.roles.get(str(rid or ""))

    def substitute(self, rid: str) -> Optional[Role]:
        """CEO 点了不在岗的岗位：换成同一条线上第一个在岗的；没有 ⇒ None（通用会话）。"""
        want = self.get(rid)
        duty = self.on_duty()
        if want is not None and want.on_duty:
            return want
        if want is not None:
            same = [r for r in duty if r.line == want.line]
            if same:
                return same[0]
        return None

    # ---------- 记忆 ----------

    def _memory_path(self, rid: str) -> str:
        return os.path.join(self.memory_dir, rid, "MEMORY.md") if self.memory_dir and ID_RE.match(rid or "") else ""

    def memory(self, rid: str, limit_chars: int = MEMORY_CHARS) -> str:
        path = self._memory_path(rid)
        if not path:
            return ""
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read().strip()
        except OSError:
            return ""
        if len(text) <= limit_chars:
            return text
        cut = text[-limit_chars:]
        nl = cut.find("\n")
        return cut[nl + 1:] if 0 <= nl < 200 else cut

    def remember(self, rid: str, items: list) -> bool:
        """追加记忆条目（每条一行，带日期）。写成 ⇒ True。"""
        path = self._memory_path(rid)
        clean = []
        for it in items or []:
            s = " ".join(str(it or "").split())
            if s:
                clean.append(s[:MEMORY_ITEM_CHARS])
            if len(clean) >= MEMORY_ITEMS_PER_TURN:
                break
        if not path or not clean:
            return False
        role = self.get(rid)
        try:
            with self.lock:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                fresh = not os.path.exists(path)
                with open(path, "a", encoding="utf-8") as fh:
                    if fresh:
                        fh.write(f"# {role.name if role else rid} 的记忆\n\n")
                    for s in clean:
                        fh.write(f"- {self.today()} {s}\n")
            return True
        except OSError:
            logger.warning("岗位记忆写不进去 role=%s", rid, exc_info=True)
            return False

    # ---------- 交给子任务会话的岗位说明 ----------

    def brief(self, role: Role) -> str:
        parts = [f"【你的岗位：{role.name}（{role.line}线）】", role.body.strip()]
        rules = ["## 岗位规矩（系统附加，必须遵守）"]
        if "deploy" not in role.can:
            rules.append("- 禁止部署：不要运行 deploy.py、selfupgrade.py，不要切换 current、重启服务、打版本标签、"
                         "推送 main。需要发布时在交付里写明，由发布官处理。")
        if "read_chats" not in role.can:
            rules.append("- 不要读取飞书群聊和私聊消息。")
        rules.append(f"- 不要以林森的身份给任何人或群发消息。允许直接发消息的地方只有：{SEND_OK}；"
                     "其他对外内容写成草稿放在交付里。")
        if role.projects:
            rules.append("- 只在这些项目里工作：" + "、".join(role.projects) + "。")
        # 🔴 2026-12-06 第 4 波真机：周报官用 `cat <<EOF > /tmp/x.md` 写草稿，正文里有「git push」几个字，
        # 审批钩子按命令审查整段 heredoc ⇒ 判成要推代码、弹审批卡，子任务卡死；改用 Write 写 /tmp 又因为
        # /tmp 在工作区外被拦。审批闸门不放松（放松 heredoc 审查会让 `bash <<EOF … git push` 绕过），
        # 改成在这里规定写文件的方式。
        rules.append(f"- 写文件（草稿、报告、临时数据）一律用 Write 工具，写在 {DRAFTS_DIR}/ 下或项目目录里；"
                     "不要用 shell 的 heredoc（cat <<EOF）或 echo 重定向写文件，也不要写到 /tmp："
                     "前者会把文件内容当命令审查，后者在工作区外，都会停下来等审批。")
        rules.append("- 交付最后必须有一段「## 证据」：提交 SHA、测试命令和结果、截图路径或文档链接，至少一项。"
                     "没有证据的交付会被退回。")
        # 🔴 2026-12-06 E2E-4 实测：只说「记一条记忆」，会话会去写自己的 Claude Code 记忆目录
        # （~/.claude/projects/*/memory/），那是工作区外的路径，审批钩子拦下来，整个子任务卡死在等人点卡。
        # 所以这里必须把「记忆」钉死在回复正文里，并明说不要动任何记忆文件。
        rules.append("- 下次还用得上的经验，直接写在你这次回复正文最后的「## 记忆」段里，每条一行，最多 5 条；"
                     "没有就不写。**不要**用 Write / Edit 去写任何记忆文件，也不要动你自己的记忆目录 —— "
                     "系统会从你的回复里把这一段取走并存好。")
        parts.append("\n".join(rules))
        mem = self.memory(role.id)
        if mem:
            parts.append("## 你以前记下的经验\n" + mem)
        return "\n\n".join(p for p in parts if p)


def load_default(memory_dir: str) -> tuple:
    """服务里用的注册表 → (Roster, 加载问题)。"""
    roster = Roster(DEFS_DIR, memory_dir)
    problems = roster.load()
    return roster, problems
