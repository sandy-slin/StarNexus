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
        self.assertIn("任务群", json.dumps(self.b.patched[-1], ensure_ascii=False))
        # 同一张卡再点不会再开一个
        resp = self.b._on_ceo_card_click(event(ceocards.value("go", d.nonce), {ceocards.TASK_INPUT: "x"}),
                                         "ou_me", ceocards.value("go", d.nonce))
        self.assertIn("过期", toast(resp))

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
