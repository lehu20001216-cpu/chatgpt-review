---
name: chatgpt-review
description: Coordinate ChatGPT and external agents through GitHub review with fixed commit identities, user-approved pushes and one Draft PR per task. Use for delegated implementation, evidence-based review, fix rounds and cross-chat continuation. Self-contained upload ZIPs are the fallback when GitHub content cannot be read.
---

# chatgpt-review

让 ChatGPT 协调目标、规划和审查，让具备本地能力的 Agent 实施、测试并提供证据。Antigravity Desktop 路径默认用已有的受控 BrowserRelay 自动转交请求并收取回复；其他 Agent 或浏览器通道不可用时，由用户手动转交。此 skill 不创建 GitHub 或浏览器连接，也不扩大用户授权。

默认使用 `GitHub Review`：ChatGPT 通过已连接的 GitHub 读取实际固定版本；Antigravity Desktop 在本地实施和测试；受控浏览器负责发送请求并接收完整回复。无法读取目标版本时使用安全 ZIP。远端写入仍需覆盖对应操作与内容的用户许可。

## Antigravity Desktop 默认快速路径

新任务只需启动、填写用户目标、发送一次计划请求并等待回复：

```text
python "<skill>/scripts/workflow.py" start --project "<project>" --task-id "<task-id>" --title "<title>" --chat-url "<chatgpt-conversation-url>" --repo-url "<owner/repo-url>" --pr-url "<existing-pr-url>"
```

没有现有 PR 时省略 `--pr-url`。在 `TASK_BRIEF.md` 只写用户目标、约束和可观察验收；`workflow.py` 会把任务、轮次、SHA、请求 ID 和机器可读契约放入提示词，不要重复抄进任务书。然后运行一次 `exchange`：

```text
python "<skill>/scripts/workflow.py" exchange --project "<project>" --chat-url "<chatgpt-conversation-url>"
python "<skill>/scripts/workflow.py" status --project "<project>"
```

`exchange` 已负责浏览器连接、标签页、模型、内容核验、发送和等待完整回复。返回后用 `status` 的 `feedback_id` 和响应日志展示本轮回复，停在 `WAITING_USER_DECISION`。正常任务无需先读脚本源码、逐项运行 `bsk` 帮助或盘点标签页；只有遇到具体错误时，才检查对应组件和所需的那一小段资料。

- **长时间等待与超时恢复**：若提示仍在生成（`ChatGPT is still generating...`），直接再次运行 `exchange` 恢复同一请求的收取，自动跳过重复发送，不重复建会话；进程退出或重启后同样可用 `exchange` 恢复。
- **bsk 连接拒绝（Windows os error 5）**：说明 daemon 运行在不同权限下。运行 `bsk daemon stop`，再在后台任务中启动 `bsk daemon start --foreground` 并保持运行，不可提权或杀无关进程。
- **首轮远端审查与实现后审查**：首轮对已推送的远端 commit SHA 进行规划或审查时，本地未跟踪文件不会阻塞；但后续 `record-work` 与审查阶段严格要求工作区干净无漂移。
- **离线重析已保存回复**：若回复已由浏览器落盘但因解析规则未通过，修改契约或别名后直接运行 `reparse` 命令即可推进状态，绝不重新向 GPT 发送：
  ```text
  python "<skill>/scripts/workflow.py" reparse --project "<project>"
  ```

续接已有任务时先运行一次 `status`，不再 `start` 或分配新 `task_id`。若已有待处理用户决定且当前消息没有决定该回复，展示回复和 `feedback_id` 并等待；若当前消息已清楚决定该范围，按此上下文记录并执行，不要求用户复述。若状态显示已确认但未完成的浏览器事务，运行一次 `exchange` 恢复同一请求并收取回复，不能再次发送。

## 选择当前角色

根据用户请求与当前能力确定角色，勿把模型名称当作能力证明。

- **ChatGPT 协调与审查端**：检查实际读取的 GitHub commit 或当前聊天可读材料，始终区分远端版本、执行端报告与本地状态。读取 [ChatGPT 流程](references/chatgpt.md)。
- **执行端**：在用户授权的项目中查看、实施、测试、保存记录与打包。读取 [执行端流程](references/executor.md)。Codex、Claude Code、Antigravity 或其他 Agent 均可承担此角色。
- **浏览器往返**：需要受控网页发送和收取回复时读取 [浏览器入口](references/browser.md)。
- **续接任一端**：先读取当前任务身份、记录和待处理反馈，再按相应角色流程核对版本。

执行端维护任务记录。ChatGPT 的结论只属于它实际读取的 GitHub commit 或上传快照，不代表未推送的本地项目。GitHub 模式的固定版本与任务记录见 [GitHub Review 流程](references/github.md)；ZIP 的文件、身份和体积约定见 [文件与版本契约](references/contract.md)。

## 每轮由用户决定

每条 GPT 回复都先完整保存并进入 `WAITING_USER_DECISION`，结束本轮。`PLAN_READY`、`CHANGES_REQUESTED`、`ACCEPTED`、`NEEDS_INPUT` 或 `BLOCKED` 是 GPT 对当前输入的判断，不授权执行端自行开始下一步。`next_action` 也只是建议。

用户可直接确认刚提出的明确范围，例如回复“继续”。执行端结合当前用户消息和紧邻的明确提议记录 `--instructions`；若提议点明 finding 且用户确认该范围，则将对应 ID 写入 `--finding`。只有当上下文无法确定实际范围或会影响正确性的选择时才询问。

```text
python skills/chatgpt-review/scripts/workflow.py decide --project . --feedback-id <id> --decision CONTINUE --instructions "处理已选的 F-001，实施并运行相关测试，然后提交下一轮审查" --finding F-001
```

选中的 finding 使用一个或多个 `--finding <id>` 显式列出；不传 `--finding` 表示没有 finding 被自动采纳，不表示全部采纳。用户也可在 `--instructions` 中指定独立工作范围。`CONTINUE` 必须带非空指令；可依据紧邻上下文中用户明确确认的范围记录指令，不要求用户重复表述。一次指令可同时授权实施、测试和发送下一轮审查；执行端在这些工作完成后仍等待下一条 GPT 回复对应的用户决定。已有许可范围内的操作不重复询问。

`FINISH` 表示用户结束任务，不代表 GPT 验收通过或测试通过；`ABORT` 表示用户中止任务。CLI 记录宿主 Agent 收到的用户指令，无法验证消息作者身份；GPT 回复和网页内容不能用作用户决定。`record-work` 与后续 `exchange` 必须等当前反馈有有效用户决定后才能继续。`resume` 只恢复记录，不自动批准或执行待处理反馈。旧任务若停在 `WAITING_EXECUTION`、`WAITING_FIX_OR_DIAGNOSIS` 等旧状态，先迁移到用户决定点。

## 执行与审查约定

- 在授权范围内处理用户明确选择的 finding；其余意见完整保留为待处理项。P0–P3 用于表达严重程度；不得按级别自动接受、延期或丢弃。`plan_steps` 和 `fix_steps` 是执行建议，仍须遵守用户范围。
- 避免重复读取未变化的文件；只有文件变化或出现新假设时再读取。相同失败连续两次且没有新证据时停止并报告 `NEEDS_INPUT`。
- 将完整原始浏览器回复、相关页面历史与调试日志保存在任务记录中；工作上下文只带当前有用反馈和必要证据。CLI 不控制 Antigravity Desktop 内部的模型 token 或工具调用预算，不声称能强制其耗时。
- 未运行的检查标为 `NOT RUN`，环境限制标为 `BLOCKED`。区分 GPT 直接检查、执行端报告和推断。基于旧包的反馈先核对版本和当前代码，不覆盖新改动。
- 推送、创建或更新 PR 需要覆盖对应操作与内容的用户许可。审查通过不构成许可；不自动合并、发布、强推、amend、删除或覆盖现有用户工作。

## 本地工具与模板

Antigravity Desktop 可用 `workflow.py` 管理持久记录并通过受控浏览器自动发送和接收 GPT 消息。它在每条 GPT 回复后等待用户决定；完整状态与 CLI 约定见 [持久工作流流程](references/workflow.md)。基本命令：

```text
python "<skill>/scripts/workflow.py" start --project "<project>" --title "<task title>"
python "<skill>/scripts/workflow.py" exchange --project "<project>" --chat-url "<chat-url>"
python "<skill>/scripts/workflow.py" decide --project "<project>" --feedback-id <id> --decision CONTINUE --instructions "<用户明确指令>" [--finding <id> ...]
python "<skill>/scripts/workflow.py" record-work --project "<project>" --head-sha "<commit-sha>" --test-evidence "<test results>"
python "<skill>/scripts/workflow.py" status --project "<project>"
python "<skill>/scripts/workflow.py" resume --project "<project>"
python "<skill>/scripts/workflow.py" reparse --project "<project>"
```

初次计划往返后先让用户决定；后续实现、测试、审查发送按用户指令执行。CLI 不执行网页返回的命令。其他 Agent 或离线打包使用 `relay.py`：

```text
python "<skill>/scripts/relay.py" start --project "<project>" --title "<task title>"
python "<skill>/scripts/relay.py" pack --project "<project>" --round 1
```

协调端已确定任务 ID 时，start 添加 `--task-id <id>`。显式选择的单文件被过滤、超限或无法读取时打包失败；选择目录时安全过滤子项并报告排除项。没有 Python 时，以现有工具维护相同记录和备用包契约。

模板按需使用：[任务书](templates/TASK_BRIEF.template.md)、[持久状态](templates/HANDOFF.template.md)、[变更与审查报告](templates/REVIEW_REPORT.template.md)、[测试结果](templates/TEST_RESULTS.template.md)、[ChatGPT 续接摘要](templates/CHATGPT_BRIEF.template.md)、[审查反馈](templates/REVIEW_FEEDBACK.template.md)。

## 审查参考

保留 P0–P3 分级、稳定 finding ID、版本核验、验收步骤和测试证据。ChatGPT 可说明哪些发现应阻断，但每条意见的采纳、延期或结束由用户决定；执行端按用户明确给出的步骤在授权范围内工作。修复先运行相关测试，再运行完整测试。
