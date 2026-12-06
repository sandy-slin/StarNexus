"""把 14 个岗位全部调度上跑一个真任务：StarNexus 2.0.0 发版全流程（真机，4 波）。

一个任务最多 4 个子任务（MAX_SUBTASKS），所以 14 个岗位分 4 波，每波一个 CEO 任务，按真实发版顺序推进：
    1 需求与方案：需求官、架构师、调研员、质量与流程官
    2 实现与验证：开发、评审官、测试验收官、值守官
    3 发布与记录：发布官、运维管家、文稿官
    4 管理线汇总：幕僚长、周报官、人才助理

每波都是真会话、真岗位、真证据；前一波的交付摘要作为后一波的输入。
董事长（林森）这一轮只需要看 CEO 群：每波的看板卡、交付卡都在群里。

    SN_DM_CHAT=<私聊 chat_id> python3 tests/live/chairman_all_roles.py [波号 ...]

红线（写进每个波的指令里）：不合 main、不打标签、不部署、不给任何人发消息、不改 ~/.carher-feishu-agent。
报告：~/work/AI_native/live-regression/all-roles-<时间>.md
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))

from tests.live.live_regression import (  # noqa: E402
    HOME, WORK, _ceo_group, send,
)

REPO = "/Users/LinSen/work/remote_control-wt/ceo-cards"
LIMITS = ("红线：不要合并到 main、不要打版本标签、不要运行 deploy.py / selfupgrade.py、"
          "不要给任何人或群发飞书消息、不要改 ~/.carher-feishu-agent 下的任何东西。"
          "需要这些动作时只写在交付里，由董事长决定。")

WAVES = [
    {
        "key": "1",
        "name": "需求与方案",
        "roles": ["需求官", "架构师", "调研员", "质量与流程官"],
        "goal": (
            "【第 1 波：需求与方案】给 StarNexus 2.0.0（董事长模式）做发版前的需求和方案复核。"
            f"代码在 {REPO}，读 docs/product/chairman-prd.md、chairman-architecture.md、chairman-test-plan.md。"
            "派 4 个子任务，每个交给一个岗位，各自只做自己那份：\n"
            "1 需求官：核对 CH-01~42 里标 P0 的需求，逐条说「已实现 / 部分 / 没做」，证据给文件和行号；"
            "补齐缺的验收句。\n"
            "2 架构师：核对实现和 chairman-architecture.md 是否一致（roles.py、evidence.py、ceocards.py、"
            "ceo_ui.py、ceo.py 的改动），列出偏差和最小修正建议。\n"
            "3 调研员：查 Multica 和 Orca 最新版（GitHub），看它们的任务台账 / 岗位模型这两个月有什么变化"
            "值得 2.3 借鉴，每条结论标来源和可信度。\n"
            "4 质量与流程官：按仓库 AGENTS.md 的门禁和 Obsidian 研发流程（研发流程/00-总览、09-决策、通知策略）"
            "检查这次 2.0.0 的过程合规性，出差距清单。\n" + LIMITS
        ),
    },
    {
        "key": "2",
        "name": "实现与验证",
        "roles": ["开发", "评审官", "测试验收官", "值守官"],
        "goal": (
            "【第 2 波：实现与验证】接着第 1 波的结论，做 StarNexus 2.0.0 的实现收尾和验证。"
            f"代码在 {REPO}（分支 claude/ceo-cards，已有提交）。派 4 个子任务：\n"
            "1 开发：在当前分支上修一个第 1 波指出的小问题（挑最小、最确定的一个），先写会失败的测试再改，"
            "提交到当前分支（只 commit，不 push、不合并）。没有值得修的就说明理由，不要为改而改。\n"
            "2 评审官：评审 claude/ceo-cards 相对 origin/main 的全部改动，只拦会让验收失败或线上出事的问题，"
            "每条给文件、行号、失败场景。不改代码。\n"
            "3 测试验收官：跑全量单元测试（服务 venv），再跑 tests/live/chairman_e2e.py 里的 e2e1，"
            "报告命令、通过 / 失败条数和失败原文。\n"
            "4 值守官：查本机 StarNexus 服务健康：current 指向哪个版本、服务在不在、最近一小时日志里的"
            "ERROR / WARNING 有哪些、有没有和 2.0.0 相关的异常。只读，不重启。\n" + LIMITS
        ),
    },
    {
        "key": "3",
        "name": "发布与记录",
        "roles": ["发布官", "运维管家", "文稿官"],
        "goal": (
            "【第 3 波：发布与记录】为 StarNexus 2.0.0 做发版准备和对外材料草稿。派 3 个子任务：\n"
            f"1 发布官：在 {REPO} 上做发版前检查（不执行发版）：确认分支基于最新 origin/main、"
            "单元测试状态、待办的回归项，写出一份发版清单（每一步的命令和预期结果），"
            "并明确说明还缺董事长的合入授权（D7）。禁止真的合并、打标签或部署。\n"
            "2 运维管家：检查本机为 2.0.0 做好准备没有：lark-cli 授权状态和到期时间、磁盘空间、"
            "~/.carher-feishu-agent 下 releases 目录占用、roles 记忆目录是否存在。只读，不清理、不生成授权链接。\n"
            f"3 文稿官：读 {REPO}/docs/product/chairman-prd.md，写一份 2.0.0 发版说明草稿（给董事长看，"
            "500 字以内）：这版能做什么、和 1.18.0 的区别、还缺什么。写成飞书文档，把链接放在交付里。\n"
            + LIMITS
        ),
    },
    {
        "key": "4",
        "name": "管理线汇总",
        "roles": ["幕僚长", "周报官", "人才助理"],
        "goal": (
            "【第 4 波：管理线汇总】把前三波的结果变成董事长要看的东西。派 3 个子任务：\n"
            f"1 幕僚长：汇总前三波各岗位的交付（在 {HOME}/ceo_missions.json 里能读到），"
            "出一份一页纸：做完了什么、还缺什么、要董事长拍板的事（每条给推荐答案）。\n"
            "2 周报官：写一份 StarNexus 本周进展周报草稿（本周窗口 2026-11-30 至 12-06）：进展、偏差和风险、"
            f"下周计划，素材只用 {REPO} 的 git log 和 docs/product 下的文档，每条有来源。写成飞书文档，链接放交付里。\n"
            f"3 人才助理：读 {REPO}/bridge/roles/ 下 14 个岗位定义，评估这套岗位设置："
            "哪些岗位职责重叠、哪些关键能力没人负责、哪个岗位的「做完标准」写得不够可验证，"
            "给出调整建议（改哪个文件的哪一段）。\n" + LIMITS
        ),
    },
]


def group_for(name: str) -> tuple:
    return _ceo_group("", f"SN·回归·全岗位·{name}·{time.strftime('%H%M%S')}")


def mission_of(chat: str) -> dict:
    """服务端的任务记录（ceo_missions.json）里这个群最新的任务。"""
    try:
        with open(os.path.join(HOME, "ceo_missions.json"), encoding="utf-8") as fh:
            rows = [m for m in json.load(fh).get("missions") or [] if m.get("chat_id") == chat]
    except (OSError, ValueError):
        return {}
    return max(rows, key=lambda m: m.get("created_at", 0)) if rows else {}


def wait_mission(chat: str, timeout: float) -> dict:
    """🔴 2026-12-06 实测：原来等群消息里出现「交付」二字，分工消息里岗位说明就有这两个字 ⇒
    55 秒误判第 1 波通过，第 2 波在第 1 波还在跑时就开了。改成看服务端任务状态。"""
    end = time.time() + timeout
    m = {}
    while time.time() < end:
        m = mission_of(chat)
        if m.get("state") in ("done", "failed", "cancelled", "waiting_human", "interrupted"):
            return m
        time.sleep(20)
    return m


def summarize(m: dict) -> str:
    out = [f"任务状态 {m.get('state')}，第 {m.get('round')} 轮"]
    for sub in m.get("subtasks") or []:
        ev = "有证据" if sub.get("evidence") else "无证据"
        out.append(f"- {sub['n']} {sub.get('role_name', '')} {sub.get('state')} {ev}："
                   + " ".join(str(sub.get("result", "")).split())[:300])
    if m.get("report"):
        out.append("CEO 结论：" + " ".join(str(m["report"]).split())[:800])
    if m.get("question"):
        out.append("CEO 在问：" + " ".join(str(m["question"]).split())[:400])
    return "\n".join(out)


def run_wave(wave: dict, carry: str, chat: str = "") -> dict:
    out = {"key": wave["key"], "name": wave["name"], "roles": wave["roles"], "ok": False,
           "chat": chat, "note": "", "plan": "", "report": "", "seconds": 0}
    t0 = time.time()
    if not chat:
        chat, why = group_for(wave["name"])
        if not chat:
            out["note"] = why
            return out
        out["chat"] = chat
        goal = wave["goal"] + (f"\n\n【上一波的结论，供参考】\n{carry[:1500]}" if carry else "")
        if not send(chat, "/ceo " + goal):
            out["note"] = "发 /ceo 任务失败"
            return out
    m = wait_mission(chat, timeout=4200)
    out["seconds"] = round(time.time() - t0)
    out["report"] = summarize(m)
    out["plan"] = "\n".join(f"{s['n']}. {s.get('title')} → {s.get('role_name')}" for s in m.get("subtasks") or [])
    names = [s.get("role_name") for s in m.get("subtasks") or []]
    missing = [r for r in wave["roles"] if r not in names]
    done = [s for s in m.get("subtasks") or [] if s.get("state") == "done"]
    out["missing"] = missing
    if m.get("state") not in ("done", "waiting_human"):
        out["note"] = f"任务没结束：{m.get('state') or '找不到任务'}"
    elif missing:
        out["note"] = "这些岗位没被派到：" + "、".join(missing)
    elif len(done) < len(m.get("subtasks") or []):
        out["note"] = f"{len(m['subtasks']) - len(done)} 个子任务没做成"
    else:
        out["ok"] = True
        out["note"] = "交付" if m.get("state") == "done" else "CEO 问董事长"
    return out


def main(argv: list) -> int:
    # 用法：chairman_all_roles.py [波号 ...]；接着等一个已经在跑的波：波号=chat_id（例如 1=oc_xxx）
    attach = dict(a.split("=", 1) for a in argv if "=" in a)
    keys = [a.split("=", 1)[0] for a in argv] or [w["key"] for w in WAVES]
    os.makedirs(WORK, exist_ok=True)
    results, carry = [], ""
    for wave in WAVES:
        if wave["key"] not in keys:
            continue
        r = run_wave(wave, carry, attach.get(wave["key"], ""))
        results.append(r)
        carry = r["report"][:1500]
        print(f"{'PASS' if r['ok'] else 'FAIL'} 波{r['key']} {r['name']}（{r['seconds']}s）：{r['note']}",
              flush=True)
    lines = [f"# 14 个岗位全调度 · StarNexus 2.0.0 发版全流程 {time.strftime('%Y-%m-%d %H:%M')}", ""]
    for r in results:
        lines += [f"## 波{r['key']} {r['name']} {'✅' if r['ok'] else '❌'}（{r['seconds']} 秒）", "",
                  f"- 岗位：{'、'.join(r['roles'])}", f"- CEO 群：{r['chat']}", f"- 结果：{r['note']}", "",
                  "### 分工", "```", r["plan"][:1200], "```", "", "### 交付", "```", r["report"][:3000], "```", ""]
    path = os.path.join(WORK, f"all-roles-{time.strftime('%Y%m%d-%H%M%S')}.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    print("报告：", path)
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
