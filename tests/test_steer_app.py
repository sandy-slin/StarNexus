"""插话：别人开着的那一轮也能插进去。

- Codex（App 或终端开着的那一轮）⇒ 走官方 app-server 守护进程的 `turn/steer`
  （bridge/fleet/appsteer.py，1.17.1 从 App 私有通道换过来）
- 电脑终端里开着的 Claude 会话 ⇒ 走会话间消息送进它的输入队列，不等回复
"""
import base64
import hashlib
import json
import os
import socket
import struct
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from tests import helpers  # noqa: F401

from bridge.fleet import appsteer
from bridge.fleet.claude import STEER_OK, WHY_STEER_NOT_RUNNING, ClaudeAdapter
from bridge.fleet.codex import CodexAdapter
from bridge.fleet.model import ActionResult

TID = "01a1dac3-9c25-7963-a9e2-fd7a615b0ea3"
SID = "7ad2f201-aaaa-bbbb-cccc-444444444444"


class FakeDaemon:
    """照官方 app-server 守护进程的样子应答：Unix socket 上的 websocket + JSON-RPC。

    `turns` 决定 `thread/turns/list` 返回什么；`reply` 决定 `turn/steer` 怎么回。
    """

    def __init__(self, reply="ok", turns=(("turn-1", "inProgress"),)):
        self.reply = reply
        self.turns = list(turns)
        self.home = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.home, "app-server-control"), exist_ok=True)
        self.path = os.path.join(self.home, "app-server-control", "app-server-control.sock")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(1)
        self.seen = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    # --- websocket 最小实现（服务端不掩码，客户端必须掩码）---
    def _recv(self, conn, want):
        buf = b""
        while len(buf) < want:
            chunk = conn.recv(want - len(buf))
            if not chunk:
                raise OSError("closed")
            buf += chunk
        return buf

    def _read(self, conn):
        head = self._recv(conn, 2)
        masked = bool(head[1] & 0x80)
        size = head[1] & 0x7F
        if size == 126:
            size = struct.unpack(">H", self._recv(conn, 2))[0]
        elif size == 127:
            size = struct.unpack(">Q", self._recv(conn, 8))[0]
        mask = self._recv(conn, 4) if masked else b"\x00\x00\x00\x00"
        body = self._recv(conn, size)
        if masked:
            body = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
        return json.loads(body.decode("utf-8"))

    def _send(self, conn, obj):
        body = json.dumps(obj).encode()
        size = len(body)
        head = b"\x81"
        if size < 126:
            head += bytes([size])
        elif size < 65536:
            head += bytes([126]) + struct.pack(">H", size)
        else:
            head += bytes([127]) + struct.pack(">Q", size)
        conn.sendall(head + body)

    def _handshake(self, conn):
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(4096)
            if not chunk:
                raise OSError("closed")
            buf += chunk
        key = ""
        for line in buf.decode("utf-8", "replace").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        return buf

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        try:
            if self.reply == "no-handshake":
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                conn.close()
                return
            self._handshake(conn)
            while True:
                msg = self._read(conn)
                self.seen.append(msg)
                method = msg.get("method")
                if "id" not in msg:
                    continue  # initialized 这种通知不用回
                if method == "initialize":
                    self._send(conn, {"jsonrpc": "2.0", "id": msg["id"],
                                      "result": {"codexHome": self.home}})
                    continue
                if method == 'thread/loaded/list':
                    loaded = [] if self.reply == 'private' else [TID]
                    self._send(conn, {'id': msg['id'], 'result': {'data': loaded, 'nextCursor': None}})
                    continue
                if method == "thread/turns/list":
                    # 夹一条服务端事件：调用方必须跳过它，不能当成回执
                    self._send(conn, {"jsonrpc": "2.0", "method": "thread/event",
                                      "params": {"threadId": TID}})
                    self._send(conn, {"jsonrpc": "2.0", "id": msg["id"], "result": {
                        "data": [{"id": tid, "status": st} for tid, st in self.turns]}})
                    continue
                if method == "turn/steer":
                    if self.reply == "ok":
                        self._send(conn, {"jsonrpc": "2.0", "id": msg["id"],
                                          "result": {"turnId": msg["params"]["expectedTurnId"]}})
                    elif self.reply in ('missing', 'mismatch'):
                        result = {} if self.reply == 'missing' else {'turnId': 'other-turn'}
                        self._send(conn, {'id': msg['id'], 'result': result})
                    elif self.reply == "turn-ended":
                        self._send(conn, {"jsonrpc": "2.0", "id": msg["id"], "error": {
                            "code": -32600,
                            "message": "Cannot steer conversation because its active turn already ended"}})
                    else:
                        conn.close()
                        return
                    continue
                self._send(conn, {"jsonrpc": "2.0", "id": msg["id"],
                                  "error": {"message": "unknown"}})
        except (OSError, ValueError):
            pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class AppSteerTest(unittest.TestCase):
    """守护进程这条路：能插进去、几种插不进都安静退回。"""

    def test_private_thread_with_historical_in_progress_is_not_steered(self):
        server = FakeDaemon(reply='private')
        self.addCleanup(server.close)
        got = appsteer.steer(TID, '更正', codex_home=server.home, allow_start=False)
        self.assertFalse(got.ok)
        self.assertNotIn('turn/steer', [msg['method'] for msg in server.seen])
        self.assertIn('未加载', got.why)

    def test_no_automatic_resend_after_unconfirmed_write(self):
        for mode in ('missing', 'mismatch', 'drop'):
            with self.subTest(mode=mode):
                server = FakeDaemon(reply=mode)
                self.addCleanup(server.close)
                got = appsteer.steer(TID, '更正', codex_home=server.home, allow_start=False)
                self.assertFalse(got.ok)
                self.assertTrue(got.uncertain)
                self.assertEqual(sum(msg['method']=='turn/steer' for msg in server.seen), 1)

    def test_steers_into_running_turn(self):
        server = FakeDaemon()
        self.addCleanup(server.close)
        got = appsteer.steer(TID, "改一下方向", codex_home=server.home, allow_start=False)
        self.assertTrue(got.ok, got.why)
        self.assertEqual(got.turn_id, "turn-1")
        sent = [m for m in server.seen if m.get("method") == "turn/steer"][0]
        self.assertEqual(sent["params"]["threadId"], TID)
        self.assertEqual(sent["params"]["expectedTurnId"], "turn-1")
        self.assertEqual(sent["params"]["input"][0]["text"], "改一下方向")

    def test_picks_the_in_progress_turn(self):
        server = FakeDaemon(turns=(("turn-now", "inProgress"), ("turn-old", "completed")))
        self.addCleanup(server.close)
        got = appsteer.steer(TID, "x", codex_home=server.home, allow_start=False)
        self.assertTrue(got.ok, got.why)
        self.assertEqual(got.turn_id, "turn-now")

    def test_no_running_turn_is_not_ok(self):
        server = FakeDaemon(turns=(("turn-old", "completed"),))
        self.addCleanup(server.close)
        got = appsteer.steer(TID, "x", codex_home=server.home, allow_start=False)
        self.assertFalse(got.ok)
        self.assertIn("没有在跑", got.why)
        self.assertFalse([m for m in server.seen if m.get("method") == "turn/steer"])

    def test_turn_already_ended_is_not_ok(self):
        server = FakeDaemon(reply="turn-ended")
        self.addCleanup(server.close)
        got = appsteer.steer(TID, "x", codex_home=server.home, allow_start=False)
        self.assertFalse(got.ok)
        self.assertIn("already ended", got.why)

    def test_socket_closed_midway_is_handled(self):
        server = FakeDaemon(reply="drop")
        self.addCleanup(server.close)
        self.assertFalse(appsteer.steer(TID, "x", codex_home=server.home, allow_start=False).ok)

    def test_handshake_refused_is_handled(self):
        server = FakeDaemon(reply="no-handshake")
        self.addCleanup(server.close)
        self.assertFalse(appsteer.steer(TID, "x", codex_home=server.home, allow_start=False).ok)

    def test_missing_socket_and_empty_text(self):
        empty = tempfile.mkdtemp()
        self.assertFalse(appsteer.available(empty))
        self.assertFalse(appsteer.steer(TID, "x", codex_home=empty, allow_start=False).ok)
        self.assertFalse(appsteer.steer(TID, "  ", codex_home=empty, allow_start=False).ok)
        self.assertFalse(appsteer.steer("", "x", codex_home=empty, allow_start=False).ok)

    def test_stale_socket_file_does_not_crash(self):
        """1.9.9 踩过的坑：socket 文件在、但没人监听 ⇒ 安静退回，不抛。"""
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, "app-server-control"))
        path = os.path.join(home, "app-server-control", "app-server-control.sock")
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(path)
        dead.close()
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        got = appsteer.steer(TID, "x", codex_home=home, allow_start=False)
        self.assertFalse(got.ok)
        self.assertIn("连不上", got.why)


class EnsureDaemonTest(unittest.TestCase):
    def test_running_daemon_is_used_as_is(self):
        server = FakeDaemon()
        self.addCleanup(server.close)
        with mock.patch.object(appsteer.subprocess, "run") as run:
            self.assertTrue(appsteer.ensure_daemon(server.home))
            run.assert_not_called()

    def test_not_allowed_to_start(self):
        self.assertFalse(appsteer.ensure_daemon(tempfile.mkdtemp(), allow_start=False))

    def test_start_failure_is_quiet_and_backs_off(self):
        home = tempfile.mkdtemp()
        appsteer._last_start_failed_at = 0.0
        self.addCleanup(lambda: setattr(appsteer, "_last_start_failed_at", 0.0))
        with mock.patch.object(appsteer.subprocess, "run",
                               return_value=SimpleNamespace(returncode=1, stderr="boom")) as run:
            self.assertFalse(appsteer.ensure_daemon(home))
            self.assertEqual(run.call_count, 1)
            # 刚失败过 ⇒ 不再连着重试
            self.assertFalse(appsteer.ensure_daemon(home))
            self.assertEqual(run.call_count, 1)

    def test_start_crash_is_quiet(self):
        appsteer._last_start_failed_at = 0.0
        self.addCleanup(lambda: setattr(appsteer, "_last_start_failed_at", 0.0))
        with mock.patch.object(appsteer.subprocess, "run", side_effect=OSError("no binary")):
            self.assertFalse(appsteer.ensure_daemon(tempfile.mkdtemp()))


def codex_adapter(owner, live=None):
    ad = CodexAdapter.__new__(CodexAdapter)
    ad.home = "/tmp/sn-codex-home"
    ad._live = {TID: live} if live is not None else {}
    ad._live_guard = threading.Lock()
    ad._state = lambda ids: {TID: (owner, (1,), "running")} if owner != "none" else {}
    return ad


class CodexSteerRoutingTest(unittest.TestCase):
    def test_bridge_turn_still_uses_stdin_path(self):
        live = SimpleNamespace(steer=lambda text: True, steered=1)
        with mock.patch.object(appsteer, "steer") as app_path:
            self.assertTrue(codex_adapter("bridge", live).steer(TID, "改方向").ok)
            app_path.assert_not_called()

    def test_app_turn_goes_through_daemon(self):
        with mock.patch.object(appsteer, "steer",
                               return_value=appsteer.SteerOutcome(True, "", "turn-9")) as app_path:
            got = codex_adapter("app").steer(TID, "改方向")
        self.assertTrue(got.ok)
        self.assertTrue(got.delivered)
        self.assertEqual(app_path.call_args[0][:2], (TID, "改方向"))

    def test_daemon_failure_falls_back(self):
        with mock.patch.object(appsteer, "steer",
                               return_value=appsteer.SteerOutcome(False, "no-client-found")):
            got = codex_adapter("app").steer(TID, "改方向")
        self.assertFalse(got.ok)

    def test_terminal_owned_codex_also_goes_through_daemon(self):
        """1.17.1：终端占着也试一次守护进程，插不进照样退回。"""
        with mock.patch.object(appsteer, "steer",
                               return_value=appsteer.SteerOutcome(True, "", "turn-7")) as path:
            self.assertTrue(codex_adapter("terminal").steer(TID, "改方向").ok)
            self.assertEqual(path.call_args[0][:2], (TID, "改方向"))

    def test_nobody_running_skips_daemon(self):
        with mock.patch.object(appsteer, "steer") as path:
            self.assertFalse(codex_adapter("none").steer(TID, "改方向").ok)
            path.assert_not_called()


def claude_adapter(relay):
    ad = ClaudeAdapter.__new__(ClaudeAdapter)
    ad._live = {}
    ad._live_guard = threading.Lock()
    ad._relay = lambda: relay
    return ad


class ClaudeSteerViaRelayTest(unittest.TestCase):
    def test_terminal_session_is_steered_through_courier(self):
        relay = SimpleNamespace(
            check=lambda sid: SimpleNamespace(ok=True, why=""),
            deliver=mock.Mock(return_value=ActionResult(True, "已送进", SID, delivered=True)))
        got = claude_adapter(relay).steer(SID, "改方向")
        self.assertTrue(got.ok)
        self.assertIn('终端已收到', got.text)
        self.assertNotIn('已插进', got.text)
        self.assertEqual(relay.deliver.call_args[0][:2], (SID, "改方向"))

    def test_not_relayable_falls_back(self):
        relay = SimpleNamespace(check=lambda sid: SimpleNamespace(ok=False, why="没开着"),
                                deliver=mock.Mock())
        got = claude_adapter(relay).steer(SID, "改方向")
        self.assertFalse(got.ok)
        self.assertEqual(got.text, WHY_STEER_NOT_RUNNING)
        relay.deliver.assert_not_called()

    def test_not_delivered_falls_back(self):
        relay = SimpleNamespace(check=lambda sid: SimpleNamespace(ok=True, why=""),
                                deliver=lambda sid, text: ActionResult(False, "没确认", sid))
        self.assertFalse(claude_adapter(relay).steer(SID, "改方向").ok)

    def test_relay_exception_falls_back(self):
        def boom(sid, text):
            raise RuntimeError("x")

        relay = SimpleNamespace(check=lambda sid: SimpleNamespace(ok=True, why=""), deliver=boom)
        self.assertFalse(claude_adapter(relay).steer(SID, "改方向").ok)

    def test_bridge_turn_still_preferred(self):
        relay = SimpleNamespace(check=lambda sid: SimpleNamespace(ok=True, why=""), deliver=mock.Mock())
        ad = claude_adapter(relay)
        ad._live = {SID: SimpleNamespace(write=lambda text: True, written=2, approval_dir="")}
        self.assertTrue(ad.steer(SID, "改方向").ok)
        relay.deliver.assert_not_called()


if __name__ == "__main__":
    unittest.main()
