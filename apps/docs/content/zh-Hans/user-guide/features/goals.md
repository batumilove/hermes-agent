---
sidebar_position: 16
title: "持久目标"
description: "设置一个持续目标，让 Hermes 跨轮次持续工作直到完成。我们对 Ralph loop 的实现。"
---

# 持久目标（`/goal`）

`/goal` 为 Hermes 设置一个跨轮次持续存在的目标。每轮结束后，一个轻量级裁判模型会检查目标是否已被助手的最新回复满足。若未满足，Hermes 会自动将一条续行 prompt（提示词）注入同一会话并继续工作——直到目标达成、你暂停或清除目标，或者轮次预算耗尽为止。

这是我们对 **Ralph loop** 的实现，直接受 Eric Traut（OpenAI）在 [Codex CLI 0.128.0 的 `/goal`](https://github.com/openai/codex) 中的启发。核心思路——跨轮次保持目标存活、不达成不停止——源自他们。此处的实现是独立的，并已适配 Hermes 的架构。

## 适用场景

当你希望 Hermes 自主迭代、无需每轮重新提示时，使用 `/goal`：

- "修复 `src/` 中的所有 lint 错误，并验证 `ruff check` 通过"
- "从仓库 Y 移植功能 X，包含测试，并让 CI 变绿"
- "调查为何会话 ID 有时在中途压缩时发生漂移，并撰写报告"
- "构建一个小型 CLI，按 EXIF 日期重命名文件，然后对 photos/ 文件夹进行测试"

只需一轮即可完成的任务不需要 `/goal`。*否则你需要说三次"继续"* 的任务，才是它的用武之地。

## 快速开始

```
/goal Fix every failing test in tests/hermes_cli/ and make sure scripts/run_tests.sh passes for that directory
```

你将看到：

1. **目标已接受** — `⊙ Goal set (20-turn budget): <your goal>`
2. **第 1 轮运行** — Hermes 开始工作，就像你发送了一条普通消息一样。
3. **裁判运行** — 轮次结束后，裁判模型判定 `done`、`continue`、`needs_user` 或 `blocked`。
4. **若需要则触发循环** — 若为 `continue`，你将看到 `↻ Continuing toward goal (1/20): <judge's reason>`，Hermes 自动执行下一步。
5. **终止** — 最终你会看到 `✓ Goal achieved: <reason>` 或 `⏸ Goal paused — N/20 turns used`。

## 命令

| 命令 | 功能 |
|---|---|
| `/goal <text>` | 设置（或替换）持续目标。立即启动第一轮，无需再发送单独消息。在消息平台上，作为图片或文件说明文字（caption）发送的 `/goal` 会将该附件保留在启动轮上。 |
| `/goal -- <text>` | 设置以控制词开头的目标文本（`/goal -- pause the nightly cron`）。若不使用 `--`，则以 `resume`/`continue`/`unpause`/`pause`/`status`/`show`/`unwait` 开头并后跟文字的命令会执行控制命令并忽略其余部分。 |
| `/goal draft <text>` | 从自然语言目标起草结构化完成契约，然后设置它。参见[完成契约](#完成契约)。 |
| `/goal show` | 打印当前目标的完成契约。 |
| `/goal` 或 `/goal status` | 显示当前目标、状态及已用轮次。 |
| `/goal pause` | 停止自动续行循环，但不清除目标。 |
| `/goal resume` | 恢复循环（将轮次计数器重置为零）。 |
| `/goal clear` | 完全删除目标。 |
| `/goal wait <pid> [reason]` | 将循环停靠在某个后台进程上——进程运行期间不再每轮反复唤醒 agent，进程退出后自动恢复。 |
| `/goal unwait` | 移除等待屏障并立即恢复循环。 |
| `/goal gate add <command>` | 添加**质量门禁**：一条必须在目标被判定完成前通过的 shell 命令。参见[质量门禁](#质量门禁)。 |
| `/goal gate add --freeze <path> <command>` | 添加门禁并冻结其检查的文件，使 agent 无法通过修改这些文件来通过门禁。参见[冻结门禁检查的内容](#冻结门禁检查的内容)。 |
| `/goal gate` 或 `/goal gate list` | 列出目标的门禁及其通过/失败状态。 |
| `/goal gate remove <N>` | 移除第 N 个门禁（从 1 开始计数）。 |
| `/goal gate clear` | 移除所有门禁。 |

经典 CLI、TUI、Desktop、仪表盘聊天以及消息 gateway 共用同一个 `/goal` 命令处理器，涵盖 draft/show、内联契约、wait/unwait、质量门禁以及 clear/stop/done 别名。Desktop 的目标控件同样使用该处理器。ACP 目前不发布也不实现 `/goal`。

`/goal draft <text>` 会同时创建目标并启动其第一轮，包括当起草不可用、Hermes 回退为自由文本目标时。

消息平台保留其访问规则：`/goal gate add` 需要显式配置的 gateway 管理员；列出、移除和清除门禁仍可用于恢复。渲染与轮次调度因界面而异，但命令解析与已持久化的目标变更在各界面间共享。

## 完成契约

裸 `/goal <text>` 完全可用，但*含糊*的目标会导致含糊的裁判——裁判只能检查你告诉它要检查的内容。Codex 的 `/goal` 指南也持同样观点：持久目标最好明确**何为完成、如何证明、不能破坏什么、范围是什么、何时停止**。Hermes 将其适配为一个可选、叠加在既有目标循环之上的**完成契约**。

契约有五个字段，全部可选：

| 字段 | 含义 |
|---|---|
| `outcome` | 完成时必须为真的单一终态。 |
| `verification` | *证明*该终态的具体测试 / 命令 / 产物。 |
| `constraints` | 不得改变或回归的内容。 |
| `boundaries` | 处于范围内的文件、目录、工具或系统。 |
| `stop_when` | Hermes 应停止并请求输入的条件。 |

设置契约后，两条 prompt 都会改变：**续行 prompt** 告诉 agent 瞄准验证面并遵守约束；**裁判 prompt** 仅在验证标准以具体证据（命令结果、文件摘录、测试输出）满足时才判定 `done`——而非宽松的"看起来完成了"。这直接收紧了最常见的 `/goal` 失败模式（对描述不清的目标过早完成或无限续行）。

用 `field: value` 行内联书写：

```
/goal Migrate auth to JWT
verify: pytest tests/auth passes
constraints: keep the /login response shape unchanged
boundaries: only touch services/auth and its tests
stop when: a DB schema migration is required
```

契约与目标一起持久化存储在会话存储的 `state_meta` 中，因此在 `/resume` 后依然有效。契约与 `/goal add` 条件可组合：子目标会作为裁判也必须满足的额外条件折叠进契约。

## 目标进行中追加条件：`/goal add`

目标激活期间，你可以使用 `/goal add <text>` 追加额外的验收条件，而不会重置循环。每次调用会向目标的子目标列表添加一个编号条目；下一轮 agent 看到的**续行 prompt** 包含原始目标以及一个"用户在循环中途追加的额外条件"块，**裁判 prompt** 也会被重写，使裁判在判定时必须考虑所有子目标——只有原始目标**和**所有子目标均满足时，目标才会被标记为完成。

| 命令 | 功能 |
|---|---|
| `/goal add <text>` | 向活跃目标追加一个新条件。需要有活跃的 `/goal`。 |
| `/goal subgoals` | 显示当前编号子目标列表。 |
| `/goal remove <N>` | 删除第 N 个子目标（从 1 开始计数）。 |
| `/goal remove all` | 删除所有子目标，但保留原始目标。 |

子目标与目标一起持久化存储在会话存储的 `state_meta` 中，因此在 `/resume` 后依然有效。设置新的 `/goal <text>` 会替换目标并清空子目标列表；`/goal clear` 同样如此。

当你启动一个循环（"修复失败的测试"）后，中途发现还需要"为刚修复的 bug 添加回归测试"时，使用此功能——`/goal add a regression test` 可在不中断运行循环的情况下收紧成功条件。

## 质量门禁

完成契约让裁判更严格，但裁判终究是阅读散文的 LLM。**质量门禁**更强：一条在目标完全完成之前必须以 0 退出的确定性 shell 命令。

```
/goal Fix the flaky session tests
/goal gate add scripts/run_tests.sh tests/hermes_cli/test_goals.py
```

每轮的工作方式：

1. **门禁在裁判之前运行。** 任一门禁失败时，裁判*不被调用*——红色的门禁是目标未完成的确定性证据。门禁的退出码与输出尾部（最后约 3 KB）成为续行 prompt，使 agent 针对真实失败而非感觉进行迭代。
2. **所有门禁通过 → 正常裁判。** LLM 裁判随后照常判定 done/blocked/needs_user/continue/wait。
3. **每个边界都会重跑失败的门禁。** 命令每次都针对当前输入执行；陈旧结果从不重放，因此你刚修复输入的门禁会在下一个边界通过。重试上限用于约束真正卡住的红色套件。
4. **重试有界。** 每个门禁默认 3 次重试、5 分钟超时。门禁用尽重试后，目标会自动暂停（如同轮次预算），并提示你手动修复、移除门禁或 `/goal resume`。

门禁随目标持久化存储在会话存储的 `state_meta` 中（在 `/resume` 和上下文压缩后依然有效），且门禁管理（`/goal gate …`）在 gateway 上运行中安全——门禁只在轮次边界运行。

### 冻结门禁检查的内容

门禁只有在 agent 无法改动检查本身时才能证明目标完成。若无冻结，卡在失败测试上的 agent 可以编辑测试直到通过，门禁便会变绿。

`--freeze <path>` 在你添加门禁时对指定文件或目录进行哈希：

```
/goal gate add --freeze tests/test_auth.py --freeze tests/fixtures scripts/run_tests.sh tests/test_auth.py
```

每个轮次边界，门禁会先重新哈希其冻结路径。若任何字节发生变化，或在冻结目录下新增、删除、重命名了文件，门禁会在*不运行*的情况下失败。agent 会被告知哪些路径发生了变化并被要求恢复，且该尝试如同任何其他失败一样计入门禁的重试次数。文件再次匹配后，门禁正常运行。

- 冻结目录中唯一被排除的是检查每次运行时都会重新生成的缓存目录（`__pycache__`、`.pytest_cache`、`.mypy_cache`、`.ruff_cache`）。其余一切（包括游离的 `.pyc`）都被纳入。添加时若目录含符号链接或仓库（`.git`），或含超过 10,000 个条目，会被拒绝。
- 冻结路径还会在命令运行后再次检查；若某个路径仍被改动，则丢弃该次通过。运行中途换入文件、在命令退出前又恢复的进程不会被捕获。
- 冻结按门禁选择加入；明确要修改某个被冻结文件时，先 `/goal gate remove` 再重新添加以拍摄新快照。

## 停靠在后台进程上：自动，并带手动覆盖

有些目标取决于需要数分钟、自行运行的事物——已推送 PR 上的 CI、长时间构建、测试矩阵、部署、限流冷却。若无此机制，目标循环会在等待期间每轮反复唤醒 agent 做"完成了吗？"的无用功。

**这是自动处理的。** 每轮，裁判会被展示 agent 自身的实时后台进程（本会话通过 `terminal(background=true)` 注册表启动的条目——pid、会话 id、命令、运行时长、近期输出，以及任何 `watch_patterns` / `notify_on_complete` 触发；由委派子 agent 启动的进程不会展示，因此扇出父级永远不会被某个 worker 的轮询器停靠）以及目标和 agent 的响应。当 agent 的进展确实被其中某个进程门控时，裁判返回 **`wait`** 判定而非 `continue`，循环即**停靠**：后续轮次被跳过（不调用裁判、不续行、不消耗轮次），直到等待满足——然后带着结果正常恢复。pid/session 等待上限为 30 分钟；永不退出的进程无法无限期停靠目标。`/goal status` 在停靠期间显示 `⏳ Goal (parked …)`。

你不需为此输入任何内容——这是裁判根据循环提供的进程上下文做出的决定。手动命令作为覆盖存在：

| 命令 | 功能 |
|---|---|
| `/goal wait <pid> [reason]` | 手动将循环停靠到指定 PID 的进程退出为止。该 PID 必须是 Hermes 主机上的活跃进程；远程或已退出的 PID 会被拒绝。 |
| `/goal unwait` | 清除任何等待屏障（裁判或手动设置的）并立即恢复。 |

屏障随目标持久化存储在会话存储的 `state_meta` 中，因此在 `/resume` 后依然有效。`/goal pause`、`/goal resume` 和 `/goal clear` 都会移除它。若设置屏障时 PID 已死、或在停靠期间死亡，或时间截止已过，屏障会在下次检查时清除——陈旧屏障永远不会卡住循环。

## 行为细节

### 裁判

每轮结束后，Hermes 会调用一个辅助模型，传入：

- 持续目标文本
- agent 最新的最终回复（最后约 4 KB 文本）
- 一个系统 prompt，要求裁判以严格的一行 JSON 回复：`{"verdict": "done" | "blocked" | "needs_user" | "continue" | "wait", "reason": "<one-sentence rationale>"}`（wait 判定附带 `wait_on_session` / `wait_on_pid` / `wait_for_seconds`；旧式 `{"done": <bool>, "reason": "..."}` 形状仍被接受）

裁判刻意保守：只有当回复**明确**确认目标已完成、且最终交付物具备具体证据时，才会将目标标记为 `done`。部分进度（仍有后续步骤或计划下一轮完成）、不可用/未经验证的证据（跳过或未展示的检查）以及传输/工具失败（超时、限流、5xx/连接错误）永远不会被判定为 `done`。当 agent 无法继续时，裁判说明原因并**暂停**目标，而非消耗预算或草率放行：

- **`needs_user`** — agent 在等待只有你能做或回答的事。目标以 `⏸ Goal waiting on you` 暂停，状态行读作 `⏸ Goal (waiting on you — resumes when you reply that it is done, or /goal resume, N/M turns — <blocker>)`。经典 CLI 还会在约 2、5、10 分钟时自行检查：每次检查是一个简短的目标轮次，agent 用其工具测试阻塞项且不采取其他动作，裁判读取其报告。这些轮次计入目标的轮次预算。三次自动检查均未发现阻塞项清除后，它停止检查并保持，直到 `/goal resume`。
- **`blocked`** — 目标按所述**不可达成**。目标以 `🚫 Goal judged unachievable — paused` 暂停，直到你 `/goal resume` 或用 `/goal <text>` 替换它：回复永远不会重启它。

### 失败开放语义

若裁判出错（网络抖动、响应格式错误、辅助客户端不可用），Hermes 将判定视为 `continue`——损坏的裁判不会阻塞进度。连续的解析失败与连续的传输/客户端不可用失败（包括辅助客户端导入不可用）被分别跟踪，并会以配置提示自动暂停目标，以防损坏的裁判耗尽整个轮次预算。**轮次预算**才是真正的硬性兜底。

### 被拒绝的完成声明

当裁判在 agent 声称完成之后返回 `continue`，下一条续行 prompt 会附上简短、脱敏的原因，并要求给出具体证据。当前完成契约以及通过 `/goal add` 追加的条件都会保留在 prompt 中。

对于“Goal complete”这类裸回复，Hermes 会先检查是否存在通过的门禁，或超越跟踪器状态的工具结果，才会接受肯定的完成判定。失败的命令或退出码未知的截断终端结果不能支撑裸完成声明。如果相关输出不在最近的转录窗口内，请在回复中直接给出具体验证。

连续出现**三次等价的拒绝**后，Hermes 会以 `stalled:` 原因暂停，并报告裁判认为缺少什么。把“Goal complete”换成“Done”会被视为同一声明。短回复中出现不同的测试结果，或最新的非跟踪器结果发生变化，都会重置计数。仅因为工单 ID 变化而重新轮询账本，不会隐藏先前的测试结果，也不会重置计数。检测器比较的是有界文本，因此可能漏掉摘录之外的改动。

使用 `/goal add <criterion>` 澄清验收，`/goal gate add <command>` 要求确定性检查，或 `/goal resume` 开启新一轮。失败的门禁仍会在裁判之前运行。解析和传输失败不算作拒绝。非完成声明的回复、`/goal add` 或 `/goal resume` 也会重置计数。

### 轮次预算

默认为 20 个续行轮次（`config.yaml` 中的 `goals.max_turns`）。预算耗尽时，Hermes 自动暂停并告知你如何继续：

```
⏸ Goal paused — 20/20 turns used. Use /goal resume to keep going, or /goal clear to stop.
```

`/goal resume` 将计数器重置为零并推进目标状态中显示的轮次。用 `/goal <text>` 替换目标会从第一轮开始。这两种操作都会记录预算变更。如果裁判运行期间已存储的目标发生变化，gateway 会丢弃迟到的判定，保留更新的轮次计数和条件。如果状态写入失败，会记录一条警告，重新加载后可能显示较旧的计数。

### 用户消息始终优先

目标激活期间，你发送的任何真实消息都优先于续行循环。在 CLI 上，你的消息会在队列中的续行消息之前进入 `_pending_input`；在 gateway 上，它以同样的方式通过适配器 FIFO 传递。你的轮次结束后裁判会再次运行——因此如果你的消息恰好完成了目标，裁判会捕获到并停止循环。

### 运行中安全性（gateway）

agent 正在运行时，`/goal status`、`/goal pause`、`/goal clear`、`/goal wait` 和 `/goal unwait` 可以安全执行——它们只操作控制面状态，不会中断当前轮次。在运行中设置**新**目标（`/goal <new text>`）会被拒绝，并提示你先执行 `/stop`，以防旧续行与新目标产生竞争。

### 当活跃目标停止回复时

`active` 描述的是已保存的目标，而非正在运行的 worker。裁判的 `continue` 判定并不证明另一个轮次已开始。在消息 gateway 上，你看到上一条回答后，下一轮可能仍在投递或会话记账之后等待。

若看到"This session is finishing its previous response"，请在原会话中检查 `/goal status`。在重复任何有副作用的指令前，先检查上一个结果，也不要仅仅为了唤醒第一个目标而创建第二个目标。一条要求你检查并 `/goal resume` 的状态通知意味着 gateway 因结果不确定而有意暂停了目标。这与静默停滞不同。

停滞目标审计是一个库，而非命令：不存在 `hermes goal audit` 或 `hermes goal recover` 子命令。它取两次实时样本，并在任何含糊之处拒绝恢复；仅靠 viewer 探测无法看到适配器队列，因此它报告的是干运行候选，而非可恢复目标。将审计结果视为运维人员的线索，而非恢复按钮。

### 持久化与持久续行（Gateway）

目标状态存储在会话存储的 `state_meta` 中，以 `goal:<session_id>` 为键。这意味着 `/resume` 可以从你离开的地方继续——设置目标、合上笔记本、明天回来、执行 `/resume`，目标依然完好如初（活跃、暂停或已完成）。

在 gateway 侧，当裁判（或未通过的质量门禁）决定继续下一轮时，Hermes 会在 `GoalState` 中原子持久化带有确定性标识（`goal-cont:<session_id>:<created_at>:<turns_used>`）的 `pending_continuation`，并尽可能通过会话权威的持久化 FIFO（`admit_route_wake`）提交：

- **重启后无重复执行**：若 judge 写入状态后 gateway 重启，恢复巡检会以同一确定性 `request_id` 重放（始终礼让用户输入并遵守响应后置屏障）。
- **含糊时失败关闭**：若已受理的续行在中断/崩溃后落入 `unknown` 状态、以非正常终态结束、命中搁置的 Telegram 投递义务，或耗尽有界指数退避重试，目标会自动暂停并发送可操作通知，供你检查并 `/goal resume`。

### Prompt 缓存

续行 prompt 是一条以用户角色追加到历史记录中的普通消息。它**不会**修改系统 prompt、切换工具集，也不会以任何使 Hermes prompt 缓存失效的方式改动对话。运行一个 20 轮目标，在缓存层面与 20 轮普通对话的开销相同。

## 配置

在 `~/.hermes/config.yaml` 中添加：

```yaml
goals:
  # Hermes 自动暂停并要求你执行 /goal resume 之前的最大续行轮次。
  # 默认 20。若想要更紧凑的循环可降低此值；
  # 长时间重构可适当提高。
  max_turns: 20
```

### 选择裁判模型

裁判使用 `goal_judge` 辅助任务。默认情况下，它解析为你的主模型（参见[辅助模型](../configuration.mdx#auxiliary-models)）。若想将裁判路由到廉价快速的模型以降低成本，可添加覆盖配置：

```yaml
auxiliary:
  goal_judge:
    provider: openrouter
    model: google/gemini-3-flash-preview
```

裁判调用量小（约 200 个输出 token），每轮运行一次，因此廉价快速的模型通常是正确选择。

## 示例演练

```
You: /goal Create four files /tmp/note_{1..4}.txt, one per turn, each containing its number as text

  ⊙ Goal set (20-turn budget): Create four files /tmp/note_{1..4}.txt, one per turn, each containing its number as text

Hermes: Creating /tmp/note_1.txt now.
  💻 echo "1" > /tmp/note_1.txt   (0.1s)
  I've created /tmp/note_1.txt with the content "1". I'll continue with the remaining files on the next turn as you specified.

  ↻ Continuing toward goal (1/20): Only 1 of 4 files has been created; 3 files remain.

Hermes: [Continuing toward your standing goal]
  💻 echo "2" > /tmp/note_2.txt   (0.1s)
  Created /tmp/note_2.txt. Two more to go.

  ↻ Continuing toward goal (2/20): 2 of 4 files created; 2 remain.

Hermes: [Continuing toward your standing goal]
  💻 echo "3" > /tmp/note_3.txt   (0.1s)
  Created /tmp/note_3.txt.

  ↻ Continuing toward goal (3/20): 3 of 4 files created; 1 remains.

Hermes: [Continuing toward your standing goal]
  💻 echo "4" > /tmp/note_4.txt   (0.1s)
  All four files have been created: /tmp/note_1.txt through /tmp/note_4.txt, each containing its number.

  ✓ Goal achieved: All four files were created with the specified content, completing the goal.

You: _
```

四轮，一次 `/goal` 调用，你零次"继续"提示。

## 活跃目标能证明什么、不能证明什么

活跃目标是已保存的意图，而非正在运行的 worker；循环的保证比"目标正在被推进"要窄：

- **裁判只看到有限切片。** 它接收目标文本（上限约 2000 字符）、agent 最终回复的最后约 4 KB、同一会话自目标创建以来最新的工具调用与结果的有界摘要（约十几行、每行几百字符，已脱敏并标记为用于核对回复的数据）、任何 `wait_on_*` 后台进程块、实时委派批次数以及当前时间。它看不到完整转录、该窗口之外的 agent 未总结工具输出，或磁盘上的文件。判定的质量取决于这些切片暴露了什么。
- **判定是一个决定，而非执行的证明。** `continue` 意味着"下一步看起来可行"，而非"某个轮次正在运行"。在 gateway 上续行仍须被受理并投递，因此存在一个状态已变更但轮次尚未启动的窗口。
- **证据诚实性由 prompt 强制，并对裸完成声明设有确定性守卫。** 裁判被告知绝不把部分进度、未展示的检查、传输失败或仅凭跟踪器/账本状态当作 `done`；同时，像“Goal complete”这样的裸完成声明，除非门禁已通过，或会话证据中存在成功的非跟踪器工具结果，否则不能结束目标。在该守卫之外，裁判仍信任 agent 自己的报告——一段详细但失实的叙述仍可能被判为 `done`。
- **失败开放是刻意的。** 裁判出错会变为 `continue`；连续的解析失败与连续的传输失败分别计数，并在各自上限处自动暂停。重复的等价不受支持完成声明也会暂停目标（见下文）。硬性停止仍是轮次预算，而非裁判。

### 当循环在不受支持的完成上反复空转时

最常见的卡死循环形态，是 agent 用裁判读来不置可否的散文反复断言目标已完成，于是循环在无法收敛的情况下反复重新提示。Hermes 现在会自行处理重复声明的情况：裁判脱敏后的拒绝原因会被送入下一条续行 prompt，而连续三次等价的、不受支持的完成声明会以诊断信息暂停目标。出现这种情况时，或为了预防它：

- **更精确地重设目标。** 将验收测试写进契约（`/goal draft …`，或内联 `verify:`/`constraints:`/`boundaries:`/`stop when:` 行），使裁判拥有具体、可检查的标准而非感觉。用 `/goal show` 迭代收紧。
- **让"完成"可机械检查。** 添加质量门禁（`/goal gate add <command>`，可选 `--freeze`），使完成由确定性命令而非散文把关。
- **补上缺失的条件。** 若中途意识到目标描述不足，`/goal add <criterion>` 会把它折叠进裁判 prompt 而无需重启。
- **停下并编辑。** `/goal pause`（或 `/stop`）结束当前轮次；`/goal clear` 或新 `/goal <text>` 重置。`/goal resume` 会重置计数器并开启新一轮——只有在改变了目标、添加了门禁或修复了环境之后才使用它，因为未改变的卡死循环会照旧卡死。

**自动处理的部分：** 连续三次等价的、不受支持的完成声明会以 `stalled:` 原因暂停目标，并给出可操作的建议（指出缺失的证据；若既无契约也无门禁，还会提示你明确验收标准）。非完成声明的回复、新的测试结果、非 `continue` 判定、`/goal add` 或 `/goal resume` 都会重置计数。空回复不构成完成声明，因此不被该检测器计数，循环仍会运行到预算、门禁、裁判暂停或你停止它为止。解析和传输失败从不计为拒绝。

## 回归验收矩阵（开发者指南）

当你修改目标循环、其裁判 prompt 或其 prompt 输入时，用聚焦矩阵保持变更诚实。每一行都是行为契约，而非读取源码的检查；断言可观察的决定，而非内部调用形状。优先使用事件而非固定 sleep，并断言*哪个*轮次运行了、运行了*多少次*。

| # | 场景 | 搭建 | 预期 |
|---|---|---|---|
| 1 | 真正完成 | 裁判返回 `done` | 判定 `done`，状态 `done`，不排入续行。 |
| 2 | 部分进度 | 裁判返回 `continue`，预算尚有 | 排入一次续行，`turns_used` 自增，确定性 `goal-cont:` 标识。 |
| 3 | 预算耗尽 | 在 `continue` 上达到 `max_turns` | 状态 `paused` 并带预算原因；不再续行。 |
| 4 | 不可达成 | 裁判返回 `blocked` | 状态 `paused`（`judged unachievable`）；普通回复不会重启；`/goal resume` 会。 |
| 5 | 等待用户 | 裁判返回 `needs_user` | 状态 `paused`（`waiting on you`）；定时/空闲重查有界（3 次），之后保持直到恢复。 |
| 6 | 裁判出错失败开放 | 辅助客户端抛错/返回垃圾 | 判定 `continue`；连续解析/传输计数器分别跟踪；仅在各自上限处自动暂停。 |
| 7 | 门禁失败短路 | 某门禁以非零退出 | 不调用裁判；门禁输出作为续行 prompt；重试有界后自动暂停。 |
| 8 | 冻结输入被篡改 | 编辑某个 `--freeze` 路径 | 门禁不运行即失败；恢复后门禁重新生效；重试计数。 |
| 9 | 等待屏障 | 裁判返回 `wait` / `/goal wait <pid>` | 循环停靠且不消耗轮次；在进程自身触发或 30 分钟上限时释放；pause/resume/clear 会移除它。 |
| 10 | 人始终优先 | 在重试退避期间投递真实用户消息 | 用户轮次先运行；排队的续行礼让；裁判针对用户轮次的回复运行。 |
| 11 | 重启恢复幂等 | 在裁判写入状态与 dispatch 之间中断 | 重启重放同一 `request_id`；轮次恰好运行一次，绝不两次。 |
| 12 | 被替换的目标胜出 | 运行中 `/goal <new text>`（或陈旧的慢裁判） | 陈旧判定永不覆盖替换（`superseded`）。 |
| 13 | 含糊时失败关闭 | `unknown` 受理 / 非正常终态 / 搁置的 Telegram 义务 | 目标自动暂停并发出可操作通知；不会静默恢复。 |
| 14 | 重复的不受支持声明 | 裁判连续拒绝三次等价的完成声明 | 前两次拒绝将脱敏后的裁判原因送入下一条续行；第三次以 `stalled:` 暂停并给出裁判原因与建议；不再续行。 |
| 15 | 仅凭账本完成 | 裸“Goal complete”，仅有跟踪器/账本/工单 `accepted` 结果且无门禁 | 肯定的完成判定被降级为 `continue`；目标不会被标记为完成。 |
| 16 | 拒绝反馈安全 | 裁判原因包含控制字符、疑似机密值或过长 | 续行携带脱敏、有界、单行的原因；解析/传输占位文本不会反馈给 agent。 |
| 17 | 陈旧写入无法回退 | 慢裁判在 `/goal add`、`/goal resume` 或更新的结果保存后才返回 | 比较并交换发现状态已变（`superseded`）；更新的轮次计数、条件与轮次被保留。 |
| 18 | 显式预算重置 | 暂停后执行 `/goal resume`，以及 `/goal <new text>` | resume 将 `turns_used` 重置为 0、推进 `round` 并记录日志；新目标从第一轮开始。重新加载后两者都保留。 |

指南：第 1–5 行锚定裁判判定契约；第 6–8 行锚定其周围的确定性层；第 9–13 行锚定持久性与优先级；第 14–18 行锚定被拒绝声明的反馈、停滞暂停、证据充分性与预算记账。任何行为变更，运行你触及的行加上失败开放行（6、13）——它们最容易被"让它更严格"的编辑廉价地破坏。跨界面一致性（CLI/TUI/Desktop/消息 vs gateway）是独立的检查：共享处理器决定状态，因此断言同一决定到达每个界面的状态行。

## 裁判判断有误时

没有裁判是完美的。需注意两种失败模式：

**假阴性——目标实际已完成，裁判却说继续。** 轮次预算会兜底。你会看到 `⏸ Goal paused`，可以执行 `/goal clear` 或直接发送新消息。

**假阳性——工作尚未完成，裁判却说已完成。** 你会看到 `✓ Goal achieved`，但你知道实际情况并非如此。发送后续消息继续，或更精确地重新设置目标：`/goal <更具体的文本>`。裁判的系统 prompt 刻意保守：部分进度、缺少验证证据以及传输/工具错误不会被判定为 `done`，并且连续的裁判解析失败或传输/辅助客户端不可用错误会自动暂停目标而不是耗尽预算。

如果你觉得某次裁判判定不可信，`↻ Continuing toward goal` 或 `✓ Goal achieved` 行中的原因文本会告诉你裁判看到了什么。这通常足以诊断出是目标文本存在歧义，还是模型的回复有问题。

## 致谢

`/goal` 是 Hermes 对 **Ralph loop** 模式的实现。面向用户的设计——跨轮次保持目标存活、不达成不停止，以及创建/暂停/恢复/清除控制——由 OpenAI Codex 团队的 Eric Traut 在 [Codex CLI 0.128.0](https://github.com/openai/codex) 中推广并落地。我们的实现是独立的（中央 `CommandDef` 注册表、会话存储 `state_meta` 持久化、辅助客户端裁判、gateway 侧的适配器 FIFO 续行），但这个想法源自他们。功劳归于应得之人。
