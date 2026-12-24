"""StarNexus 部署（1.15.0）：把某个**已提交**的版本装进运行目录，切过去，起不来就切回来。

运行目录（`~/.carher-feishu-agent`）只放配置、状态、日志、venv 和发布版本，不放源码仓库：

    releases/<x.y.z|dev>-<提交前 7 位>/   每个版本一个目录，部署后不再改
        bridge/                           git archive 导出的 bridge/
        launch-guard.sh                   同一提交的 installers/launch-guard.sh
        selfupgrade.py, deploy.py         同一提交的 tools/（定时任务从 current/ 调）
        RELEASE.json                      tag / commit / 来源 / 部署时间 / 触发者
    current -> releases/<当前>            唯一表示「正在跑哪个版本」的地方
    bridge  -> current/bridge             launchd 照旧在运行目录里 `python -m bridge.app`
    launch-guard.sh -> current/launch-guard.sh

来源：
    --from local <ref>    开发仓库（或 worktree）里的提交；有未提交的改动且 ref 是 HEAD ⇒ 拒绝
    --from github <tag>   GitHub 上的 x.y.z 标签（定时自升级走这条）

流程（任一步失败 ⇒ current 不动，或切回原来那个）：
    导出 → 用服务 venv 在新目录跑单元测试 → 切 current → 重启服务
    → 90 秒内看到「桥已启动」+ 长连接 connected、进程号换新 → 3 分钟内不退不重启
    → 不满足就切回上一个版本、重启、确认旧版本起来。保留最近 KEEP_RELEASES 个版本。

通知：私聊主人（+ 配置里的 dev 群），写明哪个 Bot（飞书里读应用名）、哪台机器、谁触发、哪个版本。
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import tomllib
import urllib.error
import urllib.request
from typing import Callable, Optional

APP_HOME = os.path.expanduser("~/.carher-feishu-agent")
REPO_URL = "git@github.com:sandy-slin/StarNexus.git"
LABEL = "com.carher.feishu-agent"
TAG_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# 多账号（1.17.0）：别的账号的运行目录 = `<主目录>-<名字>`，launchd 标签 = `<主标签>.<名字>`
INSTANCE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
START_WAIT_SEC = 90
STABLE_SEC = 180
KEEP_RELEASES = 3
NET_TRIES = 3
NET_TIMEOUT_SEC = 90
NET_BACKOFF_SEC = 10
# 只导出跑起来和验证需要的：bridge/ 代码、tests/（部署前在新目录里跑）、启动守卫、部署/升级脚本。
EXPORT_PATHS = ("bridge", "tests", "installers/launch-guard.sh", "tools/deploy.py", "tools/selfupgrade.py")
SSH = ("ssh -o ConnectTimeout=20 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 "
       "-o ControlMaster=no -o ControlPath=none -o BatchMode=yes")


def log(msg: str) -> None:
    print(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} [deploy] {msg}", flush=True)


def version(tag: str) -> Optional[tuple]:
    hit = TAG_RE.match(tag or "")
    return tuple(int(x) for x in hit.groups()) if hit else None


class DeployError(Exception):
    """部署没进行下去（current 没动过）。"""


class Deployer:
    def __init__(self, home: str = APP_HOME, *, run: Callable = subprocess.run, sleep: Callable = time.sleep,
                 now: Callable = time.time, notify: Optional[Callable] = None, label: str = LABEL,
                 repo_url: str = REPO_URL, start_wait: int = START_WAIT_SEC, stable: int = STABLE_SEC,
                 keep: int = KEEP_RELEASES, parent: Optional["Deployer"] = None) -> None:
        self.home = home
        self.parent = parent
        self.run = run
        self.sleep = sleep
        self.now = now
        self.label = label
        self.repo_url = repo_url
        self.start_wait, self.stable, self.keep = start_wait, stable, keep
        self.notify = notify or self._notify_feishu
        self.releases = os.path.join(home, "releases")
        self.current = os.path.join(home, "current")
        # 副实例共用主实例的 venv（副实例目录里不放 venv）
        self.python = os.path.join((parent.home if parent else home), "venv", "bin", "python")
        self.log_path = os.path.join(home, "logs", "agent.log")
        self.work = os.path.join(home, "upgrade")

    # ---------- 小工具 ----------

    def sh(self, argv: list, *, cwd: str = "", timeout: float = 600, env: Optional[dict] = None,
           unset: tuple = ()):
        merged = dict(os.environ, GIT_SSH_COMMAND=os.environ.get("GIT_SSH_COMMAND") or SSH, **(env or {}))
        for key in unset:
            merged.pop(key, None)
        return self.run(argv, cwd=cwd or None, env=merged, capture_output=True, text=True, timeout=timeout)

    def net(self, argv: list, *, timeout: float = NET_TIMEOUT_SEC, tries: int = NET_TRIES):
        """访问 GitHub 的 git 命令：每次有硬超时，失败或卡住就等一会儿重试，最多 tries 次。"""
        res = None
        for attempt in range(1, tries + 1):
            try:
                res = self.sh(argv, timeout=timeout)
            except subprocess.TimeoutExpired:
                res = subprocess.CompletedProcess(argv, 124, "", f"超过 {int(timeout)} 秒没响应")
            if res.returncode == 0:
                return res
            if attempt < tries:
                print(f"[deploy] 网络命令第 {attempt} 次失败，{NET_BACKOFF_SEC}s 后重试：{(res.stderr or '').strip()[:120]}",
                      file=sys.stderr, flush=True)
                self.sleep(NET_BACKOFF_SEC)
        return res

    def git(self, repo: str, *args: str, timeout: float = 120):
        return self.sh(["git", "-C", repo, *args], timeout=timeout)

    def current_release(self) -> str:
        """current 指向的版本目录名；还没迁移（没有 current）⇒ ""。"""
        try:
            return os.path.basename(os.readlink(self.current).rstrip("/"))
        except OSError:
            return ""

    def release_info(self, name: str) -> dict:
        try:
            with open(os.path.join(self.releases, name, "RELEASE.json"), encoding="utf-8") as fh:
                got = json.load(fh)
            return got if isinstance(got, dict) else {}
        except (OSError, ValueError):
            return {}

    def service_print(self) -> str:
        res = self.sh(["launchctl", "print", f"gui/{os.getuid()}/{self.label}"], timeout=20)
        return res.stdout or "" if res.returncode == 0 else ""

    def service_pid(self) -> str:
        hit = re.search(r"^\s*pid = (\d+)", self.service_print(), re.M)
        return hit.group(1) if hit else ""

    def service_running(self) -> bool:
        return re.search(r"^\s*state = running", self.service_print(), re.M) is not None

    def restart(self) -> None:
        """先清掉启动守卫的「连续崩溃」计数：不然守卫会先睡一段才拉起，90 秒的确认会落空。"""
        try:
            os.remove(os.path.join(self.home, "crashloop.state"))
        except OSError:
            pass
        self.sh(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{self.label}"], timeout=60)

    def log_size(self) -> int:
        try:
            return os.path.getsize(self.log_path)
        except OSError:
            return 0

    def log_since(self, offset: int) -> str:
        try:
            with open(self.log_path, "rb") as fh:
                fh.seek(offset)
                return fh.read().decode("utf-8", "replace")
        except OSError:
            return ""

    # ---------- 1. 取代码 ----------

    def resolve(self, source: str, ref: str, repo: str) -> tuple:
        """→ (git 仓库路径, 完整提交, tag 或 "")。local：开发仓库；github：在 upgrade/mirror 里 fetch 标签。"""
        if source == "local":
            if not ref or ref == "HEAD":
                dirty = self.git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip()
                if dirty:
                    raise DeployError("开发仓库有未提交的改动，只能部署已提交的版本（先 commit）")
                ref = "HEAD"
            res = self.git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
            if res.returncode != 0:
                raise DeployError(f"开发仓库里找不到 {ref}")
            commit = res.stdout.strip()
            tags = [t for t in self.git(repo, "tag", "--points-at", commit).stdout.split() if version(t)]
            return repo, commit, (max(tags, key=version) if tags else "")
        if source == "github":
            if version(ref) is None:
                raise DeployError("GitHub 来源只认 x.y.z 标签")
            mirror = os.path.join(self.work, "mirror.git")
            if not os.path.isdir(mirror):
                os.makedirs(self.work, exist_ok=True)
                res = self.sh(["git", "init", "-q", "--bare", mirror], timeout=30)
                if res.returncode != 0:
                    raise DeployError("建本地镜像失败")
            res = self.net(["git", "-C", mirror, "fetch", "-q", "--depth", "1", self.repo_url,
                            f"+refs/tags/{ref}:refs/tags/{ref}"], timeout=300)
            if res.returncode != 0:
                raise DeployError("从 GitHub 取标签失败：" + (res.stderr or "").strip()[:200])
            commit = self.git(mirror, "rev-parse", f"refs/tags/{ref}^{{commit}}").stdout.strip()
            if not commit:
                raise DeployError(f"标签 {ref} 取下来了但解析不出提交")
            return mirror, commit, ref
        raise DeployError(f"不认识的来源 {source}")

    def export(self, repo: str, commit: str, name: str, meta: dict) -> str:
        """git archive 导出到 releases/<name>.tmp，补上 RELEASE.json，原子改名成 releases/<name>。"""
        final = os.path.join(self.releases, name)
        if os.path.isdir(final):
            return final
        os.makedirs(self.releases, exist_ok=True)
        tmp = final + ".tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        src = tmp + "/src"
        os.makedirs(src)
        archive = tmp + "/src.tar"
        listed = set(self.git(repo, "ls-tree", "--name-only", "-r", commit, timeout=60).stdout.split())
        paths = [p for p in EXPORT_PATHS if p in listed or any(f.startswith(p + "/") for f in listed)]
        res = self.git(repo, "archive", "--format=tar", "-o", archive, commit, *paths, timeout=120)
        if res.returncode != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            raise DeployError("git archive 导出失败：" + (res.stderr or "").strip()[:200])
        with tarfile.open(archive) as tar:
            tar.extractall(src, filter="data")
        os.remove(archive)
        if not os.path.isdir(os.path.join(src, "bridge")):
            shutil.rmtree(tmp, ignore_errors=True)
            raise DeployError("导出的代码里没有 bridge/")
        with open(os.path.join(src, "RELEASE.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=2)
        os.rename(src, final + ".staged")
        shutil.rmtree(tmp, ignore_errors=True)
        os.rename(final + ".staged", final)
        return final

    # ---------- 2. 测试 ----------

    def run_tests(self, release_dir: str) -> tuple:
        res = self.sh([self.python, "-m", "unittest", "discover", "-s", "tests", "-t", "."], cwd=release_dir,
                      timeout=900, unset=("CARHER_HOOK_FLAVOR", "CARHER_APPROVAL_DIR"))
        lines = (res.stderr or "").strip().splitlines()
        summary = [s for s in lines if s.startswith(("Ran ", "OK", "FAILED"))] or lines[-2:]
        return res.returncode == 0, " / ".join(summary)

    # ---------- 3. 切换 ----------

    def point_to(self, name: str) -> None:
        """current → releases/<name>，bridge / launch-guard.sh → current/…；每一个都原子替换。"""
        self._swap_link(self.current, os.path.join("releases", name))
        self._swap_link(os.path.join(self.home, "bridge"), os.path.join("current", "bridge"))
        self._swap_link(os.path.join(self.home, "launch-guard.sh"), os.path.join("current", "installers", "launch-guard.sh"))

    def _swap_link(self, path: str, target: str) -> None:
        if os.path.islink(path) and os.readlink(path) == target:
            return
        if os.path.exists(path) and not os.path.islink(path):
            raise DeployError(f"{path} 还是普通目录/文件，先跑 --adopt 迁移")
        tmp = f"{path}.new-link"
        try:
            os.remove(tmp)
        except OSError:
            pass
        os.symlink(target, tmp)
        os.replace(tmp, path)

    # ---------- 4. 确认 ----------

    def verify(self, offset: int, before_pid: str, quick: bool = False) -> tuple:
        end = self.now() + self.start_wait
        started = connected = False
        while self.now() < end:
            text = self.log_since(offset)
            started = started or "桥已启动" in text
            connected = connected or "connected to wss://" in text
            if started and connected:
                break
            self.sleep(3)
        if not (started and connected):
            return False, f"{self.start_wait} 秒内没看到服务启动并连上飞书"
        if quick:
            return True, ""
        pid = self.service_pid()
        if not pid or pid == before_pid:
            return False, "服务进程没有换成新的"
        end = self.now() + self.stable
        while self.now() < end:
            self.sleep(10)
            if not self.service_running() or self.service_pid() != pid:
                return False, f"启动后 {self.stable // 60} 分钟内服务退出或重启了"
        if self.log_since(offset).count("桥已启动") > 1:
            return False, "启动后又重启过"
        return True, ""

    # ---------- 主流程 ----------

    def behind_current(self, repo_dir: str, commit: str, previous: str) -> str:
        """要部署的提交不包含正在跑的那个提交 ⇒ 返回说明（部署会把已上线的功能退掉）；包含 / 判断不了 ⇒ ""。

        🔴 2026-12-24 真机：别人发了 2.3.0（正在跑），我从 2.3.0 之前的 main 拉的分支部署候选，
        2.3.0 的功能被退掉约 4 分半。回滚（--rollback）和明确要降级（--allow-downgrade）不走这道检查。
        """
        cur = str(self.release_info(previous).get("commit") or "") if previous else ""
        if not cur or not commit or cur == commit:
            return ""
        res = subprocess.run(["git", "-C", repo_dir, "merge-base", "--is-ancestor", cur, commit],
                             capture_output=True, text=True)
        if res.returncode == 1:
            return (f"要部署的 {commit[:7]} 不包含正在跑的 {previous}（{cur[:7]}）：部署会把已上线的功能退掉。"
                    "先把最新 main 合进来再部署；确实要降级加 --allow-downgrade")
        return ""  # 0 = 包含；其他 = 仓库里没有那个提交等，判断不了就不拦

    def deploy(self, source: str, ref: str, *, repo: str = "", trigger: str = "",
               allow_downgrade: bool = False) -> dict:
        """→ {outcome: deployed|unchanged|failed|rolled_back, name, tag, commit, detail}。"""
        trigger = trigger or f"人工（{os.environ.get('USER', '?')}）"
        result = {"outcome": "failed", "name": "", "tag": "", "commit": "", "detail": "", "trigger": trigger}
        try:
            repo_dir, commit, tag = self.resolve(source, ref, repo)
        except DeployError as exc:
            result["detail"] = str(exc)
            return self._finish(result, notify=True)
        name = f"{tag or 'dev'}-{commit[:7]}"
        result.update(name=name, tag=tag, commit=commit)
        previous = self.current_release()
        if not previous:
            result["detail"] = "运行目录还没迁移成 releases/ + current，先跑 --adopt"
            return self._finish(result, notify=True)
        if not allow_downgrade:
            why = self.behind_current(repo_dir, commit, previous)
            if why:
                result["detail"] = why
                log(why)
                return self._finish(result, notify=False)
        if previous == name:
            result.update(outcome="unchanged", detail="current 已经是这个版本")
            self._finish(result)
            # 主账号已经是这个版本，副账号可能还落后（比如刚加的账号）⇒ 照样跟上
            self.deploy_siblings(result, repo_dir, source, ref,
                                 {"tag": tag, "commit": commit, "source": source, "ref": ref or "HEAD",
                                  "repo": repo_dir if source == "local" else self.repo_url})
            return result
        meta = {"name": name, "tag": tag, "commit": commit, "source": source,
                "ref": ref or "HEAD", "repo": repo_dir if source == "local" else self.repo_url,
                "deployed_at": datetime.datetime.fromtimestamp(self.now()).isoformat(timespec="seconds"),
                "trigger": trigger, "host": socket.gethostname()}
        log(f"部署 {name}（{source}:{ref or 'HEAD'}，{trigger}）：导出")
        try:
            target = self.export(repo_dir, commit, name, meta)
        except DeployError as exc:
            result["detail"] = str(exc)
            return self._finish(result, notify=True)
        log("跑单元测试")
        ok, summary = self.run_tests(target)
        if not ok:
            result["detail"] = "单元测试没过：" + summary
            self._discard(name)
            return self._finish(result, notify=True)
        log("单元测试通过：" + summary)
        before_pid, offset = self.service_pid(), self.log_size()
        self.point_to(name)
        self.restart()
        good, why = self.verify(offset, before_pid)
        if not good:
            log(f"新版本没起来（{why}），切回 {previous}")
            self.point_to(previous)
            mark = self.log_size()
            self.restart()
            back, _ = self.verify(mark, "", quick=True)
            result.update(outcome="rolled_back", detail=f"{why}；已切回 {previous}"
                          + ("，服务已恢复" if back else "，⚠️ 旧版本也没起来，需要人工处理"))
            self._discard(name)
            return self._finish(result, notify=True)
        self.prune()
        result.update(outcome="deployed", detail=f"上一个版本 {previous}")
        self._finish(result, notify=True)
        self.deploy_siblings(result, repo_dir, source, ref, meta)
        return result

    # ---------- 多账号（1.17.0）----------

    def siblings(self) -> list:
        """同一台机器上别的账号的运行目录：`<home>-<名字>/`，里面有 config.toml 和 current 链接。

        只有一个账号 ⇒ 没有这样的目录 ⇒ 返回 []，部署流程和以前完全一样。
        """
        if self.parent:
            return []  # 自己就是副实例：不再往下找
        base = self.home.rstrip(os.sep)
        out = []
        for path in sorted(glob.glob(base + "-*")):
            name = os.path.basename(path)[len(os.path.basename(base)) + 1:]
            if (INSTANCE_RE.match(name) and os.path.isfile(os.path.join(path, "config.toml"))
                    and os.path.islink(os.path.join(path, "current"))):
                out.append((name, path))
        return out

    def sibling(self, name: str, path: str) -> "Deployer":
        return Deployer(path, run=self.run, sleep=self.sleep, now=self.now, label=f"{self.label}.{name}",
                        repo_url=self.repo_url, start_wait=self.start_wait, stable=self.stable, keep=self.keep,
                        parent=self, notify=None if self.notify == self._notify_feishu else self.notify)

    def deploy_siblings(self, result: dict, repo_dir: str, source: str, ref: str, meta: dict) -> None:
        """主账号这个版本测试过、起来了 ⇒ 同一个提交装到别的账号（不再跑一遍测试）。"""
        if result["outcome"] not in ("deployed", "unchanged"):
            return
        for name, path in self.siblings():
            dep = self.sibling(name, path)
            log(f"同一版本装到账号 {name}（{path}）")
            got = dep.install(repo_dir, result["commit"], result["tag"], source, ref,
                              dict(meta, trigger=f"{result['trigger']}（跟随主账号）"), tests=False)
            result.setdefault("instances", {})[name] = got["outcome"]

    def install(self, repo_dir: str, commit: str, tag: str, source: str, ref: str, meta: dict,
                tests: bool = True) -> dict:
        """导出 → (测试) → 切 current → 重启 → 确认；不行就切回。给副实例用（主实例走 deploy）。"""
        name = f"{tag or 'dev'}-{commit[:7]}"
        result = {"outcome": "failed", "name": name, "tag": tag, "commit": commit, "detail": "",
                  "trigger": meta.get("trigger", "")}
        previous = self.current_release()
        if not previous:
            result["detail"] = "运行目录还没迁移成 releases/ + current"
            return self._finish(result, notify=True)
        if previous == name:
            result.update(outcome="unchanged", detail="current 已经是这个版本")
            return self._finish(result)
        meta = dict(meta, name=name, host=socket.gethostname(),
                    deployed_at=datetime.datetime.fromtimestamp(self.now()).isoformat(timespec="seconds"))
        try:
            target = self.export(repo_dir, commit, name, meta)
        except DeployError as exc:
            result["detail"] = str(exc)
            return self._finish(result, notify=True)
        if tests:
            ok, summary = self.run_tests(target)
            if not ok:
                result["detail"] = "单元测试没过：" + summary
                self._discard(name)
                return self._finish(result, notify=True)
        before_pid, offset = self.service_pid(), self.log_size()
        self.point_to(name)
        self.restart()
        good, why = self.verify(offset, before_pid)
        if not good:
            self.point_to(previous)
            mark = self.log_size()
            self.restart()
            back, _ = self.verify(mark, "", quick=True)
            result.update(outcome="rolled_back", detail=f"{why}；已切回 {previous}"
                          + ("，服务已恢复" if back else "，⚠️ 旧版本也没起来，需要人工处理"))
            self._discard(name)
            return self._finish(result, notify=True)
        self.prune()
        result.update(outcome="deployed", detail=f"上一个版本 {previous}")
        return self._finish(result, notify=True)

    def _discard(self, name: str) -> None:
        if self.current_release() != name:
            shutil.rmtree(os.path.join(self.releases, name), ignore_errors=True)

    def prune(self) -> None:
        """保留最近 keep 个（按部署时间）；current 永远保留。"""
        cur = self.current_release()
        names = [n for n in os.listdir(self.releases)
                 if os.path.isdir(os.path.join(self.releases, n)) and not n.endswith((".tmp", ".staged"))]
        names.sort(key=lambda n: (self.release_info(n).get("deployed_at", ""), n))
        keep = set(names[-self.keep:]) | {cur}
        for name in names:
            if name not in keep:
                shutil.rmtree(os.path.join(self.releases, name), ignore_errors=True)

    def _finish(self, result: dict, notify: bool = False) -> dict:
        log(f"结果 {result['outcome']}：{result['name'] or '-'} {result['detail']}")
        if notify:
            self.notify(self.message(result))
        return result

    def message(self, result: dict) -> str:
        bot = self.bot_name()
        who = f"{bot}（{socket.gethostname()}）" if bot else socket.gethostname()
        label = result["tag"] or result["name"] or "新版本"
        sha = (result["commit"] or "")[:8]
        head = {"deployed": f"✅ {who} 已部署 StarNexus {label}（{sha}）：单元测试通过，服务启动并连上飞书，"
                            f"{self.stable // 60} 分钟内稳定",
                "rolled_back": f"❌ {who} 部署 StarNexus {label}（{sha}）失败，已自动回滚",
                "failed": f"❌ {who} 部署 StarNexus {label} 没进行（运行中的版本没动）"}[result["outcome"]]
        return f"{head}。\n触发：{result['trigger']}\n详情：{result['detail']}"

    # ---------- 迁移 ----------

    def adopt(self, name: str, meta: dict) -> str:
        """把现有的普通 `bridge/` 目录原样登记成 releases/<name>，换成链接。服务不重启（代码一字未变）。"""
        bridge = os.path.join(self.home, "bridge")
        if os.path.islink(bridge):
            return f"已经迁移过：current → {self.current_release()}"
        target = os.path.join(self.releases, name)
        if os.path.exists(target):
            raise DeployError(f"{target} 已存在")
        os.makedirs(target)
        shutil.copytree(bridge, os.path.join(target, "bridge"), symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        guard = os.path.join(self.home, "launch-guard.sh")
        os.makedirs(os.path.join(target, "installers"))
        shutil.copy2(os.path.realpath(guard), os.path.join(target, "installers", "launch-guard.sh"))
        here = os.path.dirname(os.path.abspath(__file__))
        os.makedirs(os.path.join(target, "tools"))
        for script in ("deploy.py", "selfupgrade.py"):
            shutil.copy2(os.path.join(here, script), os.path.join(target, "tools", script))
        meta = dict(meta, name=name, source="adopted",
                    deployed_at=datetime.datetime.fromtimestamp(self.now()).isoformat(timespec="seconds"))
        with open(os.path.join(target, "RELEASE.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=2)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.now()))
        os.rename(bridge, f"{bridge}.pre-adopt-{stamp}")
        os.rename(guard, f"{guard}.pre-adopt-{stamp}")
        self._swap_link(self.current, os.path.join("releases", name))
        self._swap_link(bridge, os.path.join("current", "bridge"))
        self._swap_link(guard, os.path.join("current", "installers", "launch-guard.sh"))
        return f"已登记 {name}，current → releases/{name}"

    # ---------- 通知 ----------

    def http_json(self, url: str, body: Optional[dict], token: str = "") -> dict:
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read() or b"{}")
            except ValueError:
                return {"code": exc.code, "msg": "HTTP error"}
        except (OSError, ValueError) as exc:
            return {"code": -1, "msg": type(exc).__name__}

    def config(self) -> dict:
        """[feishu] 凭据 + 主人；[deploy] notify_chats（这台 Bot 的通知群，按 Bot 配，不写死在代码里）。"""
        try:
            with open(os.path.join(self.home, "config.toml"), "rb") as fh:
                cfg = tomllib.load(fh)
        except (OSError, ValueError):
            cfg = {}
        sec = cfg.get("feishu") if isinstance(cfg.get("feishu"), dict) else cfg
        dep = cfg.get("deploy") if isinstance(cfg.get("deploy"), dict) else {}
        return {"app_id": sec.get("app_id", ""), "app_secret": sec.get("app_secret", ""),
                "owners": list(sec.get("owner_open_ids") or []),
                "chats": [c for c in (dep.get("notify_chats") or []) if isinstance(c, str)]}

    def token(self, cfg: dict) -> str:
        if not (cfg["app_id"] and cfg["app_secret"]):
            return ""
        got = self.http_json("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                             {"app_id": cfg["app_id"], "app_secret": cfg["app_secret"]})
        return got.get("tenant_access_token", "")

    def bot_name(self) -> str:
        """这台的 Bot 名字从飞书读（应用名），不写死；读不到 ⇒ ""（消息里只写机器名）。"""
        cfg = self.config()
        token = self.token(cfg)
        if not token:
            return ""
        got = self.http_json("https://open.feishu.cn/open-apis/bot/v3/info", None, token)
        return str((got.get("bot") or {}).get("app_name") or "")

    def _notify_feishu(self, text: str) -> None:
        cfg = self.config()
        token = self.token(cfg)
        content = json.dumps({"text": text}, ensure_ascii=False)
        targets = [("open_id", o) for o in cfg["owners"]] + [("chat_id", c) for c in cfg["chats"]]
        for kind, rid in targets:
            ok = False
            if token:
                got = self.http_json(f"https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type={kind}",
                                     {"receive_id": rid, "msg_type": "text", "content": content}, token)
                ok = got.get("code") == 0
                if not ok:
                    log(f"飞书通知：机器人发 {kind} 失败 code={got.get('code')} msg={got.get('msg')}")
            if not ok and kind == "chat_id":
                ok = self._notify_as_user(rid, text)
            log(f"飞书通知：{'私聊主人' if kind == 'open_id' else '通知群'} {'已发' if ok else '未发出'}")

    def _notify_as_user(self, chat_id: str, text: str) -> bool:
        lark = shutil.which("lark-cli")
        if not lark:
            return False
        try:
            res = self.sh([lark, "im", "+messages-send", "--chat-id", chat_id, "--as", "user", "--text", text],
                          timeout=60)
        except (OSError, subprocess.SubprocessError):
            return False
        return res.returncode == 0


def status(dep: Deployer) -> str:
    cur = dep.current_release()
    if not cur:
        return "运行目录还没迁移（没有 current 链接）"
    lines = [f"current → releases/{cur}"]
    for name in sorted(os.listdir(dep.releases)):
        info = dep.release_info(name)
        mark = "*" if name == cur else " "
        lines.append(f" {mark} {name:24} {info.get('source', '?'):8} {info.get('deployed_at', '')} {info.get('trigger', '')}")
    for name, path in dep.siblings():
        sib = dep.sibling(name, path)
        state = "running" if sib.service_running() else "not running"
        lines.append(f"账号 {name}：current → releases/{sib.current_release() or '?'}（{state}）")
    return "\n".join(lines)


CEO_ACTIVE = ("planning", "running", "waiting_human")


def ceo_active(home: str) -> list:
    """还没结束的 CEO 任务 → [(任务 id, 目标前 30 字)]。

    🔴 2026-12-06 真机：主人 22:44 下的 CEO 任务正在跑，22:45 部署开发版重启服务把它打断了，
    主人随后的补充被当成新任务。CEO 任务在后台线程里跑，**不在 inflight.json 里**，所以原来的
    「忙不忙」判断看不见它。部署（含 --from local）和自升级都要先看这里。
    """
    try:
        with open(os.path.join(home, "ceo_missions.json"), encoding="utf-8") as fh:
            missions = json.load(fh).get("missions") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [(str(m.get("id", "")), " ".join(str(m.get("goal", "")).split())[:30])
            for m in missions if isinstance(m, dict) and m.get("state") in CEO_ACTIVE]


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="StarNexus 部署：releases/ + current 链接，起不来自动回滚")
    ap.add_argument("--from", dest="source", choices=("local", "github"), help="代码来源")
    ap.add_argument("ref", nargs="?", default="", help="local：提交/分支/标签（默认 HEAD）；github：x.y.z 标签")
    ap.add_argument("--repo", default=os.getcwd(), help="local 来源的开发仓库（默认当前目录）")
    ap.add_argument("--trigger", default="", help="写进通知和 RELEASE.json 的触发者")
    ap.add_argument("--status", action="store_true", help="看看现在跑哪个版本、留着哪些版本")
    ap.add_argument("--rollback", action="store_true", help="切回上一个保留的版本")
    ap.add_argument("--adopt", default="", metavar="NAME", help="一次性迁移：把现有 bridge/ 登记成 releases/NAME")
    ap.add_argument("--home", default=APP_HOME, help=argparse.SUPPRESS)
    ap.add_argument("--allow-downgrade", action="store_true",
                    help="要部署的提交不包含正在跑的版本也照样部署（会退掉已上线的功能）")
    ap.add_argument("--interrupt-ceo", action="store_true",
                    help="有 CEO 任务在跑也照样部署（会把它打断成「被重启打断」，要发 /ceo 继续）")
    args = ap.parse_args(argv)
    dep = Deployer(args.home)
    if args.status:
        print(status(dep))
        return 0
    os.makedirs(dep.work, exist_ok=True)
    with open(os.path.join(dep.work, "lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("另一次部署/升级还在跑，这次不做")
            return 3
        if args.adopt:
            print(dep.adopt(args.adopt, {"trigger": args.trigger or "迁移"}))
            return 0
        if args.rollback:
            return rollback(dep, args.trigger)
        if not args.source:
            ap.error("需要 --from local|github，或 --status / --rollback / --adopt")
        active = ceo_active(dep.home)
        if active and not args.interrupt_ceo:
            log("有 CEO 任务还没结束，这次不部署（重启会打断它）："
                + "；".join(f"{mid} {goal}" for mid, goal in active)
                + "。等它交付，或确认要打断就加 --interrupt-ceo")
            return 4
        if active:
            log("加了 --interrupt-ceo：照样部署，会打断 " + "、".join(mid for mid, _ in active))
        repo = os.path.abspath(args.repo) if args.source == "local" else ""
        if args.source == "local":
            top = subprocess.run(["git", "-C", repo, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
            if top.returncode != 0:
                log(f"{repo} 不是 git 仓库")
                return 2
            repo = top.stdout.strip()
        result = dep.deploy(args.source, args.ref, repo=repo, trigger=args.trigger,
                            allow_downgrade=args.allow_downgrade)
    return 0 if result["outcome"] in ("deployed", "unchanged") else 1


def rollback(dep: Deployer, trigger: str) -> int:
    cur = dep.current_release()
    names = sorted((n for n in os.listdir(dep.releases) if n != cur and os.path.isdir(os.path.join(dep.releases, n))),
                   key=lambda n: dep.release_info(n).get("deployed_at", ""))
    if not names:
        log("没有可以切回的版本")
        return 1
    target = names[-1]
    before, offset = dep.service_pid(), dep.log_size()
    dep.point_to(target)
    dep.restart()
    ok, why = dep.verify(offset, before, quick=True)
    dep.notify(f"↩️ {dep.bot_name() or socket.gethostname()} 手动回滚 StarNexus：{cur} → {target}"
               f"（{'服务已起来' if ok else why}）\n触发：{trigger or os.environ.get('USER', '?')}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
