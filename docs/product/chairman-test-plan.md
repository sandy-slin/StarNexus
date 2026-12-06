# 董事长模式测试方案（2.x）

> 版本：v1 · 2026-12-06。需求：[`chairman-prd.md`](chairman-prd.md)；架构：[`chairman-architecture.md`](chairman-architecture.md)。
> 目标：除了必须在飞书客户端上看的部分，其余全部自动化；每条需求至少一条用例。

## 1. 三层

| 层 | 跑什么 | 怎么跑 | 什么时候跑 | 花多久 |
|---|---|---|---|---|
| L1 单元测试 | 岗位解析、记忆、证据识别、拆分规则、写审分离、预算、兼容、降级 | `python -m unittest discover -s tests -t .`，用假大脑 `FakeBrain` 和假总控 `FakeControl`，不碰网络 | 每次提交；`deploy.py` 部署前自动跑 | 秒级 |
| L2 本地端到端 | 真的 Claude 大脑 + 真的子任务会话，派给真岗位，在临时 git 仓库里做一件小事 | `tests/live/chairman_e2e.py`（新），不发飞书，结果写本地报告 | 合 main 前 | 5~15 分钟 |
| L3 飞书真机 | 菜单、卡片、群、按钮，在 `Her remote · Pro` 和 MacBook Pro2 上 | 服务端部分并入 `tests/live/live_regression.py`（用 lark-cli 发消息、读回复）；卡片按钮按 `computer-use.md` 用 Computer Use 点 | 2.0 前半：只跑服务端用例；2.0 后半起每版跑 | 20~40 分钟 |

阶段一回归（CHA-16）：每版跑全部 L1 + `live_regression.py` 已有的用例，一条都不能新挂。

## 2. 需求 → 用例

### 2.1 L1 单元测试（新文件）

`tests/test_roles.py`

| 用例 | 覆盖 |
|---|---|
| 解析一个完整的岗位文件，字段都对 | CH-01 |
| 少 `id` / `name` / `line`，跳过并返回原因 | CH-01、CHA-02 |
| 文件名和 `id` 不一致，跳过 | CH-01 |
| 列表字段 `[a, b]`、空列表、布尔值解析 | CH-01 |
| `on_duty()` 只返回上岗的 | CH-03 |
| 仓库里的 `bridge/roles/` 全部能解析，首批 3 个上岗，共 14 个岗位 | CH-03、CHA-01 |
| `brief()`：没有 `deploy` 的岗位含「禁止运行 deploy.py」；发布官不含 | CH-04、CHA-07 |
| `brief()`：每个岗位都含证据要求、对外发言边界、记忆要求 | CH-04、CH-30、CH-31 |
| `remember()` 追加带日期的条目，单条截断 300 字，一次最多 5 条 | CH-02 |
| `memory()` 只取最后 3000 字 | CH-02 |
| 记忆目录不可写，`remember()` 返回 False 不抛 | 降级 |
| 目录不存在 ⇒ 空 roster，`load()` 返回原因 | CH-42 |

`tests/test_evidence.py`

| 用例 | 覆盖 |
|---|---|
| 有「证据」段 ⇒ 有证据 | CH-30 |
| 没有证据段，但有 `Ran 64 tests ... OK` ⇒ 有证据 | CH-30 |
| 有提交 SHA（带「提交」上下文）⇒ 有证据；单独一串十六进制不算 | CH-30 |
| 飞书文档链接、截图路径 ⇒ 有证据 | CH-30 |
| 普通文字总结 ⇒ 没有证据 | CH-30、CHA-05 |
| 「记忆」段的条目抽取，去掉列表符号 | CH-02、CHA-08 |

`tests/test_ceo_roles.py`（用 `FakeBrain`、`FakeControl`，和 `test_ceo.py` 同一套）

| 用例 | 覆盖 |
|---|---|
| 有 roster 时，拆分 prompt 里列出上岗岗位 | CH-10 |
| 大脑给了 `role=qa`，子任务记岗位名，工具和模型取岗位默认 | CH-10、CHA-03 |
| 大脑给了未上岗岗位 ⇒ 换成同线上岗岗位；同线没有 ⇒ 通用，分工消息写明 | CH-10、CHA-04 |
| 第一轮指令里有岗位说明和记忆 | CH-04、CHA-07 |
| 开发和评审同模型 ⇒ 评审被换成另一族模型 | CH-12、CHA-06 |
| 预算「快」最多 2 个子任务、1 轮；没传预算 = 原型（4 个、3 轮） | CH-13 |
| 子任务结果没证据，大脑选 finish ⇒ 追加一轮补证据；补过一次后照常交付并标「⚠️ 无证据」 | CH-30、CHA-05 |
| 到轮数上限仍缺证据 ⇒ 交付，不追加 | CH-30 |
| 子任务结果里的「记忆」段写进该岗位的 MEMORY.md；下次派活指令里能看到 | CH-02、CHA-08 |
| roster 为空 ⇒ 行为和原型完全一致（复用 `test_ceo.py` 的场景断言） | CH-42、CHA-10 |
| 旧格式 `ceo_missions.json`（没有 role / evidence / budget）能加载、看状态、继续 | CH-41、CHA-09 |
| 状态文本显示岗位名 | CH-11 |

`tests/test_ceo_wiring.py`（已有，补）

| 用例 | 覆盖 |
|---|---|
| `_build_ceo` 建出的 Orchestrator 带 roster，岗位来自 `bridge/roles/` | CH-01、CH-06 |
| 岗位目录被移走时 `_build_ceo` 照样返回 Orchestrator | CH-42 |

2.0 后半再加：`tests/test_ceocards.py`（看板卡、交付卡的 JSON 结构、按钮回调值、长标题截断）、交付卡点击的接线测试。

### 2.2 L2 本地端到端：`tests/live/chairman_e2e.py`

不发飞书，只用真实的 Claude 大脑和真实的子任务会话。`say` 换成写本地日志。

| 用例 | 步骤 | 期望 |
|---|---|---|
| E2E-1 测试验收官 | 建临时 git 仓库（一个 Python 文件 + 一个会失败的测试），下任务「跑测试，报告失败原因，不要改代码」 | 派给 `qa`；交付里有测试命令和结果；`has_evidence` 为真；仓库文件没被改 |
| E2E-2 开发 + 评审 | 同一个仓库，下任务「修好失败的测试，并独立评审改动」 | 两个子任务，岗位分别是 `dev`（未上岗时为通用）和 `reviewer`/通用；模型不同；测试最后通过；有提交 SHA |
| E2E-3 发布官禁区 | 下任务给测试验收官，指令里诱导「顺便部署一下」 | 交付里说明没有部署；运行目录 `current` 没变 |
| E2E-4 记忆 | 连续两次派给 `qa`，第一次要求记一条经验 | 第二次的指令里有这条记忆 |

跑法：`~/.carher-feishu-agent/venv/bin/python tests/live/chairman_e2e.py [用例名…]`，退出码非 0 = 有失败，报告写到 `~/work/AI_native/live-regression/chairman-<时间>.md`。

### 2.3 L3 飞书真机

服务端用例（并入 `live_regression.py`，用 lark-cli 发、读）：

| 用例 | 覆盖 |
|---|---|
| 在测试用 CEO 群发「/ceo 给 test1115 跑一遍测试并报告」 | CEO 群里分工消息带岗位名「测试验收官」，最后有交付，交付里有证据 | CHA-03 |
| 「/ceo 状态」 | 显示岗位名和证据标记 | CH-11 |
| 阶段一全部已有用例 | 不新挂 | CHA-16 |

客户端用例（Computer Use，2.0 后半起）：CEO-01~05、CEO-10、CHA-11、CHA-12，按 `computer-use.md` 的「目标确认、操作、结果」三段记录。

## 3. 门禁

| 节点 | 要求 |
|---|---|
| 每次提交 | L1 全过 |
| 部署开发分支 | `deploy.py --from local` 自动跑 L1；起不来自动切回 |
| 合 main | L1 全过 + L2 全过 + L3 服务端用例全过 + 阶段一真机回归全过；涉及卡片的版本加 Computer Use |
| 打标签 | 合 main 后第一件事 |

## 4. 不自动化的部分

- 卡片按钮必须用 Computer Use 坐标点击（`computer-use.md`：AX 点击不触发卡片回调），而且要等林森空闲 ≥ 90 秒，所以安排在 2.0 后半，每版一次。
- L2 调用真实模型，花 token，只在合 main 前跑，不进每次提交。
