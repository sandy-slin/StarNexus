"""一轮结尾「等你定」⇒ 飞书按钮：App 下一步框（wrap_up）、编号选项、是非题。"""
import unittest
from types import SimpleNamespace
from unittest import mock

from tests import helpers  # noqa: F401
from tests.helpers import Clock, FakeBinds, FakeBound, View, sess

from bridge import app as app_mod
from bridge.fleet.claude import _clean_user_text, _content_text
from bridge.fleet.grouppush import GroupPusher
from bridge.fleet.model import Message
from bridge.fleet.nextstep import (CONFIRM_NO, CONFIRM_YES, Offer, confirm_offer, offer_for,
                                   offer_from_wrap_up, wrap_up_offer)

# 2026-12-24 本机 jsonl 实测（Claude 桌面 App 2.1.355）
MEASURED_INPUT = {
    "actions": [{"label": "按三层改"}, {"label": "只做本机优先"}],
    "ask": "按「本机 → 普通搜索 → 知识搜索」三层来改？",
    "recap": "两种搜索都对比过了。本机优先的改动还没动手，也没有改任何文件。",
}


def human(content):
    return bool(_clean_user_text(_content_text(content)))


def assistant_tool(name, inp, tid="t1"):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def tool_result(tid="t1"):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                                     "content": [{"type": "text", "text": "Shown"}]}]}}


def user_says(text):
    return {"type": "user", "message": {"content": text}}


def reply(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


class WrapUpTest(unittest.TestCase):
    def test_measured_shape(self):
        offer = offer_from_wrap_up(MEASURED_INPUT)
        self.assertEqual(offer.options, ("按三层改", "只做本机优先"))
        self.assertIn("三层", offer.question)
        self.assertEqual(offer.source, "wrap_up")

    def test_recap_only_gives_nothing(self):
        self.assertIsNone(offer_from_wrap_up({"recap": "改完了。"}))
        self.assertIsNone(offer_from_wrap_up({"recap": "x", "ask": "提交吗？", "actions": []}))

    def test_app_actions_become_plain_sentences(self):
        offer = offer_from_wrap_up({"ask": "要提交吗？", "actions": [{"action": "commit"}, {"label": "先不提交"}]})
        self.assertEqual(offer.options, ("提交改动", "先不提交"))
        # App 自己的界面动作会话做不了 ⇒ 不出按钮
        self.assertIsNone(offer_from_wrap_up({"ask": "归档吗？", "actions": [{"action": "archive"}]}))

    def test_latest_turn_from_records(self):
        records = [user_says("对比两种搜索"), assistant_tool("mcp__ccd_turn__wrap_up", MEASURED_INPUT),
                   tool_result(), reply("对比完了。")]
        self.assertEqual(wrap_up_offer(records, human).options, ("按三层改", "只做本机优先"))

    def test_answered_turn_is_stale(self):
        records = [assistant_tool("mcp__ccd_turn__wrap_up", MEASURED_INPUT), tool_result(),
                   reply("对比完了。"), user_says("按三层改")]
        self.assertIsNone(wrap_up_offer(records, human))

    def test_sidechain_ignored(self):
        rec = assistant_tool("mcp__ccd_turn__wrap_up", MEASURED_INPUT)
        rec["isSidechain"] = True
        self.assertIsNone(wrap_up_offer([rec], human))


class ConfirmTest(unittest.TestCase):
    def test_asks_permission(self):
        for text in ("改好了，测试全过。\n\n要我现在提交吗？", "Done.\n\nWant me to push it?",
                     "方案已经写好。\n\n**是否按这个方案开始改？**"):
            self.assertEqual(confirm_offer(text).options, (CONFIRM_YES, CONFIRM_NO), text)

    def test_plain_question_or_statement_is_not_confirm(self):
        for text in ("改完了。", "为什么会这样？我查了一下，是缓存。", "你用的是哪个版本？",
                     "要我现在提交吗？\n\n已经提交了。"):
            self.assertIsNone(confirm_offer(text), text)

    def test_priority(self):
        wrap = Offer(question="q", options=("A",), source="wrap_up")
        self.assertIs(offer_for("要我提交吗？", wrap), wrap)
        self.assertEqual(offer_for("选哪个？\n1. 甲\n2. 乙").source, "numbered")
        self.assertEqual(offer_for("要我提交吗？").source, "confirm")
        self.assertIsNone(offer_for("改完了。"))


class BridgeTest(unittest.TestCase):
    def make(self, next_step=None):
        bridge = app_mod.Bridge.__new__(app_mod.Bridge)
        bridge.settings = SimpleNamespace(owner_open_ids=frozenset({"ou_me"}))
        bridge.pending = []
        bridge.fleet = SimpleNamespace(set_pending=lambda *a: bridge.pending.append(a),
                                       next_step=lambda tool, sid: next_step)
        bridge._loop = object()
        return bridge

    def click(self, bridge, value):
        sent = []

        async def fake_send(scope, chat_id, text):
            sent.append((scope, chat_id, text))

        bridge._maybe_send_to_fleet = fake_send

        def schedule(coro, loop):
            import asyncio
            asyncio.run(coro)

        with mock.patch.object(app_mod.asyncio, "run_coroutine_threadsafe", schedule):
            bridge._on_choice_click(None, "ou_me", value)
        return sent

    def test_wrap_up_buttons_send_label_back(self):
        bridge = self.make(offer_from_wrap_up(MEASURED_INPUT))
        buttons = bridge._choice_buttons("group:oc_g", "oc_g", "claude", "s1", "对比完了。")
        self.assertEqual(len(buttons), 2)
        self.assertIn("按三层改", buttons[0]["text"]["content"])
        self.assertIn("三层来改", bridge._choice_note("group:oc_g"))
        sent = self.click(bridge, buttons[1]["behaviors"][0]["value"])
        self.assertEqual(sent, [("group:oc_g", "oc_g", "只做本机优先")])
        self.assertEqual(bridge.pending, [("group:oc_g", "claude", "s1")])

    def test_confirm_buttons(self):
        bridge = self.make()
        buttons = bridge._choice_buttons("group:oc_g", "oc_g", "claude", "s1", "改好了。\n\n要我现在提交吗？")
        self.assertEqual([b["text"]["content"] for b in buttons], [f"👉 {CONFIRM_YES}", f"👉 {CONFIRM_NO}"])
        self.assertEqual(bridge._choice_note("group:oc_g"), "")  # 问题就在回复里，卡上不重复
        self.assertEqual(self.click(bridge, buttons[0]["behaviors"][0]["value"])[0][2], CONFIRM_YES)

    def test_done_push_gets_buttons(self):
        clock = Clock()
        binds = FakeBinds([FakeBound("oc_group", "claude", "s1")])
        bridge = self.make(offer_from_wrap_up(MEASURED_INPUT))
        bridge.fleet.detail = lambda tool, sid, n=4: (None, [Message(role="assistant", text="对比完了。")], "")
        bridge.chat_binds = binds
        bridge.group_pusher = GroupPusher(now=clock)
        bridge.waiting_notifier = SimpleNamespace(enabled=False, due=lambda v: [])
        said, cards = [], []
        bridge._say = lambda chat_id, text: said.append((chat_id, text)) or True
        bridge._send_buttons = lambda chat_id, buttons, note="": cards.append((chat_id, buttons, note)) or True
        bridge._group_push_tick(View([sess(status="running")]))
        bridge._group_push_tick(View([sess(last_turn="done", last_turn_at=clock() + 1)]))
        clock.tick(60)
        bridge._group_push_tick(View([sess(last_turn="done", last_turn_at=clock() - 59)]))
        self.assertEqual(len(said), 1)
        self.assertEqual(len(cards), 1)
        chat_id, buttons, note = cards[0]
        self.assertEqual(chat_id, "oc_group")
        self.assertEqual(len(buttons), 2)
        self.assertIn("三层", note)


if __name__ == "__main__":
    unittest.main()
