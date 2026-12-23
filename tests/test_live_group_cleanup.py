import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.live import live_regression as live


class LiveGroupCleanupTest(unittest.TestCase):
    chat = 'oc_' + 'a' * 32
    name = 'SN·Claude·lr-case'

    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'pending.json'
        self.enterContext(patch.multiple(live, PENDING_GROUPS_PATH=str(self.path), HOME=folder,
                                         CREATED_TEST_GROUPS={}, GROUP_CLEANUP_FAILURES=[], EXPECTED_NAMES=set()))
        self.enterContext(patch.object(live, 'verified_owner', return_value='ou_owner'))
        self.info = dict(name=self.name, chat_mode='group', chat_status='normal', owner_id='ou_owner',
                         user_count='1', external=False)
        self.deleted = {'ok': True, 'data': {'chat_status': 'dissolved'}}

    def test_new_group_is_registered_durably(self):
        live.register_test_group(self.chat, self.name)
        self.assertEqual(live.pending_test_groups(), {self.chat: self.name})

    def test_group_name_waits_for_feishu_without_masking_a_mismatch(self):
        replies = [{"ok": False}, {"ok": True, "data": {}}, {"ok": True, "data": {"name": "different"}}]
        with patch.object(live, 'group_info', side_effect=replies), patch.object(live.time, 'sleep') as wait:
            self.assertEqual(live.group_name(self.chat), 'different')
            self.assertEqual(wait.call_count, 2)

    def test_group_created_after_slow_first_turn_is_still_collected(self):
        live.EXPECTED_NAMES.add(self.name)
        with patch.object(live, 'service_config', return_value={'agent': {'turn_timeout_sec': 900}}), \
                patch.object(live, 'binds', side_effect=[{}, {self.chat: {'name': self.name}}]), \
                patch.object(live.time, 'sleep'), patch.object(live.time, 'time', side_effect=[0, 1, 565]):
            self.assertEqual(live.wait_new_group(set()), self.chat)
        self.assertEqual(live.pending_test_groups(), {self.chat: self.name})

    def test_malformed_pending_file_fails_closed(self):
        for value in ('{', '["oc_test"]', '{"oc_invalid":"other"}'):
            self.path.write_text(value)
            with self.assertRaises(ValueError):
                live.pending_test_groups()

    def test_scope_cleans_only_expected_group_even_after_failure(self):
        previous = {'oc_' + 'b' * 32: {'name': self.name}}
        created = {**previous, self.chat: {'name': self.name},
                   'oc_' + 'c' * 32: {'name': 'SN·Claude·lr-other'}, 'real': {'name': 'SN·Claude·work'}}
        with patch.object(live, 'binds', side_effect=[previous, previous, created]), \
                patch.object(live, 'disband_test_group', return_value=(True, 'ok')) as disband:
            with self.assertRaisesRegex(RuntimeError, 'send failed'):
                with live.test_group_scope():
                    live.expect_group('claude', 'lr-case')
                    raise RuntimeError('send failed')
        disband.assert_called_once_with(self.chat, self.name)
        self.assertEqual(live.pending_test_groups(), {})

    def test_cli_raw_response_and_confirmed_cleanup(self):
        live.register_test_group(self.chat, self.name)
        responses = [self.info, {}, {'chat_status': 'dissolved'}]
        with patch.object(live.subprocess, 'run', side_effect=[SimpleNamespace(
                returncode=0, stdout=json.dumps({'code': 0, 'data': data})) for data in responses]) as command:
            live.cleanup(live.pending_test_groups())
        self.assertEqual(command.call_args_list[1].args[0][1:4], ['api', 'DELETE', '/open-apis/im/v1/chats/' + self.chat])
        self.assertFalse(live.pending_test_groups())
        self.assertFalse(live.GROUP_CLEANUP_FAILURES)

    def test_previously_dissolved_is_not_deleted_again(self):
        live.register_test_group(self.chat, self.name)
        for response in (self.deleted, {'ok': False, 'error': {'code': 232009}}):
            with patch.object(live, 'group_info', return_value=response), patch.object(live, 'lark') as delete:
                self.assertTrue(live.disband_test_group(self.chat, self.name)[0])
                delete.assert_not_called()

    def test_preserves_group_if_identity_or_membership_changes(self):
        live.register_test_group(self.chat, self.name)
        for update in (dict(name='SN·Claude·lr-other'), dict(chat_mode='p2p'), dict(owner_id='other'),
                       dict(user_count='2'), dict(external=True), dict(name='production')):
            with patch.object(live, 'group_info', return_value={'ok': True, 'data': {**self.info, **update}}), \
                    patch.object(live, 'lark') as delete:
                self.assertFalse(live.disband_test_group(self.chat, self.name)[0])
                delete.assert_not_called()

    def test_probe_failure_stops_before_business_case_and_retry(self):
        (self.path.parent / 'config.toml').write_text('[feishu]\napp_id="pro"\n')
        self.enterContext(patch.object(live, 'messages', return_value=[{'sender': {'sender_type': 'app', 'id': 'pro'}}]))
        self.enterContext(patch.object(live, 'group_info', return_value={'data': {'chat_mode': 'p2p'}}))
        client = Mock()
        client.create.return_value = self.chat, 0, ''
        case = Mock()
        with patch.object(live, 'binds', return_value={}), patch.dict(live.CASES, ns_claude=case), \
                patch.object(live, '_service_groups', return_value=(client, 'owner')), \
                patch.object(live, 'disband_test_group', return_value=(False, 'not confirmed')):
            for attempt in range(2):
                self.assertEqual(live.run_cases('dm', ['ns_claude']), 1)
        client.create.assert_called_once()
        case.assert_not_called()
        self.assertIn(self.chat, live.pending_test_groups())

    def test_ceo_child_needs_matching_parent_and_session(self):
        parent = 'oc_' + 'b' * 32
        live.register_test_group(parent, 'SN·回归·CEO岗位·123456')
        child = {'group': self.chat, 'session_id': 'task', 'tool': 'claude'}
        mission = {'chat_id': parent, 'subtasks': [child]}
        (self.path.parent / 'ceo_missions.json').write_text(json.dumps({'missions': [mission]}))
        bound = dict(id='task', tool='claude', name='SN·Claude·project·CEO1·测试验收官')
        with patch.object(live, 'binds', return_value={self.chat: bound}):
            live.discover_groups(set())
        self.assertEqual(live.pending_test_groups()[self.chat], bound['name'])

    def test_ambiguous_create_recovers_only_verified_current_group(self):
        client = Mock()
        client.create.return_value = '', 2200, 'internal error'
        name = 'SN·回归·CEO岗位·abcdef012345'
        candidate = dict(name=name, chat_id=self.chat, create_time='2026-12-23T08:00:11Z')
        result = {'ok': True, 'data': {'chats': [candidate]}}
        info = dict(self.info, name=name, bot_count='1', chat_type='private')
        client._authed.return_value = {'code': 0, 'data': info}
        start = live.datetime.fromisoformat(candidate['create_time']).timestamp()
        with patch.object(live.time, 'sleep'), patch.object(live, 'lark', return_value=result), \
                patch.object(live.time, 'time', return_value=start) as clock:
            for owner, now in [('other', start), ('ou_owner', start + 60)]:
                clock.return_value = now
                self.assertFalse(live._create_probe_group(client, owner, name)[0])
                self.assertFalse(live.pending_test_groups())
            clock.return_value = start
            self.assertEqual(live._create_probe_group(client, 'ou_owner', name)[0], self.chat)
            self.assertEqual(live.pending_test_groups(), {self.chat: name})
