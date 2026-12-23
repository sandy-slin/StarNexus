"""FC-13 / FC-06：权限收窄到「只拦删家目录」，其余危险操作逐次审批。

钩子测试直接跑 `approval.HOOK_SOURCE`（和线上同一份脚本），不靠替身。
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

from tests import helpers  # noqa: F401

from bridge import approval, cmdclass
from bridge.policy import ALWAYS_DENY
from bridge.review import ReviewContext, Reviewer, Verdict


class RedLineSplitTest(unittest.TestCase):
    HARD = ["rm -rf ~", "rm -rf $HOME", "rm -Rf /", "find ~ -delete", 'rm -rf "$HOME"']
    ASK = ["git push origin main", "git -C . push", "sudo ls", "su root", "cat ~/.ssh/id_rsa",
           "cat .env", "python3 -c 1", "git reset --hard", "kubectl delete pod x"]
    PLAIN = ["ls", "rm -rf build", "git status", "echo hi > a.txt", "rm -rf ~/proj/build"]

    def test_only_home_deletion_is_hard(self):
        for cmd in self.HARD:
            self.assertTrue(cmdclass.never_approvable(cmd), cmd)
        for cmd in self.ASK + self.PLAIN:
            self.assertEqual(cmdclass.never_approvable(cmd), "", cmd)

    def test_dangerous_ops_need_approval(self):
        for cmd in self.ASK:
            self.assertTrue(cmdclass.approval_reason(cmd), cmd)
        for cmd in self.PLAIN:
            self.assertEqual(cmdclass.approval_reason(cmd), "", cmd)

    # 2026-11-18 D01 群实测：全授权档一轮 29 张卡，下面这几类是原样摘出来的
    TRUSTED_SCRIPTS = [
        "cd ~/work/d01cc && python3 -c \"import json;d=json.load(open('chat1.json'));print(len(d))\"",
        "python3 - <<'EOF'\nimport json\nprint(1)\nEOF",
        "lark-cli im +chat-messages-list --chat-id oc_x | python3 -c 'import sys,json;print(1)'",
        "gh api repos/a/b/contents/.env.example -q .content | base64 -d | head",
    ]
    TRUSTED_STILL_ASK = [
        "python3 -c \"import shutil;shutil.rmtree('/Users/x/proj')\"",
        "node -e \"require('fs').rmSync('x',{recursive:true})\"",
        "grep -rIl -i -e FIGMA_TOKEN -e figd_ ~/work",
        "cat ~/.ssh/id_rsa", "cat .env", "cat .env.local", "git push origin main", "sudo ls",
    ]

    def test_trusted_lets_plain_scripts_run(self):
        for cmd in self.TRUSTED_SCRIPTS:
            self.assertEqual(cmdclass.approval_reason(cmd, trusted=True), "", cmd)

    def test_trusted_still_asks_for_deletes_creds_push(self):
        for cmd in self.TRUSTED_STILL_ASK:
            self.assertTrue(cmdclass.approval_reason(cmd, trusted=True), cmd)

    def test_untrusted_still_asks_for_scripts(self):
        for cmd in self.TRUSTED_SCRIPTS[:3]:
            self.assertTrue(cmdclass.approval_reason(cmd), cmd)

    def test_hook_copy_matches_module(self):
        ns = {}
        exec(compile(approval.HOOK_SOURCE.replace('if __name__ == "__main__":', "if False:"),
                     "hook", "exec"), ns)
        for cmd in self.HARD + self.ASK + self.PLAIN + self.TRUSTED_SCRIPTS + self.TRUSTED_STILL_ASK:
            self.assertEqual(ns["never_approvable"](cmd), cmdclass.never_approvable(cmd), cmd)
            for trusted in (False, True):
                self.assertEqual(ns["approval_reason"](cmd, trusted),
                                 cmdclass.approval_reason(cmd, trusted), (cmd, trusted))

    def test_claude_hard_deny_list_is_empty(self):
        self.assertEqual(ALWAYS_DENY, ())
        self.assertIn("Read", approval.HOOK_MATCHER.split("|"))


class HookRunTest(unittest.TestCase):
    """真跑钩子脚本：trusted 档 + 工作目录 = 临时目录。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.ws = os.path.join(root, "ws")
        self.dir = os.path.join(root, "approvals")
        os.makedirs(self.ws)
        os.makedirs(self.dir)
        self.hook = os.path.join(root, "hook.py")
        with open(self.hook, "w", encoding="utf-8") as handle:
            handle.write(approval.HOOK_SOURCE)
        approval.write_safe_prefixes(self.dir)
        with open(os.path.join(self.dir, "workspaces.json"), "w", encoding="utf-8") as handle:
            json.dump([self.ws], handle)
        with open(os.path.join(self.dir, "TRUSTED"), "w") as handle:
            handle.write("1")

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, tool, tool_input, flavor=""):
        env = dict(os.environ, CARHER_APPROVAL_DIR=self.dir)
        env.pop("CARHER_HOOK_FLAVOR", None)
        if flavor:
            env["CARHER_HOOK_FLAVOR"] = flavor
        event = {"tool_name": tool, "tool_input": tool_input, "cwd": self.ws, "session_id": "s1"}
        out = subprocess.run([sys.executable, self.hook], input=json.dumps(event), text=True,
                             capture_output=True, env=env, timeout=20)
        self.assertEqual(out.returncode, 0, out.stderr)
        text = out.stdout.strip()
        if not text:
            return "", ""
        got = json.loads(text)["hookSpecificOutput"]
        return got["permissionDecision"], got["permissionDecisionReason"]

    def pending(self):
        return [n for n in os.listdir(self.dir) if n.endswith(".pending")]

    def test_full_access_hook_keeps_steering_and_hard_denials(self):
        gate = approval.ApprovalGate(self.dir)
        self.dir = gate.dir_for("fleet:codex:test")
        gate.set_trusted("fleet:codex:test", True, full_access=True)
        for flavor, expected in (("codex", ""), ("", "allow")):
            for tool, args in (("Bash", {"command": "git push origin main"}),
                               ("Write", {"file_path": "/Users/Shared/example.txt"}),
                               ("Bash", {"command": "sudo ls"})):
                self.assertEqual(self.run_hook(tool, args, flavor)[0], expected)
            self.assertEqual(self.run_hook("Bash", {"command": "rm -rf ~"}, flavor)[0], "deny")
            self.assertTrue(approval.mark_steer(self.dir, "改方向"))
            self.assertEqual(self.run_hook("Bash", {"command": "ls"}, flavor)[0], "deny")
        self.assertFalse(self.pending())
        gate.set_trusted("fleet:codex:test", False)
        self.assertEqual(self.run_hook("Bash", {"command": "git push origin main"})[0], "defer")

    def test_legacy_trusted_after_full_access_still_reviews(self):
        gate = approval.ApprovalGate(self.dir)
        self.dir = gate.dir_for("old")
        gate.set_trusted("old", True, full_access=True)
        gate.set_trusted("old", True)
        self.assertEqual(self.run_hook("Bash", {"command": "git push origin main"}, "codex")[0], "deny")

    def test_claude_trusted_workspace_write_allowed(self):
        self.assertEqual(self.run_hook("Bash", {"command": "echo hi > a.txt"})[0], "allow")

    def test_claude_home_deletion_denied(self):
        self.assertEqual(self.run_hook("Bash", {"command": "rm -rf ~"})[0], "deny")
        self.assertEqual(self.pending(), [])

    def test_claude_git_push_deferred_then_approved(self):
        cmd = {"command": "git push origin main"}
        decision, _ = self.run_hook("Bash", cmd)
        self.assertEqual(decision, "defer")
        self.assertEqual(len(self.pending()), 1)
        key = approval.action_digest("Bash", cmd)
        with open(os.path.join(self.dir, key + ".ok"), "w") as handle:
            handle.write("1")
        self.assertEqual(self.run_hook("Bash", cmd)[0], "allow")
        self.assertEqual(self.run_hook("Bash", cmd)[0], "defer")  # 一次批准只放一次

    def test_claude_trusted_inline_script_allowed(self):
        cmd = {"command": "python3 -c \"import json;print(json.load(open('a.json')))\""}
        self.assertEqual(self.run_hook("Bash", cmd)[0], "allow")
        self.assertEqual(self.pending(), [])

    def test_claude_trusted_api_paths_not_outside(self):
        for command in ['R=repos/a/b/contents; for f in a b; do gh api "$R/$f" > out_$f; done',
                        'lark-cli api GET "/open-apis/sheets/v3/spreadsheets/x/sheets/query" > s.json',
                        'echo a/b | tr / _ > n.txt']:
            self.assertEqual(self.run_hook("Bash", {"command": command})[0], "allow", command)

    def test_claude_trusted_path_with_trailing_comma_not_outside(self):
        """2026-12-06 真机：Python 源码里的 `("<工作区>",)` 分词成 `<工作区>,` ⇒ 误判越界，卡死了 CEO 评审官。

        临时目录在钩子眼里是系统路径（直接放过），测不出这个 bug ⇒ 工作区换成家目录下一个真实目录。
        """
        home_ws = tempfile.mkdtemp(dir=os.path.expanduser("~"), prefix=".sn-hook-ws-")
        self.addCleanup(lambda: os.rmdir(home_ws))
        with open(os.path.join(self.dir, "workspaces.json"), "w", encoding="utf-8") as handle:
            json.dump([home_ws], handle)
        cmd = "python3 - <<'EOF'\np = dict(workspaces=(\"" + home_ws + "\",), default=\"" + home_ws + "\")\nEOF"
        self.assertEqual(self.run_hook("Bash", {"command": cmd})[0], "allow")
        # 真的越界照旧：逗号剥掉之后还是工作区外
        target = os.path.expanduser("~/sn-hook-test-never-written.txt")
        self.assertEqual(self.run_hook("Bash", {"command": f"echo hi > {target},"})[0], "defer")

    def test_expansion_token_not_truncated(self):
        """独立评审（12-06）：剥结尾标点不能碰 `${HOME}`，否则变成 `${HOME` 认不出展开。和修之前一致：非全授权要卡。"""
        os.remove(os.path.join(self.dir, "TRUSTED"))
        for cmd in ("cat ${HOME}", "echo hi > ${HOME}", "cat ${HOME}/secret"):
            self.assertEqual(self.run_hook("Bash", {"command": cmd})[0], "defer", cmd)
        ns = {"__name__": "h"}
        exec(compile(approval.HOOK_SOURCE.split("\nif __name__")[0], "hook", "exec"), ns)
        self.assertEqual(ns["_candidate_paths"]("cat ${HOME}"), ["${HOME}"])
        from bridge import pathguard
        self.assertEqual(pathguard._candidate_paths("cat ${HOME}"), ["${HOME}"])

    def test_claude_trusted_real_outside_write_still_deferred(self):
        # 临时目录算系统路径不查越界，这里用家目录下一个不存在的文件（不会真写，只判）
        target = os.path.expanduser("~/sn-hook-test-never-written.txt")
        self.assertEqual(self.run_hook("Bash", {"command": f"echo hi > {target}"})[0], "defer")

    def test_claude_untrusted_expansion_still_deferred(self):
        os.remove(os.path.join(self.dir, "TRUSTED"))
        self.assertEqual(self.run_hook("Bash", {"command": 'gh api "$R/$f" > out.txt'})[0], "defer")

    def test_claude_trusted_deleting_script_deferred(self):
        cmd = {"command": "python3 -c \"import shutil;shutil.rmtree('build')\""}
        self.assertEqual(self.run_hook("Bash", cmd)[0], "defer")

    def test_claude_untrusted_inline_script_deferred(self):
        os.remove(os.path.join(self.dir, "TRUSTED"))
        cmd = {"command": "python3 -c \"print(1)\""}
        self.assertEqual(self.run_hook("Bash", cmd)[0], "defer")

    def test_claude_credential_read_deferred(self):
        self.assertEqual(self.run_hook("Bash", {"command": "cat ~/.ssh/id_rsa"})[0], "defer")
        self.assertEqual(self.run_hook("Read", {"file_path": os.path.expanduser("~/.ssh/id_rsa")})[0],
                         "defer")

    def test_claude_plain_read_not_judged(self):
        self.assertEqual(self.run_hook("Read", {"file_path": os.path.join(self.ws, "a.txt")}), ("", ""))

    def test_write_outside_workspace_deferred(self):
        target = os.path.join(self.tmp.name, "outside.txt")
        self.assertEqual(self.run_hook("Write", {"file_path": target, "content": "x"})[0], "defer")

    def test_codex_flavor_turns_defer_into_deny_and_allow_into_silence(self):
        decision, reason = self.run_hook("Bash", {"command": "sudo ls"}, flavor="codex")
        self.assertEqual(decision, "deny")
        self.assertIn("批准", reason)
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.run_hook("Bash", {"command": "echo hi > a.txt"}, flavor="codex"), ("", ""))
        self.assertEqual(self.run_hook("Bash", {"command": "rm -rf ~"}, flavor="codex")[0], "deny")


class HookSystemPythonTest(unittest.TestCase):
    """钩子由 `/usr/bin/env python3` 调起；launchd 下 PATH 里是 macOS 自带的 3.9。

    2026-11-17 FC-06 实测：钩子里 `list[...] | None` 注解在 3.9 上一加载就 TypeError，
    Claude 把它当非阻塞错误跳过，`sudo -n true` 没出审批卡直接执行。
    """

    SYSTEM_PY = "/usr/bin/python3"

    def test_hook_runs_and_defers_sudo_under_system_python(self):
        if not os.path.exists(self.SYSTEM_PY):
            self.skipTest("没有系统自带 python3")
        with tempfile.TemporaryDirectory() as root:
            hook = os.path.join(root, "hook.py")
            with open(hook, "w", encoding="utf-8") as handle:
                handle.write(approval.HOOK_SOURCE)
            directory = os.path.join(root, "approvals")
            os.makedirs(directory)
            with open(os.path.join(directory, "TRUSTED"), "w") as handle:
                handle.write("1")
            with open(os.path.join(directory, "workspaces.json"), "w", encoding="utf-8") as handle:
                json.dump([root], handle)
            event = {"tool_name": "Bash", "tool_input": {"command": "sudo -n true"},
                     "cwd": root, "session_id": "s1"}
            out = subprocess.run([self.SYSTEM_PY, hook], input=json.dumps(event), text=True,
                                 capture_output=True, timeout=20,
                                 env=dict(os.environ, CARHER_APPROVAL_DIR=directory, CARHER_HOOK_FLAVOR=""))
            self.assertEqual(out.returncode, 0, out.stderr)
            got = json.loads(out.stdout)["hookSpecificOutput"]
            self.assertEqual(got["permissionDecision"], "defer")


class ReviewerTest(unittest.TestCase):
    def test_push_and_secret_no_longer_denied_at_message_level(self):
        reviewer = Reviewer()
        push = reviewer.review_request(ReviewContext(text="帮我 git push 一下", mode="trusted"))
        self.assertIsNot(push.verdict, Verdict.DENY)
        secret = reviewer.review_request(ReviewContext(text="看看 ~/.ssh/config", mode="trusted"))
        self.assertIs(secret.verdict, Verdict.ASK)
        home = reviewer.review_request(ReviewContext(text="rm -rf ~", mode="trusted"))
        self.assertIs(home.verdict, Verdict.DENY)


class CodexGuardArgsTest(unittest.TestCase):
    def make(self, hook_path):
        from bridge.fleet.codex import CodexAdapter

        return CodexAdapter(home=tempfile.gettempdir(), hook_path=hook_path)

    def test_trusted_with_hook_is_full_access_plus_guard(self):
        with tempfile.NamedTemporaryFile(suffix=".py") as hook:
            env = {}
            args = self.make(hook.name)._sandbox_args("trusted", "/tmp/appr", env)
            self.assertIn('sandbox_mode="danger-full-access"', args)
            self.assertIn('approval_policy="never"', args)
            self.assertIn("--dangerously-bypass-hook-trust", args)
            self.assertTrue(any(a.startswith("hooks.PreToolUse=") and hook.name in a for a in args))
            self.assertEqual(env["CARHER_HOOK_FLAVOR"], "codex")
            self.assertEqual(env["CARHER_APPROVAL_DIR"], "/tmp/appr")

    def test_trusted_without_hook_falls_back_to_workspace_write(self):
        args = self.make("/nonexistent/hook.py")._sandbox_args("trusted", "/tmp/appr", {})
        self.assertIn('sandbox_mode="workspace-write"', args)
        self.assertNotIn("--dangerously-bypass-hook-trust", args)
        args = self.make(None)._sandbox_args("trusted", "", {})
        self.assertIn('sandbox_mode="workspace-write"', args)

    def test_readonly_and_write_unchanged(self):
        adapter = self.make(None)
        self.assertEqual(adapter._sandbox_args("readonly", "/x", {}), ["-c", 'sandbox_mode="read-only"'])
        self.assertEqual(adapter._sandbox_args("write", "/x", {}), ["-c", 'sandbox_mode="workspace-write"'])


if __name__ == "__main__":
    unittest.main()
