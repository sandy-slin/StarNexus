import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from tests import helpers  # noqa: F401

from bridge.fleet.catalog import Catalog, Choice, ModelPrefs
from bridge.fleet.modelcard import home_card, list_card, resolve_click


def write(path, data):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(data if isinstance(data, str) else json.dumps(data))


class CatalogFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.claude = os.path.join(root, "settings.json")
        self.codex_home = os.path.join(root, "codex")
        os.makedirs(self.codex_home)
        write(self.claude, {"model": "claude-opus-5-5", "modelPicker": {"options": [
            {"model": "claude-opus-5-5"}, {"model": "claude-sonnet-5-5"},
            {"model": "gpt-6-sol", "behavesAs": "claude-sonnet-5-5"}, {"model": "-bad"}]}})
        write(os.path.join(self.codex_home, "config.toml"), 'model = "gpt-6-sol"\nmodel_catalog_json = "cat.json"\n')
        write(os.path.join(self.codex_home, "cat.json"), {"models": [
            {"slug": "gpt-6-luna", "visibility": "list", "priority": 3,
             "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "max"}],
             "default_reasoning_level": "medium"},
            {"slug": "gpt-6-sol", "visibility": "list", "priority": 2,
             "supported_reasoning_levels": [{"effort": "low"}, {"effort": "ultra"}]},
            {"slug": "hidden", "visibility": "hide", "priority": 1}]})
        self.catalog = Catalog(self.claude, self.codex_home, fetch=_offline, background=False)
        self.prefs_path = os.path.join(root, "model_prefs.json")
        self.prefs = ModelPrefs(self.prefs_path, self.catalog)

    def tearDown(self):
        self.tmp.cleanup()


class CatalogTest(CatalogFixture):
    def test_claude_reads_model_picker_native_first(self):
        self.assertEqual(self.catalog.names("claude"), ("claude-opus-5-5", "claude-sonnet-5-5", "gpt-6-sol"))

    def test_codex_reads_visible_models_by_priority(self):
        self.assertEqual(self.catalog.names("codex"), ("gpt-6-sol", "gpt-6-luna"))
        self.assertEqual(self.catalog.efforts("codex", "gpt-6-luna"), ("low", "medium", "max"))

    def test_fallback_when_config_missing(self):
        empty = Catalog("/nonexistent/settings.json", "/nonexistent/codex", fetch=_offline, background=False)
        self.assertIn("claude-sonnet-5-5", empty.names("claude"))
        self.assertIn("gpt-6-sol", empty.names("codex"))
        self.assertEqual(empty.source["claude"], "builtin")


# 网关 /v1/models 的真实形状（2026-12-01 实测名单的子集）
GATEWAY_IDS = [
    "auto", "claude-haiku-4-5", "claude-haiku-5-5", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8",
    "claude-opus-5", "claude-opus-5-5", "claude-sonnet-4-6", "claude-sonnet-5", "claude-sonnet-5-5",
    "codex-auto-review", "composer-2.5-fast", "deepseek-v4.1-flash", "gemini-3.8-flash", "glm-5.3-flash",
    "glm-5.4", "gpt-5.6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-6-astra", "gpt-6-luna", "gpt-6-sol",
    "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-image-2", "gpt-reserve", "grok-4.20",
    "grok-4.3", "grok-4.5", "grok-4.6", "grok-4.7", "grok-build-0.1", "grok-imagine", "grok-imagine-image-2.0",
    "kimi-k3", "qwen3-coder-next", "zai-claude-glm-5.4", "glm-5.3-flash-high", "grok-4.6-latest", "cr-g-5.6-pro",
]


def _offline(tool):
    raise OSError("测试里不联网")


class CurateTest(unittest.TestCase):
    def test_claude_and_openai_six_others_two(self):
        from bridge.fleet.catalog import curate

        got = curate(GATEWAY_IDS)
        self.assertEqual(got[:6], ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
                                   "claude-opus-5", "claude-sonnet-5", "claude-opus-4-8"))
        self.assertEqual(got[6:12], ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol",
                                     "gpt-6-astra", "gpt-6-sol"))
        self.assertEqual(got[12:], ("gemini-3.8-flash", "grok-4.7", "grok-4.6", "glm-5.4", "glm-5.3-flash",
                                    "deepseek-v4.1-flash", "kimi-k3", "qwen3-coder-next", "composer-2.5-fast"))

    def test_drops_images_aliases_and_unknown_routes(self):
        from bridge.fleet.catalog import curate

        got = curate(GATEWAY_IDS)
        for name in ("auto", "gpt-image-2", "gpt-reserve", "grok-imagine", "grok-build-0.1", "codex-auto-review",
                     "zai-claude-glm-5.4", "glm-5.3-flash-high", "grok-4.6-latest", "cr-g-5.6-pro", "-bad"):
            self.assertNotIn(name, got)

    def test_versions_compare_as_decimals(self):
        from bridge.fleet.catalog import curate

        self.assertEqual(curate(["grok-4.20", "grok-4.3", "grok-4.7"]), ("grok-4.7", "grok-4.3"))
        self.assertEqual(curate(["gpt-6-sol", "gpt-6.1-sol", "gpt-5.5"])[0], "gpt-6.1-sol")


class LiveCatalogTest(CatalogFixture):
    def _catalog(self, fetch, **kw):
        self.cache = os.path.join(self.tmp.name, "models_cache.json")
        return Catalog(self.claude, self.codex_home, cache_path=self.cache, fetch=fetch, background=False, **kw)

    def test_live_list_wins_and_is_cached_to_disk(self):
        catalog = self._catalog(lambda tool: GATEWAY_IDS)
        self.assertEqual(catalog.names("claude")[0], "claude-opus-5-5")
        self.assertEqual(catalog.source["claude"], "live")
        with open(self.cache, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["claude"]["ids"], GATEWAY_IDS)

    def test_upstream_failure_uses_disk_cache(self):
        self._catalog(lambda tool: GATEWAY_IDS).names("claude")
        down = self._catalog(_offline)
        self.assertEqual(down.names("claude"), self._catalog(lambda tool: GATEWAY_IDS).names("claude"))
        self.assertEqual(down.source["claude"], "cache")

    def test_no_cache_falls_back_to_local_config(self):
        catalog = self._catalog(_offline)
        self.assertEqual(catalog.names("claude"), ("claude-opus-5-5", "claude-sonnet-5-5", "gpt-6-sol"))
        self.assertEqual(catalog.source["claude"], "config")

    def test_codex_efforts_come_from_local_catalog_even_hidden(self):
        catalog = self._catalog(lambda tool: ["gpt-6-sol", "gpt-6-luna", "gpt-6.1-sol"])
        self.assertEqual(catalog.efforts("codex", "gpt-6-sol"), ("low", "ultra"))
        self.assertEqual(catalog.efforts("codex", "gpt-6.1-sol"), ("low", "medium", "high", "xhigh"))

    def test_stale_memory_returns_old_list_then_refreshes_in_background(self):
        from tests.helpers import Clock

        clock = Clock()
        lists = [["claude-opus-5"], ["claude-opus-5-5"]]
        cache = os.path.join(self.tmp.name, "models_cache.json")
        catalog = Catalog(self.claude, self.codex_home, now=clock, cache_path=cache,
                          fetch=lambda tool: lists.pop(0), background=True)
        self.assertEqual(catalog.names("claude"), ("claude-opus-5",))
        clock.tick(61)
        self.assertEqual(catalog.names("claude"), ("claude-opus-5",))  # 先回旧的，不等网络
        for thread in __import__("threading").enumerate():
            if thread.name == "catalog-claude":
                thread.join(5)
        self.assertEqual(catalog.names("claude"), ("claude-opus-5-5",))

    def test_upstream_reads_claude_env_and_codex_provider(self):
        write(self.claude, {"env": {"ANTHROPIC_BASE_URL": "https://gw.example/pro/", "ANTHROPIC_API_KEY": "k1"}})
        write(os.path.join(self.codex_home, "config.toml"),
              'model_provider = "p"\n[model_providers.p]\nbase_url = "http://127.0.0.1:9/v1"\n'
              'experimental_bearer_token = "k2"\n')
        catalog = self._catalog(_offline)
        self.assertEqual(catalog.upstream("claude"), ("https://gw.example/pro/v1/models?limit=1000", "k1"))
        self.assertEqual(catalog.upstream("codex"), ("http://127.0.0.1:9/v1/models", "k2"))


class NativeModelTest(CatalogFixture):
    def test_codex_reads_top_level_model_and_effort(self):
        write(os.path.join(self.codex_home, "config.toml"),
              'model = "gpt-6-sol"\nmodel_reasoning_effort = "ultra"\n[profiles.x]\nmodel = "other"\n')
        self.assertEqual(self.catalog.native("codex"), Choice("gpt-6-sol", "ultra"))

    def test_claude_reads_settings_model(self):
        self.assertEqual(self.catalog.native("claude").model, "claude-opus-5-5")

    def test_missing_or_unsafe_is_empty(self):
        write(self.claude, {"model": "-bad"})
        self.assertEqual(self.catalog.native("claude"), Choice())
        self.assertEqual(Catalog("/nonexistent.json", "/nonexistent").native("codex"), Choice())


class ModelPrefsTest(CatalogFixture):
    def test_defaults_are_per_tool(self):
        self.assertTrue(self.prefs.set_default("claude", model="claude-sonnet-5-5"))
        self.assertTrue(self.prefs.set_default("codex", model="gpt-6-luna", effort="max"))
        self.assertEqual(self.prefs.default("claude"), Choice("claude-sonnet-5-5", ""))
        self.assertEqual(self.prefs.default("codex"), Choice("gpt-6-luna", "max"))

    def test_unknown_model_or_effort_rejected(self):
        self.assertFalse(self.prefs.set_default("codex", model="nope"))
        self.assertFalse(self.prefs.set_default("codex", model="gpt-6-luna", effort="ultra"))
        self.assertFalse(self.prefs.set_default("cursor", model="gpt-6-luna"))

    def test_session_override_does_not_touch_default(self):
        self.prefs.set_default("codex", model="gpt-6-sol")
        self.assertTrue(self.prefs.set_session("codex", "t1", model="gpt-6-luna"))
        self.assertEqual(self.prefs.effective("codex", "t1").model, "gpt-6-luna")
        self.assertEqual(self.prefs.effective("codex", "t2").model, "gpt-6-sol")
        self.assertEqual(self.prefs.default("codex").model, "gpt-6-sol")

    def test_changing_model_drops_unsupported_effort(self):
        self.prefs.set_session("codex", "t1", model="gpt-6-sol", effort="ultra")
        self.prefs.set_session("codex", "t1", model="gpt-6-luna")
        self.assertEqual(self.prefs.session("codex", "t1"), Choice("gpt-6-luna", ""))

    def test_persists_across_reload(self):
        self.prefs.set_default("claude", model="claude-opus-5-5", effort="high")
        self.prefs.set_session("codex", "t1", model="gpt-6-luna")
        again = ModelPrefs(self.prefs_path, self.catalog)
        self.assertEqual(again.default("claude"), Choice("claude-opus-5-5", "high"))
        self.assertEqual(again.session("codex", "t1").model, "gpt-6-luna")

    def test_corrupt_file_is_ignored(self):
        write(self.prefs_path, "{not json")
        self.assertEqual(ModelPrefs(self.prefs_path, self.catalog).default("claude"), Choice())


class ModelCardTest(CatalogFixture):
    def test_resolve_click_whitelist(self):
        self.assertEqual(resolve_click({"act": "mdl", "op": "m", "to": "s", "tool": "codex", "i": 1}),
                         {"op": "m", "to": "s", "tool": "codex", "i": 1})
        self.assertIsNone(resolve_click({"act": "mdl", "op": "m", "to": "s", "tool": "codex", "i": "1"}))
        self.assertIsNone(resolve_click({"act": "mdl", "op": "rm", "to": "d", "tool": "codex"}))
        self.assertIsNone(resolve_click({"act": "mdl", "op": "open", "to": "d", "tool": "cursor"}))
        self.assertIsNone(resolve_click({"act": "mdl", "op": "e", "to": "d", "tool": "codex", "e": "x;rm"}))

    def test_cards_never_carry_model_names_or_session_ids(self):
        self.prefs.set_session("codex", "secret-sid", model="gpt-6-luna")
        card = json.loads(list_card(self.prefs, "s", "codex", "secret-sid", "SN·Codex·x·y"))
        values = json.dumps([b["behaviors"] for b in _buttons(card)])
        self.assertNotIn("secret-sid", values)
        self.assertNotIn("gpt-6-luna", values)

    def test_home_card_shows_session_line_only_in_group(self):
        self.assertNotIn("这个会话", home_card(self.prefs, None))
        self.assertIn("这个会话", home_card(self.prefs, ("codex", "t1", "SN·Codex·x·y")))


def _buttons(card):
    out = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("tag") == "button":
                out.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(card)
    return out


class ArgvTest(unittest.TestCase):
    def test_codex_model_args(self):
        from bridge.fleet.codex import _model_args

        argv = ["codex", "exec"]
        self.assertEqual(_model_args(argv, "gpt-6-luna", "high"), "")
        self.assertEqual(argv[2:], ["-m", "gpt-6-luna", "-c", 'model_reasoning_effort="high"'])
        bad = ["codex"]
        self.assertTrue(_model_args(bad, "-x", ""))
        self.assertTrue(_model_args(bad, "", 'hi"; rm'))
        self.assertEqual(bad, ["codex"])

    def test_claude_send_argv_puts_model_before_multi_value_flags(self):
        from bridge.fleet.claude import ClaudeAdapter, _model_problem

        adapter = object.__new__(ClaudeAdapter)
        adapter.claude_bin = "claude"
        adapter._auth = lambda: ({}, {})
        policy = SimpleNamespace(allowed_tools=lambda: ["Read"], disallowed_tools=lambda: ["Bash(sudo:*)"])
        argv = adapter._send_argv("sid", "hi", policy, None, model="claude-opus-5-5", effort="high")
        self.assertLess(argv.index("--model"), argv.index("--allowed-tools"))
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertNotIn("--model", adapter._send_argv("sid", "hi", policy, None))
        self.assertTrue(_model_problem("", "ultra"))
        self.assertEqual(_model_problem("claude-opus-5-5", "max"), "")


class ControlForwardTest(unittest.TestCase):
    def test_send_forwards_model_only_when_set(self):
        from bridge.fleet.control import FleetControl
        from bridge.fleet.model import ActionResult

        calls = []

        class Adapter:
            def send(self, sid, text, **kw):
                calls.append(kw)
                return ActionResult(True, "ok", sid)

        fleet = SimpleNamespace(adapter=lambda tool: Adapter())
        control = FleetControl(fleet)
        control._cwd_of = lambda tool, sid: ""
        policy = SimpleNamespace(mode="trusted", resolve_workspace=lambda p: p)
        control.send("codex", "t1", "hi", policy=policy, model="gpt-6-luna", effort="high")
        control.send("codex", "t1", "hi", policy=policy)
        self.assertEqual(calls[0]["model"], "gpt-6-luna")
        self.assertEqual(calls[0]["effort"], "high")
        self.assertNotIn("model", calls[1])


class StatusCardModelButtonTest(CatalogFixture):
    """状态卡上的「🧠 模型」：模型卡另发一条，置顶状态卡不被替换（选完模型还能接着选推理强度）。"""

    def _bridge(self):
        from bridge import app as app_mod

        bridge = app_mod.Bridge.__new__(app_mod.Bridge)
        bridge.settings = SimpleNamespace(owner_open_ids=frozenset({"ou_owner"}))
        bridge.model_prefs = self.prefs
        bridge._model_session_of = lambda chat_id: ("claude", "s1", "SN·Claude·x")
        bridge.sent = []
        bridge._in_background = lambda fn, *args: fn(*args)
        bridge._send_card_or_text = lambda chat_id, card, fallback: bridge.sent.append((chat_id, card))
        return bridge

    def _event(self):
        return SimpleNamespace(context=SimpleNamespace(open_chat_id="oc_group"))

    def test_status_card_button_sends_separate_card(self):
        bridge = self._bridge()
        resp = bridge._on_model_click(self._event(), "ou_owner",
                                      {"act": "mdl", "op": "home", "to": "s", "src": "sc"})
        self.assertIsNone(resp.card)
        self.assertEqual(len(bridge.sent), 1)
        self.assertEqual(bridge.sent[0][0], "oc_group")
        self.assertIn("换这个会话的模型", bridge.sent[0][1])

    def test_model_card_home_still_replaces_in_place(self):
        bridge = self._bridge()
        resp = bridge._on_model_click(self._event(), "ou_owner", {"act": "mdl", "op": "home", "to": "s"})
        self.assertEqual(bridge.sent, [])
        self.assertIn("换这个会话的模型", json.dumps(resp.card.data, ensure_ascii=False))

    def test_status_card_button_carries_source(self):
        from bridge.fleet.statuscard import CardInfo, build_card

        card = build_card(CardInfo(tool="claude", sid="s1", title="t", project="p", model="m",
                                   mode="全授权", status="idle"))
        self.assertIn('"src": "sc"', card)


if __name__ == "__main__":
    unittest.main()
