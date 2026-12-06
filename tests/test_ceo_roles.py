"""CEO 按岗位派活、证据门禁、写审分离、预算、兼容（docs/product/chairman-test-plan.md 2.1 test_ceo_roles.py）。"""

import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

import tests.helpers  # noqa: F401
from bridge.fleet import ceo, roles
from bridge.fleet.model import ActionResult
from tests.test_ceo import FakeBrain, FakeControl

ROLE = """---
id: {id}
name: {name}
line: {line}
on_duty: {on}
tool: {tool}
model: {model}
projects: {projects}
can: {can}
---
## 职责
- {name}的活。

## 交付物与做完标准
- 带证据。
"""

EVID = "\n\n## 证据\n- Ran 3 tests in 0.1s OK"


class EvidControl(FakeControl):
    """结果带不带证据可控；第二次（补证据）带上。"""

    def __init__(self, with_evidence=True, fix_on_followup=True, memory=""):
        super().__init__()
        self.with_evidence = with_evidence
        self.fix_on_followup = fix_on_followup
        self.memory = memory

    def start(self, tool, cwd, text, *, policy=None, approval_dir="", timeout=600, model="", on_pid=None):
        res = super().start(tool, cwd, text, policy=policy, approval_dir=approval_dir, timeout=timeout,
                            model=model, on_pid=on_pid)
        body = res.text + (EVID if self.with_evidence else "") + self.memory
        return ActionResult(res.ok, body, res.session_id)

    def send(self, tool, sid, text, *, policy=None, approval_dir="", timeout=600, relay=False):
        res = super().send(tool, sid, text, policy=policy, approval_dir=approval_dir, timeout=timeout, relay=relay)
        return ActionResult(True, res.text + (EVID if self.fix_on_followup else ""), sid)


class RoleCeoTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.defs = os.path.join(self.dir, "roles")
        self.mem = os.path.join(self.dir, "mem")
        os.makedirs(self.defs)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.add("qa", "测试验收官", "研发", True, "claude", "claude-sonnet-5-5", "[remote_control]", "[test]")
        self.add("release", "发布官", "研发", True, "claude", "claude-sonnet-5-5", "[]", "[deploy]")
        self.add("dev", "开发", "研发", True, "codex", "gpt-6-sol", "[]", "[code, test]")
        self.add("reviewer", "评审官", "研发", True, "codex", "gpt-6-sol", "[]", "[]")
        self.add("writer", "文稿官", "管理", False, "claude", "claude-opus-5-5", "[]", "[write_docs]")
        self.add("pm", "需求官", "研发", False, "claude", "claude-opus-5-5", "[]", "[]")
        self.said = []

    def add(self, rid, name, line, on, tool, model, projects, can):
        with open(os.path.join(self.defs, rid + ".md"), "w", encoding="utf-8") as fh:
            fh.write(ROLE.format(id=rid, name=name, line=line, on=str(on).lower(), tool=tool, model=model,
                                 projects=projects, can=can))

    def roster(self):
        r = roles.Roster(self.defs, self.mem)
        self.assertEqual(r.load(), [])
        return r

    def orch(self, brain, control, roster="default", store=None):
        store = store or ceo.MissionStore(os.path.join(self.dir, "ceo.json"))
        return ceo.Orchestrator(
            store, brain, control, lambda chat, text: self.said.append((chat, text)),
            policy=lambda: SimpleNamespace(mode="trusted"),
            projects=lambda: [("her", "/w/her"), ("remote_control", "/w/rc")],
            spawn=lambda fn: fn(),
            roster=self.roster() if roster == "default" else roster)

    def texts(self):
        return "\n".join(t for _, t in self.said)

    def finish(self):
        return {"summary": "好了", "decision": "finish", "report": "交付"}

    # --- 拆分 ---
    def test_plan_prompt_lists_on_duty_roles(self):
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish()])
        self.orch(brain, EvidControl()).start("oc", "跑回归")
        plan = brain.prompts[0]
        self.assertIn("在岗的专职岗位", plan)
        self.assertIn("qa：测试验收官", plan)
        self.assertNotIn("writer", plan)  # 未上岗不列

    def test_role_defaults_tool_model_project(self):
        control = EvidControl()
        brain = FakeBrain({"summary": "s", "subtasks": [
            {"title": "测", "role": "qa", "project": 0, "brief": "跑测试"}]}, [self.finish()])
        o = self.orch(brain, control)
        _, mid = o.start("oc", "跑回归")
        sub = o.store.missions[mid]["subtasks"][0]
        self.assertEqual((sub["role"], sub["role_name"], sub["tool"], sub["model"]),
                         ("qa", "测试验收官", "claude", "claude-sonnet-5-5"))
        self.assertEqual(sub["project"], "remote_control")  # 白名单收窄
        self.assertEqual(control.starts[0][1], "/w/rc")
        self.assertIn("测试验收官", self.texts())

    def test_whitelist_matches_path_style_project_names(self):
        """真机项目短名带路径（~/work/remote_control），白名单只写最后一级也要认得出。"""
        control = EvidControl()
        brain = FakeBrain({"summary": "s", "subtasks": [
            {"title": "测", "role": "qa", "project": 0, "brief": "跑测试"}]}, [self.finish()])
        store = ceo.MissionStore(os.path.join(self.dir, "p.json"))
        o = ceo.Orchestrator(store, brain, control, lambda c, t: self.said.append((c, t)),
                             policy=lambda: SimpleNamespace(mode="trusted"),
                             projects=lambda: [("~/work/her", "/w/her"), ("~/work/remote_control", "/w/rc")],
                             spawn=lambda fn: fn(), roster=self.roster())
        _, mid = o.start("oc", "跑回归")
        self.assertEqual(o.store.missions[mid]["subtasks"][0]["project"], "~/work/remote_control")
        self.assertEqual(control.starts[0][1], "/w/rc")

    def test_project_whitelist_without_available_project_does_not_widen_scope(self):
        """没有白名单项目时，不能退回到 CEO 选中的越权项目。"""
        with open(os.path.join(self.defs, "qa.md"), "w", encoding="utf-8") as fh:
            fh.write(ROLE.format(id="qa", name="测试验收官", line="研发", on="true",
                                 tool="claude", model="claude-sonnet-5-5", projects="[missing]", can="[test]"))
        control = EvidControl()
        brain = FakeBrain({"summary": "s", "subtasks": [
            {"title": "测", "role": "qa", "project": 0, "brief": "跑测试"}]}, [self.finish()])
        o = self.orch(brain, control)

        _, mid = o.start("oc", "跑回归")

        self.assertEqual(o.store.missions[mid]["state"], "failed")
        self.assertEqual(control.starts, [])
        self.assertIn("不能按该岗位派活", self.texts())
        self.assertIn("只能在 missing 干活", self.texts())

    def test_role_tool_and_model_win_over_ceo(self):
        """Q6：按岗位派活时，CEO 给的工具 / 模型和岗位定义不一致 ⇒ 用岗位的，分工消息写明。"""
        control = EvidControl()
        brain = FakeBrain({"summary": "s", "subtasks": [
            {"title": "测", "role": "qa", "tool": "codex", "model": "gpt-6-sol", "brief": "跑测试"}]}, [self.finish()])
        o = self.orch(brain, control)
        _, mid = o.start("oc", "跑回归")
        sub = o.store.missions[mid]["subtasks"][0]
        self.assertEqual((sub["tool"], sub["model"]), ("claude", "claude-sonnet-5-5"))
        self.assertEqual(control.starts[0][0], "claude")
        self.assertIn("按岗位定义用 Claude", self.texts())

    def test_generic_subtask_still_uses_ceo_choice(self):
        o = self.orch(FakeBrain({"summary": "s", "subtasks": [
            {"title": "x", "tool": "codex", "model": "gpt-6-sol", "brief": "x"}]}, [self.finish()]), EvidControl())
        _, mid = o.start("oc", "做")
        sub = o.store.missions[mid]["subtasks"][0]
        self.assertEqual((sub["tool"], sub["model"], sub["role_name"]), ("codex", "gpt-6-sol", ceo.GENERIC))

    def test_off_duty_substituted(self):
        brain = FakeBrain({"summary": "s", "subtasks": [
            {"title": "需求", "role": "pm", "brief": "写需求"},
            {"title": "稿子", "role": "writer", "brief": "写稿"}]}, [self.finish()])
        o = self.orch(brain, EvidControl())
        _, mid = o.start("oc", "做事")
        subs = o.store.missions[mid]["subtasks"]
        on_duty_dev_line = [r.name for r in o.roster.on_duty() if r.line == "研发"]
        self.assertEqual(subs[0]["role_name"], on_duty_dev_line[0])  # 研发线第一个在岗（按文件名排序）
        self.assertEqual((subs[1]["role"], subs[1]["role_name"]), ("", ceo.GENERIC))
        self.assertIn("需求官", self.texts())
        self.assertIn("未上岗", self.texts())

    def test_brief_and_memory_in_first_turn(self):
        r = self.roster()
        r.remember("qa", ["跑单测要用服务 venv"])
        control = EvidControl()
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish()])
        self.orch(brain, control, roster=r).start("oc", "跑回归")
        first = control.starts[0][2]
        self.assertIn("【你的岗位：测试验收官", first)
        self.assertIn("禁止部署", first)
        self.assertIn("跑单测要用服务 venv", first)
        self.assertIn("跑测试", first)

    def test_separate_writer_and_reviewer(self):
        brain = FakeBrain({"summary": "s", "subtasks": [
            {"title": "写", "role": "dev", "brief": "改代码"},
            {"title": "审", "role": "reviewer", "brief": "评审"}]}, [self.finish()])
        o = self.orch(brain, EvidControl())
        _, mid = o.start("oc", "修 bug")
        dev, rev = o.store.missions[mid]["subtasks"]
        self.assertEqual((dev["tool"], dev["model"]), ("codex", "gpt-6-sol"))
        self.assertNotEqual((rev["tool"], rev["model"]), (dev["tool"], dev["model"]))
        self.assertEqual(rev["tool"], "claude")
        self.assertIn("和写代码的错开", self.texts())

    def test_budget_caps(self):
        many = {"summary": "s", "subtasks": [{"title": f"t{i}", "role": "qa", "brief": "x"} for i in range(4)]}
        loop = {"summary": "再来", "decision": "continue", "followups": [{"n": 1, "instruction": "再看"}]}
        brain = FakeBrain(many, [loop] * 5)
        o = self.orch(brain, EvidControl())
        _, mid = o.start("oc", "做", budget="快")
        m = o.store.missions[mid]
        self.assertEqual(len(m["subtasks"]), 2)
        self.assertEqual(m["round"], 1)
        self.assertEqual(m["state"], "done")
        self.assertIn("1~2 个", brain.prompts[0])

    def test_no_budget_is_prototype(self):
        many = {"summary": "s", "subtasks": [{"title": f"t{i}", "role": "qa", "brief": "x"} for i in range(6)]}
        o = self.orch(FakeBrain(many, [self.finish()]), EvidControl())
        _, mid = o.start("oc", "做")
        m = o.store.missions[mid]
        self.assertEqual(len(m["subtasks"]), ceo.MAX_SUBTASKS)
        self.assertEqual(m["limit"], ceo.MAX_ROUNDS)

    # --- 证据 ---
    def test_missing_evidence_asks_once_then_delivers(self):
        control = EvidControl(with_evidence=False, fix_on_followup=True)
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish(), self.finish()])
        o = self.orch(brain, control)
        _, mid = o.start("oc", "跑回归")
        m = o.store.missions[mid]
        self.assertEqual(len(control.sends), 1)
        self.assertIn("## 证据", control.sends[0][2])
        self.assertTrue(m["subtasks"][0]["evidence"])
        self.assertEqual(m["state"], "done")
        self.assertIn("没有证据，先让它补上", self.texts())
        self.assertIn("证据：缺", brain.prompts[1])
        self.assertIn("证据：有", brain.prompts[2])

    def test_still_no_evidence_marked(self):
        control = EvidControl(with_evidence=False, fix_on_followup=False)
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish(), self.finish()])
        o = self.orch(brain, control)
        _, mid = o.start("oc", "跑回归")
        m = o.store.missions[mid]
        self.assertEqual(len(control.sends), 1)  # 只补一次
        self.assertEqual(m["state"], "done")
        self.assertFalse(m["subtasks"][0]["evidence"])
        self.assertIn("⚠️ 无证据", self.texts())

    def test_evidence_followup_even_on_fast_budget(self):
        """第 1 波拍板项 2（推荐）：快预算只有 1 轮，补证据那一轮照样走，每个子任务一次。"""
        control = EvidControl(with_evidence=False, fix_on_followup=True)
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish(), self.finish()])
        o = self.orch(brain, control)
        _, mid = o.start("oc", "跑回归", budget="fast")
        self.assertEqual(len(control.sends), 1)
        m = o.store.missions[mid]
        self.assertEqual(m["state"], "done")
        self.assertTrue(m["subtasks"][0]["evidence"])

    def test_memory_written_from_delivery(self):
        control = EvidControl(memory="\n\n## 记忆\n- 回归前先 fetch main")
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish()])
        o = self.orch(brain, control)
        o.start("oc", "跑回归")
        self.assertIn("回归前先 fetch main", o.roster.memory("qa"))
        # 下一次派活带上
        control2 = EvidControl()
        brain2 = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "再跑"}]},
                           [self.finish()])
        o2 = self.orch(brain2, control2, roster=o.roster)
        o2.start("oc2", "再跑回归")
        self.assertIn("回归前先 fetch main", control2.starts[0][2])

    # --- 降级与兼容 ---
    def test_empty_roster_is_prototype(self):
        empty = roles.Roster(os.path.join(self.dir, "none"), self.mem)
        empty.load()
        control = FakeControl()
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish()])
        o = self.orch(brain, control, roster=empty)
        _, mid = o.start("oc", "跑回归")
        sub = o.store.missions[mid]["subtasks"][0]
        self.assertNotIn("role", sub)
        self.assertNotIn("evidence", sub)
        self.assertNotIn("在岗的专职岗位", brain.prompts[0])
        self.assertNotIn("你的岗位", control.starts[0][2])
        self.assertIn("专职岗位没加载上", self.texts())
        self.assertEqual(o.store.missions[mid]["state"], "done")

    def test_none_roster_says_nothing(self):
        o = self.orch(FakeBrain({"summary": "s", "subtasks": [{"title": "测", "brief": "x"}]}, [self.finish()]),
                      FakeControl(), roster=None)
        o.start("oc", "做")
        self.assertNotIn("专职岗位", self.texts())

    def test_legacy_store_loads_and_resumes(self):
        path = os.path.join(self.dir, "old.json")
        old = {"chats": {"oc": {"name": "", "at": 1}}, "missions": [{
            "id": "m1", "chat_id": "oc", "goal": "旧任务", "state": "interrupted", "round": 1, "limit": 3,
            "subtasks": [{"n": 1, "title": "旧", "tool": "claude", "model": "", "project": "her", "cwd": "/w/her",
                          "brief": "b", "next": "", "state": "done", "session_id": "s1", "result": "旧结果",
                          "turns": 1}],
            "human": [], "question": "", "report": "", "events": [], "created_at": 1, "updated_at": 1}]}
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(old, fh)
        brain = FakeBrain({}, [self.finish()])
        o = self.orch(brain, FakeControl(), store=ceo.MissionStore(path))
        self.assertIn("旧任务", o.status_text("oc"))
        self.assertIn("接着做", o.resume("oc"))
        self.assertEqual(o.store.missions["m1"]["state"], "done")
        self.assertIn("最多追加 3 轮", brain.prompts[0])

    def test_accept_lines_stored_and_shown(self):
        """CH-11 / A1：验收句从董事长原话切出来存下，状态里看得到。"""
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish()])
        o = self.orch(brain, EvidControl())
        _, mid = o.start("oc", "【第 1 波】跑全量单测。报告失败条数；不要改代码")
        self.assertEqual(o.store.missions[mid]["accept"], ["跑全量单测", "报告失败条数", "不要改代码"])
        self.assertIn("验收：跑全量单测", o.status_text("oc"))
        self.assertEqual(ceo.accept_lines(""), [])

    def test_card_project_pins_all_subtasks(self):
        """独立评审（12-06）：卡上选的项目要钉死，CEO 返回别的序号也不能换到别的项目。"""
        control = EvidControl()
        brain = FakeBrain({"summary": "s", "subtasks": [
            {"title": "a", "role": "dev", "project": 0, "brief": "x"},
            {"title": "b", "role": "dev", "project": 1, "brief": "y"}]}, [self.finish()])
        o = self.orch(brain, control)
        _, mid = o.start("oc", "做事", project=("~/work/her", "/w/her"))
        self.assertEqual({s[1] for s in control.starts}, {"/w/her"})
        self.assertNotIn("remote_control", brain.prompts[0].split("## 可用项目")[1].split("##")[0])

    def test_status_shows_role(self):
        brain = FakeBrain({"summary": "s", "subtasks": [{"title": "测", "role": "qa", "brief": "跑测试"}]},
                          [self.finish()])
        o = self.orch(brain, EvidControl())
        o.start("oc", "跑回归")
        self.assertIn("测试验收官", o.status_text("oc"))

    def test_broken_roster_falls_back(self):
        class Broken:
            def on_duty(self):
                raise RuntimeError("坏了")

        o = self.orch(FakeBrain({"summary": "s", "subtasks": [{"title": "测", "brief": "x"}]}, [self.finish()]),
                      FakeControl(), roster=Broken())
        _, mid = o.start("oc", "做")
        self.assertEqual(o.store.missions[mid]["state"], "done")


if __name__ == "__main__":
    unittest.main()
