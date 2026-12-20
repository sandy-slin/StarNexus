import unittest
import json
import tempfile
from unittest.mock import patch

from tests.live import live_regression


class LiveGroupCleanupTest(unittest.TestCase):
    def test_new_group_is_registered_durably_for_finally_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            path = f"{folder}/pending.json"
            with patch.object(live_regression, "PENDING_GROUPS_PATH", path), \
                    patch.object(live_regression, "CREATED_TEST_GROUPS", []):
                live_regression.register_test_group("oc_test")
                with open(path, encoding="utf-8") as fh:
                    self.assertEqual(json.load(fh), ["oc_test"])

    def test_malformed_pending_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = f"{folder}/pending.json"
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{")
            with patch.object(live_regression, "PENDING_GROUPS_PATH", path):
                with self.assertRaises(json.JSONDecodeError):
                    live_regression.pending_test_groups()

    def test_new_group_detection_ignores_non_test_bindings(self):
        test_id = "oc_test"
        with patch.object(live_regression, "binds", return_value={
                test_id: {"name": "SN·Claude·lr-case"},
                "oc_real": {"name": "SN·Claude·production"}}), \
                patch.object(live_regression, "register_test_group") as register:
            found = live_regression.wait_new_group(set(), timeout=0.01)
        self.assertEqual(found, test_id)
        register.assert_called_once_with(test_id)

    def test_scope_finally_catches_group_created_before_later_step_failed(self):
        created = {"oc_test": {"name": "SN·Claude·lr-case"}}
        with patch.object(live_regression, "CREATED_TEST_GROUPS", []), \
                patch.object(live_regression, "GROUP_CLEANUP_FAILURES", []), \
                patch.object(live_regression, "binds", side_effect=[{}, created, created]), \
                patch.object(live_regression, "register_test_group") as register, \
                patch.object(live_regression, "disband_test_group", return_value=(True, "test")), \
                patch.object(live_regression, "save_pending_test_groups"):
            with self.assertRaisesRegex(RuntimeError, "first message send failed"):
                with live_regression.test_group_scope():
                    raise RuntimeError("first message send failed")
        register.assert_called_once_with("oc_test")

    def test_disbands_only_verified_owned_regular_test_group(self):
        with patch.object(live_regression, "group_info", side_effect=[
                    {"ok": True, "data": {"name": "SN·Claude·lr-case", "chat_mode": "group", "owner_id": "ou_owner"}},
                    {"ok": True, "data": {"chat_status": "dissolved"}}]), \
                patch.object(live_regression, "lark", side_effect=[
                    {"identities": {"user": {"openId": "ou_owner"}}}, {"ok": True}]) as call:
            self.assertEqual(live_regression.disband_test_group("oc_test"), (True, "SN·Claude·lr-case"))
        self.assertEqual(call.call_args_list[1].args,
                         ("api", "DELETE", "/open-apis/im/v1/chats/oc_test"))

    def test_preserves_group_without_test_prefix(self):
        with patch.object(live_regression, "group_info", return_value={
                "ok": True, "data": {"name": "SN·Claude·production", "chat_mode": "group", "owner_id": "ou_owner"}}), \
                patch.object(live_regression, "lark") as call:
            ok, note = live_regression.disband_test_group("oc_real")
        self.assertFalse(ok)
        self.assertIn("跳过非测试群", note)
        call.assert_not_called()

    def test_preserves_group_if_mode_or_owner_is_uncertain(self):
        cases = [
            {"ok": True, "data": {"name": "SN·Claude·lr-case", "chat_mode": "p2p", "owner_id": "ou_owner"}},
            {"ok": True, "data": {"name": "SN·Claude·lr-case", "chat_mode": "group", "owner_id": "ou_someone"}},
        ]
        for info in cases:
            with self.subTest(info=info), patch.object(live_regression, "group_info", return_value=info), \
                    patch.object(live_regression, "lark", return_value={
                        "identities": {"user": {"openId": "ou_owner"}}}) as call:
                ok, _ = live_regression.disband_test_group("oc_test")
            self.assertFalse(ok)
            self.assertFalse(any(call_item.args[:2] == ("api", "DELETE") for call_item in call.call_args_list))


if __name__ == "__main__":
    unittest.main()
