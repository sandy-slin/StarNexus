"""会话总控的状态：最近一次扫描、每个聊天的「待发目标」、把发 / 停分给对应那家。

飞书那一层（`bridge/app.py`）只管收发；这里不碰飞书、只用标准库，方便单测。

- **已知 id**：只有最近一次扫描（总览或详情刷新）里出现过的 (tool, id) 才能被按钮点到。
- **待发目标**：点 [接着聊] 之后，这个聊天的下一条普通消息发到那个会话。一个聊天只记一个，
  5 分钟过期；`/cancel` 或「取消」清掉。真正发之前 adapter 会**在锁里再查一次**能不能发
  （五分钟里终端可能打开了它）。
- **对话模式**：点 [接着聊] 进去之后**一直**发给那个会话，直到 `/cancel`。
  进去之前要过一次权限确认（`consent.RelayConsent`，24 小时记忆）。

## 两条路的分工（别混）

| | 走哪个方法 | 什么时候能用 |
|---|---|---|
| 普通「接着聊」 | `adapter.send()` | **没人占着**那个会话（Claude 一定要没人占，不然分叉） |
| 对话模式 | `adapter.relay()` / `Relay.send()` | 目标**正开着**也行（会话间消息 / codex queue） |
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .model import ActionResult, Session, friendly_error, short_title
from .scan import TOOL_LABELS, Fleet, Overview, activity_key

logger = logging.getLogger("feishu-bridge.fleet")

PENDING_TTL_SEC = 5 * 60
DETAIL_MESSAGES = 4

WHY_NO_ADAPTER = "这类会话这台电脑上读不了。"
# 工作目录白名单之外。手机用户改不了 config.toml —— 告诉他在哪看、找谁改，不甩术语。
# 🔴 app._maybe_send_to_fleet 靠**开头那半句**认出它、给它配「换项目」按钮 —— 开头别改。
WHY_OUTSIDE_WORKSPACE = (
    "这个项目不在手机能用的目录里，先不发。点「换项目」看现在能用哪些；"
    "要放开得在电脑上改这个助手的设置。"
)
WHY_UNKNOWN_TARGET = "这个会话不在刚才的列表里了，点「回到总览」重新看一眼。"
# termsend 在那个窗口里替你按了一下 Esc 之后的那句话。这条路**没有回执**（没人回报「停了」），
# 所以只说「按下去了」，不号称它一定停住了 —— 那一轮可能正好在收尾。
WHY_STOPPED_BY_ESC = "已经替你在那个窗口里按了一下 Esc。它手里那一轮应该停了，到电脑上或等会话卡刷新看一眼它最后说了什么。"


@dataclass(frozen=True)
class Target:
    tool: str
    id: str
    title: str
    expires_at: float

    @property
    def label(self) -> str:
        name = self.title or self.id[:8]
        return f"{TOOL_LABELS.get(self.tool, self.tool)}「{name}」"


WHY_OTHER_INSTANCE_BUSY = "另一个飞书账号正在给这个会话发消息，等它这一轮回完再发。"


class SessionFileLocks:
    """跨进程的「这个会话有人在发」锁（1.17.0 多账号）。

    两个账号（两个桥进程）看到的是同一批会话；各自进程里的锁互相看不见 ⇒ 可能同时
    `--resume` 同一个会话 ⇒ 分叉。这里每个会话一个 flock 文件，拿不到就说一声，不排队不等。
    只在多账号时启用（`root` 为空 ⇒ 不加锁，单账号行为不变）。
    """

    def __init__(self, root: str) -> None:
        self.root = root

    def acquire(self, tool: str, sid: str):
        """→ 句柄（拿到）/ None（别人拿着）。root 为空 ⇒ 返回一个空句柄（等于不加锁）。"""
        if not self.root:
            return _NoLock()
        import fcntl
        import hashlib

        os.makedirs(self.root, mode=0o700, exist_ok=True)
        name = hashlib.sha256(f"{tool}:{sid}".encode()).hexdigest()[:24] + ".lock"
        handle = open(os.path.join(self.root, name), "a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return None
        return _FileLock(handle)


class _NoLock:
    def release(self) -> None:
        return None


class _FileLock:
    def __init__(self, handle) -> None:
        self._handle = handle

    def release(self) -> None:
        try:
            self._handle.close()  # 关掉文件描述符 = 释放 flock
        except OSError:
            pass


class FleetControl:
    def __init__(self, fleet: Fleet, *, ttl: float = PENDING_TTL_SEC,
                 now: Callable[[], float] = time.time, session_locks: Optional[SessionFileLocks] = None) -> None:
        self.fleet = fleet
        self.ttl = float(ttl)
        self._now = now
        self.session_locks = session_locks or SessionFileLocks("")
        self._lock = threading.Lock()
        self._known: dict = {}  # (tool, id) → Session（最近一次扫描）
        self._pending: dict = {}  # scope → Target
        self._names: dict = {}  # (tool, id) → 主人用 /ns 起的名字
        self.last: Optional[Overview] = None

    # ---------- 扫描 ----------

    def overview(self) -> Overview:
        view = self.fleet.overview()
        with self._lock:
            # 🔴 **按家合并**，不整体替换。某一家这次读超时 / 被跳过时它不在结果里 ——
            # 整体替换会把它的编号全清掉，用户点之前那张卡上的按钮就报「过期了」
            # （2026-11-04 稳定性审查）。只替换这次真读到的那几家。
            fresh_tools = {sess.tool for sess in view.sessions}
            fresh_tools |= set(getattr(view, "ok_tools", ()) or ())
            kept = {k: v for k, v in self._known.items() if k[0] not in fresh_tools}
            kept.update({sess.key: sess for sess in view.sessions})
            self._known = kept
            self.last = view
        return view

    def running(self) -> list:
        """最近一次扫描里正在跑的会话（私聊「停下」选哪个用，FC-11/12）。手机自己起的排前面，再按更新时间。"""
        with self._lock:
            items = [s for s in self._known.values() if getattr(s, "status", "") == "running"]
        return sorted(items, key=lambda s: (not getattr(s, "can_stop", False), -float(getattr(s, "updated_at", 0) or 0)))

    def search(self, query: str, limit: int = 8) -> list:
        """按标题 / 项目目录 / 会话编号找会话（§5.7 搜索）。多个词都要命中；不分大小写。"""
        words = [w.lower() for w in str(query or "").split() if w]
        if not words:
            return []
        with self._lock:
            items = list(self._known.values())
        hits = []
        for sess in items:
            hay = " ".join([str(getattr(sess, "title", "") or ""), str(getattr(sess, "cwd", "") or ""),
                            str(getattr(sess, "id", "") or ""), str(getattr(sess, "tool", "") or "")]).lower()
            if all(w in hay for w in words):
                hits.append(sess)
        hits.sort(key=activity_key)
        return hits[:limit]

    def known_keys(self) -> set:
        with self._lock:
            return set(self._known)

    def cached(self, tool: str, sid: str) -> Optional[Session]:
        with self._lock:
            return self._known.get((tool, sid))

    def stoppable(self, tool: str, sid: str) -> bool:
        """桥自己给这个会话起的进程还在 ⇒ 停得了（不看发之前那张快照）。"""
        adapter = self.fleet.adapter(tool)
        jobs = getattr(adapter, "jobs", None)
        if jobs is None or not sid:
            return False
        key = str(sid)
        return bool(jobs.jobs(tool=tool, session_id=key) or jobs.jobs(tool=tool, session_id=key.lower()))

    def _remember(self, sess: Session) -> None:
        with self._lock:
            self._known[sess.key] = sess

    def refresh(self, tool: str, sid: str) -> tuple:
        """现查一个会话还在不在 → (Session 或 None, 读失败时的一句话)。

        给「一个群 = 一个会话」用（bridge/fleet/chatbind.py）：群绑定是长期的，
        重启之后 `_known` 是空的，群里来一条消息时要靠这里把那个会话重新认回来。
        - 查到了 ⇒ 记进 `_known`（之后确认卡、停下这些按钮才点得动）
        - `(None, "")` ⇒ **确实没了**（电脑上关掉了 / 删了）
        - `(None, "原因")` ⇒ **没读出来**，不知道在不在 —— 调用方别当成「没了」
        """
        adapter = self.fleet.adapter(tool)
        if adapter is None:
            return None, WHY_NO_ADAPTER
        try:
            sess = adapter.find(sid)
        except Exception as exc:  # adapter 约定不抛；保险
            return None, friendly_error(exc, "现在读不出它的状态", log_as=f"现查会话失败 tool={tool}")
        if sess is None:
            # 🔴 **「找不到」和「读不出来」要分开**。2026-11-05 体验审查：Codex 的 state db
            # 被 App 锁住、Cursor 的库读不到时 find() 也返回 None ⇒ 群里报「会话已经关掉或删了」，
            # 而它其实还在电脑上好好跑着。读失败时把 adapter 的 last_error 带出去，
            # 调用方走「读不出来」那条分支（app.py 的「现在读不出它的状态」）。
            err = str(getattr(adapter, "last_error", "") or "")
            if err:
                return None, f"现在读不出它的状态：{err}"
            return None, ""
        self._remember(sess)
        return sess, ""

    def record_path(self, tool: str, sid: str) -> str:
        """会话记录文件（进展卡读新增部分用）。Claude = jsonl；Codex = 最新的 rollout 分段。读不到 ⇒ 空串。"""
        adapter = self.fleet.adapter(tool)
        try:
            if tool == "claude" and hasattr(adapter, "_jsonl_path"):
                return adapter._jsonl_path(sid) or ""
            if tool == "codex" and hasattr(adapter, "_segments"):
                segs = adapter._segments(sid)
                return segs[0] if segs else ""
        except Exception:  # noqa: BLE001 —— 只少了进展那几行
            return ""
        return ""

    def next_step(self, tool: str, sid: str):
        """这一轮收尾时 App「下一步」框的问题和按钮；这家没有 / 读不出 ⇒ None。"""
        adapter = self.fleet.adapter(tool)
        reader = getattr(adapter, "next_step", None)
        if reader is None or not sid:
            return None
        try:
            return reader(sid)
        except Exception:  # noqa: BLE001
            return None

    def detail(self, tool: str, sid: str, n: int = DETAIL_MESSAGES) -> tuple:
        """(Session 或 None, 最近 n 条, 一句说明)。状态现查；查不到用上次扫描的并说明。"""
        adapter = self.fleet.adapter(tool)
        if adapter is None:
            return None, [], WHY_NO_ADAPTER
        note = ""
        fresh = None
        try:
            fresh = adapter.find(sid)
        except Exception as exc:  # adapter 约定不抛；保险
            note = friendly_error(exc, "现在的状态没读出来", log_as=f"刷新会话状态失败 tool={tool}")
        sess = fresh or self.cached(tool, sid)
        if fresh is None and sess is not None and not note:
            note = "现在的状态没读出来，下面是刚才列表里的样子。"
        if sess is not None:
            self._remember(sess)
        try:
            messages = list(adapter.read(sid, n) or [])
        except Exception as exc:
            messages = []
            note = note or friendly_error(exc, "最近的消息没读出来")
        if not messages and getattr(adapter, "last_error", ""):
            note = note or str(adapter.last_error)
        return sess, messages, note

    # ---------- 待发目标 ----------

    def set_name(self, tool: str, sid: str, name: str) -> None:
        if name:
            with self._lock:
                self._names[(tool, sid)] = name

    def name_of(self, tool: str, sid: str) -> str:
        with self._lock:
            return self._names.get((tool, sid), "")

    def set_pending(self, scope: str, tool: str, sid: str) -> Target:
        sess = self.cached(tool, sid)
        title = self.name_of(tool, sid) or (sess.title if sess is not None else "") or ""
        target = Target(tool, sid, title, self._now() + self.ttl)
        with self._lock:
            self._pending[scope] = target
        return target

    def peek_pending_fresh(self, scope: str) -> tuple:
        """(没过期的 Target 或 None, 是否过期)。**只看不取** —— 取走是 /cancel / 过期的事。

        🔴 原来发消息走 `take_pending`（看一眼就清掉），导致消息在飞的那段时间里
        「在不在对话模式」这个状态凭空消失：补一句会落进桥自己的 claude、/cancel 说
        没东西可取消、刷新卡片看不出在跟谁说话（2026-11-04 三个审查角色各自撞到）。
        """
        target = self.peek_pending(scope)
        if target is None:
            return None, False
        if self._now() > target.expires_at:
            return None, True
        return target, False

    def peek_pending(self, scope: str) -> Optional[Target]:
        with self._lock:
            return self._pending.get(scope)

    def take_pending(self, scope: str) -> tuple:
        """(Target 或 None, 是否已过期)。取出即清掉。"""
        with self._lock:
            target = self._pending.pop(scope, None)
        if target is None:
            return None, False
        if self._now() > target.expires_at:
            return None, True
        return target, False

    def clear_pending(self, scope: str) -> Optional[Target]:
        with self._lock:
            return self._pending.pop(scope, None)

    # ---------- 发 / 停 ----------

    def send(self, tool: str, sid: str, text: str, **kw: Any) -> ActionResult:
        """多账号时先拿跨进程的会话锁（单账号 ⇒ 空锁，直接发）。参数同 `_send`。"""
        held = self.session_locks.acquire(tool, sid)
        if held is None:
            return ActionResult(False, WHY_OTHER_INSTANCE_BUSY, sid)
        try:
            return self._send(tool, sid, text, **kw)
        finally:
            held.release()

    def _send(self, tool: str, sid: str, text: str, *, policy: Any = None, approval_dir: str = "",
              timeout: float = 600, relay: bool = False, model: str = "", effort: str = "",
              on_delivery: Optional[Callable] = None) -> ActionResult:
        """按家分派。三家的 send 都在锁里**再查一次**有没有人占着，这里不重复查。

        `relay=True`：走「进会话聊天」那条路（adapter 的 `relay()`）。Codex / Cursor 的
        relay 和 send 的区别在**能不能发给一个别人正开着的会话**、以及怎么取回复；
        没实现 relay 的那家自动退回 `send()`，调用方不用分情况。
        """
        adapter = self.fleet.adapter(tool)
        if adapter is None:
            return ActionResult(False, WHY_NO_ADAPTER, sid)
        try:
            if tool == "claude":
                # 🔴 **终端里开着的会话只能走 relay**。`send()` 那条路是 `claude -p --resume`，
                # 对一个有进程占着的会话会在同一个 jsonl 里**静默分叉**，终端那边永远看不到
                # （claude.py 模块头的实测）。所以这里按「有没有人占着」选路，不按调用方的心愿：
                # relay=True 但其实没人占着 ⇒ 还是走 send（同步拿回复，不用等信使）；
                # relay=False 但终端占着 ⇒ send 自己会拒（它在锁里复查），不会分叉。
                # 🔴 第三条路（termsend，借鉴官方 20261123 第 41 轮）：**只接「非它不可」的那一种
                # 消息**，排在 relay 之前。它是「往那个终端窗口里打字」=模拟主人按键 ⇒ 斜杠命令真执行。
                # 判据见 `termsend.wants_terminal`：现在只有斜杠命令。普通话一律走 relay（进输入队列、
                # 不打断、不丢、自带去重和送达确认）。排在 relay **之前**：顺序反了的话斜杠命令先被
                # relay 接走、上游写死的 `skipSlashCommands` 让它当闲话，这条路永远试不到。
                termsent = self._claude_term_first(adapter, sid, text)
                if termsent is not None:
                    return termsent
                if relay and hasattr(adapter, "relay"):
                    can, why = self._claude_relay_ready(adapter, sid)
                    if can:
                        # relay 不起目标进程、不传档位：目标用的是它在电脑上那套权限
                        return adapter.relay(sid, text, timeout=timeout)
                    if why:
                        return ActionResult(False, why, sid)
                return adapter.send(sid, text, timeout=timeout, policy=policy, approval_dir=approval_dir,
                                    **_model_kw(model, effort))
            # Codex 跟随当前权限档位：普通 trusted 可写，write 限定工作区，readonly 才只读。
            # 工作目录仍要和 Claude 一样过一遍白名单。
            cwd = self._cwd_of(tool, sid)
            if cwd and policy is not None and hasattr(policy, "resolve_workspace"):
                if policy.resolve_workspace(cwd) is None:
                    return ActionResult(False, WHY_OUTSIDE_WORKSPACE, sid)
            method = getattr(adapter, "relay", None) if relay else None
            if method is None:
                method = adapter.send
            mode = getattr(policy, "mode", "trusted") if policy is not None else "trusted"
            from .model import can

            extra = _model_kw(model, effort if can(tool, "effort") else "") if tool in ("codex", "opencode") else {}
            if tool == "codex" and approval_dir:
                extra["approval_dir"] = approval_dir
            if tool == 'codex' and relay and on_delivery and hasattr(adapter, 'relay'):
                extra['on_delivery'] = on_delivery
            return method(sid, text, timeout=timeout, mode=mode, **extra)
        except Exception as exc:
            # 不带前缀：app.py 那边已经套了「❌ 没发进去：」，再加一层就是「没发进去：没发出去：」
            return ActionResult(False, friendly_error(exc, log_as=f"会话总控发送失败 tool={tool}"), sid)

    def relay_queued(self, tool: str, sid: str, text: str, timeout: float = 600,
                     on_delivery: Optional[Callable] = None) -> ActionResult:
        """上一句还在等时再来一句：排到电脑上开着的那个会话的队列里，等这句的回复。不适用 ⇒ ok=False 且 text 为空。"""
        adapter = self.fleet.adapter(tool)
        method = getattr(adapter, "relay_queued", None) if adapter is not None else None
        if method is None:
            return ActionResult(False, '这句没有插入，当前工具没有可用的排队通道。', sid)
        try:
            return method(sid, text, timeout=timeout, on_delivery=on_delivery)
        except Exception as exc:
            return ActionResult(False, friendly_error(exc, log_as=f"排队失败 tool={tool}"), sid)

    def steer(self, tool: str, sid: str, text: str) -> ActionResult:
        """一轮在跑时中途插话（docs/product/steering.md）。不支持 / 插不进 ⇒ ok=False，调用方照旧处理。"""
        from .model import can

        adapter = self.fleet.adapter(tool)
        method = getattr(adapter, "steer", None) if adapter is not None and can(tool, "steer") else None
        if method is None:
            return ActionResult(False, "", sid)
        try:
            return method(sid, text)
        except Exception as exc:
            logger.warning('插话回执异常 tool=%s error=%s', tool, type(exc).__name__)
            return ActionResult(False, '未确认插话是否送达，未自动重发。', sid, uncertain=True)

    def start(self, tool: str, cwd: str, text: str, *, policy: Any = None, approval_dir: str = "",
              timeout: float = 600, model: str = "", on_pid: Any = None, effort: str = "",
              fork_from: str = "", session_id: str = "", on_ready: Optional[Callable] = None) -> ActionResult:
        """`fork_from`：复制那个会话的上下文开新会话（同一个工具）。手机上「➕ 新建会话」：在 `cwd` 新开一个会话，`text` 是第一句。

        闸门和 `send()` 同一套：工作目录先过 `policy.resolve_workspace`；Claude 按手机档位 + 审批钩子；
        Codex 跟随当前权限档位：trusted 可写，write 限定工作区，readonly 只读。开成了就记进 `_known`，
        之后的 [停下] / 确认卡 / 对话模式都认得它。
        """
        adapter = self.fleet.adapter(tool)
        if adapter is None or not hasattr(adapter, "start"):
            return ActionResult(False, WHY_NO_ADAPTER, "")
        if policy is None or not hasattr(policy, "resolve_workspace"):
            return ActionResult(False, "手机发消息的权限档位没配好，先不开。", "")
        resolved = policy.resolve_workspace(cwd) if cwd else None
        if not resolved:
            return ActionResult(False, WHY_OUTSIDE_WORKSPACE, "")
        try:
            from .model import can

            extra = _model_kw(model, effort if can(tool, "effort") else "") if can(tool, "model") else {}
            if on_pid is not None and can(tool, "start"):
                extra["on_pid"] = on_pid
            if fork_from and can(tool, "fork"):
                extra["fork_from"] = fork_from
            if tool in ('claude', 'codex', 'opencode') and on_ready:
                extra['on_ready'] = on_ready
            if session_id and tool == "claude":
                # 先定好会话号：这一轮还在跑时，桥上就能按它插话（新建会话第一轮）
                extra["session_id"] = session_id
            if tool == "claude":
                result = adapter.start(resolved, text, timeout=timeout, policy=policy, approval_dir=approval_dir,
                                       **extra)
            else:
                if tool == "codex" and approval_dir:
                    extra["approval_dir"] = approval_dir
                result = adapter.start(resolved, text, timeout=timeout,
                                       mode=getattr(policy, "mode", "trusted"), **extra)
        except Exception as exc:
            return ActionResult(False, friendly_error(exc, log_as=f"新建会话失败 tool={tool}"), "")
        if result.session_id:
            try:
                sess = adapter.find(result.session_id)
            except Exception:  # noqa: BLE001
                sess = None
            if sess is None:
                sess = Session(tool=tool, surface="cli", id=result.session_id, title=short_title(text, 40),
                               cwd=resolved, status="idle", owner="none", updated_at=self._now(),
                               can_send=True)
            self._remember(sess)
        return result

    def _claude_relay_ready(self, adapter: Any, sid: str) -> tuple:
        """这条 Claude 会话该不该走 relay → (走不走, 不走时要不要告诉用户为什么)。

        `why` 为空串的意思是「**退回 `send()`**」，不是「拒绝」：没人占着的会话走 resume
        那条路更好（同步拿回复，不用起信使），而 `send()` 自己会在锁里复查一次。
        `why` 有内容才是真的做不到，照实说。
        """
        checker = getattr(adapter, "can_relay", None)
        if checker is None:
            return False, ""
        try:
            can, why = checker(sid)
        except Exception as exc:  # adapter 约定不抛；防它自己炸
            return False, friendly_error(exc, "看不出能不能送进去", log_as=f"查能不能接着聊失败 sid={sid}")
        if can:
            return True, ""
        # 不能 relay。终端正占着它 ⇒ 只有 relay 这条路，没成就得说清为什么
        # （退回 send() 的话会被「会分叉」拒绝，那句话在 relay 存在之后是误导）。
        sess = self.cached("claude", sid)
        if sess is not None and sess.owner == "terminal":
            return False, why or "现在送不进去。到电脑上和它说吧。"
        return False, ""

    def _cwd_of(self, tool: str, sid: str) -> str:
        sess = self.cached(tool, sid)
        return str(getattr(sess, "cwd", "") or "") if sess else ""

    def signal_spawned(self, tool: str, pid: int) -> ActionResult:
        """停一个桥自己起的进程（新开会话那一轮，还不知道会话编号时用）。只认登记过的进程。"""
        adapter = self.fleet.adapter(tool)
        jobs = getattr(adapter, "jobs", None)
        if jobs is None:
            return ActionResult(False, WHY_NO_ADAPTER, "")
        return jobs.signal(pid)

    def archive(self, tool: str, sid: str) -> ActionResult:
        """归档会话：Codex 用它自己的 archive；别的工具只在我们这边记成「结束」（调用方处理）。"""
        adapter = self.fleet.adapter(tool)
        method = getattr(adapter, "archive", None) if adapter is not None else None
        if method is None:
            return ActionResult(False, "", sid)
        try:
            return method(sid)
        except Exception as exc:
            return ActionResult(False, friendly_error(exc, "没归档成", log_as=f"归档失败 tool={tool}"), sid)

    def stop(self, tool: str, sid: str, *, relay: bool = False) -> ActionResult:
        """`relay=True`：对话模式里的 `/stop`。

        停不了的一律照实说在哪停（Claude 终端会话、Codex App / 终端那一轮都停不了），
        **不假装能停** —— 从外面发信号会直接关掉用户整个会话。
        """
        adapter = self.fleet.adapter(tool)
        if adapter is None:
            return ActionResult(False, WHY_NO_ADAPTER, sid)
        try:
            # 🔴 termsend：**先试「在那个窗口里按 Esc」**。这是唯一能真停下终端会话那一轮的办法
            # （从外面发信号会把主人整个会话关掉，见 relay.py 模块头）。办不到就原样退回下面两条，
            # 用户看到的还是今天那句「只能到电脑上按 Esc」。
            if tool == "claude":
                stopped = self._claude_term_stop(adapter, sid)
                if stopped is not None:
                    return stopped
            method = (getattr(adapter, "relay_stop", None) if relay else None) or adapter.stop
            return method(sid)
        except Exception as exc:
            return ActionResult(False, friendly_error(exc, "没停成", log_as=f"会话总控停止失败 tool={tool}"), sid)

    def _claude_term_first(self, adapter: Any, sid: str, text: str) -> Optional[ActionResult]:
        """这句话该打进终端窗口吗？⇒ 打完的结果，或者 `None` = 「这条路不管，按原来的走」。

        🔴 返回 `None` 和返回一个失败的 `ActionResult` 是两回事：
        `None` ⇒ 下面的 relay / resume 接着照原样处理（**今天的行为一个字不变**）；
        失败的 ActionResult ⇒ 这件事只有这条路能办、而它办不到，照实告诉用户。
        后者只在「要打进去的是斜杠命令」且「这条路给了实话」时才出现 —— 否则会把
        relay 本来能办的普通消息一起挡掉。
        """
        from .termsend import wants_terminal

        if not wants_terminal(text):
            return None
        checker = getattr(adapter, "can_term_send", None)
        sender = getattr(adapter, "term_send", None)
        if checker is None or sender is None:
            return None
        try:
            can, why = checker(sid)
        except Exception as exc:  # adapter 约定不抛；防它自己炸
            logger.debug("查能不能打进窗口失败 sid=%s", str(sid)[:8], exc_info=exc)
            return None
        if can:
            return sender(sid, text)
        # `why` 空串 = 「退回别的路」（和 can_relay 同一个约定）⇒ relay 去处理，
        # 斜杠命令在那条路上会得到说清为什么的话，比这儿编一句准。
        if not why:
            return None
        return ActionResult(False, why, sid)

    def _claude_term_stop(self, adapter: Any, sid: str) -> Optional[ActionResult]:
        """能在那个窗口里按 Esc 吗 ⇒ 按完的结果，或 `None` = 「按不了，走原来那两条」。

        🔴 这里**只回 `None` 不回失败**：停不了的那句话（`relay.WHY_STOP_TARGET` / 各家的
        `why_not_stop`）比这条路能编的任何一句都准，让原路去说。
        `for_key=True`：要停的本来就是正在跑的那一轮，`can_send` 那道「它正忙着」不适用。
        """
        from .termsend import KEY_ESC

        checker = getattr(adapter, "can_term_send", None)
        presser = getattr(adapter, "term_key", None)
        if checker is None or presser is None:
            return None
        try:
            can, _why = checker(sid, for_key=True)
        except Exception as exc:  # adapter 约定不抛；防它自己炸
            logger.debug("查能不能按 Esc 失败 sid=%s", str(sid)[:8], exc_info=exc)
            return None
        if not can:
            return None
        out = presser(sid, KEY_ESC)
        if not getattr(out, "ok", False):
            return None
        # 🔴 成了也要**带一句话**：`term_key` 成功时 `text` 是空串（它只管送，不编文案），
        # 这条路**没有回执**（没人回报「我停了」），所以这句话只敢说「按下去了」，
        # 不号称它一定停住了 —— 上面那一轮可能正好在收尾。
        return ActionResult(True, WHY_STOPPED_BY_ESC, sid)


def build_default(*, policy: Callable[[], Any], bridge_home: str, hook_settings: Any = None,
                  jobs: Any = None, hook_path: Any = None, session_lock_dir: str = "") -> FleetControl:
    """真实家目录下的三家 + 一份共用的 FleetJobs。"""
    from .claude import ClaudeAdapter
    from .codex import CodexAdapter
    from .cursor import CursorAdapter
    from .model import FleetJobs

    jobs = jobs if jobs is not None else FleetJobs()
    adapters = {
        "claude": ClaudeAdapter(bridge_home=bridge_home, jobs=jobs, policy=policy,
                                hook_settings=hook_settings),
        "codex": CodexAdapter(jobs=jobs, hook_path=hook_path),
    }
    # 2026-11-16 林森决定：Cursor 移出目标（首批只做 Claude 和 Codex）。代码保留，默认不进总览；
    # 要临时看 Cursor 会话就在服务环境里设 CARHER_FLEET_CURSOR=1。
    try:
        from .opencode import OpencodeAdapter

        if OpencodeAdapter().binary or shutil.which("opencode") or os.path.exists(os.path.expanduser("~/.local/bin/opencode")):
            adapters["opencode"] = OpencodeAdapter(jobs=jobs)
    except Exception:  # noqa: BLE001 —— 第三个工具起不来不影响 Claude / Codex
        logger.exception("opencode 接入没起来")
    if os.environ.get("CARHER_FLEET_CURSOR") == "1":
        adapters["cursor"] = CursorAdapter(jobs=jobs, mode=lambda: getattr(policy(), "mode", "readonly"))
    return FleetControl(Fleet(adapters), session_locks=SessionFileLocks(session_lock_dir))


def _model_kw(model: str = "", effort: str = "") -> dict:
    """只把真设了的模型 / effort 传给 adapter：老的 adapter（和测试替身）不认这两个参数。"""
    out = {}
    if model:
        out["model"] = model
    if effort:
        out["effort"] = effort
    return out
