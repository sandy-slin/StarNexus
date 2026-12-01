"""1.17.0 多账号：一台机器跑两个飞书应用，看同一批会话。MA-01 ~ MA-12。

重点是「只有一个账号时什么都不变」（MA-01 ~ MA-05）。
"""

import os
import shutil
import tempfile
import threading
import unittest
from types import SimpleNamespace

from tests import helpers  # noqa: F401
from tests.test_deploy import FakeService, commit_change, deploy, git, make_repo

from bridge import app as app_mod
from bridge.fleet.control import WHY_OTHER_INSTANCE_BUSY, FleetControl, SessionFileLocks
from bridge.fleet.model import ActionResult
from bridge.osenv import instance_lock_path


def write_config(path, extra=""):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write('[feishu]\napp_id = "cli_x"\napp_secret = "s"\nowner_open_ids = ["ou_a"]\n'
                 '[agent]\nworkspaces = ["/tmp"]\n' + extra)


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = os.path.join(self.tmp, "config.toml")

    def test_ma01_single_account_config_is_unchanged(self):
        write_config(self.cfg)
        s = app_mod.Settings.load(self.cfg)
        self.assertEqual((s.instance, s.multi), ("", False))
        self.assertIsNone(instance_lock_path(self.cfg, s.instance))  # ⇒ 老锁路径
        self.assertEqual(app_mod.bridge_claude_dir(s.instance), os.path.expanduser("~/.claude-feishu-bridge"))

    def test_ma02_primary_in_multi_mode_keeps_old_paths(self):
        write_config(self.cfg, "[instance]\n")
        s = app_mod.Settings.load(self.cfg)
        self.assertEqual((s.instance, s.multi), ("", True))
        self.assertIsNone(instance_lock_path(self.cfg, s.instance))
        self.assertEqual(app_mod.bridge_claude_dir(s.instance), os.path.expanduser("~/.claude-feishu-bridge"))

    def test_ma03_named_instance_gets_own_lock_and_claude_dir(self):
        write_config(self.cfg, '[instance]\nname = "air"\n')
        s = app_mod.Settings.load(self.cfg)
        self.assertEqual((s.instance, s.multi), ("air", True))
        self.assertEqual(instance_lock_path(self.cfg, "air"), os.path.join(self.tmp, "bridge.lock"))
        self.assertEqual(app_mod.bridge_claude_dir("air"), os.path.expanduser("~/.claude-feishu-bridge-air"))

    def test_ma04_bad_instance_name_refuses_to_start(self):
        write_config(self.cfg, '[instance]\nname = "../x"\n')
        with self.assertRaises(app_mod.PolicyError):
            app_mod.Settings.load(self.cfg)


class _Adapter:
    def __init__(self):
        self.calls = []
        self.gate = threading.Event()
        self.entered = threading.Event()

    def send(self, sid, text, **kw):
        self.calls.append(text)
        self.entered.set()
        self.gate.wait(5)
        return ActionResult(True, "ok", sid)


def _control(adapter, lock_dir):
    fleet = SimpleNamespace(adapter=lambda tool: adapter)
    control = FleetControl(fleet, session_locks=SessionFileLocks(lock_dir))
    control._cwd_of = lambda tool, sid: ""
    return control


class SessionLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_ma05_single_account_takes_no_file_lock(self):
        adapter = _Adapter()
        adapter.gate.set()
        control = FleetControl(SimpleNamespace(adapter=lambda tool: adapter))
        control._cwd_of = lambda tool, sid: ""
        self.assertTrue(control.send("codex", "t1", "hi", policy=None).ok)
        self.assertEqual(SessionFileLocks("").acquire("codex", "t1").__class__.__name__, "_NoLock")

    def test_ma06_two_instances_cannot_send_to_same_session_at_once(self):
        lock_dir = os.path.join(self.tmp, "locks")
        first, second = _Adapter(), _Adapter()
        second.gate.set()
        a, b = _control(first, lock_dir), _control(second, lock_dir)
        out = {}
        worker = threading.Thread(target=lambda: out.setdefault("a", a.send("codex", "t1", "one")))
        worker.start()
        self.assertTrue(first.entered.wait(5))
        got = b.send("codex", "t1", "two")
        self.assertFalse(got.ok)
        self.assertEqual(got.text, WHY_OTHER_INSTANCE_BUSY)
        self.assertEqual(second.calls, [])
        self.assertTrue(b.send("codex", "t2", "other session").ok)  # 别的会话不受影响
        first.gate.set()
        worker.join(5)
        self.assertTrue(out["a"].ok)
        self.assertTrue(b.send("codex", "t1", "three").ok)  # 第一个发完 ⇒ 锁放了

    def test_ma07_lock_released_when_send_raises(self):
        class Boom:
            def send(self, sid, text, **kw):
                raise RuntimeError("x")

        lock_dir = os.path.join(self.tmp, "locks")
        control = _control(Boom(), lock_dir)
        self.assertFalse(control.send("codex", "t1", "hi").ok)
        self.assertIsNotNone(SessionFileLocks(lock_dir).acquire("codex", "t1"))


class WriteGuardTest(unittest.TestCase):
    def test_ma08_other_instance_homes_are_not_writable(self):
        from bridge import approval

        ns = {}  # 钩子脚本本身（线上同一份），和 test_permissions 一样跑
        exec(compile(approval.HOOK_SOURCE.replace('if __name__ == "__main__":', "if False:"), "hook", "exec"), ns)
        _write_inside = ns["_write_inside"]
        home = os.path.expanduser("~")
        ws = [home]
        self.assertFalse(_write_inside(os.path.join(home, ".carher-feishu-agent", "config.toml"), ws, home))
        self.assertFalse(_write_inside(os.path.join(home, ".carher-feishu-agent-air", "config.toml"), ws, home))
        self.assertFalse(_write_inside(os.path.join(home, ".claude-feishu-bridge-air", "settings.json"), ws, home))
        self.assertTrue(_write_inside(os.path.join(home, "work", "x.txt"), ws, home))


class MultiService(FakeService):
    """按 launchd 标签分家的假服务：主标签 → 主目录，`<主标签>.<名字>` → 副目录。"""

    def __init__(self, homes, **kw):
        super().__init__(homes[deploy.LABEL], **kw)
        self.homes = homes
        self.pids = {label: 100 for label in homes}
        self.kicked = []

    def _home_of(self, argv):
        target = argv[-1]
        label = target.rsplit("/", 1)[-1]
        return label, self.homes.get(label, self.home)

    def run(self, argv, cwd=None, env=None, capture_output=True, text=True, timeout=None):
        if argv[:2] == ["launchctl", "kickstart"]:
            label, home = self._home_of(argv)
            self.kicked.append(label)
            self.pids[label] += 1
            with open(os.path.join(home, "logs", "agent.log"), "a") as fh:
                fh.write("2026-12-01 09:00:00 INFO 桥已启动。\nconnected to wss://x\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[:2] == ["launchctl", "print"]:
            label, _ = self._home_of(argv)
            return SimpleNamespace(returncode=0, stdout=f"\tstate = running\n\tpid = {self.pids[label]}\n", stderr="")
        return super().run(argv, cwd=cwd, env=env, capture_output=capture_output, text=text, timeout=timeout)


class SiblingDeployTest(unittest.TestCase):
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

    def _adopt(self, dep, home):
        shutil.copytree(os.path.join(self.repo, "bridge"), os.path.join(home, "bridge"))
        shutil.copy(os.path.join(self.repo, "installers", "launch-guard.sh"), os.path.join(home, "launch-guard.sh"))
        dep.adopt("1.0.0-" + self.c1[:7], {"tag": "1.0.0", "commit": self.c1})

    def _sibling_home(self, name="air"):
        path = self.home + "-" + name
        os.makedirs(os.path.join(path, "logs"))
        open(os.path.join(path, "logs", "agent.log"), "w").close()
        write_config(os.path.join(path, "config.toml"), f'[instance]\nname = "{name}"\n')
        return path

    def _make(self, homes):
        svc = MultiService(homes)
        dep = deploy.Deployer(self.home, run=svc.run, sleep=svc.sleep, now=svc.now, notify=self.notes.append,
                              repo_url=self.repo)
        dep.bot_name = lambda: "Bot"
        return svc, dep

    def test_ma09_single_account_deploy_touches_nothing_else(self):
        svc, dep = self._make({deploy.LABEL: self.home})
        self._adopt(dep, self.home)
        os.makedirs(self.home + "-notaninstance")  # 没有 config.toml / current ⇒ 不算
        commit_change(self.repo, "V2")
        result = dep.deploy("local", "HEAD", repo=self.repo)
        self.assertEqual(result["outcome"], "deployed")
        self.assertEqual(dep.siblings(), [])
        self.assertNotIn("instances", result)
        self.assertEqual(set(svc.kicked), {deploy.LABEL})

    def test_ma10_deploy_follows_to_sibling_instance(self):
        side = self._sibling_home()
        label = deploy.LABEL + ".air"
        svc, dep = self._make({deploy.LABEL: self.home, label: side})
        self._adopt(dep, self.home)
        self._adopt(dep.sibling("air", side), side)
        c2 = commit_change(self.repo, "V2")
        result = dep.deploy("local", "HEAD", repo=self.repo, trigger="t")
        self.assertEqual(result["outcome"], "deployed")
        self.assertEqual(result["instances"], {"air": "deployed"})
        with open(os.path.join(side, "bridge", "app.py")) as fh:
            self.assertEqual(fh.read(), "V2")
        self.assertEqual(os.readlink(os.path.join(side, "current")), os.path.join("releases", "dev-" + c2[:7]))
        self.assertIn(label, svc.kicked)
        tests_run = [c for c in svc.calls if "unittest" in c]
        self.assertEqual(len(tests_run), 1)  # 副实例不重复跑测试

    def test_ma11_sibling_uses_primary_venv(self):
        side = self._sibling_home()
        _, dep = self._make({deploy.LABEL: self.home})
        self.assertEqual(dep.sibling("air", side).python, os.path.join(self.home, "venv", "bin", "python"))
        self.assertEqual(dep.sibling("air", side).siblings(), [])

    def test_ma12_unchanged_primary_still_brings_sibling_up_to_date(self):
        side = self._sibling_home()
        label = deploy.LABEL + ".air"
        svc, dep = self._make({deploy.LABEL: self.home, label: side})
        self._adopt(dep, self.home)
        self._adopt(dep.sibling("air", side), side)
        commit_change(self.repo, "V2")
        dep.siblings = lambda: []  # 第一次只装主账号
        dep.deploy("local", "HEAD", repo=self.repo)
        del dep.siblings
        result = dep.deploy("local", "HEAD", repo=self.repo)
        self.assertEqual(result["outcome"], "unchanged")
        self.assertEqual(result["instances"], {"air": "deployed"})


if __name__ == "__main__":
    unittest.main()
