"""外部会话回复的跨重启待回传记录。

StarNexus 重启不会影响 Codex App 正在执行的轮次，但会丢掉等待该轮结果的
asyncio task。记录请求的会话和时间，重启后可从会话记录补回最终回复。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from typing import Optional

FILE_NAME = "pending_replies.json"


class PendingReplies:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._memory: dict[str, dict] = {}

    def _load(self) -> dict:
        if not self.path:
            return dict(self._memory)
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        if not self.path:
            self._memory = dict(data)
            return
        folder = os.path.dirname(self.path) or "."
        os.makedirs(folder, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=folder, prefix=".pending-replies.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.chmod(name, 0o600)
            os.replace(name, self.path)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass

    def put(self, key: str, **fields) -> dict:
        with self._lock:
            data = self._load()
            row = dict(fields)
            row["key"] = key
            data[key] = row
            self._save(data)
            return row

    def pop(self, key: str) -> Optional[dict]:
        with self._lock:
            data = self._load()
            row = data.pop(key, None)
            self._save(data)
            return row if isinstance(row, dict) else None

    def all(self) -> list[dict]:
        with self._lock:
            data = self._load()
        return [dict(row) for row in data.values() if isinstance(row, dict)]
