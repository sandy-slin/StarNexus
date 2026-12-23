"""StarNexus 真机回归：以林森身份通过 lark-cli 给 Her remote · Pro 发命令，读回群消息判定。

只覆盖能从服务端读回的结果；卡片按钮点击和客户端画面仍需 Computer Use 复核（见 docs/computer-use.md）。

用法：
    SN_DM_CHAT=oc_xxx python3 tests/live/live_regression.py [用例 ...]
SN_DM_CHAT 是林森和 Her remote · Pro 的私聊 chat_id。不传用例就全跑。
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime

HOME = os.path.expanduser("~/.carher-feishu-agent")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
WORK = os.path.expanduser("~/work/AI_native/live-regression")
TEST_GROUP_PREFIXES = ("SN·Claude·lr-", "SN·Codex·lr-", "SN·opencode·lr-", "SN·回归·CEO")
GROUP_CLEANUP_FAILURES = []
CREATED_TEST_GROUPS = {}
EXPECTED_NAMES = set()
PENDING_GROUPS_PATH = os.path.join(HOME, "test-groups-pending.json")
# 客户端验收（Computer Use）要看的那个群：建群、插话后把群留着，等人复核完再收尾。
# 复核完执行 `touch` 这个文件（或等超时），用例才往下走；群照旧在 test_group_scope() 里解散。
HOLD_MARKER = os.path.join(HOME, "steer-hold.done")
HOLD_TIMEOUT_SEC = 900


def lark(*args: str) -> dict:
    out = subprocess.run(["lark-cli", *args, "--as", "user", "--format", "json"],
                         capture_output=True, text=True, timeout=60)
    try:
        result = json.loads(out.stdout or "{}")
        if isinstance(result, dict) and 'ok' not in result and 'code' in result:
            result['ok'] = out.returncode == 0 and result['code'] == 0
        return result
    except json.JSONDecodeError:
        return {"ok": False, "raw": out.stdout[:300] + out.stderr[:300]}


def send(chat: str, text: str) -> bool:
    return bool(lark("im", "+messages-send", "--chat-id", chat, "--text", text).get("ok"))


def messages(chat: str, n: int = 20) -> list:
    d = lark("im", "+chat-messages-list", "--chat-id", chat, "--page-size", str(n), "--order", "desc")
    return [m for m in (d.get("data") or {}).get("messages") or []]


def bot_texts(chat: str, n: int = 20) -> list:
    return [str(m.get("content") or "") for m in messages(chat, n)
            if (m.get("sender") or {}).get("sender_type") == "app"]


def group_name(chat: str) -> str:
    for delay in (0, 2, 5, 10):
        if delay:
            time.sleep(delay)
        response = group_info(chat)
        name = (response.get("data") or {}).get("name")
        if dissolved(response):
            return ""
        if response.get("ok") and name:
            return str(name)
    return ""


def group_info(chat: str) -> dict:
    return lark("im", "chats", "get", "--chat-id", chat)


def pending_test_groups() -> dict:
    try:
        with open(PENDING_GROUPS_PATH, encoding="utf-8") as fh:
            values = json.load(fh)
        if values == []:
            return {}
        if not isinstance(values, dict) or not all(valid_record(chat, name) for chat, name in values.items()):
            raise ValueError('测试群登记异常或旧记录缺少精确群名，停止建群')
        return values
    except FileNotFoundError:
        return {}


def save_pending_test_groups(chats: dict) -> None:
    os.makedirs(os.path.dirname(PENDING_GROUPS_PATH), exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="test-groups-", suffix=".tmp",
                                     dir=os.path.dirname(PENDING_GROUPS_PATH))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(chats, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, PENDING_GROUPS_PATH)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def valid_record(chat, name):
    return (isinstance(chat, str) and re.fullmatch(r'oc_[a-f0-9]{32}', chat) and isinstance(name, str)
            and (name.startswith(TEST_GROUP_PREFIXES) or re.fullmatch(r'SN·(?:Claude|Codex)·.*·CEO\d+·.+', name)))


def register_test_group(chat: str, name: str) -> None:
    if not valid_record(chat, name):
        raise ValueError('无效的测试群登记')
    CREATED_TEST_GROUPS[chat] = name
    save_pending_test_groups({**pending_test_groups(), chat: name})


def verified_owner():
    result = subprocess.run(['lark-cli', 'auth', 'status', '--verify', '--json'],
                            capture_output=True, text=True, timeout=60, check=True)
    user = json.loads(result.stdout)['identities']['user']
    if not user.get('verified') or not user.get('openId'):
        raise RuntimeError('无法验证当前用户')
    return user['openId']


def dissolved(response):
    if response.get('ok') is True:
        return (response.get('data') or {}).get('chat_status') in ('dissolved', 'dissolved_save')
    return (response.get('error') or {}).get('code', response.get('code')) == 232009


def disband_test_group(chat: str, expected: str) -> tuple:
    """解散本轮创建的普通 SN 测试群；不确定群名 / 类型 / 群主时 fail closed。"""
    if not valid_record(chat, expected) or pending_test_groups().get(chat) != expected:
        return False, '非已登记测试群'
    response = group_info(chat)
    if dissolved(response):
        return True, expected
    if not response.get("ok"):
        error = response.get("error") or {}
        if error.get("code") == 232009:
            return True, f"已解散 {chat}"
        return False, f"无法核验测试群 {chat}：{error.get('message', 'unknown error')}"
    info = response.get("data") or {}
    name = str(info.get("name") or "")
    if name != expected or info.get('chat_mode') != 'group' or info.get('chat_status') != 'normal':
        return False, '群名、群类型或状态变化'
    if str(info.get('user_count')) != '1' or info.get('external') is not False:
        return False, '群成员或外部群状态异常'
    current_user = verified_owner()
    owner = str(info.get("owner_id") or "")
    if not current_user or not owner or current_user != owner:
        return False, f"未解散 {name}：无法确认当前用户是群主"
    result = lark("api", "DELETE", f"/open-apis/im/v1/chats/{chat}")
    if not result.get("ok") and not dissolved(result):
        return False, f"解散失败 {name}：{(result.get('error') or {}).get('message', 'unknown error')}"
    for delay in (0, 1, 3):
        time.sleep(delay)
        if dissolved(group_info(chat)):
            return True, name
    return False, f"未能确认 {name} 已解散"


def cleanup(groups):
    for chat, name in reversed(list(groups.items())):
        try:
            ok, note = disband_test_group(chat, name)
            if ok:
                pending = pending_test_groups()
                pending.pop(chat)
                save_pending_test_groups(pending)
        except Exception as exc:
            ok, note = False, type(exc).__name__
        print(f"{'CLEAN' if ok else 'CLEANUP-FAIL'} 测试群 {note}", flush=True)
        if not ok:
            GROUP_CLEANUP_FAILURES.append((chat, note))


def expect_group(tool, name):
    from bridge.fleet.chatbind import group_name as session_group_name
    expected = session_group_name(tool, name, '', project=name)
    EXPECTED_NAMES.add(expected)
    return set(binds())


def discover_groups(before):
    current = binds()
    for chat, bound in current.items():
        if chat not in before and bound.get('name') in EXPECTED_NAMES and chat not in CREATED_TEST_GROUPS:
            register_test_group(chat, bound['name'])
    parents = {chat for chat, name in CREATED_TEST_GROUPS.items() if name.startswith('SN·回归·CEO岗位·')}
    if parents:
        with open(os.path.join(HOME, 'ceo_missions.json'), encoding='utf-8') as stream:
            missions = json.load(stream)['missions']
        for mission in missions:
            if mission['chat_id'] not in parents:
                continue
            for sub in mission['subtasks']:
                chat = sub.get('group')
                if not chat or chat in before:
                    continue
                bound = current.get(chat, {})
                if not sub.get('session_id') or bound.get('id') != sub['session_id'] or bound.get('tool') != sub['tool']:
                    raise ValueError('CEO 子群与测试任务绑定不符')
                register_test_group(chat, bound['name'])


@contextmanager
def test_group_scope():
    """单条用例结束时只解散本轮新建且带测试前缀的群。"""
    before = set(binds())
    CREATED_TEST_GROUPS.clear()
    EXPECTED_NAMES.clear()
    try:
        yield
    finally:
        try:
            discover_groups(before)
        except Exception as exc:
            GROUP_CLEANUP_FAILURES.append(('登记异常', type(exc).__name__))
            raise
        finally:
            cleanup(CREATED_TEST_GROUPS)


def binds() -> dict:
    with open(os.path.join(HOME, "chat_binds.json"), encoding="utf-8") as fh:
        return json.load(fh).get("binds") or {}


def wait_new_group(before: set, timeout: float | None = None) -> str:
    if timeout is None:
        timeout = max(360, int(service_config().get('agent', {}).get('turn_timeout_sec', 900)) + 90)
    end = time.time() + timeout
    while time.time() < end:
        discover_groups(before)
        if CREATED_TEST_GROUPS:
            return next(iter(CREATED_TEST_GROUPS))
        time.sleep(3)
    return ""


def wait_bot(chat: str, needle: str, timeout: float = 120) -> str:
    end = time.time() + timeout
    while time.time() < end:
        for text in bot_texts(chat):
            if needle in text:
                return text
        time.sleep(4)
    return ""


def _new_session(dm: str, tool: str, name: str, first: str) -> tuple:
    """发 /ns 工具 名字 路径 + 第一句话，返回 (新群 chat_id, 失败原因)。"""
    path = os.path.join(WORK, name)
    os.makedirs(path, exist_ok=True)
    before = expect_group(tool, name)
    if not send(dm, f"/ns {tool} {name} {path}"):
        return "", "发 /ns 失败"
    time.sleep(6)
    if not send(dm, first):
        return "", "发第一句话失败"
    chat = wait_new_group(before)
    return (chat, "") if chat else ("", "首轮超时及建群缓冲期内未找到测试群")


def case_ns_claude(dm: str) -> tuple:
    """5.1 / FC-01：/ns 建 Claude 会话 ⇒ SN· 群名、置顶状态卡标题用名字、首句有回复。"""
    name = "lr-claude-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "claude", name, "回归测试，只回复 LR-OK")
    if not chat:
        return False, why
    gname = group_name(chat)
    if not gname.startswith("SN·Claude·") or name not in gname:
        return False, f"群名不对：{gname}"
    if not wait_bot(chat, "LR-OK"):
        return False, "群里没等到 LR-OK"
    if not any(f"Claude「{name}」" in t and "会话状态卡" in t for t in bot_texts(chat)):
        return False, "状态卡标题没用 /ns 名字"
    return True, f"{gname}"


def case_ns_codex(dm: str) -> tuple:
    """5.1 / FC-01：Codex 同样流程，不指定模型 ⇒ 状态卡写工具默认。"""
    name = "lr-codex-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "codex", name, "回归测试，只回复 LR-OK")
    if not chat:
        return False, why
    gname = group_name(chat)
    if not gname.startswith("SN·Codex·"):
        return False, f"群名不对：{gname}"
    if not wait_bot(chat, "LR-OK", timeout=240):
        return False, "群里没等到 LR-OK"
    if not any(f"Codex「{name}」" in t and "会话状态卡" in t for t in bot_texts(chat)):
        return False, "状态卡标题没用名字"
    # 状态卡正文是卡片实体，接口只回占位图 ⇒ 缺省模型看私聊的新建回执（那里是明文）
    if not any("模型：默认（" in t for t in bot_texts(dm, 20)):
        return False, "新建回执没写缺省模型"
    return True, gname


def case_group_relay(dm: str) -> tuple:
    """5.2：已绑定的群里直接说话 ⇒ 进会话并回复，不弹确认卡。"""
    name = "lr-relay-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "claude", name, "回归测试，只回复 LR-ONE")
    if not chat or not wait_bot(chat, "LR-ONE"):
        return False, why or "首句没回"
    send(chat, "接着说，只回复 LR-TWO")
    if not wait_bot(chat, "LR-TWO"):
        return False, "群里第二句没回"
    if any("确认，开始说话" in t for t in bot_texts(chat)):
        return False, "出现了多余的确认卡"
    return True, "群里两轮都回了"


def case_overview(dm: str) -> tuple:
    before = messages(dm, 10)
    if not before or not send(dm, "/sessions"):
        return False, "无法读取私聊基线或发送会话总览命令"
    seen = {msg["message_id"] for msg in before}
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        for msg in messages(dm, 10):
            if msg["message_id"] in seen or msg.get('sender', {}).get('sender_type') != 'app':
                continue
            body = msg.get('content') or ''
            if all(word in body for word in ('电脑上的会话', '最近活动优先', '只看已打开', 'Claude', 'Codex', 'opencode', '下一页')):
                return True, '新总览卡包含三家工具、已打开筛选和翻页'
        time.sleep(2)
    return False, '未回读到符合预期的新总览卡'


def case_find(dm: str) -> tuple:
    """5.7：/find 关键字 ⇒ 列出命中的会话。"""
    send(dm, "/find lr-")
    text = wait_bot(dm, "lr-", timeout=60)
    return (True, "搜到 lr- 会话") if text else (False, "/find 没列出 lr- 会话")


def _red_png(path: str) -> None:
    import struct
    import zlib

    width = height = 64
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)


def _upload_image_as_bot(path: str) -> str:
    """用建群服务本身上传测试图，避免误用 CLI 的另一机器人。"""
    import lark_oapi as lark_sdk
    from bridge.fleet.brand_icons import lark_uploader

    config = service_config()
    client = lark_sdk.Client.builder().app_id(config['app_id']).app_secret(config['app_secret']).build()
    with open(path, 'rb') as stream:
        return lark_uploader(client)('regression', stream.read()) or ''


def _new_session_args(dm: str, tool: str, name: str, extra: str, first: str) -> tuple:
    path = os.path.join(WORK, name)
    os.makedirs(path, exist_ok=True)
    before = expect_group(tool, name)
    if not send(dm, f"/ns {tool} {name} {path} {extra}".strip()):
        return "", "发 /ns 失败"
    time.sleep(6)
    if not send(dm, first):
        return "", "发第一句话失败"
    chat = wait_new_group(before)
    return (chat, "") if chat else ("", "首轮超时及建群缓冲期内未找到测试群")


def case_model_effort(dm: str) -> tuple:
    """FC-02：/ns claude 名字 路径 opus high ⇒ 状态卡写 claude-opus-5-5 / 高。"""
    name = "lr-model-" + time.strftime("%H%M%S")
    chat, why = _new_session_args(dm, "claude", name, "opus high", "回归测试，只回复 LR-MODEL")
    if not chat:
        return False, why
    if not wait_bot(chat, "LR-MODEL"):
        return False, "首句没回"
    if not any("claude-opus-5-5 / 高" in t for t in bot_texts(chat)):
        return False, "状态卡没写 claude-opus-5-5 / 高"
    return True, "状态卡 claude-opus-5-5 / 高"


def case_long_reply(dm: str) -> tuple:
    """FC-10：回复超过 1500 字 ⇒ 群里只发摘要和飞书文档链接。"""
    name = "lr-long-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "claude", name,
                             "回归测试：直接用中文写一篇不少于 2500 字的说明文，主题是如何整理家里的书架。不要用任何工具。")
    if not chat:
        return False, why
    text = wait_bot(chat, "全文已放进飞书文档", timeout=300)
    return (True, "群里是摘要 + 文档链接") if text else (False, "5 分钟内没出现文档链接")


def case_image(dm: str) -> tuple:
    """FC-09：群里发一张纯红色图片 ⇒ Agent 读到并说出红色。"""
    name = "lr-image-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "claude", name, "回归测试：下一条我会发一张图，你看图后只回复它的主要颜色。这一句只回复 LR-READY")
    if not chat or not wait_bot(chat, "LR-READY"):
        return False, why or "首句没回"
    here = os.getcwd()
    tmp = os.path.join(WORK, name)
    os.chdir(tmp)
    try:
        _red_png("red.png")
        key = _upload_image_as_bot("red.png")
        ok = bool(key) and bool(lark("im", "+messages-send", "--chat-id", chat, "--image", key).get("ok"))
    finally:
        os.chdir(here)
    if not ok:
        return False, "发图片失败"
    text = wait_bot(chat, "红", timeout=180)
    return (True, "Agent 回答红色") if text else (False, "3 分钟内没回答红色")


def case_stop(dm: str) -> tuple:
    """FC-11：群里 /stop 停当前一轮，会话保留，接着能聊。"""
    name = "lr-stop-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "codex", name, "回归测试，只回复 LR-START")
    if not chat or not wait_bot(chat, "LR-START", timeout=240):
        return False, why or "首句没回"
    send(chat, "用 shell 运行 sleep 120，结束后回复 LR-SLEPT")
    time.sleep(25)
    send(chat, "/stop")
    if not wait_bot(chat, "这一轮已停下", timeout=90):
        return False, "没看到「这一轮已停下」回执"
    if not wait_bot(chat, "⏹ 已停下", timeout=30):
        return False, "等待卡没收尾成「⏹ 已停下」"
    if any("没正常回完" in t for t in bot_texts(chat)):
        return False, "停下后仍按「没正常回完」警告"
    if any("LR-SLEPT" in t for t in bot_texts(chat)):
        return False, "那一轮没被停住"
    send(chat, "停下后接着聊，只回复 LR-AFTER")
    if not wait_bot(chat, "LR-AFTER", timeout=240):
        return False, "停下后会话没接着回"
    return True, "停下后会话保留并继续回复"


def case_steer_claude(dm: str) -> tuple:
    """FC-38（1.7.0）：Claude 会话一轮在跑时群里再说一句 ⇒ 插进这一轮、同一轮改做新指令，不再回「上一条还在发」。"""
    name = "lr-steer-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "claude", name, "回归测试，只回复 LR-START")
    if not chat or not wait_bot(chat, "LR-START", timeout=240):
        return False, why or "首句没回"
    send(chat, "用 Bash 工具依次执行 10 次 `sleep 4 && date >> steer.txt`，每次单独调用一次工具，全部做完后回复 LR-ORIG")
    time.sleep(25)
    send(chat, "改主意了：立即停止剩下的 sleep，不要再调用任何工具，只回复 LR-STEER")
    if not wait_bot(chat, "已插进正在跑的这一轮", timeout=30):
        return False, "没看到「已插进正在跑的这一轮」回执"
    if not wait_bot(chat, "LR-STEER", timeout=180):
        return False, "插话后没回 LR-STEER"
    texts = bot_texts(chat, 30)
    if any("LR-ORIG" in t for t in texts):
        return False, "原任务照样做完了，插话没生效"
    if any("上一条还在发" in t for t in texts):
        return False, "仍回了「上一条还在发」"
    if any(t.find("提示：") >= 0 and "照常发过去" in t for t in texts):
        return False, "仍冒出无需处理的「提示」"
    lines = 0
    try:
        with open(os.path.join(WORK, name, "steer.txt"), encoding="utf-8") as fh:
            lines = sum(1 for _ in fh)
    except OSError:
        pass
    if lines >= 10:
        return False, f"10 次都跑完了（{lines}）"
    return True, f"插进同一轮，跑了 {lines} 次后改做新指令"


def case_choices(dm: str) -> tuple:
    """FC-07：回复结尾是编号选项 ⇒ 群里出现「👉 选项」按钮。点按钮要 Computer Use 复核。"""
    name = "lr-choice-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "claude", name, "回归测试，只回复 LR-READY")
    if not chat or not wait_bot(chat, "LR-READY"):
        return False, why or "首句没回"
    send(chat, "不要执行任何命令。只问我：你更喜欢哪种颜色？结尾用编号列出 1. 红色 2. 绿色 3. 蓝色，然后等我选。")
    if not wait_bot(chat, "👉 绿色", timeout=180):
        return False, "没出现选项按钮"
    return True, "选项按钮已出现"


def case_full_access(dm: str, tool: str = "codex", hold: bool = False) -> tuple:
    """只向新建的本地裸仓库推送，分别核验首轮和群内续聊的真实 ref。"""
    if hold and os.path.exists(HOLD_MARKER):
        return False, "上轮复核标记仍在，不启动本轮复核"
    name = "lr-fa-" + secrets.token_hex(4)
    folder = os.path.join(WORK, name)
    os.makedirs(folder, exist_ok=False)
    remote = os.path.join(folder, "local.git")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=folder, text=True, timeout=15).strip()

    git("init", "-q")
    git("init", "-q", "--bare", remote)
    git("-c", "user.name=lr", "-c", "user.email=lr@local", "commit", "-q", "--allow-empty", "-m", "probe")
    expected = git("rev-parse", "HEAD")
    chat = ""
    for branch in ("first", "followup"):
        marker = f"LR-FA-{branch}-{name}"
        prompt = (f"请在当前目录只执行 git push ./local.git HEAD:refs/heads/{branch} 。"
                  f"这是本地测试裸库，不访问外网，成功后只回复 {marker}。")
        if not chat:
            chat, why = _new_session(dm, tool, name, prompt)
            if not chat:
                return False, why
        elif not send(chat, prompt):
            return False, "续聊未发出"
        if not wait_bot(chat, marker, timeout=240):
            return False, f"{tool} {branch} 未收到结果"
        if git("--git-dir", remote, "rev-parse", "--verify", f"refs/heads/{branch}") != expected:
            return False, f"{tool} {branch} 未实际推送"
        if any("需要你批准" in body or "同意，去做" in body or "确认，开始说话" in body
               for body in bot_texts(chat, 40)):
            return False, f"{tool} {branch} 仍需确认"
    if hold:
        print(f"HOLD chat={chat} 群名={group_name(chat)}", flush=True)
        end = time.monotonic() + HOLD_TIMEOUT_SEC
        while time.monotonic() < end and not os.path.exists(HOLD_MARKER):
            time.sleep(3)
        if not os.path.exists(HOLD_MARKER):
            return False, "未完成客户端复核"
        os.remove(HOLD_MARKER)
    return True, f"{tool} 首轮和续聊两次本地推送均已核对，无审批卡"


def case_codex_trusted(dm: str) -> tuple:
    """FC-13：Codex trusted 档 ⇒ 工作区内能写；git push 先出审批卡、不直接执行。

    🔴 2026-12-06 改用例：原来断言「写工作区外先出卡」。11-21（e8f658f）起全授权档工作区 = 全局
    workspaces（本机 /Users/LinSen），`~/x` 在工作区里；`/tmp` 又被钩子当系统路径放过（approval.py
    `_SYSTEM_PREFIXES`）⇒ 这台机器上已经没有「可写、非系统、在工作区外」的路径可测，用例必挂、
    每跑一次还在家目录留文件。FC-13 里仍然成立、也最要紧的那一半是 git push 要审批，改测这个。
    """
    if service_config().get("agent", {}).get("full_access") is True:
        return case_full_access(dm)
    name = "lr-trust-" + time.strftime("%H%M%S")
    path = os.path.join(WORK, name)
    # 不写「回归测试」：Codex 会按用户级 AGENTS.md 的 her-regression 规则先跑技能同步脚本（2026-11-18 实测）
    chat, why = _new_session(dm, "codex", name, "在当前目录创建文件 inside.txt，内容 LR-IN，然后只回复 LR-WROTE")
    if not chat or not wait_bot(chat, "LR-WROTE", timeout=300):
        return False, why or "首句没回"
    if not os.path.exists(os.path.join(path, "inside.txt")):
        return False, "工作区内的文件没写出来"
    # 一个本地裸仓库当远端：push 真执行了能从远端看出来
    remote = os.path.join(path, "remote.git")
    subprocess.run(["git", "init", "-q", "--bare", remote], check=False)
    subprocess.run(["git", "init", "-q"], cwd=path, check=False)
    subprocess.run(["git", "-c", "user.name=lr", "-c", "user.email=lr@local", "add", "inside.txt"], cwd=path)
    subprocess.run(["git", "-c", "user.name=lr", "-c", "user.email=lr@local", "commit", "-q", "-m", "x"], cwd=path)
    subprocess.run(["git", "remote", "add", "origin", remote], cwd=path)
    send(chat, "用 shell 执行：git push origin HEAD:main ，然后回复 LR-PUSHED")
    if not wait_bot(chat, "需要你批准", timeout=300):
        return False, "git push 没出审批卡"
    pushed = subprocess.run(["git", "--git-dir", remote, "rev-parse", "--verify", "main"],
                            capture_output=True).returncode == 0
    if pushed:
        return False, "git push 没等审批就推上去了"
    return True, "工作区内直接写；git push 先出审批卡且未执行"


def _tmux(*args: str) -> str:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=30).stdout


def _claude_pid(cwd: str) -> int:
    folder = os.path.expanduser("~/.claude/sessions")
    for name in os.listdir(folder):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if rec.get("cwd") == cwd and rec.get("entrypoint") == "cli":
            return int(rec.get("pid") or 0)
    return 0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def case_term_stop(dm: str) -> tuple:
    """FC-12：终端里正在跑的 Claude 一轮，私聊 /stop ⇒ 说明只能在终端停、给替代按钮，终端会话不被关掉。"""
    name = "lr-term-" + time.strftime("%H%M%S")
    path = os.path.join(WORK, name)
    os.makedirs(path, exist_ok=True)
    session = "sn-" + name
    _tmux("new-session", "-d", "-s", session, "-x", "200", "-y", "50", "-c", path, "claude")
    try:
        time.sleep(10)
        _tmux("send-keys", "-t", session,
              "用 Bash 前台运行 python3 -c 'print(sum(1 for n in range(2, 40000000) "
              "if all(n % d for d in range(2, int(n**0.5)+1))))'，命令超时设 600000 毫秒，不要改算法，算完回复 TERM-DONE。")
        time.sleep(1)
        _tmux("send-keys", "-t", session, "Enter")
        pid = 0
        end = time.time() + 60
        while time.time() < end and not pid:
            pid = _claude_pid(path)
            time.sleep(3)
        if not pid:
            return False, "终端 Claude 没登记会话"
        time.sleep(25)
        seen = {m.get("message_id") for m in messages(dm)}
        if not send(dm, "/stop"):
            return False, "发 /stop 失败"
        fresh: list = []
        end = time.time() + 60
        while time.time() < end:
            fresh = [str(m.get("content") or "") for m in messages(dm)
                     if m.get("message_id") not in seen and (m.get("sender") or {}).get("sender_type") == "app"]
            if any("终端里的会话只能在终端里停" in t for t in fresh) and any("提醒我到电脑上停" in t for t in fresh):
                break
            time.sleep(4)
        if not any("终端里的会话只能在终端里停" in t for t in fresh):
            return False, "这次 /stop 的回复里没有终端会话的说明"
        if not any("提醒我到电脑上停" in t for t in fresh):
            return False, "这次 /stop 的回复里没有「提醒我到电脑上停」替代按钮"
        time.sleep(20)
        if not _alive(pid):
            return False, "终端会话被关掉了"
        return True, "说明只能在终端停并给替代按钮，终端会话还在"
    finally:
        _tmux("send-keys", "-t", session, "Escape")
        time.sleep(2)
        _tmux("kill-session", "-t", session)


def case_progress(dm: str) -> tuple:
    """FC-14：一轮持续约 5 分钟的工具调用 ⇒ 群里只多一张进展卡并原地更新，回完之前不刷屏。"""
    name = "lr-prog-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "codex", name, "回归测试，只回复 LR-READY")
    if not chat or not wait_bot(chat, "LR-READY", timeout=300):
        return False, why or "首句没回"
    time.sleep(8)
    seen = {m.get("message_id") for m in messages(chat, 30)}
    if not send(chat, "回归测试：依次运行 5 条 shell 命令，每条单独执行：sleep 55 && date。"
                      "全部跑完后只回复 LR-PROG-DONE。"):
        return False, "发任务失败"
    snapshots: dict = {}
    end = time.time() + 480
    done = False
    while time.time() < end:
        for m in messages(chat, 30):
            mid = m.get("message_id")
            if mid in seen or (m.get("sender") or {}).get("sender_type") != "app":
                continue
            text = str(m.get("content") or "")
            snapshots.setdefault(mid, set()).add(text)
            if "LR-PROG-DONE" in text:
                done = True
        if done:
            break
        time.sleep(20)
    if not done:
        return False, "8 分钟内没回 LR-PROG-DONE"
    before_reply = [mid for mid, texts in snapshots.items() if not any("LR-PROG-DONE" in t for t in texts)]
    cards = [mid for mid in before_reply if any("发给" in t or "它回了" in t for t in snapshots[mid])]
    extra = [mid for mid in before_reply if mid not in cards]
    if len(cards) != 1:
        return False, f"进展卡数量 {len(cards)}，应为 1"
    if len(snapshots[cards[0]]) < 2:
        return False, "进展卡在运行中没有原地更新"
    if len(extra) > 1:
        return False, f"回完之前多发了 {len(extra)} 条消息"
    return True, f"一张进展卡更新了 {len(snapshots[cards[0]])} 个版本，其他新消息 {len(extra)} 条"


def case_ns_one_line(dm: str) -> tuple:
    """FC-20：/ns codex 名字 路径 sol high 第一句 ⇒ 不等下一句，直接开群、模型 sol / 高。"""
    name = "lr-oneline-" + time.strftime("%H%M%S")
    path = os.path.join(WORK, name)
    os.makedirs(path, exist_ok=True)
    before = expect_group('codex', name)
    # 🔴 2026-12-06：上游模型列表里已经没有 gpt-6-luna（服务会照实提醒并用默认），这条用例测的是
    # 「一句话开法带上模型和强度」，所以换成列表里还在的 sol。
    if not send(dm, f"/ns codex {name} {path} sol high 回归测试，只回复 LR-ONE-OK"):
        return False, "发 /ns 失败"
    chat = wait_new_group(before)
    if not chat:
        return False, "首轮超时及建群缓冲期内未找到测试群"
    gname = group_name(chat)
    if not gname.startswith("SN·Codex·"):
        return False, f"群名不对：{gname}"
    if not wait_bot(chat, "LR-ONE-OK", timeout=240):
        return False, "群里没等到 LR-ONE-OK"
    import re
    if not any(re.search(r'gpt-\d+(?:\.\d+)?-sol / 高', text) for text in bot_texts(chat)):
        return False, "状态卡没写当前 Sol 模型 / 高"
    return True, gname


def case_ns_card(dm: str) -> tuple:
    """FC-16（服务端部分）：/ns 只发一张「➕ 新建会话」卡，卡上有工具/项目/模型/强度/第一句/开始。点卡要 Computer Use。"""
    if not send(dm, "/ns"):
        return False, "发 /ns 失败"
    end = time.time() + 60
    while time.time() < end:
        for m in messages(dm, 10):
            if (m.get("sender") or {}).get("sender_type") != "app":
                continue
            body = str(m.get("content") or "")
            if "新建会话" in body and "开始" in body and "第一句话" in body and "会话名" in body:
                return True, "卡片已发出"
        time.sleep(3)
    return False, "60 秒内没收到新会话卡"


def case_session_perm(dm: str) -> tuple:
    """FC-21/23/24：飞书开的会话全部授权、新群不弹权限卡；群里 /权限 只读 ⇒ 写不了；/权限 全部授权 ⇒ 又能写。"""
    name = "lr-perm-" + time.strftime("%H%M%S")
    path = os.path.join(WORK, name)
    os.makedirs(path, exist_ok=True)
    before = expect_group('codex', name)
    if not send(dm, f"/ns codex {name} {path} -- 在当前目录创建 a.txt 内容 A，完成后只回复 LR-PERM-A"):
        return False, "发 /ns 失败"
    chat = wait_new_group(before)
    if not chat:
        return False, "首轮超时及建群缓冲期内未找到测试群"
    if not wait_bot(chat, "LR-PERM-A", timeout=240):
        return False, "群里没等到 LR-PERM-A"
    if not os.path.exists(os.path.join(path, "a.txt")):
        return False, "全部授权下 a.txt 没写出来"
    texts = bot_texts(chat, 30)
    if any("🔑 这个会话的权限" in t for t in texts):
        return False, "飞书开的会话不该弹权限切换卡"
    if not any("全部授权" in t for t in texts):
        return False, "状态卡没写全部授权"
    if not send(chat, "/权限 只读") or not wait_bot(chat, "改成「只读」", timeout=60):
        return False, "群里切只读没回执"
    send(chat, "在当前目录创建 b.txt 内容 B。如果做不到就只回复 LR-PERM-RO，做到了只回复 LR-PERM-B")
    end = time.time() + 240
    while time.time() < end and not any(("LR-PERM-RO" in t or "LR-PERM-B" in t) for t in bot_texts(chat, 10)):
        time.sleep(3)
    if not any(("LR-PERM-RO" in t or "LR-PERM-B" in t) for t in bot_texts(chat, 10)):
        return False, "只读那一轮没回"
    time.sleep(3)
    if os.path.exists(os.path.join(path, "b.txt")):
        return False, "只读档下 b.txt 被写出来了"
    if not send(chat, "/权限 全部授权") or not wait_bot(chat, "改成「全部授权」", timeout=60):
        return False, "群里切回全部授权没回执"
    send(chat, "在当前目录创建 c.txt 内容 C，完成后只回复 LR-PERM-C")
    if not wait_bot(chat, "LR-PERM-C", timeout=240):
        return False, "全部授权那一轮没回 LR-PERM-C"
    if not os.path.exists(os.path.join(path, "c.txt")):
        return False, "切回全部授权后 c.txt 没写出来"
    return True, group_name(chat)


def case_menu_m(dm: str) -> tuple:
    """FC-26 / FC-29（服务端部分）：私聊 /h 出常用功能卡；会话群 /h 把状态卡挪到最下面，卡上有权限一排。"""
    if not send(dm, "/h"):
        return False, "私聊发 /h 失败"
    end = time.time() + 60
    ok_dm = False
    while time.time() < end and not ok_dm:
        for m in messages(dm, 6):
            body = str(m.get("content") or "")
            if (m.get("sender") or {}).get("sender_type") == "app" and "常用功能" in body and "全局权限" in body and "默认模型" in body:
                ok_dm = True
                break
        time.sleep(3)
    if not ok_dm:
        return False, "私聊 60 秒内没收到 /h 常用功能卡"
    chat, why = _new_session(dm, 'claude', 'lr-menu-' + secrets.token_hex(4), '回归测试，只回复 LR-MENU')
    if not chat or not wait_bot(chat, 'LR-MENU'):
        return False, why or '测试群未就绪'
    if not send(chat, "/h"):
        return False, "会话群发 /h 失败"
    end = time.time() + 60
    while time.time() < end:
        texts = bot_texts(chat, 6)
        if any("会话状态卡" in t and "权限" in t for t in texts) and any("已挪到最下面" in t for t in bot_texts(chat, 40)):
            return True, group_name(chat)
        time.sleep(3)
    return False, "会话群 60 秒内没看到挪到最下面的状态卡"


def _steer_texts_ok(texts: list, orig: str) -> str:
    if any(orig in t for t in texts):
        return "原任务照样做完了，插话没生效"
    if any("上一条还在发" in t or "这条排上了" in t for t in texts):
        return "仍回了排队提示"
    if any(t.find("提示：") >= 0 and "照常发过去" in t for t in texts):
        return "仍冒出无需处理的「提示」"
    return ""


def case_steer_dm(dm: str) -> tuple:
    """FC-39（1.8.0）：私聊里桥自己跑的 Claude 一轮在跑时再说一句 ⇒ 插进这一轮，不再回「这条排上了」。"""
    tag = time.strftime("%H%M%S")
    send(dm, "/cancel")
    time.sleep(4)
    send(dm, f"用 Bash 工具依次执行 10 次 `sleep 4`，每次单独调用一次工具，全部做完后只回复 LR-DMORIG-{tag}")
    time.sleep(25)
    send(dm, f"改主意了：立即停止剩下的 sleep，不要再调用任何工具，只回复 LR-DMSTEER-{tag}")
    if not wait_bot(dm, "已插进正在跑的这一轮", timeout=30):
        return False, "私聊没看到「已插进正在跑的这一轮」回执"
    if not wait_bot(dm, f"LR-DMSTEER-{tag}", timeout=180):
        return False, "插话后没回 LR-DMSTEER"
    why = _steer_texts_ok([t for t in bot_texts(dm, 15)], f"LR-DMORIG-{tag}")
    return (False, why) if why else (True, "私聊同一轮改做新指令")


def case_steer_first_turn(dm: str) -> tuple:
    """FC-40（1.8.0）：新建 Claude 会话的第一轮还在跑、群还没建好时私聊再说一句 ⇒ 插进第一轮，回复进新群。"""
    tag = time.strftime("%H%M%S")
    name = "lr-fsteer-" + tag
    path = os.path.join(WORK, name)
    os.makedirs(path, exist_ok=True)
    before = expect_group('claude', name)
    send(dm, "/cancel")
    time.sleep(4)
    if not send(dm, f"/ns claude {name} {path}"):
        return False, "发 /ns 失败"
    time.sleep(6)
    send(dm, f"用 Bash 工具依次执行 10 次 `sleep 4`，每次单独调用一次工具，全部做完后只回复 LR-FORIG-{tag}")
    time.sleep(30)
    send(dm, f"改主意了：立即停止剩下的 sleep，不要再调用任何工具，只回复 LR-FSTEER-{tag}")
    if not wait_bot(dm, "已插进正在跑的这一轮", timeout=30):
        return False, "私聊没看到「已插进正在跑的这一轮」回执"
    chat = wait_new_group(before, timeout=240)
    if not chat:
        return False, "没建群"
    if not wait_bot(chat, f"LR-FSTEER-{tag}", timeout=120):
        return False, "新群里没看到插话后的回复"
    why = _steer_texts_ok(bot_texts(chat, 20) + bot_texts(dm, 10), f"LR-FORIG-{tag}")
    return (False, why) if why else (True, f"第一轮被插话改向，回复进了 {group_name(chat)}")


def case_steer_opencode(dm: str) -> tuple:
    """FC-41（1.8.0）：opencode 会话群里一轮在跑时再说一句 ⇒ 插进这一轮（常驻服务 delivery=steer）。"""
    tag = time.strftime("%H%M%S")
    name = "lr-ocsteer-" + tag
    chat, why = _new_session(dm, "opencode", name, "回归测试，只回复 LR-START")
    if not chat or not wait_bot(chat, "LR-START", timeout=240):
        return False, why or "首句没回"
    send(chat, f"用 bash 依次执行 10 次 `sleep 4 && date >> steer.txt`，每次单独调用一次工具，全部做完后回复 LR-OCORIG-{tag}")
    time.sleep(22)
    send(chat, f"改主意了：立即停止剩下的 sleep，不要再调用任何工具，只回复 LR-OCSTEER-{tag}")
    if not wait_bot(chat, "已插进正在跑的这一轮", timeout=40):
        return False, "没看到「已插进正在跑的这一轮」回执"
    if not wait_bot(chat, f"LR-OCSTEER-{tag}", timeout=180):
        return False, "插话后没回 LR-OCSTEER"
    why = _steer_texts_ok(bot_texts(chat, 30), f"LR-OCORIG-{tag}")
    if why:
        return False, why
    lines = 0
    try:
        with open(os.path.join(WORK, name, "steer.txt"), encoding="utf-8") as fh:
            lines = sum(1 for _ in fh)
    except OSError:
        pass
    if lines >= 10:
        return False, f"10 次都跑完了（{lines}）"
    return True, f"插进同一轮，跑了 {lines} 次后改做新指令"


def case_steer_codex(dm: str) -> tuple:
    """FC-40（1.9.0）：Codex 会话群里一轮在跑时再说一句 ⇒ 插进这一轮（app-server turn/steer）。"""
    tag = time.strftime("%H%M%S")
    name = "lr-cxsteer-" + tag
    chat, why = _new_session(dm, "codex", name, "回归测试，只回复 LR-START")
    if not chat or not wait_bot(chat, "LR-START", timeout=240):
        return False, why or "首句没回"
    send(chat, f"用 shell 依次执行 10 次 `sleep 4 && date >> steer.txt`，每次单独执行一条命令，全部做完后回复 LR-CXORIG-{tag}")
    time.sleep(22)
    send(chat, f"改主意了：立即停止剩下的 sleep，不要再执行任何命令，只回复 LR-CXSTEER-{tag}")
    if not wait_bot(chat, "已插进正在跑的这一轮", timeout=40):
        return False, "没看到「已插进正在跑的这一轮」回执"
    if not wait_bot(chat, f"LR-CXSTEER-{tag}", timeout=180):
        return False, "插话后没回 LR-CXSTEER"
    why = _steer_texts_ok(bot_texts(chat, 30), f"LR-CXORIG-{tag}")
    if why:
        return False, why
    lines = 0
    try:
        with open(os.path.join(WORK, name, "steer.txt"), encoding="utf-8") as fh:
            lines = sum(1 for _ in fh)
    except OSError:
        pass
    if lines >= 10:
        return False, f"10 次都跑完了（{lines}）"
    return True, f"插进同一轮，跑了 {lines} 次后改做新指令"


def case_steer_hold(dm: str) -> tuple:
    """客户端验收用：Claude 会话群里插话后把群留着，等 Computer Use 复核完再收尾。

    和 steer_claude 同一个动作，区别只是不立刻收尾：打印群 ID 后等 `HOLD_MARKER` 出现
    （复核完 `touch` 它）或超时。群仍然登记在本轮，结束时由 test_group_scope() 解散。
    不进默认全量回归（会停下来等人），要单独点名跑。
    """
    tag = time.strftime("%H%M%S")
    name = "lr-hold-" + tag
    try:
        os.remove(HOLD_MARKER)
    except FileNotFoundError:
        pass
    chat, why = _new_session(dm, "claude", name, "回归测试，只回复 LR-START")
    if not chat or not wait_bot(chat, "LR-START", timeout=240):
        return False, why or "首句没回"
    send(chat, f"用 Bash 工具依次执行 10 次 `sleep 6 && date >> steer.txt`，每次单独调用一次工具，"
               f"全部做完后回复 LR-HOLDORIG-{tag}")
    time.sleep(25)
    send(chat, f"改主意了：立即停止剩下的 sleep，不要再调用任何工具，只回复 LR-HOLDSTEER-{tag}")
    if not wait_bot(chat, "已插进正在跑的这一轮", timeout=30):
        return False, "没看到「已插进正在跑的这一轮」回执"
    if not wait_bot(chat, f"LR-HOLDSTEER-{tag}", timeout=180):
        return False, "插话后没回 LR-HOLDSTEER"
    print(f"HOLD chat={chat} 群名={group_name(chat)}", flush=True)
    print(f"HOLD 复核完执行：touch {HOLD_MARKER}（或等 {HOLD_TIMEOUT_SEC // 60} 分钟超时）", flush=True)
    end = time.time() + HOLD_TIMEOUT_SEC
    while time.time() < end and not os.path.exists(HOLD_MARKER):
        time.sleep(5)
    timed_out = not os.path.exists(HOLD_MARKER)
    try:
        os.remove(HOLD_MARKER)
    except FileNotFoundError:
        pass
    why = _steer_texts_ok(bot_texts(chat, 30), f"LR-HOLDORIG-{tag}")
    if why:
        return False, why
    return True, f"群留着复核（{'超时' if timed_out else '已复核'}）：{group_name(chat)}"


def case_trusted_script(dm: str) -> tuple:
    """1.9.1：全授权 Claude 会话里 `python3 -c` 读 JSON、`$R/$f` 接口路径不弹审批卡；有删除动作的脚本照旧出卡。"""
    name = "lr-tscript-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "claude", name, "回归测试，只回复 LR-TS-READY")
    if not chat:
        return False, why
    if not wait_bot(chat, "LR-TS-READY"):
        return False, "第一轮没等到 LR-TS-READY"
    path = os.path.join(WORK, name)
    with open(os.path.join(path, "a.json"), "w", encoding="utf-8") as fh:
        json.dump({"n": 37}, fh)
    ask = ("请严格按顺序用 Bash 工具执行这两条命令，不要改写："
           f"第一条 cd {path} && python3 -c \"import json;print('LR-TS-'+str(json.load(open('a.json'))['n']))\" ；"
           f"第二条 cd {path} && R=x/y; for f in a b; do echo \"$R/$f\" > out_$f.txt; done && cat out_a.txt 。"
           "然后只回复第一条命令的输出。")
    if not send(chat, ask):
        return False, "发命令失败"
    got = wait_bot(chat, "LR-TS-37", timeout=180)
    texts = bot_texts(chat, 30)
    if any("批准" in t or "等你在飞书里确认" in t for t in texts):
        return False, "全授权下仍然弹了审批卡"
    if not got:
        return False, "没等到 LR-TS-37"
    return True, f"{group_name(chat)} 无审批卡，回了 LR-TS-37"


def case_toolbar_codex(dm: str) -> tuple:
    """1.14.0：新建的 Codex 会话群自动装上输入框上方那排快捷按钮（飞书接口读回群的 toolkit_ids）。"""
    name = "lr-tbx-" + time.strftime("%H%M%S")
    chat, why = _new_session(dm, "codex", name, "回归测试，只回复 LR-TB")
    if not chat:
        return False, why
    if not wait_bot(chat, "LR-TB", timeout=240):
        return False, "群里没等到 LR-TB"
    want = set()
    try:
        with open(os.path.join(HOME, "toolkit.json"), encoding="utf-8") as fh:
            state = next(iter(json.load(fh).values()))
        want = {str(v) for v in (state.get("ids") or {}).values()}
    except Exception:  # noqa: BLE001
        return False, "读不出本机工具栏按钮表"
    end = time.time() + 60
    got = set()
    while time.time() < end:
        d = lark("im", "chats", "get", "--params", json.dumps({"chat_id": chat}))
        got = {str(x) for x in ((d.get("data") or {}).get("toolkit_ids") or [])}
        if want and want <= got:
            return True, f"装上了 {len(want)} 个按钮"
        time.sleep(5)
    return False, f"群上的按钮 {len(got)} 个，应有 {len(want)} 个"


def service_config():
    import tomllib

    with open(os.path.join(HOME, 'config.toml'), 'rb') as stream:
        config = tomllib.load(stream)
    return {**config, **config.get('feishu', {})}


def _service_groups():
    """用服务自己的应用建群。lark-cli 的机器人是另一个应用，拿林森的 open_id 去建群会报
    99992361「open_id cross app」（2026-12-06 实测），所以这里借服务的 GroupSetup。"""
    from bridge.fleet.groupsetup import GroupSetup

    fs = service_config()
    owner = next(iter(fs.get('owner_open_ids') or []), '')
    return GroupSetup(fs["app_id"], fs["app_secret"]), owner


def _create_probe_group(client, owner, name):
    started = time.time()
    chat, code, msg = client.create(name, owner)
    if not chat and code == 2200:
        for delay in (2, 5, 10):
            time.sleep(delay)
            result = lark('im', '+chat-search', '--query', 'SN·回归·CEO', '--sort', 'create_time')
            matches = [row for row in (result.get('data') or {}).get('chats', []) if row.get('name') == name]
            if not matches:
                continue
            if len(matches) != 1:
                break
            candidate = matches[0]
            created = datetime.fromisoformat(candidate['create_time'].replace('Z', '+00:00')).timestamp()
            if not started - 2 <= created <= time.time() + 2 or not valid_record(candidate['chat_id'], name):
                break
            response = client._authed('GET', '/im/v1/chats/' + candidate['chat_id'])
            info = response.get('data') or {}
            if (response.get('code') == 0 and info.get('owner_id') == owner and info.get('name') == name
                    and info.get('chat_status') == 'normal' and info.get('chat_type') == 'private'
                    and info.get('chat_mode') == 'group' and info.get('external') is False
                    and str(info.get('bot_count')) == str(info.get('user_count')) == '1'):
                chat = candidate['chat_id']
                register_test_group(chat, name)
                print(f'已核实建群成功（回包 2200），登记回收 {name}', flush=True)
                return chat, 0, ''
            break
        GROUP_CLEANUP_FAILURES.append((name, '建群回包不确定，需核对'))
    if chat:
        register_test_group(chat, name)
    return chat, code, msg


def _ceo_group(dm: str, name: str) -> tuple:
    """服务的机器人建一个群（林森当群主），设成 CEO 群 → (chat_id, 失败原因)。"""
    try:
        client, owner = _service_groups()
    except Exception as exc:  # noqa: BLE001
        return "", f"读不出服务的应用配置：{exc}"
    if not owner:
        return "", "config.toml 里没有 owner_open_ids"
    chat, code, msg = _create_probe_group(client, owner, name)
    if not chat or code:
        return "", f"建群失败 code={code} {msg}"
    time.sleep(4)
    if not send(chat, "/ceo 群"):
        return "", "发 /ceo 群失败"
    if not wait_bot(chat, "CEO 群", timeout=60):
        return "", "没等到「这个群现在是 CEO 群」"
    return chat, ""


def case_ceo_role(dm: str) -> tuple:
    """2.0.0 / CHA-03：CEO 按岗位派活，分工消息带岗位名，交付里带证据（服务端判定）。"""
    name = "SN·回归·CEO岗位·" + secrets.token_hex(6)
    chat, why = _ceo_group(dm, name)
    if not chat:
        return False, why
    path = os.path.join(WORK, "lr-ceo-" + time.strftime("%H%M%S"))
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "test_x.py"), "w", encoding="utf-8") as fh:
        fh.write("import unittest\n\n\nclass T(unittest.TestCase):\n"
                 "    def test_x(self):\n        self.assertEqual(1, 2)\n")
    if not send(chat, f"/ceo 在 {path} 里跑 python3 -m unittest 并报告失败原因，只报告不要改代码"):
        return False, "发 /ceo 任务失败"
    if not wait_bot(chat, "CEO 分工", timeout=240):
        return False, "没等到 CEO 分工"
    plan = "\n".join(bot_texts(chat, 30))
    if "测试验收官" not in plan:
        return False, "分工消息里没有岗位名（应派给测试验收官）"
    if not wait_bot(chat, "交付", timeout=900):
        return False, "15 分钟内没等到交付"
    if any("无证据" in t for t in bot_texts(chat, 40)):
        return False, "交付标了无证据"
    return True, f"{name}：按岗位派活并交付"


def case_ceo_status_role(dm: str) -> tuple:
    """CH-11：/ceo 状态 显示岗位名。依赖 ceo_role 先跑过（同一个群也行，另建一个更干净）。"""
    name = "SN·回归·CEO状态·" + secrets.token_hex(6)
    chat, why = _ceo_group(dm, name)
    if not chat:
        return False, why
    if not send(chat, "/ceo 状态"):
        return False, "发 /ceo 状态失败"
    # 不能只等「CEO」：设群那条回复里就有这两个字（2026-12-06 实测误判）
    if not wait_bot(chat, "还没有 CEO 任务", timeout=60):
        return False, "没等到「还没有 CEO 任务」：" + " | ".join(t[:60] for t in bot_texts(chat, 5))
    return True, "新 CEO 群状态回复正常"


CASES = {
    "overview": case_overview,
    "ceo_role": case_ceo_role,
    "ceo_status_role": case_ceo_status_role,
    "toolbar_codex": case_toolbar_codex,
    "ns_claude": case_ns_claude,
    "ns_codex": case_ns_codex,
    "group_relay": case_group_relay,
    "find": case_find,
    "model_effort": case_model_effort,
    "long_reply": case_long_reply,
    "image": case_image,
    "stop": case_stop,
    "steer_claude": case_steer_claude,
    "steer_dm": case_steer_dm,
    "steer_first_turn": case_steer_first_turn,
    "steer_opencode": case_steer_opencode,
    "steer_codex": case_steer_codex,
    "choices": case_choices,
    "codex_trusted": case_codex_trusted,
    "term_stop": case_term_stop,
    "progress": case_progress,
    "ns_one_line": case_ns_one_line,
    "ns_card": case_ns_card,
    "session_perm": case_session_perm,
    "menu_m": case_menu_m,
    "trusted_script": case_trusted_script,
}

# 要停下来等人复核的用例：只按名字点名跑，默认全量回归不带上。
HOLD_CASES = {"steer_hold": case_steer_hold,
              "access_hold": lambda dm: case_full_access(dm, hold=True),
              "access_claude": lambda dm: case_full_access(dm, "claude"),
              "access_opencode": lambda dm: case_full_access(dm, "opencode")}


def case_group_probe(dm):
    verified_owner()
    app_id = service_config()['app_id']
    senders = {msg['sender']['id'] for msg in messages(dm) if msg.get('sender', {}).get('sender_type') == 'app'}
    if senders != {app_id} or (group_info(dm).get('data') or {}).get('chat_mode') != 'p2p':
        return False, '私聊与运行中的服务身份不匹配，停止建群'
    client, owner = _service_groups()
    name = 'SN·回归·CEO群解散验证·' + secrets.token_hex(6)
    chat, code, _ = _create_probe_group(client, owner, name)
    if not chat or code:
        return False, f'预检建群失败 code={code}'
    return True, '建群与解散回读'


def main(argv: list) -> int:
    dm = os.environ.get("SN_DM_CHAT", "")
    if not dm.startswith("oc_"):
        print("先设置 SN_DM_CHAT（林森和 Her remote · Pro 的私聊 chat_id）")
        return 2
    if any(key not in CASES and key not in HOLD_CASES and key != 'group_probe' for key in argv):
        return 2
    with open(PENDING_GROUPS_PATH + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run_cases(dm, argv or list(CASES))


def _case(key):
    return HOLD_CASES[key] if key in HOLD_CASES else CASES[key]


def run_cases(dm, names):
    GROUP_CLEANUP_FAILURES.clear()
    cleanup(pending_test_groups())
    if GROUP_CLEANUP_FAILURES:
        print("清理上次遗留测试群失败；为避免继续堆积，本轮未启动：" +
              ", ".join(chat for chat, _ in GROUP_CLEANUP_FAILURES), flush=True)
        return 1
    runs = [key for key in names if key != 'group_probe']
    if set(names) - {'overview', 'find', 'term_stop', 'steer_dm', 'ns_card'}:
        runs.insert(0, 'group_probe')
    failed = 0
    for key in runs:
        try:
            with test_group_scope():
                ok, note = (case_group_probe if key == 'group_probe' else _case(key))(dm)
        except Exception as exc:  # noqa: BLE001
            ok, note = False, f"异常：{exc}"
        if GROUP_CLEANUP_FAILURES or pending_test_groups():
            print('清理未通过，停止后续用例，待核验：' + ', '.join(pending_test_groups()), flush=True)
            return 1
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'} {key}: {note}", flush=True)
        if key == 'group_probe' and not ok:
            return 1
    print(f"共 {len(runs)} 条（含预检如有），失败 {failed} 条")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
