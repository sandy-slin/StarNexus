"""StarNexus 从 GitHub 自升级：只认 `x.y.z` 标签。由 launchd 每 6 小时在服务外面跑一次。

1.15.0 起只负责「要不要升」，真正的部署交给 `tools/deploy.py`（releases/ + current 链接，
测试不过不切、起不来自动切回；见 docs/selfupgrade.md、docs/dev-release.md）：

1. `git ls-remote --tags` 取最新 `x.y.z` 标签；不比本机已装的新 / 是坏版本 ⇒ 结束。
2. 服务正在干活（`inflight.json` 非空，或最近 3 分钟有会话活动）⇒ 下一次再来。
   `--now` 跳过这一条：开发时要部署就立刻停服部署（起不来仍自动回滚）。
3. `Deployer.deploy("github", tag)`：导出 → 测试 → 切 current → 重启 → 确认；不行就切回。
4. 测试没过 / 起不来 ⇒ 记坏版本，这个标签不再自动重试；取代码失败 ⇒ 不记坏版本，下一拍再试。

状态文件 `~/.carher-feishu-agent/upgrade/state.json`：{installed, installed_sha, bad: {tag: 原因}, history: [...]}。
定时任务直接跑 `~/.carher-feishu-agent/current/tools/selfupgrade.py`：脚本跟着版本走，不用手动复制。
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from typing import Callable, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("starnexus_deploy", os.path.join(HERE, "deploy.py"))
deploy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deploy)

APP_HOME = deploy.APP_HOME
REPO_URL = deploy.REPO_URL
BUSY_RECENT_SEC = 180
version = deploy.version


def log(msg: str) -> None:
    print(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} [selfupgrade] {msg}", flush=True)


def newest_tag(lines: str) -> tuple:
    """`git ls-remote --tags` 的输出 → (最新标签, 它指向的提交)。没有合规标签 ⇒ ("", "")。"""
    tags: dict = {}
    for line in lines.splitlines():
        parts = line.split()
        if len(parts) != 2 or not parts[1].startswith("refs/tags/"):
            continue
        name = parts[1][len("refs/tags/"):]
        peeled = name.endswith("^{}")
        name = name[:-3] if peeled else name
        if version(name) is None:
            continue
        if peeled or name not in tags:
            tags[name] = parts[0]
    if not tags:
        return "", ""
    best = max(tags, key=version)
    return best, tags[best]


class Upgrader:
    def __init__(self, home: str = APP_HOME, repo: str = REPO_URL, *, run: Callable = subprocess.run,
                 sleep: Callable = time.sleep, now: Callable = time.time, notify: Optional[Callable] = None,
                 deployer: Optional[object] = None) -> None:
        self.home = home
        self.repo = repo
        self.run = run
        self.now = now
        self.work = os.path.join(home, "upgrade")
        self.state_path = os.path.join(self.work, "state.json")
        self.log_path = os.path.join(home, "logs", "agent.log")
        self.deployer = deployer or deploy.Deployer(home, run=run, sleep=sleep, now=now, notify=notify,
                                                    repo_url=repo)

    # ---------- 状态 ----------

    def state(self) -> dict:
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                got = json.load(fh)
            return got if isinstance(got, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, state: dict) -> None:
        os.makedirs(self.work, exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.state_path)

    def record(self, state: dict, tag: str, outcome: str, detail: str = "") -> None:
        hist = list(state.get("history") or [])[-19:]
        hist.append({"tag": tag, "outcome": outcome, "detail": detail[:300],
                     "at": datetime.datetime.now().isoformat(timespec="seconds")})
        state["history"] = hist
        self.save(state)

    # ---------- 忙不忙 ----------

    def log_since(self, offset: int) -> str:
        try:
            with open(self.log_path, "rb") as fh:
                fh.seek(offset)
                return fh.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def busy(self) -> str:
        """服务在干活 ⇒ 返回原因；空闲 ⇒ ""。"""
        # CEO 任务在后台线程跑，不在 inflight.json 里（2026-12-06 真机打断过主人的任务）
        active = deploy.ceo_active(self.home)
        if active:
            return "有 CEO 任务还没结束（" + "、".join(mid for mid, _ in active) + "）"
        try:
            with open(os.path.join(self.home, "inflight.json"), encoding="utf-8") as fh:
                if json.load(fh):
                    return "有一轮正在跑（inflight.json 非空）"
        except (OSError, ValueError):
            pass
        try:
            size = os.path.getsize(self.log_path)
        except OSError:
            size = 0
        tail = self.log_since(max(size - 200_000, 0))
        cutoff = datetime.datetime.fromtimestamp(self.now() - BUSY_RECENT_SEC)
        for line in reversed(tail.splitlines()):
            hit = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", line)
            if not hit:
                continue
            at = datetime.datetime.strptime(hit.group(1), "%Y-%m-%d %H:%M:%S")
            if at < cutoff:
                break
            if re.search(r"收到消息|发出 tool=|新建会话 发出|会话转发|正在跑|对话模式 发出", line):
                return "最近 3 分钟有会话活动"
        return ""

    # ---------- 主流程 ----------

    def check(self) -> tuple:
        res = self.deployer.net(["git", "ls-remote", "--tags", self.repo], timeout=60)
        if res.returncode != 0:
            raise RuntimeError("连不上 GitHub：" + (res.stderr or "").strip()[:200])
        return newest_tag(res.stdout)

    def tick(self, force_tag: str = "", dry_run: bool = False, now: bool = False) -> str:
        """跑一次。返回一个词：noop / busy / bad / installed / rolled_back / failed / would_install。

        `now=True`（命令行 `--now`）：立刻停服部署，不等空闲（主人 2026-11-21 定的规则）。
        跳过的只有「让着人用」这一条 —— 测试、起不来自动切回全都照跑。
        """
        state = self.state()
        tag, _sha = (force_tag, "") if force_tag else self.check()
        installed = state.get("installed", "")
        if not tag:
            log("GitHub 上没有 x.y.z 标签")
            return "noop"
        if not force_tag and installed and version(installed) and version(tag) <= version(installed):
            log(f"已是最新：本机 {installed}，GitHub 最新 {tag}")
            return "noop"
        if tag in (state.get("bad") or {}) and not force_tag:
            log(f"{tag} 之前装失败过（{state['bad'][tag]}），等更新的标签")
            return "bad"
        if dry_run:
            log(f"发现新版本 {tag}（本机 {installed or '未记录'}）")
            return "would_install"
        why = "" if now else self.busy()
        if why:
            log(f"{tag} 待安装，但{why}，下一次再来")
            return "busy"
        trigger = "开发者 --now 立刻部署" if now else ("人工指定 --tag" if force_tag else "定时自升级（每 6 小时）")
        if now:
            busy_now = self.busy()
            log(f"{tag} 立刻部署（--now）" + (f"：{busy_now}，照样停服" if busy_now else ""))
        result = self.deployer.deploy("github", tag, trigger=trigger)
        outcome = result["outcome"]
        if outcome in ("deployed", "unchanged"):
            state["installed"] = tag
            state["installed_sha"] = result["commit"]
            (state.get("bad") or {}).pop(tag, None)
            self.record(state, tag, "installed", result["commit"][:12])
            log(f"{tag} 安装完成")
            return "installed"
        retryable = outcome == "failed" and not result["detail"].startswith("单元测试没过")
        if not retryable:
            state.setdefault("bad", {})[tag] = result["detail"][:200]
        self.record(state, tag, outcome, result["detail"])
        log(f"{tag} 安装失败：{result['detail']}" + ("（下一次再试）" if retryable else "（记为坏版本）"))
        return outcome


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只看有没有新标签")
    ap.add_argument("--tag", default="", help="指定装某个标签（人工；绕过坏版本记录）")
    ap.add_argument("--mark-installed", default="", help="把当前运行的版本记为这个标签")
    ap.add_argument("--now", action="store_true",
                    help="立刻停服部署，不等空闲（开发时用；测试和起不来回滚照跑）")
    args = ap.parse_args()
    up = Upgrader()
    if args.mark_installed:
        if version(args.mark_installed) is None:
            log("标签格式必须是 x.y.z")
            return 2
        state = up.state()
        state["installed"] = args.mark_installed
        up.record(state, args.mark_installed, "marked", "人工登记当前运行版本")
        log(f"已登记本机版本 {args.mark_installed}")
        return 0
    os.makedirs(up.work, exist_ok=True)
    with open(os.path.join(up.work, "lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("上一次升级/部署还在跑，这次跳过")
            return 0
        try:
            outcome = up.tick(force_tag=args.tag, dry_run=args.dry_run, now=args.now)
        except Exception as exc:  # noqa: BLE001
            log(f"这一次没跑成：{exc}")
            return 1
    return 0 if outcome in ("noop", "busy", "bad", "installed", "would_install") else 1


if __name__ == "__main__":
    sys.exit(main())
