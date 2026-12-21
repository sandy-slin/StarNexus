import asyncio
import json
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bridge import app as app_mod
from bridge.fleet import appsteer, codex_appserver
from bridge.fleet.codex import CodexAdapter, RelayReply, STEER_OK
from bridge.fleet.model import ActionResult, RunResult
from tests.test_steer_app import TID
from tests.test_steering import bridge_with


class CodexCoordinationTest(unittest.TestCase):
    def setUp(self):
        self.adapter = CodexAdapter(home='/tmp/sn-isolated')
        self.adapter._row = Mock(return_value={'id': TID, 'cwd': '/tmp'})
        self.adapter._state = Mock(return_value={TID: ('app', (123,), 'running')})
        self.adapter._segments = Mock(return_value=['/tmp/sn-isolated/missing'])
        self.adapter.runner = Mock()
        self.adapter._codex = Mock(return_value='codex')
        self.adapter._env = Mock(return_value={})
        self.received = []

    def test_first_mobile_message_steers_and_waits_for_exact_turn(self):
        records = [{'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': turn,
                                                      'last_agent_message': reply}}
                   for turn, reply in [('previous', '旧结果'), ('current', '新结果'), ('other', '别的结果')]]
        self.adapter._new_records = Mock(return_value=records)
        with patch.object(appsteer, 'steer', return_value=appsteer.SteerOutcome(True, '', 'current')) as steer:
            result = self.adapter.relay(TID, '改方向', on_delivery=self.received.append)
        self.assertEqual(result.text, '新结果')
        self.assertEqual(self.received, [STEER_OK])
        steer.assert_called_once_with(TID, '改方向', codex_home=self.adapter.home, allow_start=False)
        self.adapter.runner.run.assert_not_called()

    def test_private_thread_only_acknowledges_queue_after_success(self):
        self.adapter._await_reply = Mock(return_value=ActionResult(True, 'ok', TID, delivered=True))
        with patch.object(appsteer, 'steer', return_value=appsteer.SteerOutcome(False, 'private')):
            self.adapter.runner.run.return_value = RunResult(returncode=1)
            self.assertFalse(self.adapter.relay(TID, '未提交', on_delivery=self.received.append).ok)
            self.assertFalse(self.received)
            self.adapter.runner.run.return_value = RunResult(returncode=0)
            self.assertTrue(self.adapter.relay(TID, '补充', on_delivery=self.received.append).ok)
            self.assertEqual(len(self.received), 1)
            self.assertIn('排在它后面', self.received[0])
            self.assertNotIn('已插进', self.received[0])

    def test_lost_ack_never_queues_or_tries_second_transport(self):
        with patch.object(appsteer, 'steer', return_value=appsteer.SteerOutcome(False, uncertain=True)) as steer:
            self.assertTrue(self.adapter.relay(TID, '补充').uncertain)
            self.adapter._live[TID] = Mock()
            self.adapter._live[TID].steer.side_effect = codex_appserver.Unconfirmed('timeout')
            self.assertTrue(self.adapter.steer(TID, '改方向').uncertain)
            self.assertEqual(steer.call_count, 1)
        self.adapter.runner.run.assert_not_called()

    def test_no_attempt_on_unknown_holder_or_archived_thread(self):
        self.adapter._state.return_value = {TID: ('unknown', (), 'unknown')}
        with patch.object(appsteer, 'steer') as steer:
            self.assertFalse(self.adapter.relay(TID, '补充').ok)
            self.adapter._row.return_value['archived'] = True
            self.assertFalse(self.adapter.relay(TID, '补充').ok)
            steer.assert_not_called()
        self.adapter.runner.run.assert_not_called()

    def test_loaded_pagination_and_stale_history(self):
        client = Mock()
        client.request.side_effect = [{'result': {'data': ['other'], 'nextCursor': 'next'}},
                                      {'result': {'data': [TID]}},
                                      {'result': {'data': [{'id': 'latest', 'status': 'completed'},
                                                           {'id': 'old', 'status': 'inProgress'}]}}]
        self.assertTrue(appsteer.loaded(client, TID))
        self.assertEqual(appsteer.running_turn(client, TID), '')

    def test_progress_timeout_is_not_a_final_answer(self):
        self.adapter._new_records = Mock(return_value=[{'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'assistant', 'phase': 'commentary',
            'content': [{'type': 'output_text', 'text': '还在做'}]}}])
        result = self.adapter._await_reply(TID, '补充', {}, 0.01, 0.01, 0, turn_id='current')
        self.assertFalse(result.ok)
        self.assertTrue(result.delivered)
        self.assertIn('最终回复', result.text)

    def test_queue_echo_and_completion_must_belong_to_one_turn(self):
        tracker = RelayReply('继续')
        def event(kind, turn):
            return {'type': 'event_msg', 'payload': {'type': kind, 'turn_id': turn, 'last_agent_message': turn}}

        def user(text):
            return {'type': 'response_item', 'payload': {'type': 'message', 'role': 'user',
                    'content': [{'type': 'input_text', 'text': text}]}}

        self.assertFalse(tracker.consume([user('不要继续'), event('task_complete', 'old')])[0])
        self.assertTrue(tracker.consume([event('task_started', 'new'), user('继续')])[0])
        self.assertEqual(tracker.consume([event('task_complete', 'other')]), (True, '', ''))
        self.assertEqual(tracker.consume([event('task_complete', 'new'), event('task_complete', 'next')]),
                         (True, 'new', 'complete'))

    def test_bounded_incremental_read_reaches_final_after_large_record(self):
        with tempfile.NamedTemporaryFile() as stream, patch('bridge.fleet.codex.RELAY_TAIL_BYTES', 24):
            self.adapter._segments.return_value = [stream.name]
            marks = {stream.name: 0}
            stream.write(b'x' * 700 + b'\n' + json.dumps({'type': 'event_msg'}).encode())
            stream.flush()
            for attempt in range(5):
                self.assertEqual(self.adapter._new_records(TID, marks), [])
            stream.write(b'\n')
            stream.flush()
            self.assertEqual(self.adapter._new_records(TID, marks), [{'type': 'event_msg'}])
            self.assertFalse(self.adapter._new_records(TID, marks))


class MultiEntryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge, self.said = bridge_with(SimpleNamespace(tool='codex', id=TID, owner='bridge', cwd='/tmp'))
        self.target = self.bridge.fleet.set_pending('group:here', 'codex', TID)
        self.bridge._fleet_inflight = {'dm:other': ('codex', TID)}
        self.bridge._talk_ident_same = Mock(return_value=True)
        self.bridge.fleet.relay_queued = Mock()

    async def test_cross_scope_same_session_steers_after_identity_check(self):
        self.assertTrue(await self.bridge._maybe_send_to_fleet('group:here', 'here', '修正'))
        self.bridge._talk_ident_same.assert_called_once()
        self.assertEqual(self.bridge.fleet.steered, [('codex', TID, '修正')])
        self.bridge.fleet.relay_queued.assert_not_called()

    async def test_unconfirmed_is_terminal_not_retry(self):
        self.bridge.fleet.steer = Mock(return_value=ActionResult(False, '未确认', TID, uncertain=True))
        await self.bridge._maybe_send_to_fleet('group:here', 'here', '修正')
        self.bridge.fleet.relay_queued.assert_not_called()
        self.assertEqual(self.said, ['未确认'])

    async def test_changed_binding_never_receives_stale_input(self):
        other = SimpleNamespace(tool='codex', id='another', on=True)
        self.bridge.chat_binds = SimpleNamespace(of_scope=lambda scope: other)
        self.assertTrue(await self.bridge._try_steer('group:here', 'here', self.target, '旧指令'))
        self.assertEqual(self.bridge.fleet.steered, [])
        self.assertIn('没有发送', self.said[0])

    async def test_wait_for_new_id_without_using_old_pending(self):
        ready = asyncio.Event()
        self.bridge._opening_sessions = {'group:here': ready}
        self.bridge._fleet_inflight = {'group:here': ('codex', '(new)')}
        job = asyncio.create_task(self.bridge._maybe_send_to_fleet('group:here', 'here', '第一轮更正'))
        await asyncio.sleep(0.02)
        self.assertFalse(self.bridge.fleet.steered)
        self.bridge._fleet_inflight['group:here'] = ('codex', 'new-thread')
        ready.set()
        self.assertTrue(await job)
        self.assertEqual(self.bridge.fleet.steered, [('codex', 'new-thread', '第一轮更正')])

    async def test_second_sentence_waits_while_first_is_still_preparing(self):
        gate = asyncio.Event()
        entered = []

        async def hold(*args):
            entered.append(1)
            if len(entered) > 1:
                return False
            await gate.wait()
            return False

        self.bridge._group_bind_arm = hold
        self.bridge._fleet_preparing = {}
        first = asyncio.create_task(self.bridge._maybe_send_to_fleet('group:here', 'here', '第一句'))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(self.bridge._maybe_send_to_fleet('group:here', 'here', '第二句'))
        await asyncio.sleep(0.05)
        self.assertEqual(self.bridge.fleet.steered, [])
        self.assertEqual(entered, [1])  # 第二句在等第一句登记，没有自己进去发
        self.assertIn('group:here', self.bridge._fleet_preparing)
        # 第一句登记上「在飞」后，第二句才按插话走（不是自己当第一句去发）
        self.bridge._fleet_inflight['group:here'] = ('codex', TID)
        self.bridge._fleet_preparing['group:here'].set()
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.assertTrue(await second)
        self.assertEqual(self.bridge.fleet.steered, [('codex', TID, '第二句')])

    async def test_new_session_settling_never_falls_into_bridge_claude(self):
        settling = asyncio.Event()
        settling.note = 'group'
        self.bridge._opening_sessions = {'group:here': settling}
        self.bridge._fleet_inflight = {}
        self.bridge.fleet.pending.clear()
        job = asyncio.create_task(self.bridge._maybe_send_to_fleet('group:here', 'here', '建群时补一句'))
        await asyncio.sleep(0.02)
        self.assertFalse(job.done())
        # 登记完成：标记撤掉、没有待发目标 ⇒ 明说没发，不返回 False（False 会落进桥自己的 claude）
        self.bridge._opening_sessions.pop('group:here')
        settling.set()
        self.assertTrue(await job)
        self.assertEqual(self.bridge.fleet.steered, [])
        self.assertIn('新群里说', self.said[0])

    async def test_startup_window_retries_until_turn_is_registered(self):
        calls = []

        def submit(tool, sid, text):
            calls.append(text)
            return ActionResult(True, '收到', sid, delivered=True) if len(calls) > 2 else ActionResult(False, '', sid)

        self.bridge.fleet.steer = submit
        self.bridge._fleet_started_at = {('codex', TID): time.monotonic()}
        with patch.object(app_mod, 'STEER_STARTUP_POLL_SEC', 0.01):
            self.assertTrue(await self.bridge._try_steer('group:here', 'here', self.target, '改方向'))
        self.assertEqual(calls, ['改方向'] * 3)

    async def test_startup_retry_stops_on_unconfirmed_and_outside_window(self):
        calls = []

        def unconfirmed(tool, sid, text):
            calls.append(text)
            return ActionResult(False, '未确认', sid, uncertain=True)

        self.bridge.fleet.steer = unconfirmed
        self.bridge._fleet_started_at = {('codex', TID): time.monotonic()}
        self.assertTrue(await self.bridge._try_steer('group:here', 'here', self.target, '改方向'))
        self.assertEqual(calls, ['改方向'])
        self.assertEqual(self.said, ['未确认'])

        calls.clear()
        self.bridge.fleet.steer = lambda tool, sid, text: calls.append(text) or ActionResult(False, '', sid)
        self.bridge._fleet_started_at = {('codex', TID): time.monotonic() - app_mod.STEER_STARTUP_WINDOW_SEC - 1}
        self.assertFalse(await self.bridge._try_steer('group:here', 'here', self.target, '改方向'))
        self.assertEqual(calls, ['改方向'])

    async def test_two_updates_are_serialized_per_thread(self):
        started = threading.Event()
        release = threading.Event()
        order = []
        def submit(tool, sid, text):
            if text == 'first':
                started.set()
                release.wait(2)
            order.append(text)
            return ActionResult(True, '收到', sid, delivered=True)

        self.bridge.fleet.steer = submit
        first = asyncio.create_task(self.bridge._try_steer('dm:other', 'other', self.target, 'first'))
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
        second = asyncio.create_task(self.bridge._try_steer('group:here', 'here', self.target, 'second'))
        await asyncio.sleep(0.05)
        self.assertEqual(order, [])
        release.set()
        self.assertEqual(await asyncio.gather(first, second), [True, True])
        self.assertEqual(order, ['first', 'second'])
