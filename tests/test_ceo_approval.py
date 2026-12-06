"""CH-32：CEO 子任务停在审批钩子上 ⇒ 不算「没做成」，任务挂起，审批卡出在子任务群；批完续跑交回 CEO 接着做。"""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import tests.helpers  # noqa: F401
from bridge.ceo_ui import CeoUI
from bridge.fleet import ceo
from bridge.fleet.claude import WHY_SEND_DEFERRED
from bridge.fleet.model import ActionResult
from tests.test_ceo import FakeBrain, FakeControl

PLAN1 = {"summary": "一路", "subtasks": [{"title": "改东西", "tool": "claude", "brief": "改"}]}
PLAN2 = {"summary": "两路", "subtasks": [{"title": "改东西", "tool": "claude", "brief": "改"},
                                        {"title": "看看", "tool": "codex", "brief": "看"}]}


class DeferControl(FakeControl):
    def start(self, tool, cwd, text, **kw):
        res = super().start(tool, cwd, text, **kw)
        if tool == "claude":
            return ActionResult(False, "做了一半，" + WHY_SEND_DEFERRED, res.session_id)
        return res


class UI:
    def __init__(self):
        self.approvals = []

    def board(self, m):
        return True

    def approval(self, m, sub):
        self.approvals.append(sub["n"])
        return True


class ApprovalTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.said = []

    def orch(self, brain, control, ui=None):
        return ceo.Orchestrator(
            ceo.MissionStore(os.path.join(self.dir, "c.json")), brain, control,
            lambda chat, text: self.said.append(text),
            policy=lambda: SimpleNamespace(mode="trusted"),
            projects=lambda: [("rc", "/w/rc")], spawn=lambda fn: fn(), ui=ui)

    def test_constant_matches_adapter(self):
        self.assertEqual(ceo.WHY_DEFERRED, WHY_SEND_DEFERRED)

    def test_deferred_pauses_mission_not_failed(self):
        ui = UI()
        brain = FakeBrain(PLAN2, [{"summary": "好", "decision": "finish", "report": "r"}])
        o = self.orch(brain, DeferControl(), ui)
        _, mid = o.start("oc", "做事")
        m = o.store.missions[mid]
        sub1, sub2 = m["subtasks"]
        self.assertEqual(sub1["state"], "waiting_approval")
        self.assertEqual(sub2["state"], "done")
        self.assertEqual(m["state"], "waiting_human")
        self.assertIn("1 号", m["question"])
        self.assertEqual(ui.approvals, [1])
        self.assertEqual(m["bother"]["approvals"], 1)
        self.assertEqual(m["round"], 0)  # 没复核：那一步还没做
        self.assertEqual(sub1["approval_key"], f"ceo-{mid}-1")

    def test_approved_result_resumes_and_delivers(self):
        brain = FakeBrain(PLAN1, [{"summary": "好", "decision": "finish", "report": "交付"}])
        o = self.orch(brain, DeferControl(), UI())
        _, mid = o.start("oc", "做事")
        sid = o.store.missions[mid]["subtasks"][0]["session_id"]
        self.assertTrue(o.approved("claude", sid, True, "改好了\n## 证据\n- Ran 3 tests OK"))
        m = o.store.missions[mid]
        self.assertEqual(m["subtasks"][0]["state"], "done")
        self.assertEqual(m["state"], "done")
        self.assertIn("改好了", brain.prompts[-1])

    def test_deferred_again_keeps_waiting(self):
        o = self.orch(FakeBrain(PLAN1, []), DeferControl(), UI())
        _, mid = o.start("oc", "做事")
        sid = o.store.missions[mid]["subtasks"][0]["session_id"]
        self.assertTrue(o.approved("claude", sid, False, "又一步，" + WHY_SEND_DEFERRED))
        self.assertEqual(o.store.missions[mid]["subtasks"][0]["state"], "waiting_approval")
        self.assertEqual(o.store.missions[mid]["state"], "waiting_human")

    def test_unrelated_session_ignored(self):
        o = self.orch(FakeBrain(PLAN1, []), DeferControl(), UI())
        o.start("oc", "做事")
        self.assertFalse(o.approved("claude", "nope", True, "x"))

    def test_text_while_waiting_approval_points_to_cards(self):
        o = self.orch(FakeBrain(PLAN1, []), DeferControl(), UI())
        _, mid = o.start("oc", "做事")
        self.assertTrue(o.handle_text("oc", "怎么还没好"))
        self.assertIn("点审批卡", self.said[-1])
        self.assertEqual(o.store.missions[mid]["state"], "waiting_human")
        self.assertIn("怎么还没好", o.store.missions[mid]["human"])

    def test_no_ui_says_text(self):
        o = self.orch(FakeBrain(PLAN1, []), DeferControl(), None)
        o.start("oc", "做事")
        self.assertTrue(any("要你批准" in t for t in self.said))

    def test_resume_after_restart_retries_step(self):
        o = self.orch(FakeBrain(PLAN1, [{"summary": "好", "decision": "finish", "report": "r"}]),
                      DeferControl(), UI())
        _, mid = o.start("oc", "做事")
        m = o.store.missions[mid]
        m["state"] = "interrupted"
        sid = m["subtasks"][0]["session_id"]
        control = FakeControl()
        o.control = control
        o.resume("oc")
        self.assertEqual(len(control.sends), 1)
        self.assertEqual(control.sends[0][1], sid)
        self.assertIn("重新做那一步", control.sends[0][2])


class RecoverBoardTest(unittest.TestCase):
    def test_recover_refreshes_board(self):
        """CH-40 / B1：重启后置顶看板卡要改成「被重启打断」。"""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        store = ceo.MissionStore(os.path.join(d, "c.json"))
        store.missions["m1"] = {"id": "m1", "chat_id": "oc", "goal": "g", "state": "running", "round": 1,
                                "subtasks": [], "human": [], "events": [], "created_at": 1}
        seen = []
        ui = SimpleNamespace(board=lambda m: seen.append(m["state"]) or True)
        o = ceo.Orchestrator(store, None, None, lambda *a: None, policy=lambda: None, projects=lambda: [],
                             ui=ui)
        self.assertEqual(o.recover(), 1)
        self.assertEqual(seen, ["interrupted"])


class PersistCardIdsTest(unittest.TestCase):
    """2026-12-06 真机：看板卡 / 交付卡的消息 id 只在内存里，ceo_missions.json 里是空的 ⇒ 重启后刷不了看板卡。"""

    def test_board_and_delivery_ids_saved(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "c.json")

        class SavingUI:
            def board(self, m):
                m.setdefault("board_msg", "om_board")
                return True

            def delivered(self, m):
                m["delivery_msg"] = "om_deliv"
                return True

        o = ceo.Orchestrator(ceo.MissionStore(path), FakeBrain(PLAN1, [{"summary": "好", "decision": "finish",
                                                                         "report": "r"}]),
                             FakeControl(), lambda *a: None, policy=lambda: SimpleNamespace(mode="trusted"),
                             projects=lambda: [("rc", "/w/rc")], spawn=lambda fn: fn(), ui=SavingUI())
        _, mid = o.start("oc", "做事")
        reloaded = ceo.MissionStore(path).missions[mid]
        self.assertEqual(reloaded.get("board_msg"), "om_board")
        self.assertEqual(reloaded.get("delivery_msg"), "om_deliv")

    def test_accept_lines_skip_system_project_note(self):
        self.assertEqual(ceo.accept_lines("快速：跑一遍单测并报告\n（项目：~/work/remote_control）"),
                         ["快速：跑一遍单测并报告"])


class UIApprovalTest(unittest.TestCase):
    def test_cards_go_to_subtask_group_with_first_turn_scope(self):
        calls, said = [], []
        b = SimpleNamespace(_fleet_ask_approval=lambda *a: calls.append(a) or 2,
                            _say=lambda chat, text: said.append((chat, text)))
        ui = CeoUI(b)
        m = {"chat_id": "oc_ceo"}
        sub = {"n": 1, "title": "改", "tool": "claude", "session_id": "s1", "group": "oc_g1", "turns": 1,
               "approval_key": "ceo-m1-1"}
        self.assertTrue(ui.approval(m, sub))
        self.assertEqual(calls[0], ("group:oc_g1", "oc_g1", "claude", "s1", "fleet:claude:ceo-m1-1"))
        self.assertTrue(any(c == "oc_ceo" and "审批卡在它的群里" in t for c, t in said))
        sub["turns"] = 2
        ui.approval(m, sub)
        self.assertEqual(calls[1][4], "fleet:claude:s1")

    def test_no_group_uses_ceo_chat(self):
        calls = []
        b = SimpleNamespace(_fleet_ask_approval=lambda *a: calls.append(a) or 1, _say=lambda *a: True)
        CeoUI(b).approval({"chat_id": "oc_ceo"}, {"n": 1, "title": "t", "tool": "codex", "session_id": "s",
                                                  "turns": 3})
        self.assertEqual(calls[0][:2], ("group:oc_ceo", "oc_ceo"))

    def test_no_cards_falls_back(self):
        b = SimpleNamespace(_fleet_ask_approval=lambda *a: 0, _say=lambda *a: True)
        self.assertFalse(CeoUI(b).approval({"chat_id": "oc"}, {"n": 1, "title": "t", "tool": "claude",
                                                                "session_id": "s"}))


if __name__ == "__main__":
    unittest.main()
