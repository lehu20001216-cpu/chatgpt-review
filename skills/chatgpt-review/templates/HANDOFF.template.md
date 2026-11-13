# 任务状态：{{TITLE}}

- task_id: {{TASK_ID}}
- 模式：GitHub Review；不可读取远端时 ZIP 备用。
- 仓库 / remote：待核对。
- 功能分支 / base：待核对，不在默认分支开发。
- 同任务 Draft PR：尚未创建。
- 最近已发布 SHA / 已审查 SHA：尚无。本轮 head 以 PR/API 为准。
- 推送与 PR 操作许可：尚无，完成本地准备后请求明确许可。
- 状态：WAITING_PLAN
- 更新：{{UPDATED}}
- 决策版本：1
- 已交付轮次：0
- 待用户决定 feedback_id：暂无
- 最近一次用户决定：暂无
- 上次包身份：尚未打包；本轮快照身份以包内 PACKAGE_INFO.json 为准。
- 执行端：填写当前 Agent。
- 协调与审查端：ChatGPT。

## 当前目标

{{TITLE}}

范围、原始用户需求与验收见 TASK_BRIEF.md。

## 已核实进度

任务记录已初始化，尚未实施或验证。收到每条 GPT 回复后，记录完整反馈与输入版本，状态切换为 `WAITING_USER_DECISION`。

本地基线：待核对 Git 状态或非 Git 项目状态。

## 实现与决定

| 文件或工作项 | 当前事实 | 原因或决定 | 证据 |
|---|---|---|---|
| 尚无改动 | 未开始 | 先核对项目与验收 | TASK_BRIEF.md |

## 遗留发现与反馈

尚无审查反馈。每条 GPT 回复保留原文、`feedback_id`、发现 ID、输入版本、用户决定、处置与复核证据，原始反馈存入 feedback/。GPT 结论不代替用户决定。

## 阻塞与未验证内容

实现、测试与运行行为均未验证。

## 材料索引

- TASK_BRIEF.md：需求与授权范围。
- REVIEW_REPORT.md：实际变更和测试证据。
- TEST_RESULTS.md：实际测试输出、被测源码版本与凭据扫描。
- CHATGPT_BRIEF.md：新 ChatGPT 聊天续接摘要。
- logs/：检查输出，如有。

## 下一步

读取项目入口与配置，把真实范围和 A-001 验收方法写入 TASK_BRIEF.md。

预期结果：明确允许修改的文件、真实检查命令及基线结果。
