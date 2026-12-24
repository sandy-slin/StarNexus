"""菜单「🧭 CEO」→ 下任务卡 → 建 CEO 群开任务；交付卡通过 / 退回；闸门（主人、形状、草稿、任务归属）。"""

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import tests.helpers  # noqa: F401
from bridge import app as app_mod
from bridge.fleet import ceo, ceocards
from tests.test_ceo import PLAN, FakeBrain, FakeControl


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def make_bridge(root):
    b = app_mod.Bridge.__new__(app_mod.Bridge)
    b.settings = SimpleNamespace(owner_open_ids={"ou_me"})
    b.cards, b.said, b.patched = [], [], []
    b.replier = SimpleNamespace(send_card=lambda chat, card: b.cards.append((chat, json.loads(card))) or True,
                                send_card_id=lambda chat, card: b.cards.append((chat, json.loads(card))) or "om_x",
                                patch_card=lambda mid, card: b.patched.append(json.loads(card)) or True)
    b._say = lambda chat, text: b.said.append((chat, text)) or True
    b._click_scope = lambda event, clicker: ("oc_dm", "dm:ou_me")
    b._loop = None
    b.created = []

    def create(name, owner):
        b.created.append((name, owner))
        return "oc_ceo_new", 0, ""

    b.group_client = SimpleNamespace(create=create, pin=lambda mid: True, open_link=lambda c: "")
    b.ceo = ceo.Orchestrator(ceo.MissionStore(os.path.join(root, "c.json")),
                             FakeBrain(PLAN, [{"summary": "好", "decision": "finish", "report": "交付"}]),
                             FakeControl(), b._say, policy=lambda: SimpleNamespace(mode="trusted"),
                             projects=lambda: [("remote_control", "/w/rc")], spawn=lambda fn: fn())

    async def enter(chat):
        return {"tag": "button", "text": {"tag": "plain_text", "content": "进群"}}

    b._group_enter_button = enter

    async def ns_patch(mid, card):
        b.patched.append(card)
        return True

    b._ns_patch = ns_patch
    return b


def event(value, form=None, chat="oc_dm", mid="om_card"):
    return SimpleNamespace(action=SimpleNamespace(value=value, option=None, form_value=form, input_value=None),
                           context=SimpleNamespace(open_message_id=mid, open_chat_id=chat))


def toast(resp):
    return resp.toast.content if getattr(resp, "toast", None) else ""


class TaskCardTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.b = make_bridge(self.root)
        self.p = mock.patch.object(app_mod.Bridge, "_ceo_projects",
                                   lambda self: [("/w/rc", "remote_control"), ("/w/her", "her")])
        self.p.start()
        self.addCleanup(self.p.stop)

    def test_menu_ceo_in_dm_sends_task_card(self):
        run(self.b._handle_ceo_command("dm:ou_me", "oc_dm", "/ceo"))
        chat, card = self.b.cards[-1]
        self.assertEqual(card["header"]["title"]["content"], "🧭 交给 CEO")

    def test_ceo_help_in_group_unchanged(self):
        run(self.b._handle_ceo_command("group:oc_g", "oc_g", "/ceo"))
        self.assertIn("CEO 编排", self.b.said[-1][1])
        run(self.b._handle_ceo_command("dm:ou_me", "oc_dm", "/ceo 帮助"))
        self.assertIn("CEO 编排", self.b.said[-1][1])

    def draft(self):
        return self.b._ceo_drafts().new("dm:ou_me", [("/w/rc", "remote_control"), ("/w/her", "her")])

    def test_go_creates_group_and_mission(self):
        d = self.draft()
        loop = asyncio.new_event_loop()
        self.b._loop = loop
        scheduled = []
        with mock.patch.object(app_mod.asyncio, "run_coroutine_threadsafe",
                               lambda coro, lp: scheduled.append(coro)):
            resp = self.b._on_ceo_card_click(
                event(ceocards.value("go", d.nonce),
                      {ceocards.TASK_INPUT: "跑回归", ceocards.PROJ_SELECT: "p1", ceocards.BUDGET_SELECT: "fast"}),
                "ou_me", ceocards.value("go", d.nonce))
        self.assertIn("交给 CEO 了", toast(resp))
        self.assertEqual(len(scheduled), 1)
        loop.run_until_complete(scheduled[0])
        loop.close()
        self.assertEqual(self.b.created, [("SN·CEO·跑回归", "ou_me")])
        self.assertTrue(self.b.ceo.is_ceo_chat("oc_ceo_new"))
        m = self.b.ceo.store.latest("oc_ceo_new")
        self.assertEqual(m["budget"], "fast")
        self.assertIn("项目：her", m["goal"])
        self.assertEqual(m["project"], ["her", "/w/her"])  # 卡上选的项目落盘，派活时钉死
        self.assertIn("任务群", json.dumps(self.b.patched[-1], ensure_ascii=False))
        # 同一张卡再点不会再开一个
        resp = self.b._on_ceo_card_click(event(ceocards.value("go", d.nonce), {ceocards.TASK_INPUT: "x"}),
                                         "ou_me", ceocards.value("go", d.nonce))
        self.assertIn("过期", toast(resp))

    def test_one_sentence_infers_project_and_budget(self):
        """2.0.2：卡上只写一句话，项目和预算从话里推断。"""
        d = self.draft()
        loop = asyncio.new_event_loop()
        self.b._loop = loop
        scheduled = []
        with mock.patch.object(app_mod.asyncio, "run_coroutine_threadsafe",
                               lambda coro, lp: scheduled.append(coro)):
            self.b._on_ceo_card_click(event(ceocards.value("go", d.nonce), {ceocards.TASK_INPUT: "快速看下 her 的日志"}),
                                      "ou_me", ceocards.value("go", d.nonce))
        loop.run_until_complete(scheduled[0])
        loop.close()
        m = self.b.ceo.store.latest("oc_ceo_new")
        self.assertEqual(m["budget"], "fast")
        self.assertEqual(m["project"], ["her", "/w/her"])

    def test_go_without_task(self):
        d = self.draft()
        resp = self.b._on_ceo_card_click(event(ceocards.value("go", d.nonce), {}), "ou_me",
                                         ceocards.value("go", d.nonce))
        self.assertIn("先写", toast(resp))

    def test_group_create_failure_falls_back_to_dm(self):
        self.b.group_client.create = lambda name, owner: ("", 99991672, "no permission")
        run(self.b._ceo_open_mission("oc_dm", "ou_me", "om_card", "跑回归", "fast"))
        self.assertIsNotNone(self.b.ceo.store.latest("oc_dm"))
        self.assertTrue(any("这次就在这个聊天里跟进" in t for _, t in self.b.said))

    def test_cancel(self):
        d = self.draft()
        resp = self.b._on_ceo_card_click(event(ceocards.value("cancel", d.nonce)), "ou_me",
                                         ceocards.value("cancel", d.nonce))
        self.assertIn("不下了", toast(resp))

    def test_guards(self):
        d = self.draft()
        v = ceocards.value("go", d.nonce)
        stranger = toast(self.b._on_ceo_card_click(event(v), "ou_other", v))
        self.assertEqual(stranger, app_mod._CARD_TOASTS[app_mod.ApprovalStore.FORBIDDEN])
        self.assertIsNotNone(self.b._ceo_drafts().get("dm:ou_me", d.nonce)[0])  # 陌生人点了不消耗草稿
        bad = {"act": "ceo", "op": "go", "n": "../x"}
        self.assertTrue(toast(self.b._on_ceo_card_click(event(bad), "ou_me", bad)))
        self.assertEqual(self.b.created, [])


class DeliveryClickTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.b = make_bridge(self.root)
        ok, self.mid = self.b.ceo.start("oc_ceo", "做事")
        self.assertTrue(ok)

    def click(self, op, chat="oc_ceo", who="ou_me"):
        v = ceocards.value(op, self.mid)
        return self.b._on_ceo_card_click(event(v, chat=chat), who, v)

    def test_accept(self):
        resp = self.click("accept")
        self.assertIn("已通过", toast(resp))
        self.assertEqual(self.b.ceo.store.missions[self.mid]["verdict"], "accept")
        self.assertIn("已通过", json.dumps(resp.card.data, ensure_ascii=False))
        self.assertIn("已经处理过", toast(self.click("accept")))

    def test_reject(self):
        self.assertIn("已退回", toast(self.click("reject")))
        self.assertEqual(self.b.ceo.store.missions[self.mid]["verdict"], "reject")

    def test_missing_chat_id_refused(self):
        """独立评审（12-06）：回调没带 open_chat_id 不能跳过任务归属检查。"""
        v = ceocards.value("accept", self.mid)
        resp = self.b._on_ceo_card_click(event(v, chat=""), "ou_me", v)
        self.assertIn("找不到", toast(resp))
        self.assertNotIn("verdict", self.b.ceo.store.missions[self.mid])

    def test_other_chat_and_stranger(self):
        self.assertIn("找不到", toast(self.click("accept", chat="oc_other")))
        self.click("accept", who="ou_other")
        self.assertNotIn("verdict", self.b.ceo.store.missions[self.mid])


class SubtaskGroupTest(unittest.TestCase):
    """C1：子任务会话群。建成 ⇒ 绑定、记确认、发说明、刷状态卡；建不成 ⇒ None，绝不碰主人私聊。"""

    def setUp(self):
        from bridge.fleet.chatbind import ChatBinds

        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.b = make_bridge(self.root)
        self.b.chat_binds = ChatBinds(os.path.join(self.root, "binds.json"))
        self.b._new_session_name = {"sid-1": "CEO1·测试验收官·跑回归"}
        self.granted, self.cards = [], []
        self.b._relay_granted = lambda scope, tool, sid: False
        self.b._grant_by_open_click = lambda scope, tool, sid: self.granted.append((scope, tool, sid))
        self.b._refresh_status_card = lambda chat: self.cards.append(chat)
        self.b.group_client.exists = lambda chat: True

    def test_created(self):
        self.b.group_client.create = lambda name, owner: ("oc_sub1", 0, "")
        with mock.patch("bridge.fleet.toolkit.ensure_bound", lambda chat: None):
            bound = run(self.b._ceo_subtask_group("ou_me", "claude", "sid-1", "/w/rc"))
        self.assertEqual(bound.chat_id, "oc_sub1")
        self.assertTrue(bound.name.startswith("SN·Claude"))
        self.assertIn("CEO1·测试验收官", bound.name)
        self.assertEqual(self.granted, [("group:oc_sub1", "claude", "sid-1")])
        self.assertEqual(self.cards, ["oc_sub1"])
        self.assertTrue(any(c == "oc_sub1" and "CEO 派的一个子任务" in t for c, t in self.b.said))
        self.assertEqual(self.b.chat_binds.of_session("claude", "sid-1").chat_id, "oc_sub1")

    def test_create_fails_no_dm_fallback(self):
        self.b.group_client.create = lambda name, owner: ("", 99991672, "no permission")
        bound = run(self.b._ceo_subtask_group("ou_me", "claude", "sid-1"))
        self.assertIsNone(bound)
        self.assertEqual(self.granted, [])
        self.assertEqual(self.b.said, [])  # 不在任何地方说「就在这里跟它聊」


if __name__ == "__main__":
    unittest.main()


class NonOwnerCannotReachCeoTest(unittest.TestCase):
    """独立评审（12-06）担心「普通成员在 CEO 群里发 /ceo 停 / 普通话就能操作 CEO」。
    实际闸门在 on_message：非主人的消息在进 _handle 之前就丢了。这里钉住它，别哪天被挪走。"""

    def test_non_owner_group_message_dropped_before_handle(self):
        b = app_mod.Bridge.__new__(app_mod.Bridge)
        b.settings = SimpleNamespace(owner_open_ids=frozenset({"ou_me"}))
        b.touch = lambda: None
        b._seen_messages = {}
        b._loop = object()
        reached = []
        b._handle = lambda *a: reached.append(a)
        message = SimpleNamespace(message_id="om_x", message_type="text", chat_id="oc_ceo", chat_type="group",
                                  content=json.dumps({"text": "/ceo 停"}), mentions=None, create_time=None)
        data = SimpleNamespace(event=SimpleNamespace(
            sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id="ou_stranger")),
            message=message))
        with mock.patch.object(app_mod.asyncio, "run_coroutine_threadsafe", lambda coro, loop: reached.append(coro)):
            b.on_message(data)
        self.assertEqual(reached, [])

    def test_ceo_entry_points_refuse_non_owner_directly(self):
        """纵深防御：_handle_ceo_command / _maybe_ceo_text 自己也认发送人（调用方传了才查）。"""
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        b = make_bridge(root)
        b.ceo.mark_chat("oc_ceo")
        self.assertFalse(run(b._maybe_ceo_text("group:oc_ceo", "oc_ceo", "做事", sender="ou_stranger")))
        run(b._handle_ceo_command("group:oc_ceo", "oc_ceo", "/ceo 退出", sender="ou_stranger"))
        self.assertTrue(b.ceo.is_ceo_chat("oc_ceo"))
        self.assertTrue(run(b._maybe_ceo_text("group:oc_ceo", "oc_ceo", "做事", sender="ou_me")))


class TextVerdictTest(unittest.TestCase):
    """2026-12-24 主人反馈：交付卡发出超过 15 天按钮失效 ⇒ /ceo 通过、/ceo 退回 要改什么 文字等价。"""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.b = make_bridge(self.root)
        ok, self.mid = self.b.ceo.start("oc_ceo", "做事")

    def last(self):
        return self.b.said[-1][1]

    def test_parse(self):
        self.assertEqual(ceo.parse_command("/ceo 通过"), ("accept", ""))
        self.assertEqual(ceo.parse_command("/ceo 退回 再数一遍"), ("reject", "再数一遍"))
        self.assertEqual(ceo.parse_command("/ceo 退回"), ("reject", ""))
        self.assertEqual(ceo.parse_command("/ceo 通过一下这个方案"), ("start", "通过一下这个方案"))

    def test_text_accept(self):
        run(self.b._handle_ceo_command("group:oc_ceo", "oc_ceo", "/ceo 通过"))
        self.assertIn("已通过", self.last())
        self.assertEqual(self.b.ceo.store.missions[self.mid]["verdict"], "accept")
        run(self.b._handle_ceo_command("group:oc_ceo", "oc_ceo", "/ceo 通过"))
        self.assertIn("没有等你验收", self.last())

    def test_text_reject_with_reason_reopens(self):
        run(self.b._handle_ceo_command("group:oc_ceo", "oc_ceo", "/ceo 退回 结论要写数字"))
        m = self.b.ceo.store.missions[self.mid]
        self.assertIn("结论要写数字", m["human"])
        self.assertEqual(len(self.b.ceo.store.missions), 1)

    def test_text_reject_without_reason_waits(self):
        run(self.b._handle_ceo_command("group:oc_ceo", "oc_ceo", "/ceo 退回"))
        self.assertEqual(self.b.ceo.store.missions[self.mid]["verdict"], "reject")
        self.assertIn("说一句要改什么", self.last())

    def test_dm_refused(self):
        run(self.b._handle_ceo_command("dm:ou_me", "oc_dm", "/ceo 通过"))
        self.assertIn("CEO 群里发", self.last())

    def test_card_mentions_text_fallback(self):
        m = self.b.ceo.store.missions[self.mid]
        self.assertIn("/ceo 通过", json.dumps(ceocards.build_delivery_card(m), ensure_ascii=False))
