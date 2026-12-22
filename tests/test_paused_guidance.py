import unittest

from bridge.app import _paused_guidance


class PausedGuidanceTest(unittest.TestCase):
    def test_lists_five_copyable_follow_up_actions(self):
        text = _paused_guidance("需要人确认", subject="会话")
        expected = (
            "继续当前目标：",
            "调整当前目标：",
            "暂停当前目标：",
            "只汇报状态：",
            "取消当前目标：",
        )
        for item in expected:
            self.assertIn(item, text)
        self.assertIn("/resume", text)
        self.assertIn("blocked", text)
        self.assertIn("需要人确认", text)

    def test_subject_can_be_conversation(self):
        text = _paused_guidance("审批未完成", subject="对话")
        self.assertIn("这个对话已暂停", text)
        self.assertNotIn("这个会话已暂停", text)


if __name__ == "__main__":
    unittest.main()
