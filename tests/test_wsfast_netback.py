"""1.14.0：网络一恢复就重连飞书，不等重连间隔那一拍睡完（11-30 断网实测多等了约 15 秒）。"""
import asyncio
import time
import unittest

from tests import helpers  # noqa: F401

from bridge import wsfast


def _flipper(down_for):
    state = {"n": 0}

    def probe():
        state["n"] += 1
        return state["n"] > down_for
    probe.state = state
    return probe


class WaitForRetryTest(unittest.TestCase):
    def test_returns_early_when_network_comes_back(self):
        t = time.monotonic()
        why = asyncio.run(wsfast.wait_for_retry(15, probe=_flipper(2), every=0.05))
        self.assertEqual(why, "net-back")
        self.assertLess(time.monotonic() - t, 2)

    def test_network_always_up_waits_full_interval(self):
        t = time.monotonic()
        why = asyncio.run(wsfast.wait_for_retry(0.4, probe=lambda: True, every=0.05))
        self.assertEqual(why, "interval")
        self.assertGreaterEqual(time.monotonic() - t, 0.35)

    def test_network_always_down_waits_full_interval(self):
        why = asyncio.run(wsfast.wait_for_retry(0.3, probe=lambda: False, every=0.05))
        self.assertEqual(why, "interval")

    def test_probe_exception_counts_as_down(self):
        state = {"n": 0}

        def probe():
            state["n"] += 1
            if state["n"] < 3:
                raise OSError("boom")
            return True
        why = asyncio.run(wsfast.wait_for_retry(5, probe=probe, every=0.05))
        self.assertEqual(why, "net-back")

    def test_zero_interval_returns_immediately(self):
        self.assertEqual(asyncio.run(wsfast.wait_for_retry(0, probe=lambda: False)), "interval")


class NetworkReadyTest(unittest.TestCase):
    def test_unresolvable_host_is_false(self):
        self.assertFalse(wsfast.network_ready("no-such-host.invalid"))


class PatchRetryWaitTest(unittest.TestCase):
    def _fake_sdk(self):
        import types
        mod = types.ModuleType("fake_sdk")
        mod.asyncio = asyncio
        return mod

    def test_only_reconnect_wait_is_intercepted(self):
        mod = self._fake_sdk()
        self.assertTrue(wsfast._patch_retry_wait(mod))
        self.assertTrue(getattr(mod.asyncio, "_sn_retry_proxy", False))
        self.assertIs(mod.asyncio.Queue, asyncio.Queue)
        calls = []
        orig = wsfast.wait_for_retry

        async def fake_wait(delay):
            calls.append(delay)
            return "net-back"
        wsfast.wait_for_retry = fake_wait
        try:
            async def _reconnect():
                await mod.asyncio.sleep(15)

            async def _ping_loop():
                await mod.asyncio.sleep(0.01)
            asyncio.run(_reconnect())
            asyncio.run(_ping_loop())
        finally:
            wsfast.wait_for_retry = orig
        self.assertEqual(calls, [15])

    def test_patch_is_idempotent(self):
        mod = self._fake_sdk()
        wsfast._patch_retry_wait(mod)
        proxy = mod.asyncio
        self.assertTrue(wsfast._patch_retry_wait(mod))
        self.assertIs(mod.asyncio, proxy)

    def test_module_without_asyncio_not_patched(self):
        import types
        self.assertFalse(wsfast._patch_retry_wait(types.ModuleType("empty")))

    def test_real_sdk_reconnect_retries_as_soon_as_network_is_back(self):
        import lark_oapi as lark
        client = wsfast.make_client("cli_test", "secret", event_handler=None, log_level=lark.LogLevel.ERROR)
        self.assertLessEqual(client._reconnect_interval, wsfast.MAX_INTERVAL)
        attempts = []

        async def try_connect(i):
            attempts.append(i)
            return len(attempts) >= 2
        client._try_connect = try_connect
        client._reconnect_nonce = 0
        probe = _flipper(2)
        orig = wsfast.network_ready
        wsfast.network_ready = probe
        try:
            t = time.monotonic()
            asyncio.run(client._reconnect())
            took = time.monotonic() - t
        finally:
            wsfast.network_ready = orig
        self.assertEqual(len(attempts), 2)
        self.assertLess(took, 5, "网络恢复后应马上重连，不该等满 15 秒")


if __name__ == "__main__":
    unittest.main()
