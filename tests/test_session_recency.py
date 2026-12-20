import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.helpers import sess
from tests.test_open_group import make_bridge
from tests.test_opencode import SID, make_db
from bridge.fleet import cards, claude
from bridge.fleet.chatbind import ChatBinds
from bridge.fleet.codex import CodexAdapter
from bridge.fleet.control import FleetControl
from bridge.fleet.model import ProcTable
from bridge.fleet.opencode import OpencodeAdapter
from bridge.fleet.scan import Fleet, Overview


def callbacks(node):
    if isinstance(node, dict):
        if node.get('type') == 'callback':
            yield node['value']
        for child in node.values():
            yield from callbacks(child)
    elif isinstance(node, list):
        for child in node:
            yield from callbacks(child)


def rows(card):
    return [value for value in callbacks(card) if value.get('op') in ('open', 'send', 'go')]


class SessionRecencyTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.bridge = make_bridge(ChatBinds(str(self.root / 'binds.json')))
        self.bridge.settings = SimpleNamespace(owner_open_ids={'ou_me'})
        self.bridge.fleet = FleetControl(SimpleNamespace(adapters={}))
        self.bridge._loop = None
        self.items = [sess(sid=f's{index:03}', updated_at=index, can_send=True,
                           pids=(index,) if index <= 28 else ()) for index in range(1, 59)]
        self.view = Overview(sessions=self.items, ok_tools=['claude'])
        self.bridge.fleet.last = self.view
        for item in self.items:
            self.bridge.fleet._remember(item)

    def click(self, value, chat='oc_dm'):
        event = SimpleNamespace(context=SimpleNamespace(open_chat_id=chat))
        response = self.bridge._on_fleet_click(event, 'ou_me', value)
        self.assertIsNotNone(response.card)
        self.assertTrue(cards._fits(json.dumps(response.card.data, ensure_ascii=False)))
        return response.card.data

    def test_fleet_card_and_search_ignore_status_rank(self):
        recent = sess('opencode', 'recent', updated_at=300)
        older = sess('claude', 'older', 'running', updated_at=100)
        waiting = sess('codex', 'waiting', 'waiting', updated_at=200)
        unknown = sess('claude', 'unknown', 'waiting')
        items = [older, waiting, unknown, recent]
        control = FleetControl(Fleet({'mock': SimpleNamespace(list=lambda limit: items)}))
        expected = ['recent', 'waiting', 'older', 'unknown']
        self.assertEqual([item.id for item in control.overview().sessions], expected)
        card = json.loads(cards.build_overview_card(Overview(sessions=items), settled=None))
        self.assertEqual([value['id'] for value in rows(card)], expected)
        self.assertEqual([item.id for item in control.search('任务')], expected)
        self.assertIn('等你', str(card))

    def test_legacy_more_paging_and_open_filter(self):
        self.bridge.chat_binds.bind('oc_0001abcdef', 'claude', 's058', 'SN·Claude·x')
        first = self.click(cards.fleet_value('more', 'claude'))
        self.assertEqual(rows(first)[0]['op'], 'go')
        self.assertEqual(rows(first)[1]['op'], 'send')
        self.bridge.fleet.last = Overview(sessions=list(reversed(self.items[12:])))
        for opened, total in ((False, 58), (True, 28)):
            card = first
            if opened:
                card = self.click(next(value for value in callbacks(first) if value.get('live') is True))
            result = []
            for page in range(20):
                result.extend(value['id'] for value in rows(card))
                forward = next((value for value in callbacks(card) if value.get('page') == page + 1), None)
                if not forward:
                    break
                following = self.click(forward)
                back = next(value for value in callbacks(following) if value.get('page') == page
                            and value.get('tool') == 'claude' and value.get('live') == opened)
                self.assertEqual(rows(self.click(back)), rows(card))
                card = following
            self.assertEqual(result, [f's{index:03}' for index in range(total, 0, -1)])

    def test_group_more_does_not_route_to_other_groups(self):
        self.bridge._chat_ids['group:oc_group'] = 'oc_group'
        card = self.click(cards.fleet_value('more', 'claude'), 'oc_group')
        self.assertTrue(rows(card))
        self.assertEqual({value['op'] for value in rows(card)}, {'open'})

    def test_filters_and_pages_cannot_cross_chats(self):
        first = self.click(cards.fleet_value('more', 'claude'))
        next_page = next(value for value in callbacks(first) if value.get('page') == 1)
        self.assertIsNone(self.bridge._fleet_expanded_card(self.bridge.fleet, 'other', next_page))
        for _ in range(17):
            self.bridge._remember_overview('oc_dm', self.view, [])
        self.assertIsNone(self.bridge._fleet_expanded_card(self.bridge.fleet, 'oc_dm', next_page))

    def test_equal_times_are_stable_and_missing_time_is_last(self):
        items = [sess(sid='z', updated_at=1), sess(sid='a', updated_at=1), sess(sid='unknown')]
        for source in (items, items[::-1]):
            self.assertEqual([item.id for item in cards.sort_for_overview(source)], ['a', 'z', 'unknown'])

    def test_empty_filter_can_be_cleared(self):
        card = json.loads(cards.build_overview_card(Overview(sessions=[sess()]), live=True))
        self.assertFalse(rows(card))
        self.assertTrue(any(value.get('live') is False for value in callbacks(card)))

    def test_codex_uses_latest_update_before_applying_limit(self):
        adapter = CodexAdapter(home=str(self.root))
        with sqlite3.connect(adapter.db_path) as db:
            db.execute('create table threads (id text, recency_at_ms integer, updated_at_ms integer, updated_at integer)')
            db.executemany('insert into threads values (?,?,?,?)', [
                ('new', 1700000000000, 1700000005000, 1700000005),
                ('old', 1700000001000, 1700000001000, 1700000001)])
        newest = adapter._query(limit=1)[0]
        self.assertEqual(newest['id'], 'new')
        self.assertEqual(adapter._session(newest, None).updated_at, 1700000005)

    def test_codex_history_budget_excludes_open_threads_and_subagents(self):
        adapter = CodexAdapter(home=str(self.root))
        with closing(sqlite3.connect(adapter.db_path)) as db, db:
            db.execute('create table threads (id text, updated_at integer, thread_source text)')
            db.executemany('insert into threads values (?,?,?)', [
                ('child', 1700000005, 'subagent'), ('open', 1700000004, 'user'),
                ('recent', 1700000003, 'user'), ('older', 1700000002, 'user'), ('busy', 1700000001, 'user')])
        state = {'open': ('app', (42,), 'idle'), 'busy': ('terminal', (43,), 'running'),
                 'pending': ('bridge', (44,), 'running'), 'child': ('app', (45,), 'running')}
        with patch.object(adapter, '_state', return_value=state):
            result = adapter.list(1)
        self.assertEqual([item.id for item in result], ['open', 'recent', 'busy', 'pending'])
        self.assertFalse(result[-1].can_send)

    def test_opencode_running_session_does_not_consume_history_budget(self):
        path = str(self.root / 'opencode.db')
        make_db(path, str(self.root))
        with closing(sqlite3.connect(path)) as db, db:
            db.executemany("insert into session_v2 values (?, null, 'old', ?, ?)",
                           [(SID + suffix, str(self.root), 1700000000000 + index)
                            for index, suffix in enumerate(('a', 'b'))])
        adapter = OpencodeAdapter(db_path=path)
        adapter.jobs.register(42, 'now', 'opencode', SID)
        self.assertEqual([item.id for item in adapter.list(1)], [SID, SID + 'b'])

    def test_opencode_older_running_task_survives_limit(self):
        path = str(self.root / 'opencode.db')
        make_db(path, str(self.root))
        with sqlite3.connect(path) as db:
            db.execute("insert into session_v2 values (?, null, 'new', ?, 1794958575017)",
                       (SID + 'a', str(self.root)))
        adapter = OpencodeAdapter(db_path=path)
        adapter.jobs.register(42, 'now', 'opencode', SID)
        result = adapter.list(1)
        self.assertEqual([item.id for item in result], [SID + 'a', SID])
        self.assertEqual(result[-1].status, 'running')

    def test_idle_claude_without_messages_uses_start_not_wake_touch(self):
        adapter = claude.ClaudeAdapter(home=str(self.root), procs=lambda: ProcTable())
        live = claude._iso_to_epoch('2026-12-15T01:00:00Z')
        touched = claude._iso_to_epoch('2026-12-16T01:00:00Z')
        holders = [dict(pid=42, owner='terminal', status='idle', raw='idle', entrypoint='cli',
                        rec=dict(startedAt=live * 1000, updatedAt=touched * 1000,
                                 statusUpdatedAt=touched * 1000))]
        with patch.object(adapter, '_jsonl_path', return_value=''), \
                patch.object(adapter, '_running_title', return_value='Running Claude'):
            session = adapter._running_session('session', holders, ProcTable())
        self.assertEqual(session.updated_at, live)

    def test_rejects_invalid_navigation(self):
        valid = dict(act='fleet', op='more', tool='claude', page=1, live=False, snapshot='12345678')
        self.assertIsNotNone(cards.resolve_fleet_click(valid, []))
        for change in (dict(page=-1), dict(page=True), dict(page=1.1), dict(page=10**9),
                       dict(tool='unknown'), dict(live='0'), dict(snapshot='../other'), dict(id='s123')):
            self.assertIsNone(cards.resolve_fleet_click({**valid, **change}, []))

    def test_claude_file_touch_is_not_activity(self):
        path = self.root / 'history.jsonl'
        path.write_text(json.dumps(dict(type='user', timestamp='2026-12-01T00:00:00Z',
                                        message=dict(content='hello'))) + '\n' +
                        json.dumps(dict(type='system', timestamp='2026-12-03T00:00:00Z')) + '\n')
        adapter = claude.ClaudeAdapter(home=str(self.root))
        activity = claude._iso_to_epoch('2026-12-01T00:00:00Z')
        with patch.object(adapter, '_jsonl_path', return_value=str(path)):
            holders = [dict(pid=42, owner='terminal', status='idle', raw='idle', entrypoint='cli',
                            rec=dict(updatedAt=activity + 300, statusUpdatedAt=activity + 300))]
            live = adapter._running_session('session', holders, ProcTable())
        history = adapter._history_session('session', str(path), activity + 900, None, None)
        self.assertEqual(live.updated_at, activity)
        self.assertEqual(history.updated_at, activity)

    def test_bulk_touch_does_not_displace_recent_claude_history(self):
        folder = self.root / 'projects' / 'project'
        folder.mkdir(parents=True)
        for index in range(15):
            path = folder / f'00000000-0000-0000-0000-{index:012}.jsonl'
            stamp = '2026-12-12T00:00:00Z' if index == 0 else '2026-12-01T00:00:00Z'
            path.write_text(json.dumps(dict(type='user', timestamp=stamp, message=dict(content='hello'))) + '\n')
            touched = claude._iso_to_epoch('2026-12-13T00:00:00Z') + index
            os.utime(path, (touched, touched))
        adapter = claude.ClaudeAdapter(home=str(self.root), app_root=str(self.root), bridge_home=str(self.root),
                                      procs=lambda: ProcTable())
        self.assertEqual([item.id for item in adapter.list(1)], ['00000000-0000-0000-0000-000000000000'])

    def test_failed_process_scan_keeps_history_without_send_permission(self):
        adapter = claude.ClaudeAdapter(home=str(self.root), app_root=str(self.root),
                                      procs=lambda: ProcTable(error='unavailable'))
        adapter._recent_jsonls = Mock(return_value=[(100, 'sid', 'file')])
        original = sess(sid='sid', can_send=True)
        adapter._history_session = Mock(return_value=original)
        result = adapter.list(30)
        self.assertEqual(len(result), 1)
        self.assertFalse(result[0].can_send)
        self.assertTrue(original.can_send)
