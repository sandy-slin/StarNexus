# 董事长模式 2.0.0 发版清单（待主人授权 D7）

候选：`claude/ceo-fixes` @ `4bb6650`，已部署为本机 `dev-4bb6650`。基于最新 `origin/main`（50013e0），领先 31 个提交。

## 已完成（都在 4bb6650 上）
- 单测 724 条全过；合并演练：no-ff 合入 main 无冲突，合入后单测 724 条全过。
- L2 端到端 e2e1~4 全过；L3 `ceo_role`、`ceo_status_role`、`trusted_script`、`codex_trusted`、`ns_one_line` 全过。
- 独立评审（Codex gpt-6-sol，不同模型）：5 条已处理（4 修 1 按设计保留）。
- 阶段一回归：分支没有引入新问题；main 1.18.0 上原有的 3 条失败中 2 条已修，1 条（steer_opencode）是 opencode 个人配置。

## 发版前仍缺（都要主人在场）
1. 屏幕解锁后用 Computer Use 实测 CEO-01~05、CEO-10、CHA-11、CHA-12。
2. 主人授权合入（D7）。
3. 主人拍板 Q6（岗位允许范围）、Q11（岗位没加载时证据门禁）：不拍板就按现状（放行 / 不开）发版，之后可改。

## 授权后的命令（按 docs/dev-release.md）
```bash
cd /Users/LinSen/work/remote_control
git fetch origin && git merge-base --is-ancestor origin/main claude/ceo-fixes   # 必须成立；不成立先把 main 合进分支并重跑回归
git checkout main && git pull --ff-only origin main
git merge --no-ff claude/ceo-fixes -m "Merge claude/ceo-fixes: 董事长模式 CEO 编排（2.0.0）"
git tag -a 2.0.0 -m "2.0.0 董事长模式：14 个专职岗位、CEO 卡片、证据门禁"   # 合入后第一件事
git fetch origin && git pull --rebase origin main                          # 推送前先同步远端；有新提交就重跑测试
git push origin main && git push origin 2.0.0
~/.carher-feishu-agent/venv/bin/python ~/.carher-feishu-agent/current/tools/deploy.py --from github 2.0.0
~/.carher-feishu-agent/venv/bin/python ~/.carher-feishu-agent/current/tools/deploy.py --status   # current 指向 2.0.0、服务 running
# 之后清理：git worktree remove ../remote_control-wt/{ceo-chairman,ceo-cards,ceo-fixes}；已合并的分支删除
```
注意：本机每 6 小时按最新标签自升级；标签推送后不可撤回，出问题只能发 2.0.1。
