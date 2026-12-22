import tempfile
import unittest
from types import SimpleNamespace

from bridge.app import Bridge
from bridge.fleet.model import Message
from bridge.fleet.pending_reply import PendingReplies


class PendingRepliesStoreTest(unittest.TestCase):
    def test_put_list_and_pop_are_persistent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = directory + "/pending.json"
            first = PendingReplies(path)
            first.put("k", chat_id="oc_chat", tool="codex", sid="sid", started_at=10)
            second = PendingReplies(path)
            self.assertEqual(second.all()[0]["chat_id"], "oc_chat")
            self.assertEqual(second.pop("k")["sid"], "sid")
            self.assertEqual(second.all(), [])


class PendingReplyRecoveryTest(unittest.TestCase):
    def test_recover_posts_only_new_assistant_reply_and_clears_record(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = Bridge.__new__(Bridge)
            bridge.settings = SimpleNamespace(config_path=directory + "/config.toml")
            bridge.fleet = SimpleNamespace(detail=lambda tool, sid, n: (
                None,
                [Message("user", "汇总状态", 20), Message("assistant", "完整答案", 30)],
                "",
            ))
            sent = []
            bridge._say = lambda chat_id, text: sent.append((chat_id, text)) or True
            store = bridge._pending_reply_store()
            store.put("group:oc_chat|codex|sid", scope="group:oc_chat", chat_id="oc_chat",
                      tool="codex", sid="sid", started_at=10)

            bridge._recover_pending_replies()

            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "oc_chat")
            self.assertIn("完整答案", sent[0][1])
            self.assertEqual(store.all(), [])

    def test_recover_keeps_record_when_no_new_reply_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = Bridge.__new__(Bridge)
            bridge.settings = SimpleNamespace(config_path=directory + "/config.toml")
            bridge.fleet = SimpleNamespace(detail=lambda tool, sid, n: (
                None, [Message("assistant", "旧答案", 5)], "",
            ))
            bridge._say = lambda *args: True
            store = bridge._pending_reply_store()
            store.put("group:oc_chat|codex|sid", scope="group:oc_chat", chat_id="oc_chat",
                      tool="codex", sid="sid", started_at=10)

            bridge._recover_pending_replies()

            self.assertEqual(len(store.all()), 1)


if __name__ == "__main__":
    unittest.main()
