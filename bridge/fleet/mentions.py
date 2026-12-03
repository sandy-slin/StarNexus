"""群里多个机器人时谁来接这句话（1.18.0，林森 12-01 定的方案：@ 谁谁处理）。

场景：会话群里除了我们还拉了别的机器人（例如「蛋大侠」）。原来主人在群里说的每一句都转给会话，
包括明明是 @ 蛋大侠的那句。规则（从上到下）：

1. 只 @ 了别人（别的机器人 / 别的人），没 @ 我 ⇒ **不接**
2. @ 了我（不管还 @ 了谁）⇒ 接
3. 谁都没 @ ⇒ 接（主人平时说话不用改习惯）；除非这个群设成「只接 @ 我的」⇒ 不接

别的机器人自己发的话本来就进不来（`app.py` 入口只认 `sender_type == "user"`）。

🔴 认不出我自己是谁（启动时读 `/bot/v3/info` 没成）⇒ 不按 @ 过滤，照旧全接：
宁可多接一句，也不能因为读不到自己的 id 把主人 @ 我的话全扔掉。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from typing import Any, Iterable, Optional

logger = logging.getLogger("feishu-bridge.mentions")

TAKE = "take"
SKIP_OTHERS = "skip_others"        # 只 @ 了别人
SKIP_NOT_MENTIONED = "skip_quiet"  # 群设成只接 @ 我的，这句没 @ 我

STATE_NAME = "mention_only.json"


def mentioned_ids(mentions: Optional[Iterable[Any]]) -> list:
    """飞书消息里的 mentions ⇒ 被 @ 的 open_id 列表（@所有人 的 id 是空，跳过）。"""
    out = []
    for item in mentions or ():
        uid = getattr(item, "id", None)
        if isinstance(item, dict):
            uid = item.get("id")
        open_id = (uid.get("open_id") if isinstance(uid, dict) else getattr(uid, "open_id", "")) or ""
        if open_id:
            out.append(open_id)
    return out


def decide(mentions: Optional[Iterable[Any]], self_id: str, *, only_when_mentioned: bool = False) -> str:
    ids = mentioned_ids(mentions)
    if not self_id:
        return TAKE  # 认不出自己 ⇒ 不过滤（见模块头红字）
    if self_id in ids:
        return TAKE
    if ids:
        return SKIP_OTHERS
    return SKIP_NOT_MENTIONED if only_when_mentioned else TAKE


class MentionOnly:
    """哪些群设成了「只接 @ 我的」。落盘（`mention_only.json`），重启还在。"""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._chats: set = set()
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            self._chats = {c for c in (data.get("chats") or []) if isinstance(c, str) and c.startswith("oc_")}
        except (OSError, ValueError, AttributeError):
            self._chats = set()

    def on(self, chat_id: str) -> bool:
        with self._lock:
            return chat_id in self._chats

    def set(self, chat_id: str, value: bool) -> bool:
        if not (isinstance(chat_id, str) and chat_id.startswith("oc_")):
            return False
        with self._lock:
            new = set(self._chats)
            (new.add if value else new.discard)(chat_id)
            try:
                directory = os.path.dirname(self._path) or None
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as tmp:
                    json.dump({"chats": sorted(new)}, tmp)
                    name = tmp.name
                os.replace(name, self._path)
            except OSError:
                logger.exception("「只接 @ 我的」落盘失败")
                return False
            self._chats = new
            return True
