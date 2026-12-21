import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from bridge import app as app_mod
from bridge.fleet.newsession import COMMANDS, START_TOOLS, NewSessionState, pick_model
from bridge.fleet.chatbind import group_name
from bridge.policy import Policy
from bridge.workspace import Outcome, create_missing_workspace


class PickModelTest(unittest.TestCase):
    def test_short_tiers_follow_catalog_without_rewriting_pins(self):
        from bridge.fleet.newsession import codex_tiers

        tiers = codex_tiers(['gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.1-sol', 'other-luna'])
        self.assertEqual(tiers, {'sol': 'gpt-6.2-sol'})
        self.assertEqual(pick_model('codex', 'SOL', tiers), 'gpt-6.2-sol')
        self.assertEqual(pick_model('codex', 'gpt-6-sol', tiers), 'gpt-6-sol')
        self.assertEqual(pick_model('claude', 'sol', tiers), '')

    def test_short_command_and_visible_tools(self):
        self.assertIn("/ns", COMMANDS)
        self.assertEqual(START_TOOLS, ("claude", "codex", "opencode"))

    def test_aliases(self):
        self.assertEqual(pick_model("claude", "opus"), "claude-opus-5-5")
        self.assertEqual(pick_model("claude", "Sonnet"), "claude-sonnet-5-5")
        self.assertEqual(pick_model("codex", "luna"), "gpt-6-luna")
        self.assertEqual(pick_model("codex", "gpt-6-sol"), "gpt-6-sol")

    def test_unknown_or_cross_tool(self):
        self.assertEqual(pick_model("claude", "luna"), "")
        self.assertEqual(pick_model("codex", "opus"), "")
        self.assertEqual(pick_model("cursor", "opus"), "")
        self.assertEqual(pick_model("claude", "remote_control"), "")

    def test_effort_aliases_per_tool(self):
        from bridge.fleet.newsession import pick_effort

        self.assertEqual(pick_effort("claude", "high"), "high")
        self.assertEqual(pick_effort("claude", "高"), "high")
        self.assertEqual(pick_effort("claude", "ultra"), "")
        self.assertEqual(pick_effort("codex", "ultra"), "ultra")
        self.assertEqual(pick_effort("codex", "remote_control"), "")

    def test_state_keeps_effort(self):
        state = NewSessionState()
        state.arm("dm:x", "claude", "/tmp", "claude-opus-5-5", "high")
        armed, _ = state.peek("dm:x")
        self.assertEqual((armed["model"], armed["effort"]), ("claude-opus-5-5", "high"))

    def test_state_keeps_model(self):
        state = NewSessionState()
        state.arm("dm:x", "codex", "/tmp", "gpt-6-luna")
        armed, _ = state.peek("dm:x")
        self.assertEqual(armed["model"], "gpt-6-luna")
        state.arm("dm:x", "claude", "/tmp")
        self.assertEqual(state.peek("dm:x")[0]["model"], "")


def make_bridge():
    bridge = app_mod.Bridge.__new__(app_mod.Bridge)
    bridge.prefs = None
    bridge.settings = SimpleNamespace(policy=SimpleNamespace(mode="trusted", turn_timeout_sec=60, workspaces=[]),
                                      progress_first_notice_sec=90, progress_escalate_sec=0)
    bridge.sent = []
    bridge._say = lambda chat_id, text: bridge.sent.append(text) or True
    bridge._say_with_buttons = lambda chat_id, text, buttons: bridge.sent.append(text) or True
    return bridge


class ArmTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(app_mod.workspace_mod, "short_name", lambda path, policy: "repo")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_explicit_model_shown_and_stored(self):
        bridge = make_bridge()
        bridge._arm_new_session("dm:x", "oc", "codex", "/tmp", "gpt-6-luna")
        self.assertEqual(bridge._newsession_state().peek("dm:x")[0]["model"], "gpt-6-luna")
        self.assertIn("gpt-6-luna", bridge.sent[-1])

    def test_default_model_hint(self):
        bridge = make_bridge()
        bridge._arm_new_session("dm:x", "claude", "claude", "/tmp")
        self.assertEqual(bridge._newsession_state().peek("dm:x")[0]["model"], "")
        self.assertIn("模型：默认", bridge.sent[-1])

    def test_explicit_model_and_effort_shown(self):
        bridge = make_bridge()
        bridge._arm_new_session("dm:x", "oc", "claude", "/tmp", "claude-opus-5-5", "high")
        armed = bridge._newsession_state().peek("dm:x")[0]
        self.assertEqual((armed["model"], armed["effort"]), ("claude-opus-5-5", "high"))
        self.assertIn("claude-opus-5-5 / 高", bridge.sent[-1])

    def test_carried_effort_for_same_tool(self):
        bridge = make_bridge()
        bridge._newsession_models()["dm:x"] = ("claude", "claude-opus-5-5", "high")
        bridge._arm_new_session("dm:x", "oc", "claude", "/tmp")
        self.assertEqual(bridge._newsession_state().peek("dm:x")[0]["effort"], "high")

    def test_carried_model_only_for_same_tool(self):
        bridge = make_bridge()
        bridge._newsession_models()["dm:x"] = ("claude", "claude-opus-5-5")
        bridge._arm_new_session("dm:x", "oc", "claude", "/tmp")
        self.assertEqual(bridge._newsession_state().peek("dm:x")[0]["model"], "claude-opus-5-5")
        bridge._newsession_models()["dm:x"] = ("claude", "claude-opus-5-5")
        bridge._arm_new_session("dm:x", "oc", "codex", "/tmp")
        self.assertEqual(bridge._newsession_state().peek("dm:x")[0]["model"], "")
        self.assertNotIn("dm:x", bridge._newsession_models())


class CancelReplyTest(unittest.TestCase):
    def test_cancel_before_armed_still_confirms(self):
        bridge = make_bridge()
        handled = asyncio.run(bridge._handle_newsession_command("dm:x", "oc", "/newsession cancel"))
        self.assertTrue(handled)
        self.assertEqual(bridge.sent[-1], "好，不建了。")

    def test_cancel_after_armed_clears_state(self):
        bridge = make_bridge()
        bridge._newsession_state().arm("dm:x", "codex", "/tmp")
        asyncio.run(bridge._handle_newsession_command("dm:x", "oc", "/newsession cancel"))
        self.assertEqual(bridge.sent[-1], "好，不建了。")
        self.assertIsNone(bridge._newsession_state().peek("dm:x")[0])


class FakeWaitCard:
    def __init__(self, *args, **kwargs):
        pass

    async def run(self, stop):
        await stop.wait()

    async def finish(self, result):
        return None


class StartPassesModelTest(unittest.TestCase):
    def test_model_reaches_control_start(self):
        bridge = make_bridge()
        calls = []

        def start(tool, cwd, text, **kwargs):
            calls.append((tool, cwd, text, kwargs))
            return SimpleNamespace(ok=True, session_id="s-new", text="好的")

        target = SimpleNamespace(label="Codex · repo", tool="codex", id="s-new")
        bridge.fleet = SimpleNamespace(start=start, set_pending=lambda scope, tool, sid: target)
        bridge._fleet_inflight = {}
        bridge._paused = {}
        bridge.reviewer = None
        bridge.replier = SimpleNamespace(send=lambda chat_id, text: bridge.sent.append(text) or True)
        bridge._grant_by_open_click = lambda *a: None
        bridge._sync_talk_marker = lambda scope: None
        bridge._send_buttons = lambda *a: None
        bridge._talk_buttons = lambda *a: []
        bridge._open_session_group = mock.AsyncMock(return_value=None)
        bridge._newsession_state().arm("dm:x", "codex", "/tmp", "gpt-6-luna")
        with mock.patch.object(app_mod, "_FleetWaitCard", FakeWaitCard):
            handled = asyncio.run(bridge._maybe_start_new_session("dm:x", "oc", "你好"))
        self.assertTrue(handled)
        self.assertEqual(calls[0][0], "codex")
        self.assertEqual(calls[0][3]["model"], "gpt-6-luna")
        bridge._open_session_group.assert_awaited_once_with("oc", "dm:x", "x", "codex", "s-new")


class RejectedModelWarnsTest(unittest.TestCase):
    """FC-20 真机（2026-12-06）：指定的模型不在列表里 ⇒ 不能悄悄换成默认，要照实说。"""

    def run_with(self, saved):
        bridge = make_bridge()
        start = lambda tool, cwd, text, **kw: SimpleNamespace(ok=True, session_id="s-new", text="好的")  # noqa: E731
        target = SimpleNamespace(label="Codex · repo", tool="codex", id="s-new")
        bridge.fleet = SimpleNamespace(start=start, set_pending=lambda scope, tool, sid: target)
        bridge._fleet_inflight = {}
        bridge._paused = {}
        bridge.reviewer = None
        bridge.replier = SimpleNamespace(send=lambda chat_id, text: bridge.sent.append(text) or True)
        bridge._grant_by_open_click = lambda *a: None
        bridge._sync_talk_marker = lambda scope: None
        bridge._send_buttons = lambda *a: None
        bridge._talk_buttons = lambda *a: []
        bridge._open_session_group = mock.AsyncMock(return_value=None)
        said = []
        bridge._say = lambda chat, text: said.append(text) or True
        bridge.model_prefs = SimpleNamespace(set_session=lambda *a, **k: saved,
                                             effective=lambda tool, sid="": SimpleNamespace(model="gpt-6-astra"))
        bridge._newsession_state().arm("dm:x", "codex", "/tmp", "gpt-6-luna", "high")
        with mock.patch.object(app_mod, "_FleetWaitCard", FakeWaitCard):
            asyncio.run(bridge._maybe_start_new_session("dm:x", "oc", "你好"))
        return said

    def test_rejected_model_is_reported(self):
        said = self.run_with(False)
        self.assertTrue(any("gpt-6-luna" in t and "gpt-6-astra" in t for t in said), said)

    def test_accepted_model_says_nothing_extra(self):
        self.assertFalse(any("列表里没有" in t for t in self.run_with(True)))


class FirstTurnNotRepushedTest(unittest.TestCase):
    def test_first_turn_marked_relayed_for_group_push(self):
        import time as _time
        from bridge.fleet.grouppush import GroupPusher

        bridge = make_bridge()
        start = lambda tool, cwd, text, **kw: SimpleNamespace(ok=True, session_id="s-new", text="好的")
        target = SimpleNamespace(label="Codex · repo", tool="codex", id="s-new")
        bridge.fleet = SimpleNamespace(start=start, set_pending=lambda scope, tool, sid: target)
        bridge._fleet_inflight = {}
        bridge._paused = {}
        bridge.reviewer = None
        bridge.replier = SimpleNamespace(send=lambda chat_id, text: bridge.sent.append(text) or True)
        bridge._grant_by_open_click = lambda *a: None
        bridge._sync_talk_marker = lambda scope: None
        bridge._send_buttons = lambda *a: None
        bridge._talk_buttons = lambda *a: []
        bridge._open_session_group = mock.AsyncMock(return_value=None)
        bridge.group_pusher = GroupPusher()
        bridge._newsession_state().arm("dm:x", "codex", "/tmp", "")
        with mock.patch.object(app_mod, "_FleetWaitCard", FakeWaitCard):
            asyncio.run(bridge._maybe_start_new_session("dm:x", "oc", "你好"))
        self.assertTrue(bridge.group_pusher._relayed(("codex", "s-new"), _time.time()))


class MissingWorkspaceTest(unittest.TestCase):
    def test_creates_one_missing_child_inside_allowed_root(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            policy = Policy("trusted", (root,), root, "", 60, "trusted")
            target = root + "/new-session"
            result = create_missing_workspace(policy, target)
            self.assertEqual(result.outcome, Outcome.OK)
            self.assertTrue(__import__("os").path.isdir(target))

    def test_rejects_outside_without_creating(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            policy = Policy("trusted", (root,), root, "", 60, "trusted")
            target = outside + "/should-not-exist"
            result = create_missing_workspace(policy, target)
            self.assertEqual(result.outcome, Outcome.OUTSIDE)
            self.assertFalse(__import__("os").path.exists(target))


class GroupNameTest(unittest.TestCase):
    def test_uses_sn_prefix_tool_title_format(self):
        self.assertEqual(group_name("codex", "修登录", "abcdef"), "SN·Codex·修登录")

    def test_includes_project_basename(self):
        self.assertEqual(group_name("codex", "修登录", "abcdef", project="/Users/x/work/remote_control/"),
                         "SN·Codex·remote_control·修登录")

    def test_duplicate_name_gets_short_id(self):
        first = group_name("claude", "修登录", "abcdef12", project="/p/app")
        second = group_name("claude", "修登录", "99887766", project="/p/app", taken=[first])
        self.assertEqual(first, "SN·Claude·app·修登录")
        self.assertEqual(second, "SN·Claude·app·修登录 #998877")

    def test_project_separator_is_sanitized(self):
        self.assertEqual(group_name("codex", "t", "a", project="/p/a·b"), "SN·Codex·a-b·t")


if __name__ == "__main__":
    unittest.main()


class NameAndPathTest(unittest.TestCase):
    def test_name_then_full_path(self):
        import tempfile

        bridge = make_bridge()
        bridge.fleet = object()
        root = tempfile.mkdtemp()
        bridge.settings.policy = Policy("trusted", (root,), root, "", 60, "trusted")
        bridge._new_current_dir = lambda scope: root
        armed = []
        bridge._arm_new_session = lambda scope, chat_id, tool, cwd, model="", effort="", name="": armed.append(
            (tool, cwd, name))
        handled = asyncio.run(bridge._handle_newsession_command("dm:x", "oc", f"/ns claude ai-native {root}"))
        self.assertTrue(handled)
        self.assertEqual(armed, [("claude", os.path.realpath(root), "ai-native")])
        self.assertFalse(any("完整路径" in t for t in bridge.sent))

    def test_state_keeps_name(self):
        state = NewSessionState()
        state.arm("dm:x", "claude", "/tmp", name="ai-native")
        self.assertEqual(state.peek("dm:x")[0]["name"], "ai-native")


class SessionNameLabelTest(unittest.TestCase):
    def test_ns_name_beats_first_message_title(self):
        from bridge.fleet.control import FleetControl

        control = FleetControl(object())
        control._known[("claude", "b994d9f4-x")] = SimpleNamespace(title="你好，这是 ai-native 项目的新会话")
        control.set_name("claude", "b994d9f4-x", "ai-native")
        target = control.set_pending("dm:x", "claude", "b994d9f4-x")
        self.assertEqual(target.label, "Claude「ai-native」")

    def test_without_name_keeps_session_title(self):
        from bridge.fleet.control import FleetControl

        control = FleetControl(object())
        control._known[("codex", "s1")] = SimpleNamespace(title="修登录")
        self.assertEqual(control.set_pending("dm:x", "codex", "s1").label, "Codex「修登录」")
        control.set_name("codex", "s1", "")
        self.assertEqual(control.name_of("codex", "s1"), "")


class GroupNameDedupTest(unittest.TestCase):
    def test_project_equal_to_name_not_repeated(self):
        name = group_name("claude", "ns-label-check", "e0aa0d1c", project="/Users/LinSen/work/AI_native/ns-label-check")
        self.assertEqual(name, "SN·Claude·ns-label-check")

    def test_project_different_from_name_kept(self):
        name = group_name("claude", "ai-native", "b994d9f4", project="/Users/LinSen/work/AI_native")
        self.assertEqual(name, "SN·Claude·AI_native·ai-native")


class SessionNamesPersistTest(unittest.TestCase):
    def test_names_survive_restart(self):
        import tempfile

        from bridge.fleet.control import FleetControl
        from bridge.fleet.sessnames import SessionNames

        home = tempfile.mkdtemp()
        SessionNames(os.path.join(home, "session_names.json")).put(
            "6b3b13bd-x", name="ns-greet-check", cwd="/tmp/ns-greet-check")
        bridge = app_mod.Bridge.__new__(app_mod.Bridge)
        bridge.fleet = FleetControl(object())
        bridge.fleet._known[("claude", "6b3b13bd-x")] = SimpleNamespace(title="这是群名和提示复测")
        bridge._load_session_names(home)
        self.assertEqual(bridge._new_session_name["6b3b13bd-x"], "ns-greet-check")
        self.assertEqual(bridge._new_session_cwd["6b3b13bd-x"], "/tmp/ns-greet-check")
        self.assertEqual(bridge.fleet.set_pending("group:oc", "claude", "6b3b13bd-x").label,
                         "Claude「ns-greet-check」")

    def test_broken_file_is_empty(self):
        import tempfile

        from bridge.fleet.sessnames import SessionNames

        home = tempfile.mkdtemp()
        path = os.path.join(home, "session_names.json")
        with open(path, "w") as fh:
            fh.write("{not json")
        self.assertEqual(SessionNames(path).names(), {})


class NewSessionOpeningWindowTest(unittest.TestCase):
    """新建会话从第一句到建群登记完成这一段：标记要守住，登记完必须撤掉（不然之后每句话都被拦）。"""

    def run_start(self, group_bound, ok=True):
        bridge = make_bridge()
        bridge._fleet_inflight = {}
        bridge._paused = {}
        bridge.reviewer = None
        bridge.replier = SimpleNamespace(send=lambda chat_id, text: bridge.sent.append(text) or True)
        bridge._say = lambda chat_id, text: bridge.sent.append(text) or True
        bridge._grant_by_open_click = lambda *a: None
        bridge._sync_talk_marker = lambda scope: None
        bridge._send_buttons = lambda *a: None
        bridge._talk_buttons = lambda *a: []
        seen = {}

        def start(tool, cwd, text, **kwargs):
            seen['on_ready'] = kwargs.get('on_ready')
            if kwargs.get('on_ready'):
                kwargs['on_ready']('s-new')
            return SimpleNamespace(ok=ok, session_id="s-new" if ok else "", text="好的")

        target = SimpleNamespace(label="Codex · repo", tool="codex", id="s-new")
        bridge.fleet = SimpleNamespace(start=start, set_pending=lambda scope, tool, sid: target)
        bridge._open_session_group = mock.AsyncMock(return_value=group_bound)
        bridge._send_reply_maybe_doc = mock.AsyncMock()
        bridge._newsession_state().arm("dm:x", "codex", "/tmp", "")
        with mock.patch.object(app_mod, "_FleetWaitCard", FakeWaitCard):
            handled = asyncio.run(bridge._maybe_start_new_session("dm:x", "oc", "你好"))
        return bridge, handled, seen

    def test_marker_cleared_and_timed_after_group_is_bound(self):
        bound = SimpleNamespace(scope="group:oc_g", chat_id="oc_g")
        bridge, handled, seen = self.run_start(bound)
        self.assertTrue(handled)
        self.assertNotIn("dm:x", getattr(bridge, "_opening_sessions", {}))
        self.assertEqual(bridge._fleet_started_at, {})
        self.assertIsNotNone(seen['on_ready'])

    def test_marker_cleared_when_session_failed_to_open(self):
        bridge, handled, _ = self.run_start(None, ok=False)
        self.assertTrue(handled)
        self.assertNotIn("dm:x", getattr(bridge, "_opening_sessions", {}))
        self.assertEqual(bridge._fleet_started_at, {})

    def test_marker_cleared_when_group_creation_raises(self):
        bridge = make_bridge()
        bridge._fleet_inflight = {}
        bridge._paused = {}
        bridge.reviewer = None
        bridge.replier = SimpleNamespace(send=lambda chat_id, text: bridge.sent.append(text) or True)
        bridge._say = lambda chat_id, text: bridge.sent.append(text) or True
        bridge._grant_by_open_click = lambda *a: None
        bridge._sync_talk_marker = lambda scope: None
        bridge._send_buttons = lambda *a: None
        bridge._talk_buttons = lambda *a: []
        bridge.fleet = SimpleNamespace(
            start=lambda *a, **k: SimpleNamespace(ok=True, session_id="s-new", text="好的"),
            set_pending=lambda scope, tool, sid: SimpleNamespace(label="x", tool="codex", id="s-new"))
        bridge._open_session_group = mock.AsyncMock(side_effect=RuntimeError("建群失败"))
        bridge._newsession_state().arm("dm:x", "codex", "/tmp", "")
        with mock.patch.object(app_mod, "_FleetWaitCard", FakeWaitCard):
            with self.assertRaises(RuntimeError):
                asyncio.run(bridge._maybe_start_new_session("dm:x", "oc", "你好"))
        self.assertNotIn("dm:x", getattr(bridge, "_opening_sessions", {}))
        self.assertEqual(bridge._fleet_started_at, {})
