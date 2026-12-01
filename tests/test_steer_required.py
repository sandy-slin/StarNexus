"""门禁：每个能开会话的工具都必须支持中途插话（steer）。

林森 2026-12-01：「Claude 跟 OpenCode，以后所有新接入的 Harness 或者 coder，一定要支持 steering」。
手机上发的话常常是边想边补，等上一轮做完才处理就失去了纠偏的意义。

规则落在代码上就是两条：
1. `CAPS` 里声明了 `start`（能从飞书开会话）的工具，必须同时声明 `steer`。
2. 声明了 `steer` 的工具，它的 adapter 必须真有 `steer()` 和 `steerable()`。

cursor 目前只能 `send`（转一句话过去），开不了会话，所以不在门禁内；哪天给它加 `start`，
这个测试会逼着同时把插话做上。
"""
import importlib
import unittest

from tests import helpers  # noqa: F401

from bridge.fleet.model import CAPS, TOOLS, can

ADAPTERS = {
    "claude": ("bridge.fleet.claude", "ClaudeAdapter"),
    "codex": ("bridge.fleet.codex", "CodexAdapter"),
    "opencode": ("bridge.fleet.opencode", "OpencodeAdapter"),
}


class SteerRequiredTest(unittest.TestCase):
    def test_every_tool_that_can_start_can_steer(self):
        missing = [tool for tool in TOOLS if can(tool, "start") and not can(tool, "steer")]
        self.assertEqual(missing, [], f"这些工具能开会话却不支持插话：{missing}")

    def test_every_steer_tool_has_an_adapter_entry(self):
        steer_tools = sorted(tool for tool in TOOLS if can(tool, "steer"))
        self.assertEqual(steer_tools, sorted(ADAPTERS),
                         "新工具声明了 steer，请把它的 adapter 加进本测试的 ADAPTERS 并补插话测试")

    def test_steer_tools_implement_steer(self):
        for tool, (module, name) in ADAPTERS.items():
            with self.subTest(tool=tool):
                cls = getattr(importlib.import_module(module), name)
                self.assertTrue(callable(getattr(cls, "steer", None)), f"{name} 没有 steer()")
                self.assertTrue(callable(getattr(cls, "steerable", None)), f"{name} 没有 steerable()")

    def test_caps_and_tools_agree(self):
        self.assertEqual(set(CAPS), set(TOOLS))


if __name__ == "__main__":
    unittest.main()
