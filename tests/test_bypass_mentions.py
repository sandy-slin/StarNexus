"""1.18.0：全授权新会话走 bypassPermissions（BP-01~05）；群里多个机器人 @ 谁谁处理（AT-01~08）。"""

import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

from tests import helpers  # noqa: F401

from bridge.fleet.mentions import (SKIP_NOT_MENTIONED, SKIP_OTHERS, TAKE, MentionOnly, decide,
                                   mentioned_ids)
from bridge.policy import Policy

ME, DAN, OWNER = "ou_me", "ou_danxia", "ou_owner"


def at(*ids):
    return [SimpleNamespace(key=f"@_user_{i}", id=SimpleNamespace(open_id=x), name="x")
            for i, x in enumerate(ids, 1)]


def policy(mode):
    return Policy(mode=mode, workspaces=("/tmp",), default_workspace="/tmp", model="claude-sonnet-5-5",
                  turn_timeout_sec=60, ceiling_mode="trusted")


class PermissionModeTest(unittest.TestCase):
    def test_bp01_trusted_with_hook_is_bypass(self):
        self.assertEqual(policy("trusted").permission_mode(True), "bypassPermissions")

    def test_bp02_readonly_and_write_stay_manual(self):
        # bypass 下白名单不拦（2026-12-01 实测），这两档的闸门就是白名单 ⇒ 不能 bypass
        for mode in ("readonly", "write"):
            self.assertEqual(policy(mode).permission_mode(True), "manual", mode)

    def test_bp03_no_hook_stays_manual(self):
        self.assertEqual(policy("trusted").permission_mode(False), "manual")

    def test_bp04_fleet_argv_uses_policy_mode(self):
        from bridge.fleet.claude import ClaudeAdapter

        adapter = object.__new__(ClaudeAdapter)
        adapter.claude_bin = "claude"
        adapter._auth = lambda: ({}, {})
        hook = {"hooks": {"PreToolUse": []}}
        argv = adapter._send_argv("sid", "hi", policy("trusted"), hook)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        argv = adapter._send_argv("sid", "hi", policy("trusted"), None)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "manual")
        argv = adapter._send_argv("sid", "hi", policy("readonly"), hook)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "manual")
        old = SimpleNamespace(allowed_tools=lambda: [], disallowed_tools=lambda: [])  # 老替身没这个方法
        argv = adapter._send_argv("sid", "hi", old, hook)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "manual")

    def test_bp05_runner_bypass_only_with_approval_dir(self):
        from bridge.runner import ClaudeRunner

        runner = ClaudeRunner(policy("trusted"), config_dir="/tmp/x")
        argv = runner._build_argv("hi", None, "/tmp", policy("trusted"), hooked=True)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "bypassPermissions")
        argv = runner._build_argv("hi", None, "/tmp", policy("trusted"))
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "manual")
        argv = runner._build_argv("hi", None, "/tmp", policy("write"), hooked=True)
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "manual")


class MentionDecideTest(unittest.TestCase):
    def test_at01_only_other_bot_is_skipped(self):
        self.assertEqual(decide(at(DAN), ME), SKIP_OTHERS)

    def test_at02_mentioning_me_is_taken_even_with_others(self):
        self.assertEqual(decide(at(ME), ME), TAKE)
        self.assertEqual(decide(at(DAN, ME), ME), TAKE)

    def test_at03_no_mention_taken_by_default(self):
        self.assertEqual(decide([], ME), TAKE)
        self.assertEqual(decide(None, ME), TAKE)

    def test_at04_mention_only_group_skips_unmentioned(self):
        self.assertEqual(decide([], ME, only_when_mentioned=True), SKIP_NOT_MENTIONED)
        self.assertEqual(decide(at(ME), ME, only_when_mentioned=True), TAKE)
        self.assertEqual(decide(at(DAN), ME, only_when_mentioned=True), SKIP_OTHERS)

    def test_at05_unknown_self_never_drops(self):
        self.assertEqual(decide(at(DAN), ""), TAKE)
        self.assertEqual(decide([], "", only_when_mentioned=True), TAKE)

    def test_at06_mentions_from_dicts_and_at_all(self):
        self.assertEqual(mentioned_ids([{"id": {"open_id": DAN}}, {"id": {"open_id": ""}}]), [DAN])
        self.assertEqual(decide([{"id": {"open_id": ""}}], ME), TAKE)  # @所有人 不算 @ 了别人


class MentionOnlyStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "mention_only.json")

    def test_at07_toggle_persists(self):
        store = MentionOnly(self.path)
        self.assertFalse(store.on("oc_a"))
        self.assertTrue(store.set("oc_a", True))
        self.assertTrue(MentionOnly(self.path).on("oc_a"))
        self.assertTrue(store.set("oc_a", False))
        self.assertFalse(MentionOnly(self.path).on("oc_a"))
        self.assertFalse(store.set("ou_person", True))  # 不是群 id


class BridgeIntakeTest(unittest.TestCase):
    """入口：只 @ 了蛋大侠的那句不进会话；@ 我的、没 @ 的照常进。"""

    def _bridge(self, tmp):
        from bridge import app as app_mod

        bridge = app_mod.Bridge.__new__(app_mod.Bridge)
        bridge.settings = SimpleNamespace(config_path=os.path.join(tmp, "config.toml"))
        bridge._self_open_id = ME
        return bridge

    def test_at08_verdicts_through_bridge(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        bridge = self._bridge(tmp)
        self.assertEqual(bridge._mention_verdict("oc_g", at(DAN)), SKIP_OTHERS)
        self.assertEqual(bridge._mention_verdict("oc_g", at(ME)), TAKE)
        self.assertEqual(bridge._mention_verdict("oc_g", []), TAKE)
        bridge._mention_only().set("oc_g", True)
        self.assertEqual(bridge._mention_verdict("oc_g", []), SKIP_NOT_MENTIONED)
        with open(os.path.join(tmp, "mention_only.json")) as fh:
            self.assertEqual(json.load(fh), {"chats": ["oc_g"]})
        broken = self._bridge(tmp)
        broken._self_open_id = None
        broken._bot_open_id = lambda: ""
        self.assertEqual(broken._mention_verdict("oc_x", at(DAN)), TAKE)  # 认不出自己 ⇒ 照接


if __name__ == "__main__":
    unittest.main()
