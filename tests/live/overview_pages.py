"""用本机真实扫描结果逐页核对总览。只读，不向飞书发消息，不打印会话内容。"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bridge.app import Bridge
from bridge.fleet import cards
from bridge.fleet.chatbind import ChatBinds
from bridge.fleet.control import build_default
from bridge.fleet.groupsetup import GroupSetup
from tests.test_session_recency import callbacks, rows


def check(bridge, view, tool, live, snapshot):
    expected = sorted((item for item in (view.running if live else view.sessions) if not tool or item.tool == tool),
                      key=lambda item: (-item.updated_at, item.tool, item.id))
    event = SimpleNamespace(context=SimpleNamespace(open_chat_id='oc_check'))
    action = dict(act='fleet', op='more', tool=tool, live=live, page=0, snapshot=snapshot)
    actual = []
    for page in range(len(expected) + 1):
        response = bridge._on_fleet_click(event, 'check', action)
        if not response.card or not cards._fits(json.dumps(response.card.data, ensure_ascii=False)):
            raise RuntimeError(f'{tool} 第 {page + 1} 页卡片为空或超限')
        card = response.card.data
        actual.extend((row['tool'], row['id']) for row in rows(card))
        action = next((value for value in callbacks(card) if value.get('page') == page + 1), None)
        if not action:
            break
    if action or actual != [item.key for item in expected] or len(actual) != len(set(actual)):
        raise RuntimeError(f'{tool} 翻页不完整、重复或次序错误')
    print(tool or '全部工具', '已打开' if live else '含历史', len(actual), '条', page + 1, '页 PASS')


def main():
    control = build_default(policy=lambda: None, bridge_home=str(Path.home() / '.claude-feishu-bridge'))
    view = control.overview()
    if view.notes or not {'claude', 'codex', 'opencode'}.issubset(view.ok_tools) or not view.sessions:
        raise RuntimeError('未完成三家扫描，请先检查运行环境')
    bridge = Bridge.__new__(Bridge)
    bridge.fleet = control
    bridge.chat_binds = ChatBinds(str(Path.home() / '.carher-feishu-agent/chat_binds.json'))
    bridge.group_client = GroupSetup
    bridge._chat_ids = {'dm:check': 'oc_check'}
    bridge.settings = SimpleNamespace(owner_open_ids={'check'})
    bridge._loop = None
    snapshot, state = bridge._remember_overview('oc_check', view, [])
    for tool in view.ok_tools:
        adapter = control.fleet.adapter(tool)
        opened = {item.key for item in adapter.running()}
        visible = {item.key for item in state[0].running if item.tool == tool}
        if adapter.last_error or opened != visible:
            raise RuntimeError(f'{tool} 独立扫描与总览不一致：漏 {len(opened-visible)}，多 {len(visible-opened)}，请排查或在会话稳定时重试')
        print(tool, '独立核对已打开', len(opened), '条 PASS')
    for tool in ['', *view.ok_tools]:
        for live in (False, True):
            check(bridge, state[0], tool, live, snapshot)


if __name__ == '__main__':
    main()
