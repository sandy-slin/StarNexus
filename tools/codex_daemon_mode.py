"""检查 Codex 共享服务及指定会话的实际插话条件。

## 为什么要这么做

Codex App（ChatGPT.app 26.1120 起）默认自己起一个**私有**的 `codex app-server`（stdio），
会话的那一轮跑在它肚子里，外面谁都插不进；以前用来插话的跨窗口 ipc 通道也被去掉了。
环境变量和进程表都不能证明 App 正在使用共享服务。必须查询具体会话。

## 这个脚本做什么

    python3 tools/codex_daemon_mode.py status    # 看现在是什么状态
    python3 tools/codex_daemon_mode.py status <会话 UUID>
    python3 tools/codex_daemon_mode.py enable    # 开：拉起守护进程 + 让 App 下次启动连它
    python3 tools/codex_daemon_mode.py disable   # 关：App 下次启动回到自己起私有进程

- `enable`：`codex app-server daemon bootstrap`（守护进程常驻）；`launchctl setenv` 让当前登录会话
  里新开的 App 读到开关；再装一个登录时自动 setenv 的 LaunchAgent，重启电脑后仍然有效。
- 不退出或重启 Codex App，不加载或迁移会话。
- 回退：`disable` 去掉开关和 LaunchAgent。守护进程留着也无害（没人连就闲着）。
"""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
from contextlib import closing

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bridge.fleet import appsteer
from bridge.fleet.codex import CodexAdapter, is_thread_id

ENV_KEY = "CODEX_APP_SERVER_USE_LOCAL_DAEMON"
AGENT_LABEL = "com.starnexus.codex-daemon-mode"
AGENT_PATH = os.path.expanduser(f"~/Library/LaunchAgents/{AGENT_LABEL}.plist")
APP_CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"


def _run(argv, timeout=60):
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=os.path.expanduser("~"))
        return out.returncode, out.stdout, out.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def codex_bin():
    return APP_CODEX if os.path.exists(APP_CODEX) else "codex"


def daemon_version():
    rc, out, _ = _run([codex_bin(), "app-server", "daemon", "version"], timeout=10)
    if rc != 0:
        return {}
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {}


def status(thread_id=''):
    rc, env, _ = _run(["launchctl", "getenv", ENV_KEY], timeout=10)
    daemon = daemon_version()
    info = {
        "开关(当前登录会话)": env.strip() == "1",
        "开关(开机自动)": os.path.exists(AGENT_PATH),
        "守护进程": daemon.get("status") or "没在跑",
        "守护进程版本": daemon.get("appServerVersion") or "",
        '共享服务握手': False,
    }
    if thread_id:
        adapter = CodexAdapter()
        holder = adapter._state([thread_id]).get(thread_id)
        info['持有者'] = holder[0] if holder else 'unknown' if adapter.last_error else 'none'
        info['排队条数'] = adapter.pending_queued(thread_id)
    try:
        with closing(appsteer.connect()) as client:
            info['共享服务握手'] = True
            if not thread_id:
                info['提示'] = '仅确认服务在线。指定会话 UUID 才能检查该会话。'
                return info
            info['共享服务已加载目标'] = appsteer.loaded(client, thread_id)
            if info['共享服务已加载目标']:
                active = appsteer.running_turn(client, thread_id)
                info['提示'] = '已找到可尝试插话的轮次' if active else '当前没有可插话的轮次'
            elif info['持有者'] != 'none':
                info['提示'] = '目标不在共享服务中。不要抢锁或重启；当前端结束并释放后再切换。'
            else:
                info['提示'] = '未加载。需要多端协作时，可在本机用 codex resume --remote unix:// <会话 UUID> 打开。'
    except (OSError, ValueError):
        info['提示'] = '共享服务不可达或无法核实目标；不能确认插话能力。'
    return info


def enable():
    rc, out, err = _run([codex_bin(), "app-server", "daemon", "bootstrap"], timeout=90)
    if rc != 0:
        print("守护进程拉不起来：", (err or out)[-300:])
        return 1
    _run(["launchctl", "setenv", ENV_KEY, "1"], timeout=10)
    os.makedirs(os.path.dirname(AGENT_PATH), exist_ok=True)
    with open(AGENT_PATH, "wb") as fh:
        plistlib.dump({
            "Label": AGENT_LABEL,
            "ProgramArguments": ["/bin/launchctl", "setenv", ENV_KEY, "1"],
            "RunAtLoad": True,
        }, fh)
    uid = os.getuid()
    _run(["launchctl", "bootout", f"gui/{uid}", AGENT_PATH], timeout=10)
    _run(["launchctl", "bootstrap", f"gui/{uid}", AGENT_PATH], timeout=10)
    print(json.dumps(status(), ensure_ascii=False, indent=1))
    return 0


def disable():
    uid = os.getuid()
    _run(["launchctl", "unsetenv", ENV_KEY], timeout=10)
    if os.path.exists(AGENT_PATH):
        _run(["launchctl", "bootout", f"gui/{uid}", AGENT_PATH], timeout=10)
        os.unlink(AGENT_PATH)
    print(json.dumps(status(), ensure_ascii=False, indent=1))
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "enable":
        return enable()
    if cmd == "disable":
        return disable()
    thread_id = argv[2].lower() if len(argv) > 2 else ''
    if cmd != 'status' or len(argv) > 3 or (thread_id and not is_thread_id(thread_id)):
        print('用法：status [会话 UUID] | enable | disable')
        return 2
    print(json.dumps(status(thread_id), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
