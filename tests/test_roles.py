"""岗位注册表（docs/product/chairman-test-plan.md 2.1 test_roles.py）。"""

import os
import shutil
import stat
import tempfile
import unittest

import tests.helpers  # noqa: F401
from bridge.fleet import roles

GOOD = """---
id: qa
name: 测试验收官
line: 研发
on_duty: true
tool: claude
model: claude-sonnet-5-5
projects: [remote_control, her]
can: [test]
asks: []
schedule:
---
## 职责
- 跑测试并验收。
- 第二条。

## 不接
- 不改业务代码。
"""


class ParseTest(unittest.TestCase):
    def test_full(self):
        r, why = roles.parse(GOOD, "qa.md")
        self.assertEqual(why, "")
        self.assertEqual((r.id, r.name, r.line, r.on_duty, r.tool, r.model),
                         ("qa", "测试验收官", "研发", True, "claude", "claude-sonnet-5-5"))
        self.assertEqual(r.projects, ("remote_control", "her"))
        self.assertEqual(r.can, ("test",))
        self.assertEqual(r.asks, ())
        self.assertEqual(r.schedule, "")
        self.assertEqual(r.duty, "跑测试并验收。")
        self.assertIn("## 不接", r.body)

    def test_missing_required(self):
        for field in ("id", "name", "line"):
            text = "\n".join(ln for ln in GOOD.splitlines() if not ln.startswith(field + ":"))
            r, why = roles.parse(text, "qa.md")
            self.assertIsNone(r)
            self.assertIn(field, why)

    def test_filename_mismatch(self):
        r, why = roles.parse(GOOD, "tester.md")
        self.assertIsNone(r)
        self.assertIn("不一致", why)

    def test_no_header(self):
        self.assertIsNone(roles.parse("## 职责\n- x", "qa.md")[0])
        self.assertIsNone(roles.parse("---\nid: qa\n", "qa.md")[0])

    def test_bad_values(self):
        for old, new in (("line: 研发", "line: 销售"), ("tool: claude", "tool: cursor"),
                         ("can: [test]", "can: [test, sudo]"), ("id: qa", "id: QA")):
            r, why = roles.parse(GOOD.replace(old, new), "" if "id" in old else "qa.md")
            self.assertIsNone(r, old)
            self.assertTrue(why)

    def test_defaults_and_scalars(self):
        text = "---\nid: ops\nname: 运维管家\nline: 后勤\ncan: deploy\n---\n## 职责\n- 看机器"
        r, _ = roles.parse(text, "ops.md")
        self.assertFalse(r.on_duty)
        self.assertEqual(r.tool, "claude")
        self.assertEqual(r.can, ("deploy",))
        self.assertEqual(r.projects, ())


class RosterTest(unittest.TestCase):
    def setUp(self):
        self.defs = tempfile.mkdtemp()
        self.mem = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.defs, True)
        self.addCleanup(shutil.rmtree, self.mem, True)

    def write(self, name, text):
        with open(os.path.join(self.defs, name), "w", encoding="utf-8") as fh:
            fh.write(text)

    def roster(self):
        r = roles.Roster(self.defs, self.mem, today=lambda: "2026-12-06")
        return r, r.load()

    def test_load_skips_bad_and_reports(self):
        self.write("qa.md", GOOD)
        self.write("broken.md", "no header")
        self.write("_README.md", "说明")
        r, problems = self.roster()
        self.assertEqual([x.id for x in r.all()], ["qa"])
        self.assertEqual([p[0] for p in problems], ["broken.md"])

    def test_duplicate_id(self):
        self.write("qa.md", GOOD)
        self.write("qb.md", GOOD.replace("id: qa", "id: qb"))
        r, problems = self.roster()
        self.assertEqual(len(r.all()), 2)
        self.assertEqual(problems, [])

    def test_missing_dir(self):
        r = roles.Roster(os.path.join(self.defs, "nope"), self.mem)
        problems = r.load()
        self.assertEqual(r.all(), [])
        self.assertTrue(problems)

    def test_on_duty_and_substitute(self):
        self.write("qa.md", GOOD)
        self.write("dev.md", GOOD.replace("id: qa", "id: dev").replace("on_duty: true", "on_duty: false"))
        self.write("writer.md", GOOD.replace("id: qa", "id: writer").replace("line: 研发", "line: 管理")
                   .replace("on_duty: true", "on_duty: false"))
        r, _ = self.roster()
        self.assertEqual([x.id for x in r.on_duty()], ["qa"])
        self.assertEqual(r.substitute("qa").id, "qa")
        self.assertEqual(r.substitute("dev").id, "qa")  # 同线在岗
        self.assertIsNone(r.substitute("writer"))  # 管理线没人在岗
        self.assertIsNone(r.substitute("nobody"))

    def test_brief_rules(self):
        self.write("qa.md", GOOD)
        self.write("release.md", GOOD.replace("id: qa", "id: release").replace("can: [test]", "can: [deploy, test]"))
        r, _ = self.roster()
        qa = r.brief(r.get("qa"))
        self.assertIn("测试验收官", qa)
        self.assertIn("禁止部署", qa)
        self.assertIn("不要读取飞书群聊", qa)
        self.assertIn("## 证据", qa)
        self.assertIn("## 记忆", qa)
        # E2E-4 实测过的坑：不写清楚，会话会去写自己的记忆目录（工作区外）然后卡在审批上
        self.assertIn("不要", qa.split("## 记忆")[1][:200])
        self.assertIn("记忆文件", qa)
        # 第 4 波周报官实测：heredoc 写文件会被当命令审查、/tmp 在工作区外 ⇒ 规定用 Write 写到草稿目录
        self.assertIn("Write 工具", qa)
        self.assertIn(roles.DRAFTS_DIR, qa)
        self.assertIn("不要用 shell 的 heredoc", qa)
        self.assertIn("不要以林森的身份", qa)
        self.assertIn("remote_control、her", qa)
        self.assertNotIn("禁止部署", r.brief(r.get("release")))

    def test_memory_roundtrip(self):
        self.write("qa.md", GOOD)
        r, _ = self.roster()
        self.assertEqual(r.memory("qa"), "")
        self.assertTrue(r.remember("qa", ["  单测要用服务 venv  ", "", "x" * 500] + [f"条 {i}" for i in range(10)]))
        mem = r.memory("qa")
        self.assertIn("# 测试验收官 的记忆", mem)
        self.assertIn("- 2026-12-06 单测要用服务 venv", mem)
        lines = [ln for ln in mem.splitlines() if ln.startswith("- ")]
        self.assertEqual(len(lines), roles.MEMORY_ITEMS_PER_TURN)
        self.assertTrue(all(len(ln) < roles.MEMORY_ITEM_CHARS + 20 for ln in lines))
        self.assertIn("单测要用服务 venv", r.brief(r.get("qa")))

    def test_memory_tail_only(self):
        self.write("qa.md", GOOD)
        r, _ = self.roster()
        for i in range(200):
            r.remember("qa", [f"第 {i} 条经验 " + "字" * 40])
        mem = r.memory("qa")
        self.assertLessEqual(len(mem), roles.MEMORY_CHARS)
        self.assertIn("第 199 条", mem)
        self.assertNotIn("第 0 条", mem)

    def test_memory_rejects_bad_id_and_no_dir(self):
        r = roles.Roster(self.defs, "")
        self.assertFalse(r.remember("qa", ["x"]))
        r2 = roles.Roster(self.defs, self.mem)
        self.assertFalse(r2.remember("../etc", ["x"]))

    @unittest.skipIf(os.geteuid() == 0, "root 能写只读目录")
    def test_memory_unwritable(self):
        self.write("qa.md", GOOD)
        os.chmod(self.mem, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(os.chmod, self.mem, stat.S_IRWXU)
        r, _ = self.roster()
        self.assertFalse(r.remember("qa", ["写不进去"]))


class ShippedRolesTest(unittest.TestCase):
    """仓库里随代码发布的岗位定义：全部能解析，首批 3 个在岗，共 14 个。"""

    def test_shipped(self):
        r = roles.Roster(roles.DEFS_DIR, "")
        self.assertEqual(r.load(), [])
        self.assertEqual(len(r.all()), 14)
        # 2026-12-06 主人要求「把所有 agents 都调度上」⇒ 14 个岗位全部上岗
        self.assertEqual(len(r.on_duty()), 14)
        self.assertIn("qa", [x.id for x in r.on_duty()])
        deployers = [x.id for x in r.all() if "deploy" in x.can]
        self.assertEqual(deployers, ["release"])
        readers = sorted(x.id for x in r.all() if "read_chats" in x.can)
        self.assertEqual(readers, ["chief", "reporter"])
        for x in r.all():
            self.assertTrue(x.duty, x.id)
            self.assertIn("## 交付物与做完标准", x.body, x.id)


if __name__ == "__main__":
    unittest.main()
