"""插进 Codex 正在跑的那一轮（1.17.1 改走官方 app-server 守护进程）。

## 为什么要有这个模块

`codex queue` 只能排到**下一轮**：当前这一轮做完才被取走。用户原话（11-20）：
「群里发出的每一句话都能加入到 steering 中，不能等上一个任务做完才处理 …… 很多时候任务描述
并不完整，需要后面持续来修正，如果等上一句话的任务做完，反而不是我希望的结果。」
等一轮做完再处理，纠偏就失去意义了。

## 走哪条路（1.17.1）

走 **官方 app-server 守护进程**：`$CODEX_HOME/app-server-control/app-server-control.sock`，
上面跑的是 websocket + JSON-RPC，方法就是官方的 `turn/steer`。多个客户端能连同一个守护进程，
只操作这个服务实际加载的会话。桌面 App 也可能单独启动一个私有服务。

    thread/loaded/list → 确认服务持有目标会话
    thread/turns/list  → 找出 status=inProgress 的那一轮
    turn/steer {threadId, expectedTurnId, input} → 插进去，回同一个 turnId

2026-12-01 本机实测：客户端 A 开一轮长任务，客户端 B 插话，模型当场改口；rollout 里我们这句
的 user 回显和 AgentMessage 都挂在**原来那一轮**的 turn_id 下。

## 1.9.9 的老路为什么废了

老路连的是 App 各窗口之间互相转发请求用的私有 socket（`$CODEX_HOME/ipc/ipc.sock`，方法
`thread-follower-steer-turn`）。2026-11-30 09:50 Codex App 更新（ChatGPT.app 26.1120.50957）
之后，那套跨窗口转发整块去掉了：socket 文件还在但没人监听，连上去就是
`ConnectionRefusedError`，于是插话全退回排队 —— 这就是林森说的「有时插不进」。
仅当目标客户端也连接该服务时才可跨端插话。

## 边界

- 只核对加载状态、轮次和插话，不碰打断、改设置、改权限。
- 守护进程没起来 ⇒ 安静返回「这条路不通」，调用方照旧排队。要不要把它拉起来由
  `ensure_daemon()` 决定，默认只在明确允许时才拉。
- 这一轮已经结束 / 这个会话没有在跑的轮次 ⇒ 同样退回排队，不丢话。
- 发出插话后收不到匹配回执则标记未确认，禁止自动排队或重发。
- codex 升级后先跑 `docs/research/steering-probes/`。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("feishu-bridge.fleet.appsteer")

CLIENT_NAME = "starnexus"
CLIENT_TITLE = "StarNexus"
CLIENT_VERSION = "1.0"
CONNECT_TIMEOUT_SEC = 3.0
REQUEST_TIMEOUT_SEC = 15.0
DAEMON_START_TIMEOUT_SEC = 25.0
MAX_FRAME_BYTES = 8 * 1024 * 1024

# 守护进程起不来时别一直重试：记一次失败，隔一段时间再试。
_START_BACKOFF_SEC = 120.0
_last_start_failed_at = 0.0
_start_guard = threading.Lock()


@dataclass(frozen=True)
class SteerOutcome:
    """只有明确未提交才可回退排队。"""

    ok: bool
    why: str = ""
    turn_id: str = ""
    uncertain: bool = False


def _home(codex_home: str = "") -> str:
    return str(codex_home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))


def socket_path(codex_home: str = "") -> str:
    return os.path.join(_home(codex_home), "app-server-control", "app-server-control.sock")


def available(codex_home: str = "") -> bool:
    """守护进程的 socket 在、而且是自己的，才算这条路可能通。"""
    path = socket_path(codex_home)
    try:
        real = os.path.realpath(path)
        return os.path.exists(real) and os.stat(real).st_uid == os.getuid()
    except OSError:
        return False


def codex_bin() -> str:
    """优先用 App 自带的那个 codex：守护进程的协议版本要和 App 对得上。"""
    app = ("/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
           "CodexCLI.app/Contents/MacOS/codex")
    if os.path.exists(app):
        return app
    for cand in (os.path.expanduser("~/.carher-npm-global/bin/codex"),
                 "/usr/local/bin/codex", "/opt/homebrew/bin/codex"):
        if os.path.exists(cand):
            return cand
    return "codex"


def ensure_daemon(codex_home: str = "", *, allow_start: bool = True,
                  timeout: float = DAEMON_START_TIMEOUT_SEC) -> bool:
    """守护进程在跑就直接用；没跑且允许时拉一次。拉不起来记一次失败，先不再试。"""
    if available(codex_home):
        return True
    if not allow_start:
        return False
    global _last_start_failed_at
    with _start_guard:
        if time.time() - _last_start_failed_at < _START_BACKOFF_SEC:
            return False
        env = dict(os.environ)
        if codex_home:
            env["CODEX_HOME"] = codex_home
        try:
            proc = subprocess.run([codex_bin(), "app-server", "daemon", "start"],
                                  capture_output=True, text=True, timeout=max(5.0, float(timeout)),
                                  env=env, cwd=os.path.expanduser("~"))
        except (OSError, subprocess.SubprocessError) as exc:
            _last_start_failed_at = time.time()
            logger.info("app-server 守护进程 拉起失败 %s", type(exc).__name__)
            return False
        ok = available(codex_home)
        if ok:
            logger.info("app-server 守护进程 已拉起")
            return True
        _last_start_failed_at = time.time()
        logger.info("app-server 守护进程 拉起没成功 rc=%s %s",
                    proc.returncode, (proc.stderr or "")[:160])
        return False


_UNIX_PATH_MAX = 103


def _connectable(path: str) -> str:
    """Unix socket 路径在 macOS 上最多 104 字节。守护进程自己的路径是个软链到 /tmp 下的短路径，
    先解析软链；还是太长（测试的临时目录常见）就在 /tmp 下做一个短软链指过去。"""
    real = os.path.realpath(path)
    if len(real.encode()) <= _UNIX_PATH_MAX:
        return real
    import hashlib

    short = os.path.join("/tmp", "sn-steer-" + hashlib.sha1(real.encode()).hexdigest()[:16])
    try:
        if os.path.islink(short) and os.readlink(short) != real:
            os.unlink(short)
        if not os.path.lexists(short):
            os.symlink(real, short)
    except OSError:
        return real
    return short


class _Client:
    """守护进程上的 websocket + JSON-RPC 客户端（只用来查轮次和插话）。"""

    def __init__(self, path: str, timeout: float) -> None:
        self.timeout = max(1.0, float(timeout))
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(CONNECT_TIMEOUT_SEC)
        try:
            self.sock.connect(_connectable(path))
        except OSError:
            self.sock.close()
            raise
        self.sock.settimeout(self.timeout)
        self._buf = b""
        self._msgs: list = []
        self._lock = threading.Lock()
        self._next_id = 0
        self._closed = threading.Event()
        try:
            self._handshake()
        except Exception:
            self.sock.close()
            raise
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _handshake(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET /rpc HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("守护进程没完成 websocket 握手")
            head += chunk
            if len(head) > 65536:
                raise OSError("websocket 握手回包异常")
        line, rest = head.split(b"\r\n\r\n", 1)
        if b"101" not in line.split(b"\r\n")[0]:
            raise OSError("websocket 握手被拒")
        self._buf = rest

    def _recv(self, want: int) -> bytes:
        while len(self._buf) < want:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OSError("连接断了")
            self._buf += chunk
        out, self._buf = self._buf[:want], self._buf[want:]
        return out

    def _frame(self):
        head = self._recv(2)
        opcode = head[0] & 0x0F
        size = head[1] & 0x7F
        if size == 126:
            size = struct.unpack(">H", self._recv(2))[0]
        elif size == 127:
            size = struct.unpack(">Q", self._recv(8))[0]
        if size > MAX_FRAME_BYTES:
            raise OSError("回包太大")
        return opcode, self._recv(size)

    def _read_loop(self) -> None:
        try:
            self._read_frames()
        finally:
            self._closed.set()

    def _read_frames(self) -> None:
        try:
            while True:
                opcode, payload = self._frame()
                if opcode == 0x8:
                    return
                if opcode in (0x1, 0x2):
                    try:
                        msg = json.loads(payload.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        with self._lock:
                            self._msgs.append(msg)
        except Exception:  # noqa: BLE001 —— 读到底或断开都算结束
            return

    def _send(self, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        mask = os.urandom(4)
        size = len(body)
        head = b"\x81"
        if size < 126:
            head += bytes([0x80 | size])
        elif size < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", size)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", size)
        masked = bytes(byte ^ mask[i % 4] for i, byte in enumerate(body))
        self.sock.sendall(head + mask + masked)

    def request(self, method: str, params: dict) -> dict:
        self._next_id += 1
        want = self._next_id
        self._send({"jsonrpc": "2.0", "id": want, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            with self._lock:
                for msg in self._msgs:
                    if msg.get("id") == want and ("result" in msg or "error" in msg):
                        return msg
            if self._closed.is_set():
                raise OSError("守护进程断开了连接")
            time.sleep(0.02)
        raise TimeoutError('守护进程没给回执')

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def connect(codex_home: str = '', timeout: float = 4.0) -> _Client:
    if not available(codex_home):
        raise OSError('共享服务不可用')
    client = _Client(socket_path(codex_home), timeout)
    try:
        hello = client.request('initialize', {'clientInfo': {
            'name': CLIENT_NAME, 'title': CLIENT_TITLE, 'version': CLIENT_VERSION}})
        if not isinstance(hello.get('result'), dict):
            raise OSError('共享服务握手失败')
        client.notify('initialized', {})
        return client
    except Exception:
        client.close()
        raise


def loaded(client: _Client, thread_id: str) -> bool:
    params = {'limit': 100}
    cursors = set()
    for page in range(10):
        result = client.request('thread/loaded/list', params).get('result') or {}
        if not isinstance(result.get('data'), list):
            raise OSError('无法确认共享会话列表')
        if thread_id in result['data']:
            return True
        cursor = result.get('nextCursor')
        if not cursor:
            return False
        if cursor in cursors:
            break
        cursors.add(cursor)
        params = {'limit': 100, 'cursor': cursor}
    raise OSError('共享会话列表不完整')


def running_turn(client: _Client, thread_id: str) -> str:
    """这个会话现在在跑的那一轮。没有在跑的 ⇒ 空串。"""
    got = client.request("thread/turns/list", {"threadId": thread_id, 'limit': 1,
                                               'sortDirection': 'desc', 'itemsView': 'notLoaded'})
    rows = ((got.get("result") or {}).get("data")) or []
    if rows and isinstance(rows[0], dict) and rows[0].get('status') == 'inProgress':
        return str(rows[0].get('id') or '')
    return ""


def steer(thread_id: str, text: str, *, codex_home: str = "",
          timeout: float = 4.0, allow_start: bool = False) -> SteerOutcome:
    """把一句话插进 Codex 正在跑的那一轮。插不进 ⇒ `ok=False`，调用方退回排队。"""
    thread_id = str(thread_id or "").strip().lower()
    text = str(text or "").strip()
    if not thread_id or not text:
        return SteerOutcome(False, "要发的内容是空的。")
    if not ensure_daemon(codex_home, allow_start=allow_start):
        return SteerOutcome(False, "电脑上的 Codex 服务没在跑。")
    client = None
    submitted = False
    try:
        client = connect(codex_home, timeout)
        if not loaded(client, thread_id):
            return SteerOutcome(False, '共享服务未加载该会话，可能由桌面或终端独占。')
        turn = running_turn(client, thread_id)
        if not turn:
            return SteerOutcome(False, "这个会话现在没有在跑的轮次。")
        submitted = True
        got = client.request("turn/steer", {
            "threadId": thread_id, "expectedTurnId": turn,
            "input": [{"type": "text", "text": text}]})
        if "error" in got:
            why = str((got.get("error") or {}).get("message") or "")
            logger.info("插话 没插进 会话=%s 原因=%s", thread_id[:8], why[:120])
            return SteerOutcome(False, why)
        back = (got.get('result') or {}).get('turnId')
        if back != turn:
            return SteerOutcome(False, '插话回执与目标轮次不一致。', uncertain=True)
        logger.info("插话 插进 会话=%s 字数=%d 这一轮=%s", thread_id[:8], len(text), back[:8])
        return SteerOutcome(True, "", back)
    except (OSError, socket.timeout) as exc:
        logger.info("插话 连不上 会话=%s %s", thread_id[:8], type(exc).__name__)
        return SteerOutcome(False, "连不上电脑上的 Codex 服务。", uncertain=submitted)
    except Exception:  # noqa: BLE001 —— 实验协议，任何意外都当「这条路不通」
        logger.exception("插话 出错 会话=%s", thread_id[:8])
        return SteerOutcome(False, "插话没成功。", uncertain=submitted)
    finally:
        if client is not None:
            client.close()
