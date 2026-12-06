"""CEO 卡片钩子：Orchestrator 在有 ui 时用卡片、没有时退回文字；交付通过 / 退回；看板卡发一次后原地刷新。"""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import tests.helpers  # noqa: F401
from bridge.ceo_ui import CeoUI
from bridge.fleet import ceo
from tests.test_ceo import PLAN, FakeBrain, FakeControl


class FakeUI:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def board(self, m):
        self.calls.append(("board", m["state"]))
        return self.ok

    def subtask_started(self, m, sub):
        self.calls.append(("started", sub["n"]))
        sub["group"] = f"oc_g{sub['n']}"
        return self.ok

    def subtask_returned(self, m, sub):
        self.calls.append(("returned", sub["n"]))
        return self.ok

    def ask(self, m, summary, question):
        self.calls.append(("ask", question))
        return False

    def delivered(self, m):
        self.calls.append(("delivered", m["state"]))
        return self.ok


class Boom:
    def __getattr__(self, name):
        def fn(*a):
            raise RuntimeError("卡片坏了")
        return fn


class HooksTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.said = []

    def orch(self, brain, control, ui):
        return ceo.Orchestrator(
            ceo.MissionStore(os.path.join(self.dir, "c.json")), brain, control,
            lambda chat, text: self.said.append(text),
            policy=lambda: SimpleNamespace(mode="trusted"),
            projects=lambda: [("remote_control", "/w/rc"), ("her", "/w/her")],
            spawn=lambda fn: fn(), ui=ui)

    def texts(self):
        return "\n".join(self.said)

    def test_cards_replace_long_texts(self):
        ui = FakeUI()
        o = self.orch(FakeBrain(PLAN, [{"summary": "好", "decision": "finish", "report": "交付内容"}]),
                      FakeControl(), ui)
        _, mid = o.start("oc", "做事")
        kinds = [c[0] for c in ui.calls]
        self.assertIn("board", kinds)
        self.assertEqual(sorted(c[1] for c in ui.calls if c[0] == "started"), [1, 2])
        self.assertEqual(sorted(c[1] for c in ui.calls if c[0] == "returned"), [1, 2])
        self.assertEqual(ui.calls[-1], ("delivered", "done"))
        # 有交付卡 ⇒ 不再发老式长交付文字；子任务结果不在 CEO 群里全文贴
        self.assertNotIn("CEO 交付总结果", self.texts())
        self.assertNotIn("claude 结果", self.texts())
        self.assertEqual({s["group"] for s in o.store.missions[mid]["subtasks"]}, {"oc_g1", "oc_g2"})

    def test_started_only_once_per_subtask(self):
        ui = FakeUI()
        brain = FakeBrain(PLAN, [
            {"summary": "再改", "decision": "continue", "followups": [{"n": 1, "instruction": "改"}]},
            {"summary": "好", "decision": "finish", "report": "r"}])
        self.orch(brain, FakeControl(), ui).start("oc", "做事")
        self.assertEqual(sorted(c[1] for c in ui.calls if c[0] == "started"), [1, 2])

    def test_ui_false_falls_back_to_text(self):
        o = self.orch(FakeBrain(PLAN, [{"summary": "好", "decision": "finish", "report": "交付内容"}]),
                      FakeControl(), FakeUI(ok=False))
        o.start("oc", "做事")
        self.assertIn("CEO 交付总结果", self.texts())
        self.assertIn("CEO 分工", self.texts())

    def test_ui_exceptions_do_not_break_mission(self):
        o = self.orch(FakeBrain(PLAN, [{"summary": "好", "decision": "finish", "report": "交付内容"}]),
                      FakeControl(), Boom())
        _, mid = o.start("oc", "做事")
        self.assertEqual(o.store.missions[mid]["state"], "done")
        self.assertIn("CEO 交付总结果", self.texts())

    def test_no_ui_is_prototype(self):
        o = self.orch(FakeBrain(PLAN, [{"summary": "好", "decision": "finish", "report": "交付内容"}]),
                      FakeControl(), None)
        o.start("oc", "做事")
        self.assertIn("CEO 交付总结果", self.texts())
        self.assertIn("claude 结果", self.texts())

    def test_ask_counts_bother(self):
        ui = FakeUI()
        o = self.orch(FakeBrain(PLAN, [{"summary": "两条路", "decision": "ask_human", "question": "A 还是 B"}]),
                      FakeControl(), ui)
        _, mid = o.start("oc", "做事")
        m = o.store.missions[mid]
        self.assertEqual(m["bother"]["asks"], 1)
        self.assertIn("需要你拍板", self.texts())
        self.assertIn(("board", "waiting_human"), ui.calls)

    def test_accept_and_reject_reopen(self):
        ui = FakeUI()
        control = FakeControl()
        brain = FakeBrain(PLAN, [{"summary": "好", "decision": "finish", "report": "r1"},
                                 {"summary": "改好", "decision": "finish", "report": "r2"}])
        o = self.orch(brain, control, ui)
        _, mid = o.start("oc", "做事")
        self.assertEqual(o.decide("oc", mid, "reject"), (True, "↩️ 已退回。在群里说一句要改什么，CEO 接着做。"))
        self.assertFalse(o.decide("oc", mid, "accept")[0])  # 已经处理过
        self.assertTrue(o.handle_text("oc", "结论要写数字"))
        m = o.store.missions[mid]
        self.assertEqual(m["state"], "done")
        self.assertEqual(m["report"], "r2")
        self.assertTrue(any("结论要写数字" in s[2] for s in control.sends))
        self.assertEqual(len(o.store.missions), 1)  # 同一个任务，不是新任务
        # 第二次交付后可以通过
        self.assertTrue(o.decide("oc", mid, "accept")[0])
        self.assertFalse(o.handle_text("oc", "") )

    def test_decide_guards(self):
        o = self.orch(FakeBrain(PLAN, [{"summary": "两条路", "decision": "ask_human", "question": "?"}]),
                      FakeControl(), FakeUI())
        _, mid = o.start("oc", "做事")
        self.assertEqual(o.decide("oc", mid, "accept"), (False, "这个任务还没交付"))
        self.assertEqual(o.decide("oc_other", mid, "accept"), (False, "这个任务找不到了"))
        self.assertEqual(o.decide("oc", "nope", "accept"), (False, "这个任务找不到了"))

    def test_accept_then_text_is_new_mission(self):
        o = self.orch(FakeBrain(PLAN, [{"summary": "好", "decision": "finish", "report": "r1"}]),
                      FakeControl(), FakeUI())
        _, mid = o.start("oc", "做事")
        o.decide("oc", mid, "accept")
        o.handle_text("oc", "下一个任务")
        self.assertEqual(len(o.store.missions), 2)


class CeoUIBoardTest(unittest.TestCase):
    """真 CeoUI：看板卡第一次发 + 置顶，之后 patch；patch 失败重发。"""

    def bridge(self, patch_ok=True):
        sent, patched, pinned = [], [], []
        replier = SimpleNamespace(
            send_card_id=lambda chat, card: (sent.append((chat, card)) or f"om_{len(sent)}"),
            patch_card=lambda msg, card: (patched.append((msg, card)) or patch_ok))
        client = SimpleNamespace(pin=lambda msg: pinned.append(msg))
        return SimpleNamespace(replier=replier, group_client=client, _loop=None), sent, patched, pinned

    def test_send_then_patch(self):
        b, sent, patched, pinned = self.bridge()
        ui = CeoUI(b)
        m = {"id": "m1", "chat_id": "oc", "goal": "g", "state": "running", "round": 1, "subtasks": []}
        self.assertTrue(ui.board(m))
        self.assertTrue(ui.board(m))
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(patched), 1)
        self.assertEqual(pinned, ["om_1"])
        self.assertEqual(m["board_msg"], "om_1")

    def test_patch_fail_resends(self):
        b, sent, patched, pinned = self.bridge(patch_ok=False)
        ui = CeoUI(b)
        m = {"id": "m1", "chat_id": "oc", "goal": "g", "state": "running", "round": 1, "subtasks": [],
             "board_msg": "om_old"}
        self.assertTrue(ui.board(m))
        self.assertEqual(len(sent), 1)
        self.assertEqual(m["board_msg"], "om_1")

    def test_subtask_group_needs_loop(self):
        b, *_ = self.bridge()
        b.settings = SimpleNamespace(owner_open_ids=["ou_me"])

        async def never(*a, **k):
            raise AssertionError("没有事件循环时不该调")

        b._ceo_subtask_group = never
        ui = CeoUI(b)
        self.assertFalse(ui.subtask_started({"goal": "g", "chat_id": "oc"},
                                            {"n": 1, "tool": "claude", "session_id": "s1", "title": "t"}))

    def test_returned_without_group_falls_back(self):
        b, *_ = self.bridge()
        ui = CeoUI(b)
        self.assertFalse(ui.subtask_returned({"chat_id": "oc"}, {"n": 1, "title": "t", "state": "done"}))

    def test_delivered_records_message(self):
        b, sent, *_ = self.bridge()
        ui = CeoUI(b)
        m = {"id": "m1", "chat_id": "oc", "goal": "g", "state": "done", "report": "r", "subtasks": []}
        self.assertTrue(ui.delivered(m))
        self.assertEqual(m["delivery_msg"], "om_1")


if __name__ == "__main__":
    unittest.main()
