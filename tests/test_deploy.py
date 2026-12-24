"""1.15.0 部署（tools/deploy.py）+ 自升级（tools/selfupgrade.py），DP-01 ~ DP-16、UP-01 ~ UP-14。

用真的 git 仓库和真的文件系统（临时目录），只把 launchctl / 单元测试 / 飞书换成假的。
"""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


deploy = _load("deploy_under_test", "tools/deploy.py")
selfupgrade = _load("selfupgrade_under_test", "tools/selfupgrade.py")

GIT_ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL="/dev/null")


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def make_repo(path, marker="V1"):
    os.makedirs(os.path.join(path, "bridge"))
    os.makedirs(os.path.join(path, "tests"))
    os.makedirs(os.path.join(path, "installers"))
    os.makedirs(os.path.join(path, "docs"))
    with open(os.path.join(path, "bridge", "app.py"), "w") as fh:
        fh.write(marker)
    open(os.path.join(path, "tests", "__init__.py"), "w").close()
    with open(os.path.join(path, "installers", "launch-guard.sh"), "w") as fh:
        fh.write("#guard\n")
    with open(os.path.join(path, "docs", "big.md"), "w") as fh:
        fh.write("not shipped")
    subprocess.run(["git", "init", "-q", "-b", "main", path], check=True, env=GIT_ENV)
    git(path, "add", "-A")
    git(path, "commit", "-qm", "v1")
    return git(path, "rev-parse", "HEAD")


def commit_change(repo, marker, tag=""):
    with open(os.path.join(repo, "bridge", "app.py"), "w") as fh:
        fh.write(marker)
    git(repo, "commit", "-qam", marker)
    if tag:
        git(repo, "tag", tag)
    return git(repo, "rev-parse", "HEAD")


class FakeService:
    """假 launchctl + 假单元测试：重启时读 `bridge/app.py`（经过 current 链接）决定能不能起来。"""

    def __init__(self, home, *, tests_ok=True, bad_marker="", unstable_marker=""):
        self.home = home
        self.tests_ok = tests_ok
        self.bad_marker, self.unstable_marker = bad_marker, unstable_marker
        self.pid = 100
        self.clock = 1_800_000_000.0
        self.calls = []

    def code(self):
        with open(os.path.join(self.home, "bridge", "app.py")) as fh:
            return fh.read()

    def run(self, argv, cwd=None, env=None, capture_output=True, text=True, timeout=None):
        self.calls.append(list(argv))
        out = SimpleNamespace(returncode=0, stdout="", stderr="")
        if "unittest" in argv:
            self.test_env = env
            out.returncode = 0 if self.tests_ok else 1
            out.stderr = ("Task was destroyed\nRan 9 tests\n\nOK\nRuntimeWarning: noise" if self.tests_ok
                          else "FAILED (failures=2)")
            return out
        if argv[:2] == ["launchctl", "kickstart"]:
            self.pid += 1
            if self.code() != self.bad_marker:
                with open(os.path.join(self.home, "logs", "agent.log"), "a") as fh:
                    fh.write("2026-11-30 23:00:00 INFO 桥已启动。\nconnected to wss://x\n")
            return out
        if argv[:2] == ["launchctl", "print"]:
            alive = self.code() != self.unstable_marker
            out.stdout = f"\tstate = {'running' if alive else 'exited'}\n\tpid = {self.pid}\n"
            return out
        return subprocess.run(argv, cwd=cwd, env=dict(env or os.environ, **{k: v for k, v in GIT_ENV.items()
                                                                            if k.startswith("GIT_")}),
                              capture_output=True, text=True, timeout=timeout)

    def sleep(self, sec):
        self.clock += sec

    def now(self):
        return self.clock


class DeployBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "src")
        self.home = os.path.join(self.tmp, "home")
        self.c1 = make_repo(self.repo, "V1")
        git(self.repo, "tag", "1.0.0")
        for sub in ("logs", "venv/bin"):
            os.makedirs(os.path.join(self.home, sub))
        open(os.path.join(self.home, "logs", "agent.log"), "w").close()
        self.notes = []

    def make(self, **kw):
        svc = FakeService(self.home, **kw)
        dep = deploy.Deployer(self.home, run=svc.run, sleep=svc.sleep, now=svc.now, notify=self.notes.append,
                              repo_url=self.repo)
        dep.bot_name = lambda: "Her remote · Test"
        return svc, dep

    def adopt_v1(self, dep):
        """模拟老布局：运行目录里一个普通 bridge/ 目录 + 普通 launch-guard.sh，再迁移。"""
        shutil.copytree(os.path.join(self.repo, "bridge"), os.path.join(self.home, "bridge"))
        shutil.copy(os.path.join(self.repo, "installers", "launch-guard.sh"), os.path.join(self.home, "launch-guard.sh"))
        return dep.adopt("1.0.0-" + self.c1[:7], {"tag": "1.0.0", "commit": self.c1})

    def code(self):
        with open(os.path.join(self.home, "bridge", "app.py")) as fh:
            return fh.read()


class AdoptTest(DeployBase):
    def test_dp01_adopt_turns_dirs_into_links_without_changing_code(self):
        _, dep = self.make()
        self.adopt_v1(dep)
        self.assertTrue(os.path.islink(os.path.join(self.home, "bridge")))
        self.assertTrue(os.path.islink(os.path.join(self.home, "launch-guard.sh")))
        self.assertEqual(dep.current_release(), "1.0.0-" + self.c1[:7])
        self.assertEqual(self.code(), "V1")
        info = dep.release_info(dep.current_release())
        self.assertEqual((info["source"], info["commit"]), ("adopted", self.c1))
        rel = os.path.join(self.home, "releases", dep.current_release())
        self.assertTrue(os.path.isfile(os.path.join(rel, "tools", "deploy.py")))
        self.assertTrue(os.path.isfile(os.path.join(rel, "tools", "selfupgrade.py")))
        self.assertIn("已经迁移过", dep.adopt("x", {}))

    def test_dp02_deploy_refuses_before_adopt(self):
        _, dep = self.make()
        result = dep.deploy("local", "HEAD", repo=self.repo)
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("--adopt", result["detail"])


class LocalDeployTest(DeployBase):
    def test_dp03_local_commit_deploys_and_switches_current(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        c2 = commit_change(self.repo, "V2")
        result = dep.deploy("local", "HEAD", repo=self.repo, trigger="开发者测试")
        self.assertEqual(result["outcome"], "deployed")
        self.assertEqual(dep.current_release(), "dev-" + c2[:7])
        self.assertEqual(self.code(), "V2")
        info = dep.release_info(dep.current_release())
        self.assertEqual((info["source"], info["commit"], info["trigger"]), ("local", c2, "开发者测试"))
        self.assertEqual(dep.run_tests(os.path.join(self.home, "releases", dep.current_release())),
                         (True, "Ran 9 tests / OK"))

    def test_dp04_release_only_ships_runtime_files(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        commit_change(self.repo, "V2")
        dep.deploy("local", "HEAD", repo=self.repo)
        rel = os.path.join(self.home, "releases", dep.current_release())
        self.assertTrue(os.path.isfile(os.path.join(rel, "bridge", "app.py")))
        self.assertTrue(os.path.isfile(os.path.join(rel, "installers", "launch-guard.sh")))
        self.assertFalse(os.path.exists(os.path.join(rel, "docs")))
        self.assertFalse(os.path.exists(os.path.join(rel, ".git")))
        self.assertEqual(os.readlink(os.path.join(self.home, "launch-guard.sh")),
                         os.path.join("current", "installers", "launch-guard.sh"))

    def test_dp05_tagged_commit_named_by_tag(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        c2 = commit_change(self.repo, "V2", tag="1.1.0")
        dep.deploy("local", "HEAD", repo=self.repo)
        self.assertEqual(dep.current_release(), "1.1.0-" + c2[:7])

    def test_dp06_dirty_worktree_refused(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        with open(os.path.join(self.repo, "bridge", "app.py"), "w") as fh:
            fh.write("UNCOMMITTED")
        result = dep.deploy("local", "HEAD", repo=self.repo)
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("未提交", result["detail"])
        self.assertEqual(self.code(), "V1")
        self.assertFalse(any(c[:2] == ["launchctl", "kickstart"] for c in svc.calls))

    def test_dp07_tests_fail_keeps_current_and_discards_release(self):
        svc, dep = self.make(tests_ok=False)
        self.adopt_v1(dep)
        c2 = commit_change(self.repo, "V2")
        result = dep.deploy("local", "HEAD", repo=self.repo)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(self.code(), "V1")
        self.assertFalse(os.path.exists(os.path.join(self.home, "releases", "dev-" + c2[:7])))
        self.assertFalse(any(c[:2] == ["launchctl", "kickstart"] for c in svc.calls))

    def test_dp08_tests_run_without_inherited_hook_env(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        commit_change(self.repo, "V2")
        os.environ["CARHER_HOOK_FLAVOR"] = "codex"
        self.addCleanup(os.environ.pop, "CARHER_HOOK_FLAVOR", None)
        dep.deploy("local", "HEAD", repo=self.repo)
        self.assertNotIn("CARHER_HOOK_FLAVOR", svc.test_env)

    def test_dp09_not_starting_rolls_back_to_previous(self):
        svc, dep = self.make(bad_marker="V2")
        self.adopt_v1(dep)
        before = dep.current_release()
        commit_change(self.repo, "V2")
        result = dep.deploy("local", "HEAD", repo=self.repo)
        self.assertEqual(result["outcome"], "rolled_back")
        self.assertEqual(dep.current_release(), before)
        self.assertEqual(self.code(), "V1")
        self.assertIn("服务已恢复", result["detail"])

    def test_dp10_crash_after_start_rolls_back(self):
        svc, dep = self.make(unstable_marker="V2")
        self.adopt_v1(dep)
        commit_change(self.repo, "V2")
        self.assertEqual(dep.deploy("local", "HEAD", repo=self.repo)["outcome"], "rolled_back")
        self.assertEqual(self.code(), "V1")

    def test_dp11_keeps_only_last_n_releases(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        names = []
        for i in range(2, 7):
            commit_change(self.repo, f"V{i}")
            names.append(dep.deploy("local", "HEAD", repo=self.repo)["name"])
            svc.clock += 60
        left = sorted(os.listdir(os.path.join(self.home, "releases")))
        self.assertEqual(len(left), deploy.KEEP_RELEASES)
        self.assertEqual(set(left), set(names[-deploy.KEEP_RELEASES:]))
        self.assertEqual(dep.current_release(), names[-1])

    def test_dp12_same_release_is_unchanged_no_restart(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        commit_change(self.repo, "V2")
        dep.deploy("local", "HEAD", repo=self.repo)
        kicks = sum(c[:2] == ["launchctl", "kickstart"] for c in svc.calls)
        self.assertEqual(dep.deploy("local", "HEAD", repo=self.repo)["outcome"], "unchanged")
        self.assertEqual(sum(c[:2] == ["launchctl", "kickstart"] for c in svc.calls), kicks)

    def test_dp13_restart_clears_guard_crash_count(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        commit_change(self.repo, "V2")
        state = os.path.join(self.home, "crashloop.state")
        open(state, "w").write("streak=7\n")
        dep.deploy("local", "HEAD", repo=self.repo)
        self.assertFalse(os.path.exists(state))


class ManualRollbackTest(DeployBase):
    def test_dp18_manual_rollback_switches_to_previous_release(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        first = dep.current_release()
        svc.clock += 60
        commit_change(self.repo, "V2")
        dep.deploy("local", "HEAD", repo=self.repo)
        self.assertEqual(deploy.rollback(dep, "测试"), 0)
        self.assertEqual(dep.current_release(), first)
        self.assertEqual(self.code(), "V1")
        self.assertIn("回滚", self.notes[-1])


class GithubDeployTest(DeployBase):
    def test_dp14_github_tag_fetched_into_mirror(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        c2 = commit_change(self.repo, "V2", tag="1.1.0")
        result = dep.deploy("github", "1.1.0", trigger="定时")
        self.assertEqual(result["outcome"], "deployed")
        self.assertEqual(dep.current_release(), "1.1.0-" + c2[:7])
        self.assertEqual(dep.release_info(dep.current_release())["source"], "github")

    def test_dp15_github_requires_semver_tag(self):
        _, dep = self.make()
        self.adopt_v1(dep)
        self.assertIn("x.y.z", dep.deploy("github", "main")["detail"])


class NetRetryTest(DeployBase):
    def flaky(self, svc, failures, *, hang=False):
        real = svc.run
        left = {"n": failures}

        def run(argv, **kw):
            if argv[:1] == ["git"] and ("fetch" in argv or "ls-remote" in argv) and left["n"] > 0:
                left["n"] -= 1
                svc.calls.append(list(argv))
                if hang:
                    raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
                return SimpleNamespace(returncode=255, stdout="", stderr="port 443: Operation timed out")
            return real(argv, **kw)
        return run

    def test_dp19_github_fetch_retries_after_timeout(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        c2 = commit_change(self.repo, "V2", tag="1.1.0")
        dep.run = self.flaky(svc, 2, hang=True)
        result = dep.deploy("github", "1.1.0", trigger="定时")
        self.assertEqual(result["outcome"], "deployed")
        self.assertEqual(dep.current_release(), "1.1.0-" + c2[:7])
        self.assertEqual(sum(1 for c in svc.calls if "fetch" in c), 3)

    def test_dp20_github_fetch_gives_up_after_three_tries(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        commit_change(self.repo, "V2", tag="1.1.0")
        dep.run = self.flaky(svc, 9)
        result = dep.deploy("github", "1.1.0", trigger="定时")
        self.assertEqual(result["outcome"], "failed")
        self.assertIn("443", result["detail"])
        self.assertEqual(sum(1 for c in svc.calls if "fetch" in c), deploy.NET_TRIES)
        self.assertEqual(self.code(), "V1")


class NotifyTest(DeployBase):
    def test_dp16_message_names_bot_host_trigger_and_version(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        c2 = commit_change(self.repo, "V2", tag="1.1.0")
        dep.deploy("local", "HEAD", repo=self.repo, trigger="开发者 --now 立刻部署")
        text = self.notes[-1]
        self.assertIn("Her remote · Test", text)
        self.assertIn("1.1.0", text)
        self.assertIn(c2[:8], text)
        self.assertIn("开发者 --now 立刻部署", text)

    def test_dp17_notify_chats_come_from_config_not_code(self):
        with open(os.path.join(self.home, "config.toml"), "w") as fh:
            fh.write('[feishu]\napp_id = "cli_x"\napp_secret = "s"\nowner_open_ids = ["ou_o"]\n'
                     '[deploy]\nnotify_chats = ["oc_dev"]\n')
        dep = deploy.Deployer(self.home, run=lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr=""))
        posts = []

        def http_json(url, body, token=""):
            posts.append((url, body))
            return {"code": 0, "tenant_access_token": "t"} if "tenant" in url else {"code": 0}
        dep.http_json = http_json
        dep._notify_feishu("hi")
        self.assertEqual([b["receive_id"] for u, b in posts if "messages" in u], ["ou_o", "oc_dev"])
        self.assertFalse(hasattr(deploy, "DEV_CHAT"))


class UpgradeTest(DeployBase):
    def make_up(self, **kw):
        svc, dep = self.make(**kw)
        self.adopt_v1(dep)
        up = selfupgrade.Upgrader(self.home, self.repo, run=svc.run, sleep=svc.sleep, now=svc.now,
                                  deployer=dep)
        up.save({"installed": "1.0.0"})
        return svc, dep, up

    def test_up01_newest_semver_uses_peeled_commit(self):
        ls = "aaa\trefs/tags/1.0.0\nbbb\trefs/tags/1.0.0^{}\neee\trefs/tags/1.10.0\nf\trefs/tags/v2.0.0\n"
        self.assertEqual(selfupgrade.newest_tag(ls), ("1.10.0", "eee"))
        self.assertEqual(selfupgrade.newest_tag("x\trefs/heads/main\n"), ("", ""))
        self.assertGreater(selfupgrade.version("1.10.0"), selfupgrade.version("1.9.9"))

    def test_up02_noop_when_latest(self):
        svc, dep, up = self.make_up()
        self.assertEqual(up.tick(), "noop")

    def test_up03_new_tag_deploys_via_deployer(self):
        svc, dep, up = self.make_up()
        c2 = commit_change(self.repo, "V2", tag="1.1.0")
        self.assertEqual(up.tick(), "installed")
        self.assertEqual(dep.current_release(), "1.1.0-" + c2[:7])
        self.assertEqual((up.state()["installed"], up.state()["installed_sha"]), ("1.1.0", c2))
        self.assertIn("定时自升级", self.notes[-1])

    def test_up04_tests_fail_marks_bad(self):
        svc, dep, up = self.make_up(tests_ok=False)
        commit_change(self.repo, "V2", tag="1.1.0")
        self.assertEqual(up.tick(), "failed")
        self.assertIn("1.1.0", up.state()["bad"])
        self.assertEqual(up.tick(), "bad")
        self.assertEqual(self.code(), "V1")

    def test_up05_rollback_marks_bad(self):
        svc, dep, up = self.make_up(bad_marker="V2")
        commit_change(self.repo, "V2", tag="1.1.0")
        self.assertEqual(up.tick(), "rolled_back")
        self.assertIn("1.1.0", up.state()["bad"])
        self.assertEqual(up.state()["installed"], "1.0.0")

    def test_up06_fetch_failure_not_marked_bad(self):
        svc, dep, up = self.make_up()
        commit_change(self.repo, "V2", tag="1.1.0")
        up.check = lambda: ("1.2.0", "")
        self.assertEqual(up.tick(), "failed")
        self.assertNotIn("1.2.0", up.state().get("bad", {}))

    def test_up07_busy_waits_but_now_deploys(self):
        svc, dep, up = self.make_up()
        commit_change(self.repo, "V2", tag="1.1.0")
        with open(os.path.join(self.home, "inflight.json"), "w") as fh:
            json.dump({"dm:x": {}}, fh)
        self.assertEqual(up.tick(), "busy")
        self.assertEqual(self.code(), "V1")
        self.assertEqual(up.tick(now=True), "installed")
        self.assertEqual(self.code(), "V2")
        self.assertIn("--now", self.notes[-1])

    def test_up16_running_ceo_mission_counts_as_busy(self):
        """2026-12-06 真机：CEO 任务不在 inflight.json 里，自升级看不见它 ⇒ 重启打断了主人的任务。"""
        svc, dep, up = self.make_up()
        commit_change(self.repo, "V2", tag="1.1.0")
        with open(os.path.join(self.home, "ceo_missions.json"), "w") as fh:
            json.dump({"missions": [{"id": "m1", "state": "running", "goal": "汇总今天的更新"}]}, fh)
        self.assertEqual(up.tick(), "busy")
        self.assertIn("CEO", up.busy())
        self.assertEqual(self.code(), "V1")
        with open(os.path.join(self.home, "ceo_missions.json"), "w") as fh:
            json.dump({"missions": [{"id": "m1", "state": "done", "goal": "x"}]}, fh)
        self.assertEqual(up.busy(), "")

    def test_up15_ls_remote_retries_then_installs(self):
        svc, dep, up = self.make_up()
        c2 = commit_change(self.repo, "V2", tag="1.1.0")
        dep.run = NetRetryTest.flaky(self, svc, 1)
        self.assertEqual(up.tick(), "installed")
        self.assertEqual(dep.current_release(), "1.1.0-" + c2[:7])

    def test_up08_dry_run_does_nothing(self):
        svc, dep, up = self.make_up()
        commit_change(self.repo, "V2", tag="1.1.0")
        self.assertEqual(up.tick(dry_run=True), "would_install")
        self.assertEqual(self.code(), "V1")


class GuardTest(unittest.TestCase):
    def test_up13_guard_skips_report_with_local_deploy(self):
        with open(os.path.join(ROOT, "installers", "launch-guard.sh"), encoding="utf-8") as fh:
            text = fh.read()
        body = text[text.index("report_crashloop() {"):]
        self.assertLess(body.index('.local-deploy" ] && return 0'), body.index("curl "))

    def test_up14_update_word_reports_github_status(self):
        from bridge import app as app_mod

        self.assertIn("GitHub", app_mod._github_upgrade_status())


if __name__ == "__main__":
    unittest.main()


class DowngradeGuardTest(DeployBase):
    """2026-12-24 真机：从旧 main 拉的分支部署，把已上线的 2.3.0 退掉了 ⇒ 不包含正在跑的提交就不部署。"""

    def test_branch_missing_running_commit_is_refused(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        c2 = commit_change(self.repo, "V2")
        self.assertEqual(dep.deploy("local", c2, repo=self.repo)["outcome"], "deployed")
        git(self.repo, "checkout", "-q", "-b", "old", self.c1)      # 从 V2 之前拉的分支
        c3 = commit_change(self.repo, "V3-old-base")
        res = dep.deploy("local", c3, repo=self.repo)
        self.assertEqual(res["outcome"], "failed")
        self.assertIn("不包含正在跑的", res["detail"])
        self.assertEqual(self.code(), "V2")                      # 没被退掉
        res = dep.deploy("local", c3, repo=self.repo, allow_downgrade=True)
        self.assertEqual(res["outcome"], "deployed")
        self.assertEqual(self.code(), "V3-old-base")

    def test_descendant_deploys_normally(self):
        svc, dep = self.make()
        self.adopt_v1(dep)
        c2 = commit_change(self.repo, "V2")
        self.assertEqual(dep.deploy("local", c2, repo=self.repo)["outcome"], "deployed")
        c3 = commit_change(self.repo, "V3")
        self.assertEqual(dep.deploy("local", c3, repo=self.repo)["outcome"], "deployed")
        self.assertEqual(self.code(), "V3")


class CeoGuardTest(unittest.TestCase):
    """deploy.py --from local / github：有 CEO 任务没结束就不部署，除非 --interrupt-ceo。"""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)

    def write(self, states):
        with open(os.path.join(self.home, "ceo_missions.json"), "w") as fh:
            json.dump({"missions": [{"id": f"m{i}", "state": st, "goal": "目标" * 40} for i, st in enumerate(states)]}, fh)

    def test_ceo_active_lists_unfinished_only(self):
        self.write(["running", "done", "waiting_human", "interrupted", "planning", "cancelled"])
        self.assertEqual([m for m, _ in deploy.ceo_active(self.home)], ["m0", "m2", "m4"])
        self.assertTrue(all(len(g) <= 30 for _, g in deploy.ceo_active(self.home)))

    def test_missing_or_bad_file_is_not_active(self):
        self.assertEqual(deploy.ceo_active(self.home), [])
        with open(os.path.join(self.home, "ceo_missions.json"), "w") as fh:
            fh.write("{bad")
        self.assertEqual(deploy.ceo_active(self.home), [])

    def test_main_refuses_then_flag_overrides(self):
        from unittest import mock

        self.write(["running"])
        with mock.patch.object(deploy.Deployer, "deploy",
                               lambda self, *a, **k: {"outcome": "deployed"}) as _:
            self.assertEqual(deploy.main(["--home", self.home, "--from", "github", "9.9.9"]), 4)
            self.assertEqual(deploy.main(["--home", self.home, "--from", "github", "9.9.9", "--interrupt-ceo"]), 0)
        self.write(["done"])
        with mock.patch.object(deploy.Deployer, "deploy", lambda self, *a, **k: {"outcome": "deployed"}):
            self.assertEqual(deploy.main(["--home", self.home, "--from", "github", "9.9.9"]), 0)
