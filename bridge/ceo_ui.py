"""董事长模式前端接线（2.0.0，改动点 C1~C3）：下任务卡、自动建 CEO 群、看板卡、子任务群、交付卡。

拆成一个 mixin 挂到 Bridge 上，app.py 只在三处接线（/ceo 命令、卡片回调 act=ceo、_build_ceo 传 ui），
其余阶段一路径不动。所有对外动作都复用阶段一已有的东西：
- 发卡 / 原地刷新：`replier.send_card_id` / `replier.patch_card`
- 置顶：`group_client.pin`
- 建群：`group_client.create`（CEO 群）；子任务群走 `_open_session_group(..., quiet_dm=True)`，
  和「一张卡开新会话」同一条路（状态卡、插话、停下、权限现成可用）
- 进群按钮：`_group_enter_button`

需求：docs/product/chairman-prd.md 5.1~5.5、CH-20~23；架构 2.4、2.5。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Optional

logger = logging.getLogger("feishu-bridge.ceo-ui")


class CeoUI:
    """Orchestrator 的卡片钩子。在 CEO 的后台线程里被调用 ⇒ 全是同步方法，网络调用都兜住异常。"""

    def __init__(self, bridge: Any) -> None:
        self.bridge = bridge
        self.lock = threading.Lock()

    # --- 小工具 ---
    def _escape(self, text: str) -> str:
        from .app import _redact_text

        return _redact_text(text)

    def _send(self, chat_id: str, card: dict) -> str:
        from .fleet.ceocards import dumps

        sender = getattr(getattr(self.bridge, "replier", None), "send_card_id", None)
        if sender is None:
            return ""
        try:
            return str(sender(chat_id, dumps(card)) or "")
        except Exception:  # noqa: BLE001
            logger.warning("CEO 卡发送失败", exc_info=True)
            return ""

    def _patch(self, message_id: str, card: dict) -> bool:
        from .fleet.ceocards import dumps

        patch = getattr(getattr(self.bridge, "replier", None), "patch_card", None)
        if not message_id or patch is None:
            return False
        try:
            return bool(patch(message_id, dumps(card)))
        except Exception:  # noqa: BLE001
            logger.warning("CEO 卡原地刷新失败", exc_info=True)
            return False

    def _pin(self, message_id: str) -> None:
        client = getattr(self.bridge, "group_client", None)
        pin = getattr(client, "pin", None) if client is not None else None
        if pin is None or not message_id:
            return
        try:
            pin(message_id)
        except Exception:  # noqa: BLE001
            logger.debug("看板卡置顶失败", exc_info=True)

    def _run(self, coro) -> Any:
        """在 CEO 线程里跑一个桥上的协程（建群那条路是 async 的）。"""
        loop = getattr(self.bridge, "_loop", None)
        if loop is None or not loop.is_running():
            return None
        try:
            return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=120)
        except Exception:  # noqa: BLE001
            logger.warning("CEO 后台调桥协程失败", exc_info=True)
            return None

    def _links(self, m: dict) -> dict:
        from .fleet.groupsetup import GroupSetup

        out = {}
        for sub in m.get("subtasks") or []:
            chat = sub.get("group")
            if chat:
                link = GroupSetup.open_link(chat)
                if link:
                    out[sub["n"]] = link
        return out

    # --- Orchestrator 钩子 ---
    def board(self, m: dict) -> bool:
        """看板卡：第一次发并置顶，之后原地刷新（C3）。"""
        from .fleet.ceocards import build_board_card

        card = build_board_card(m, self._escape, self._links(m))
        with self.lock:
            msg = m.get("board_msg") or ""
            if msg and self._patch(msg, card):
                return True
            new = self._send(m["chat_id"], card)
            if not new:
                return False
            m["board_msg"] = new
        self._pin(new)
        return True

    def subtask_started(self, m: dict, sub: dict) -> bool:
        """子任务第一次有了会话编号 ⇒ 给它建会话群（C1），和新建会话一张卡同一条路。"""
        bridge = self.bridge
        owner = (getattr(getattr(bridge, "settings", None), "owner_open_ids", None) or [""])
        owner = next(iter(owner), "") if not isinstance(owner, str) else owner
        if not owner or not hasattr(bridge, "_ceo_subtask_group"):
            return False
        from .fleet.ceocards import subtask_title

        # 群名由 chatbind.group_name 统一拼（SN· 前缀、工具、脱敏、重名加短 id），这里只给标题：
        # 「CEO·任务短名·n·岗位」⇒ 群名形如 SN·Claude·项目·CEO·任务短名·2·测试验收官
        if not isinstance(getattr(bridge, "_new_session_name", None), dict):
            bridge._new_session_name = {}
        bridge._new_session_name[sub["session_id"]] = subtask_title(
            m.get("goal", ""), sub["n"], sub.get("role_name", ""))
        bound = self._run(bridge._ceo_subtask_group(owner, sub["tool"], sub["session_id"], sub.get("cwd", "")))
        if bound is None:
            return False
        sub["group"] = bound.chat_id
        if sub.get("result"):
            # 第一轮结果贴进子任务群（子任务群是这个会话的工作台，CEO 群只放一行）
            try:
                bridge._say(bound.chat_id, f"📋 CEO 派的子任务 {sub['n']}「{sub['title']}」第一轮结果：\n\n"
                                           + self._escape(sub["result"][:3500]))
            except Exception:  # noqa: BLE001
                logger.debug("子任务结果贴群失败", exc_info=True)
        return True

    def subtask_returned(self, m: dict, sub: dict) -> bool:
        """子任务一轮回来：CEO 群只发一行（详情在它的群里）。没建成群 ⇒ False，调用方发老式长消息。"""
        if not sub.get("group"):
            return False
        ok = sub.get("state") == "done"
        tag = "" if not ok or sub.get("evidence", True) else "（⚠️ 无证据）"
        text = (f"{'✅' if ok else '❌'} {sub['n']} 号「{sub['title']}」{'回来了' if ok else '没做成'}{tag}，"
                "详情在它的群里（看板卡上点「进群」）。")
        try:
            return bool(self.bridge._say(m["chat_id"], text))
        except Exception:  # noqa: BLE001
            return False

    def approval(self, m: dict, sub: dict) -> bool:
        """CH-32：子任务停在审批钩子上 ⇒ 审批卡出在子任务群（没群就出在 CEO 群），CEO 群提一句并 @。

        复用阶段一 `_fleet_ask_approval`：同一套待批目录、令牌、点同意后续跑（续跑结果经
        `_maybe_send_to_fleet` 交回 `Orchestrator.approved`）。新会话第一轮的批准目录按 CEO 给的
        key（`ceo-<任务>-<n>`）分 ⇒ 第一次传那个 scope，`_fleet_ask_approval` 自己挪到会话目录。
        """
        bridge = self.bridge
        ask = getattr(bridge, "_fleet_ask_approval", None)
        if ask is None or not sub.get("session_id"):
            return False
        chat = sub.get("group") or m["chat_id"]
        scope = f"group:{chat}"
        key = sub.get("approval_key") if sub.get("turns", 0) <= 1 and sub.get("approval_key") else sub["session_id"]
        try:
            sent = ask(scope, chat, sub["tool"], sub["session_id"], f"fleet:{sub['tool']}:{key}")
        except Exception:  # noqa: BLE001
            logger.exception("CEO 子任务出审批卡失败")
            return False
        if not sent:
            return False
        if chat != m["chat_id"]:
            try:
                bridge._say(m["chat_id"], f"🔒 {sub['n']} 号「{sub['title']}」要你批准 {sent} 步操作，"
                                          "审批卡在它的群里（看板卡上点「进群」）。批完 CEO 接着做。")
            except Exception:  # noqa: BLE001
                logger.debug("CEO 群提示审批失败", exc_info=True)
        return True

    def ask(self, m: dict, summary: str, question: str) -> bool:
        """问董事长：文字 + @（决策卡是 2.1），返回 False 让 Orchestrator 照旧发文字。"""
        return False

    def delivered(self, m: dict) -> bool:
        """交付卡（「通过」「退回」）。"""
        from .fleet.ceocards import build_delivery_card

        msg = self._send(m["chat_id"], build_delivery_card(m, self._escape))
        if not msg:
            return False
        m["delivery_msg"] = msg
        return True


class CeoUIMixin:
    """挂在 Bridge 上：/ceo 下任务卡、卡片点击、建 CEO 群。"""

    def _ceo_drafts(self):
        store = getattr(self, "_ceo_draft_store", None)
        if store is None:
            from .fleet.ceocards import DraftStore

            store = self._ceo_draft_store = DraftStore()
        return store

    def _ceo_projects(self) -> list:
        from . import workspace as workspace_mod

        policy = self.policy
        ceo = getattr(self, 'ceo', None)
        duty = ceo.duty_roles() if ceo is not None else ()
        required = {project for role in duty for project in role.projects}
        dirs = workspace_mod.recent_repos(policy, '', 8, include=required)
        return [(d, workspace_mod.short_name(d, policy)) for d in dirs]

    def _send_ceo_task_card(self, scope: str, chat_id: str) -> None:
        from .fleet.ceocards import build_task_card, dumps

        draft = self._ceo_drafts().new(scope, self._ceo_projects())
        card = build_task_card(draft, self._redact)
        self._send_card_or_text(chat_id, dumps(card),
                                "发「/ceo 任务内容」把任务交给 CEO（这台电脑上卡片发不出去）。")

    @staticmethod
    def _redact(text: str) -> str:
        from .app import _redact_text

        return _redact_text(text)

    def _on_ceo_card_click(self, event, clicker: str, value: dict):
        """CEO 卡片上的每一下。3 秒内返回：重活（建群、开任务）丢后台。"""
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            P2CardActionTriggerResponse,
        )

        from .app import _CARD_TOASTS
        from .review import ApprovalStore
        from .fleet import ceocards

        def reply(kind: str, content: str, card=None, result: str = ""):
            logger.info("CEO 卡 点击 op=%s 结果=%s", str(value.get("op") or "")[:8], result or content)
            body = {"toast": {"type": kind, "content": content}}
            if card is not None:
                body["card"] = {"type": "raw", "data": card}
            return P2CardActionTriggerResponse(body)

        if clicker not in self.settings.owner_open_ids:
            return reply("error", _CARD_TOASTS[ApprovalStore.FORBIDDEN], result="拒绝:不是主人")
        action = getattr(event, "action", None)
        click = ceocards.resolve_click(value, getattr(action, "form_value", None))
        if click is None:
            return reply("error", _CARD_TOASTS[ApprovalStore.MALFORMED], result="拒绝:形状不对")
        ceo = getattr(self, "ceo", None)
        if ceo is None:
            return reply("error", "CEO 现在用不了（会话总控没起来）", result="拒绝:没有CEO")
        op = click["op"]
        context = getattr(event, "context", None)
        chat_id = getattr(context, "open_chat_id", "") or ""
        message_id = getattr(context, "open_message_id", "") or ""

        if op in ("go", "cancel"):
            chat_id, scope = self._click_scope(event, clicker)
            if not chat_id or not scope:
                return reply("error", "服务刚重启过，再点一次菜单「🧭 CEO」", result="拒绝:scope")
            draft, why = self._ceo_drafts().get(scope, click["n"])
            if draft is None:
                return reply("error", why, result="拒绝:草稿")
            if draft.started:
                return reply("info", "已经交给 CEO 了，稍等", result="重复")
            if op == "cancel":
                self._ceo_drafts().finish(draft)
                return reply("info", "好，不下了", ceocards.build_cancelled_card(), "取消")
            task = click["task"]
            if not task:
                return reply("error", "先写要 CEO 做什么",
                             ceocards.build_task_card(draft, self._redact, "先在上面写要 CEO 做什么。"), "空任务")
            # 2.0.2：卡上只有一句话。老卡（还挂在聊天里的）带了项目 / 预算下拉就照用。
            picked = None  # (路径, 短名)
            if click["proj"]:
                idx = int(click["proj"][1:])
                picked = draft.projects[idx] if 0 <= idx < len(draft.projects) else None
            if picked is None:
                picked = ceocards.infer_project(task, draft.projects)
            project = picked[1] if picked else ""
            budget = click["budget"] or ceocards.infer_budget(task)
            draft.started = True
            self._ceo_drafts().finish(draft)
            goal = f"{task}\n（项目：{project}）" if project else task
            loop = getattr(self, "_loop", None)
            if loop is not None:
                asyncio.run_coroutine_threadsafe(
                    self._ceo_open_mission(chat_id, clicker, message_id, goal, budget,
                                           (picked[1], picked[0]) if picked else ()), loop)
            return reply("info", "交给 CEO 了，正在建任务群",
                         ceocards._card("🧭 交给 CEO", "wathet",
                                        [ceocards._md(f"⏳ 正在建任务群……\n任务：{self._redact(task[:80])}")]),
                         "开任务")

        mid = click["n"]
        m = ceo.store.missions.get(mid)
        # 独立评审（12-06）：回调没带 chat_id 时原来跳过归属检查 ⇒ 必须带、且严格等于任务所在的群
        if m is None or not chat_id or m.get("chat_id") != chat_id:
            return reply("error", "这个任务找不到了", result="拒绝:任务")
        if op in ("accept", "reject"):
            ok, msg = ceo.decide(m["chat_id"], mid, op)
            if not ok:
                return reply("info", msg, result="拒绝:" + msg)
            return reply("success" if op == "accept" else "info", msg,
                         ceocards.build_delivery_card(m, self._redact, decided=op), op)
        if op == "stop":
            text = ceo.cancel(m["chat_id"])
            self._say(m["chat_id"], text)
            return reply("info", "叫停了", result="叫停")
        if op == "resume":
            text = ceo.resume(m["chat_id"])
            self._say(m["chat_id"], text)
            return reply("info", "接着做", result="继续")
        return reply("error", _CARD_TOASTS[ApprovalStore.MALFORMED], result="拒绝:op")

    async def _ceo_subtask_group(self, owner: str, tool: str, sid: str, project: str = ""):
        """CEO 子任务的会话群（C1）。和 `_open_session_group` 建群那几步一样，但**没有**它的「建不成就在单聊里进
        对话模式」退路 —— 那条退路会把主人的私聊绑到这个子任务上，CEO 这里不能要。建不成 ⇒ None。

        建成：主人当群主（`ensure_group`），记成已确认（主人下任务就是同意，同 `_grant_by_open_click`），
        挂快捷工具栏，群里一句说明，置顶状态卡 —— 之后在群里说话、插话、停下、换模型都和普通会话群一样。
        """
        from .app import _redact_text
        from .fleet.chatbind import ensure_group

        binds = getattr(self, "chat_binds", None)
        client = getattr(self, "group_client", None)
        if binds is None or client is None:
            return None
        title = getattr(self, "_new_session_name", {}).get(sid, "")
        result = await asyncio.to_thread(ensure_group, binds, client, tool, sid, title,
                                         owner_open_id=owner, clean=_redact_text, project=project)
        logger.info("CEO 子任务建群 结果=%s tool=%s 会话=%s", result.how, tool, sid[:8])
        if not result.ok:
            return None
        bound = result.bound
        if not bound.on:
            binds.turn_on(bound.chat_id)
        self._adopt_session(tool, sid)
        try:
            from .fleet import toolkit

            if bound.tool in toolkit.TOOLBAR_TOOLS:
                toolkit.ensure_bound(bound.chat_id)
        except Exception:  # noqa: BLE001
            logger.debug("CEO 子任务群挂工具栏失败", exc_info=True)
        if not self._relay_granted(bound.scope, tool, sid):
            self._grant_by_open_click(bound.scope, tool, sid)
        try:
            self._say(bound.chat_id, "这个群是 CEO 派的一个子任务，直达这个会话。在这里说话、插话、停下都和普通会话群一样；"
                                     "CEO 群里只放一行进展。群里的人都能看到回复，别拉别人进来。")
            await asyncio.to_thread(self._refresh_status_card, bound.chat_id)
        except Exception:  # noqa: BLE001
            logger.exception("CEO 子任务群发说明 / 状态卡失败")
        return bound

    async def _ceo_open_mission(self, dm_chat: str, owner: str, card_msg: str, goal: str, budget: str,
                                project: tuple = ()) -> None:
        """后台：建 CEO 群 → 设成 CEO 群 → 开任务 → 私聊那张卡换成「进群」。"""
        from .fleet import ceocards

        ceo = getattr(self, "ceo", None)
        client = getattr(self, "group_client", None)
        name = ceocards.group_name(goal.split("\n")[0])
        chat = ""
        error = ""
        if client is not None:
            try:
                chat, code, msg = await asyncio.to_thread(client.create, name, owner)
                if not chat:
                    error = f"建群没成（{code}）" if code else (msg or "建群没成")
            except Exception as exc:  # noqa: BLE001
                logger.exception("CEO 建群失败")
                error = f"建群出错：{exc}"
        else:
            error = "这台电脑还不能建群"
        target = chat or dm_chat
        if chat:
            ceo.mark_chat(chat, name)
            self._say(chat, "🧭 这个群是 CEO 任务群。进展和交付都在这里；在群里说话就是对 CEO 说。"
                            "发「/ceo 状态」看进度，「/ceo 停」叫停。")
        ok, mid = await asyncio.to_thread(ceo.start, target, goal, budget, project)
        if not ok:
            error = mid
        button = await self._group_enter_button(chat) if chat else None
        card = ceocards.build_task_started_card(goal.split("\n")[0], name if chat else "", self._redact,
                                                button, "" if ok else error)
        patched = await self._ns_patch(card_msg, card) if card_msg else False
        if not patched:
            self._say(dm_chat, ("✅ 已交给 CEO" + (f"，任务群「{name}」" if chat else "") + "。") if ok
                      else f"❌ 没开成：{error}")
        if not chat and ok:
            self._say(dm_chat, f"⚠️ {error}，这次就在这个聊天里跟进。")
        logger.info("CEO 下任务 完成 ok=%s 群=%s 预算=%s", ok, bool(chat), budget)
