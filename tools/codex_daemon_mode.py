"""让 Codex App 改连官方 app-server 守护进程（1.17.1），手机插话才插得进 App 开着的那一轮。

## 为什么要这么做

Codex App（ChatGPT.app 26.1120 起）默认自己起一个**私有**的 `codex app-server`（stdio），
会话的那一轮跑在它肚子里，外面谁都插不进；以前用来插话的跨窗口 ipc 通道也被去掉了。
App 留了一个官方开关：环境变量 `CODEX_APP_SERVER_USE_LOCAL_DAEMON=1` 时，它不再自己起，
而是连 `$CODEX_HOME/app-server-control/app-server-control.sock` 上的**守护进程**。
StarNexus 连同一个守护进程，就能用官方 `turn/steer` 插进 App 正在跑的那一轮。

## 这个脚本做什么

    python3 tools/codex_daemon_mode.py status    # 看现在是什么状态
    python3 tools/codex_daemon_mode.py enable    # 开：拉起守护进程 + 让 App 下次启动连它
    python3 tools/codex_daemon_mode.py disable   # 关：App 下次启动回到自己起私有进程

- `enable`：`codex app-server daemon bootstrap`（守护进程常驻）；`launchctl setenv` 让当前登录会话
  里新开的 App 读到开关；再装一个登录时自动 setenv 的 LaunchAgent，重启电脑后仍然有效。
- **不会**自己退出或重启 Codex App：App 里可能正有任务在跑。开完要人在空闲时退出再打开 App 一次，
  `status` 会提示「App 还没重开」。
- 回退：`disable` 去掉开关和 LaunchAgent。守护进程留着也无害（没人连就闲着）。
"""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys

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


def app_uses_daemon():
    """App 现在连的是不是守护进程：App 自己那个私有 app-server 还在 ⇒ 不是。"""
    rc, out, _ = _run(["ps", "-axo", "args="], timeout=10)
    private = [line for line in out.splitlines()
               if "ChatGPT.app/Contents/Resources/codex-cli/" in line and " app-server" in line
               and "--listen" not in line and " daemon" not in line]
    return not private


def status():
    rc, env, _ = _run(["launchctl", "getenv", ENV_KEY], timeout=10)
    daemon = daemon_version()
    info = {
        "开关(当前登录会话)": env.strip() == "1",
        "开关(开机自动)": os.path.exists(AGENT_PATH),
        "守护进程": daemon.get("status") or "没在跑",
        "守护进程版本": daemon.get("appServerVersion") or "",
        "App 已连守护进程": app_uses_daemon(),
    }
    if info["开关(当前登录会话)"] and not info["App 已连守护进程"]:
        info["提示"] = "开关已开，App 还没重开：空闲时退出再打开 Codex App 一次才生效"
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
    print(json.dumps(status(), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
