import unittest

from bridge.botmenu import MENU_TREE, build_bot_menus, resolve_event_key, validate_tree
from bridge.menu import CONTROLS


class BotMenuStructureTest(unittest.TestCase):
    def test_user_flow_groups_session_entry_points(self):
        self.assertEqual(validate_tree(), [])
        self.assertEqual(len(build_bot_menus()), 10)
        self.assertEqual([item[0] for item in MENU_TREE], ["🖥 会话", "🧠 模型", "⚡ 常用", "⏹ 停下"])

        session = MENU_TREE[0]
        self.assertEqual(session[1], "")
        # 2.0.0（改动点 C2）：CEO 入口放进「🖥 会话」
        self.assertEqual(session[2], (("➕ 新建会话", "/newsession"), ("📋 会话总览（含历史）", "/sessions"),
                                      ("🧭 CEO", "/ceo")))

        common = MENU_TREE[2]
        self.assertEqual([item[0] for item in common[2]], ["🔑 权限", "🌐 网页版", "全部按钮"])

    def test_ceo_key_resolves(self):
        self.assertEqual(resolve_event_key("/ceo"), "/ceo")

    def test_moved_out_dirs_still_reachable(self):
        """「📂 换项目」让位给 CEO 之后，「全部按钮」卡上还能点到。"""
        self.assertIn(("/dirs", "📂 换项目"), CONTROLS)


if __name__ == "__main__":
    unittest.main()
