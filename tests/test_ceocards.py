"""董事长模式卡片（docs/product/chairman-test-plan.md 2.1「2.0 后半」：test_ceocards.py）。"""

import json
import unittest

import tests.helpers  # noqa: F401
from bridge.fleet import ceocards


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def buttons(card):
    return [n for n in _walk(card) if n.get("tag") == "button"]


def callbacks(card):
    out = []
    for b in buttons(card):
        for beh in b.get("behaviors") or []:
            if beh.get("type") == "callback":
                out.append(beh["value"])
    return out


def text(card):
    return "\n".join(n.get("content", "") for n in _walk(card) if n.get("tag") in ("markdown", "plain_text"))


MISSION = {
    "id": "abc123", "chat_id": "oc_ceo", "goal": "给 remote_control 跑回归并出报告", "state": "running",
    "round": 1, "budget": "balanced",
    "subtasks": [
        {"n": 1, "title": "跑回归", "tool": "claude", "model": "claude-sonnet-5-5", "role": "qa",
         "role_name": "测试验收官", "state": "running", "result": "", "group": "oc_g1"},
        {"n": 2, "title": "出报告", "tool": "codex", "model": "", "role": "", "role_name": "通用",
         "state": "done", "result": "写好了", "evidence": False},
    ],
}


class ClickTest(unittest.TestCase):
    def test_value_and_resolve(self):
        v = ceocards.value("go", "a1b2")
        self.assertEqual(v, {"act": "ceo", "op": "go", "n": "a1b2"})
        got = ceocards.resolve_click(v, {ceocards.TASK_INPUT: "  做事  ", ceocards.PROJ_SELECT: "p1",
                                         ceocards.BUDGET_SELECT: "fast"})
        self.assertEqual(got, {"op": "go", "n": "a1b2", "task": "做事", "proj": "p1", "budget": "fast"})

    def test_rejects_bad_shapes(self):
        for raw in (None, {}, {"act": "nsc", "op": "go", "n": "a"}, {"act": "ceo", "op": "rm", "n": "a"},
                    {"act": "ceo", "op": "go", "n": "../x"}, {"act": "ceo", "op": "go", "n": "a", "x": 1}):
            self.assertIsNone(ceocards.resolve_click(raw), raw)
        with self.assertRaises(ValueError):
            ceocards.value("rm", "a")

    def test_form_fields_sanitized(self):
        got = ceocards.resolve_click(ceocards.value("go", "a"), {ceocards.PROJ_SELECT: "/etc",
                                                                ceocards.BUDGET_SELECT: "max",
                                                                ceocards.TASK_INPUT: "x" * 5000})
        self.assertEqual((got["proj"], got["budget"]), ("", ""))
        self.assertEqual(len(got["task"]), ceocards.MAX_TASK_CHARS)


class TaskCardTest(unittest.TestCase):
    def test_task_card(self):
        store = ceocards.DraftStore()
        d = store.new("dm:ou_x", [("/w/rc", "remote_control"), ("/w/her", "her")])
        card = ceocards.build_task_card(d)
        self.assertEqual(card["header"]["title"]["content"], "🧭 交给 CEO")
        self.assertIn({"act": "ceo", "op": "go", "n": d.nonce}, callbacks(card))
        self.assertIn({"act": "ceo", "op": "cancel", "n": d.nonce}, callbacks(card))
        # 项目路径不在卡上，只有序号和短名
        raw = json.dumps(card, ensure_ascii=False)
        self.assertNotIn("/w/rc", raw)
        self.assertIn("remote_control", raw)
        names = {n.get("name") for n in _walk(card)}
        # 2.0.2：只有一句话，没有项目 / 预算下拉
        self.assertIn(ceocards.TASK_INPUT, names)
        self.assertNotIn(ceocards.PROJ_SELECT, names)
        self.assertNotIn(ceocards.BUDGET_SELECT, names)
        self.assertEqual([n for n in _walk(card) if n.get("tag") == "select_static"], [])

    def test_infer_project_and_budget(self):
        projects = [("/w/rc", "~/work/remote_control"), ("/w/her", "~/work/her"), ("/w/rcw", "~/work/remote_control-wt")]
        self.assertEqual(ceocards.infer_project("在 remote_control 里跑单测", projects), ("/w/rc", "~/work/remote_control"))
        self.assertEqual(ceocards.infer_project("给 her 写周报", projects), ("/w/her", "~/work/her"))
        self.assertIsNone(ceocards.infer_project("整理一下本周待办", projects))
        self.assertIsNone(ceocards.infer_project("her 和 remote_control 都看一下", projects))  # 提到两个 ⇒ 交给 CEO
        self.assertEqual(ceocards.infer_budget("快速看一眼"), "fast")
        self.assertEqual(ceocards.infer_budget("系统梳理一遍"), "deep")
        self.assertEqual(ceocards.infer_budget("跑一遍单测"), ceocards.DEFAULT_BUDGET)

    def test_input_max_length_within_feishu_limit(self):
        """真机 230099 / 11310：任何输入框 max_length > 1000，飞书拒整张卡。"""
        d = ceocards.DraftStore().new("dm:ou_x", [])
        for node in _walk(ceocards.build_task_card(d)):
            if node.get("tag") == "input":
                self.assertLessEqual(node.get("max_length", 0), 1000)

    def test_draft_scope_and_expiry(self):
        now = [1000.0]
        store = ceocards.DraftStore(now=lambda: now[0])
        d = store.new("dm:ou_x", [])
        self.assertIs(store.get("dm:ou_x", d.nonce)[0], d)
        self.assertIsNone(store.get("dm:ou_y", d.nonce)[0])
        now[0] += ceocards.DRAFT_TTL_SEC + 1
        self.assertIsNone(store.get("dm:ou_x", d.nonce)[0])


class BoardCardTest(unittest.TestCase):
    def test_rows_roles_and_links(self):
        card = ceocards.build_board_card(MISSION, links={1: "https://applink.feishu.cn/client/chat/open?openChatId=oc_g1"})
        t = text(card)
        self.assertIn("测试验收官", t)
        self.assertIn("在跑", t)
        self.assertIn("⚠️ 无证据", t)
        self.assertIn("执行中", t)
        urls = [beh.get("default_url") for b in buttons(card) for beh in b.get("behaviors") or []
                if beh.get("type") == "open_url"]
        self.assertEqual(len(urls), 1)
        self.assertIn({"act": "ceo", "op": "stop", "n": "abc123"}, callbacks(card))
        self.assertTrue(card["config"]["update_multi"])

    def test_states(self):
        planning = dict(MISSION, state="planning", subtasks=[])
        self.assertIn("正在拆分", text(ceocards.build_board_card(planning)))
        waiting = dict(MISSION, state="waiting_human", question="选 **A** 还是 `B`？")
        t = text(ceocards.build_board_card(waiting))
        self.assertIn("在等你", t)
        self.assertNotIn("`", t.split("在等你")[1])
        stale = dict(MISSION, state="interrupted")
        self.assertIn({"act": "ceo", "op": "resume", "n": "abc123"}, callbacks(ceocards.build_board_card(stale)))
        done = dict(MISSION, state="done")
        self.assertEqual(callbacks(ceocards.build_board_card(done)), [])

    def test_escape_applied(self):
        esc = lambda s: s.replace("sk-SECRET", "[脱敏]")  # noqa: E731
        m = dict(MISSION, goal="密钥 sk-SECRET", state="done", report="r")
        for card in (ceocards.build_board_card(m, escape=esc), ceocards.build_delivery_card(m, escape=esc),
                     ceocards.build_delivery_card(m, escape=esc, decided="accept")):
            self.assertNotIn("sk-SECRET", json.dumps(card, ensure_ascii=False))


class DeliveryCardTest(unittest.TestCase):
    def test_delivery(self):
        m = dict(MISSION, state="done", report="## 结论\n回归全过", bother={"asks": 2}, subtasks=[
            dict(MISSION["subtasks"][0], state="done", evidence=True,
                 result="跑完\n\n## 证据\n- Ran 659 tests OK"),
            MISSION["subtasks"][1]])
        card = ceocards.build_delivery_card(m)
        t = text(card)
        self.assertIn("回归全过", t)
        self.assertIn("Ran 659 tests OK", t)
        self.assertIn("⚠️ 无证据", t)
        self.assertIn("找你 2 次", t)
        self.assertIn({"act": "ceo", "op": "accept", "n": "abc123"}, callbacks(card))
        self.assertIn({"act": "ceo", "op": "reject", "n": "abc123"}, callbacks(card))

    def test_rows_have_result_and_legacy_generic(self):
        """B5：交付卡每行有结果摘要；CH-41：没有岗位字段的旧任务显示「通用」。"""
        m = {"id": "m", "goal": "g", "state": "done", "report": "r", "accept": ["跑全量单测"], "subtasks": [
            {"n": 1, "title": "旧", "tool": "claude", "state": "done", "result": "# 标题\n|---|\n回归 25 条全过"}]}
        t = text(ceocards.build_delivery_card(m))
        self.assertIn("回归 25 条全过", t)
        self.assertIn("（通用）", t)
        self.assertIn("跑全量单测", t)
        self.assertIn("通用", text(ceocards.build_board_card(dict(m, state="running"))))
        self.assertIn("跑全量单测", text(ceocards.build_board_card(dict(m, state="running"))))

    def test_decided(self):
        m = dict(MISSION, state="done", report="r")
        self.assertEqual(callbacks(ceocards.build_delivery_card(m, decided="accept")), [])
        self.assertIn("已通过", text(ceocards.build_delivery_card(m, decided="accept")))
        self.assertIn("退回", text(ceocards.build_delivery_card(m, decided="reject")))


class NamesTest(unittest.TestCase):
    def test_group_names(self):
        self.assertEqual(ceocards.group_name("跑 回归·出报告"), "SN·CEO·跑回归出报告")
        self.assertLessEqual(len(ceocards.group_name("很" * 100)), 40)
        self.assertTrue(ceocards.subtask_title("跑回归", 2, "测试验收官").startswith("CEO2·测试验收官"))


if __name__ == "__main__":
    unittest.main()
