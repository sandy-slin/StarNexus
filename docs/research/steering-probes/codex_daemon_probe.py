"""跨客户端插话探针：独立进程结束后，A 在共享服务续接，B 连续插话。

只证明共享服务上的双客户端协作，不能证明桌面 App 使用了共享服务。
codex 升级后先跑它：

    ~/.carher-feishu-agent/venv/bin/python docs/research/steering-probes/codex_daemon_probe.py

通过条件（三条都要满足才打印 PASS，否则退出码 1）：
1. 首轮释放后续接原 ID，两次 turn/steer 返回 A 的同轮编号；
2. 该轮的 user 回显按顺序各出现一次，队列无残留；
3. 最终回答包含上轮随机标记，证明改向和上下文保留。

守护进程未运行时退出。仅操作本次创建的探针会话，完成后归档。
"""
import glob
import json
import os
import secrets
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

from bridge.fleet import appsteer  # noqa: E402
from bridge.fleet.codex import CodexAdapter, STEER_OK

MARK = "STEER-OK"


def connect(name):
    client = appsteer._Client(appsteer.socket_path(), 60)
    client.request("initialize", {"clientInfo": {"name": name, "title": name, "version": "0"}})
    client.notify("initialized", {})
    return client


def rollout(tid):
    hits = glob.glob(os.path.expanduser(f"~/.codex/sessions/**/*{tid}.jsonl"), recursive=True)
    return hits[0] if hits else ""


def evidence(path, turn_id):
    active = ''
    echoes = []
    final = ''
    with open(path, encoding='utf-8') as stream:
        for line in stream:
            record = json.loads(line)
            payload = record.get('payload') or {}
            if record['type'] == 'event_msg' and payload.get('type') == 'task_started':
                active = payload['turn_id']
            if active != turn_id:
                continue
            if record['type'] == 'response_item' and payload.get('role') == 'user':
                for part in payload.get('content', []):
                    echoes.extend(token for token in ('SN-CHANGE-A', 'SN-CHANGE-B') if token in part.get('text', ''))
            if payload.get('type') == 'task_complete' and payload.get('turn_id') == turn_id:
                final = payload.get('last_agent_message') or ''
                break
    return echoes, final


def main():
    if not appsteer.ensure_daemon(allow_start=False):
        print("FAIL 共享服务未运行")
        return 1
    work = tempfile.mkdtemp(prefix="sn-steer-")
    adapter = CodexAdapter()
    nonce = secrets.token_hex(4)
    seed = adapter.start(work, f'记住校验词 {nonce}，不要运行工具，只回复 READY。',
                         timeout=120, mode='readonly', on_ready=lambda sid: None)
    tid = seed.session_id
    if not seed.ok or not tid or adapter._state([tid]) or adapter.last_error or adapter.pending_queued(tid) != 0:
        print('FAIL 首轮未完成、写锁未释放或队列未清空')
        return 1
    owner = connect("sn-probe-owner")
    resumed = owner.request('thread/resume', {'threadId': tid, 'cwd': work, 'sandbox': 'read-only'})
    if (resumed.get('result') or {}).get('thread', {}).get('id') != tid:
        owner.close()
        print('FAIL 未能续接原会话')
        return 1
    turn = owner.request("turn/start", {"threadId": tid, "input": [{"type": "text", "text":
        "用 shell 依次执行 15 次 `sleep 1 && echo $i`，每次单独一条命令，做完回复 DONE-ORIG。"}]})
    turn_id = turn["result"]["turn"]["id"]
    try:
        time.sleep(5)
        if not appsteer.loaded(owner, tid) or appsteer.running_turn(owner, tid) != turn_id:
            print('FAIL 探针轮次不可见')
            return 1
        if not adapter._state([tid]).get(tid):
            print('FAIL 没检测到共享会话持有者')
            return 1
        accepted = Event()
        def receipt(note):
            if note == STEER_OK:
                accepted.set()

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(adapter.relay, tid, 'SN-CHANGE-A：继续等待下一条修正，最后回复改为 A。',
                                timeout=150, poll=0.25, on_delivery=receipt)
            if not accepted.wait(10):
                print('FAIL 第一条手机补充未收到同轮回执')
                return 1
            first_elapsed = time.monotonic() - started
            second = adapter.steer(tid, f'SN-CHANGE-B：停止剩下的命令，只回复 {MARK}-加上第一轮的校验词，不要空格。')
            print('两句回执耗时（秒）', round(first_elapsed, 2), round(time.monotonic()-started-first_elapsed, 2))
            reply = first.result()
        echoes, final = evidence(rollout(tid), turn_id)
        changed = final.strip() == reply.text.strip() == f'{MARK}-{nonce}'
        ok = (second.ok and reply.ok and echoes == ['SN-CHANGE-A', 'SN-CHANGE-B']
              and changed and adapter.pending_queued(tid) == 0)
        print('同轮回显', echoes, '上下文与最终改向', changed, '耗时（秒）', round(time.monotonic()-started, 2))
    finally:
        if not appsteer.running_turn(owner, tid):
            owner.request('thread/archive', {'threadId': tid})
        owner.close()
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
