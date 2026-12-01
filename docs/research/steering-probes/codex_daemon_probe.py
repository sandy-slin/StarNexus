"""跨客户端插话探针（1.17.1）：守护进程上 A 开一轮，B（就是 StarNexus）插话。

这就是手机插话的真实形态：Codex App（或别的客户端）开着这一轮，StarNexus 从外面插一句。
codex 升级后先跑它：

    ~/.carher-feishu-agent/venv/bin/python docs/research/steering-probes/codex_daemon_probe.py

通过条件（三条都要满足才打印 PASS，否则退出码 1）：
1. `turn/steer` 返回的 turnId 和 A 开的那一轮相同；
2. rollout 里出现我们这句的 user 回显；
3. 这一轮最后一句是 STEER-OK（模型确实在同一轮里改口了）。

守护进程没在跑会先拉起来（`codex app-server daemon start`）。探针会话跑完就归档，不留在侧栏。
"""
import glob
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

from bridge.fleet import appsteer  # noqa: E402

MARK = "STEER-OK"


def connect(name):
    client = appsteer._Client(appsteer.socket_path(), 60)
    client.request("initialize", {"clientInfo": {"name": name, "title": name, "version": "0"}})
    client.notify("initialized", {})
    return client


def rollout(tid):
    hits = glob.glob(os.path.expanduser(f"~/.codex/sessions/**/*{tid}.jsonl"), recursive=True)
    return hits[0] if hits else ""


def main():
    if not appsteer.ensure_daemon():
        print("FAIL 守护进程起不来")
        return 1
    work = tempfile.mkdtemp(prefix="sn-steer-")
    owner = connect("sn-probe-owner")
    tid = owner.request("thread/start", {"cwd": work})["result"]["thread"]["id"]
    turn = owner.request("turn/start", {"threadId": tid, "input": [{"type": "text", "text":
        "用 shell 依次执行 15 次 `sleep 1 && echo $i`，每次单独一条命令，做完回复 DONE-ORIG。"}]})
    turn_id = turn["result"]["turn"]["id"]
    time.sleep(8)
    got = appsteer.steer(tid, f"改主意了：立即停止剩下的命令，只回复 {MARK}", allow_start=False)
    print("steer", got)
    final = ""
    for _ in range(90):
        time.sleep(1)
        path = rollout(tid)
        if not path:
            continue
        for line in open(path, encoding="utf-8"):
            obj = json.loads(line)
            pay = obj.get("payload") or {}
            if pay.get("type") == "task_complete" and pay.get("turn_id") == turn_id:
                final = str(pay.get("last_agent_message") or "")
        if final:
            break
    echoed = MARK in open(rollout(tid), encoding="utf-8").read() if rollout(tid) else False
    owner.request("thread/archive", {"threadId": tid})
    owner.close()
    ok = got.ok and got.turn_id == turn_id and echoed and MARK in final
    print("turn 同一轮:", got.turn_id == turn_id, "回显:", echoed, "最后一句:", final[:60])
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
