发现 5 个会影响验收或线上安全的问题，不能放行。

**阻断**

- **CEO 入口没有主人权限校验** — [bridge/app.py:5123](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/app.py:5123)、[bridge/app.py:5162](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/app.py:5162)
  - 失败场景：普通成员在已标记的 CEO 群发送普通消息，或发送 `/ceo 停`、`/ceo 继续`、`/ceo 退出`、`/ceo 任务`。
  - 错误结果：代码只判断 `scope` 和 `ceo.is_ceo_chat(chat_id)`，不判断发送者是否为 `owner_open_ids`；普通成员可以创建/推进任务、停止任务、恢复任务，甚至取消 CEO 群标记。
  - 最小修法：在 `_handle_ceo_command` 和 `_maybe_ceo_text` 入口统一校验当前发送者为主人；非主人只允许查看必要状态，不能改变 CEO 状态或派发任务。

- **路径闸门可被 `${HOME}` 形式绕过** — [bridge/approval.py:832](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/approval.py:832)、[bridge/pathguard.py:193](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/pathguard.py:193)
  - 失败场景：命令 `cat ${HOME}/secret` 或 `cat ${HOME}` 进入候选路径扫描。
  - 错误结果：无条件 `rstrip(',;)]}')` 把 `${HOME}` 截成 `${HOME`，随后展开变量正则匹配失败，路径不会进入 workspace 越界检查，可能直接放行工作区外访问。
  - 最小修法：保留原 token 做安全检查；如需兼容包裹标点，只能把去标点结果作为额外候选，不能替换原值，也不能在展开变量检查前破坏 `${...}` 结构。

- **证据门禁在岗位注册表不可用时完全失效** — [bridge/fleet/ceo.py:805](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/fleet/ceo.py:805)、[bridge/fleet/ceo.py:923](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/fleet/ceo.py:923)、[bridge/fleet/ceo.py:668](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/fleet/ceo.py:668)
  - 失败场景：岗位目录加载失败或 `roster=None`，CEO 退回通用会话；子任务成功返回“已完成”但没有提交 SHA、测试结果或截图。
  - 错误结果：无岗位时创建的子任务没有 `role` 字段，`_one()` 不写 `evidence`，复核的 `lacking` 条件也只检查带 `evidence` 键的任务，CEO 可直接交付无证据结果。
  - 最小修法：证据字段和证据检查对所有子任务启用，不应依赖岗位是否加载；岗位只是分工信息，不是证据门禁开关。

**应修**

- **CEO 卡片回调在缺少聊天上下文时可操作任意任务** — [bridge/ceo_ui.py:292](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/ceo_ui.py:292)
  - 失败场景：伪造或异常卡片回调没有 `open_chat_id`，但携带已知任务 ID，点击 `accept`、`reject`、`stop` 或 `resume`。
  - 错误结果：条件写成 `(chat_id and m.get("chat_id") != chat_id)`；`chat_id == ""` 时跳过归属检查，随后直接按任务 ID 操作。
  - 最小修法：要求 `chat_id` 非空且必须严格等于 `m["chat_id"]`；任务读取和归属校验放在 `ceo.store.lock` 内完成，避免并发删除/变更造成 TOCTOU。

- **下任务卡选择的项目没有被强制绑定** — [bridge/ceo_ui.py:275](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/ceo_ui.py:275)、[bridge/ceo_ui.py:282](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/ceo_ui.py:282)、[bridge/fleet/ceo.py:760](/Users/LinSen/work/remote_control-wt/ceo-fixes/bridge/fleet/ceo.py:760)
  - 失败场景：主人在卡片中选择项目 A，但提交后只把项目显示名拼进 `goal`；CEO 大脑返回 `project: 1`，或任务文本中没有明确项目约束。
  - 错误结果：`Orchestrator._plan()` 仍从全部可用项目中按模型返回的序号选择，子任务可能在项目 B 执行。项目选择无法作为可靠的工作目录权限边界。
  - 最小修法：把草稿选中的项目路径/受控项目 ID 作为任务字段落盘，并在 `_plan()` 中强制所有子任务使用该项目；若产品允许多项目，应显式记录并校验允许集合，而不是依赖 CEO 模型自行选择。

**已核对的风险类别**

- 状态机、暂停/恢复、审批续跑、证据门禁：发现上述证据门禁问题。
- CEO 后台线程与事件循环交界：重点检查了 `approved()`、卡片异步调度和子任务群创建，未另发现可确定阻断的问题。
- 卡片权限与任务归属：发现缺少主人入口校验及缺失 `chat_id` 校验问题。
- 路径安全：发现 `${HOME}` 被截断导致的闸门绕过。
- 阶段一新建会话、会话群、审批、菜单回归：未发现比上述问题更确定的新增回归。

未修改任何文件，未提交、推送或运行部署。