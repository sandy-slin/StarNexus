"""证据门禁的识别（docs/product/chairman-test-plan.md 2.1 test_evidence.py）。"""

import unittest

import tests.helpers  # noqa: F401
from bridge.fleet import evidence


class EvidenceTest(unittest.TestCase):
    def test_section(self):
        text = "做完了。\n\n## 证据\n- 测试命令 `python -m unittest`\n- 报告 /tmp/r.md\n\n## 记忆\n- 一条"
        ev = evidence.extract(text)
        self.assertEqual(ev["items"], ["测试命令 `python -m unittest`", "报告 /tmp/r.md"])
        self.assertTrue(evidence.has_evidence(text))

    def test_bold_heading(self):
        self.assertTrue(evidence.has_evidence("总结\n**证据**\n- 提交 abc1234def"))
        self.assertTrue(evidence.has_evidence("总结\n**证据**\n- 改了 bridge/fleet/ceo.py:583"))

    def test_loose_items_no_longer_count(self):
        """第 1 波需求官 / 架构师实测：单独的 OK、「2 通过」、a.png、有数字就算 ⇒ 门禁形同虚设。"""
        for text in ("全部 OK", "## 证据\n- 2 通过", "## 证据\n- 截了 a.png", "## 证据\n- 跑了 3 次",
                     "## 证据\n- 看过了，第 2 版"):
            self.assertFalse(evidence.has_evidence(text), text)
        self.assertTrue(evidence.has_evidence("## 证据\n- 跑了 `python -m unittest`"))
        self.assertTrue(evidence.has_evidence("截图 ~/shots/ceo-01.png"))
        self.assertTrue(evidence.has_evidence("12 条用例全部通过"))

    def test_test_output_without_section(self):
        self.assertTrue(evidence.has_evidence("跑完了：\nRan 64 tests in 3.2s\n\nOK"))
        self.assertTrue(evidence.has_evidence("12 passed in 0.4s"))
        self.assertTrue(evidence.has_evidence("618 条用例全部通过"))

    def test_sha_needs_context(self):
        self.assertTrue(evidence.has_evidence("已提交 2a20447，推送完成"))
        self.assertTrue(evidence.has_evidence("commit 50013e0abc"))
        self.assertFalse(evidence.has_evidence("颜色 deadbeef 不错"))

    def test_doc_link_and_screenshot(self):
        self.assertTrue(evidence.has_evidence("文档 https://t83dfrspj4.feishu.cn/docx/PsIDd38sgobVbNxKV6Bcghvhnck"))
        self.assertTrue(evidence.has_evidence("截图在 ~/work/shots/ceo-01.png"))

    def test_plain_summary_has_none(self):
        self.assertFalse(evidence.has_evidence("我看了代码，觉得没有问题，功能都正常。"))
        self.assertFalse(evidence.has_evidence(""))
        self.assertFalse(evidence.has_evidence("## 证据\n- 我检查过了"))

    def test_memory_lines(self):
        text = "结果\n\n## 记忆\n1. 单测要用服务 venv\n- 真机回归前先看空闲\n\n## 其他\n- 不是记忆"
        self.assertEqual(evidence.memory_lines(text), ["单测要用服务 venv", "真机回归前先看空闲"])
        self.assertEqual(evidence.memory_lines("没有记忆段"), [])
        many = "## 记忆\n" + "\n".join(f"- {i}" for i in range(9))
        self.assertEqual(len(evidence.memory_lines(many)), 5)


if __name__ == "__main__":
    unittest.main()
