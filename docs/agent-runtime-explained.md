# Agent Runtime 详解：从一次请求看运行时到底做什么

| 项目 | 内容 |
|---|---|
| 文档状态 | 说明文档 / 设计参考 |
| 日期 | 2026-11-07 |
| 关联文档 | [`code-agent-comparison.md`](./code-agent-comparison.md)、[`coding-agent-requirements.md`](./coding-agent-requirements.md) |
| 一句话 | **Agent runtime 是把“模型会思考”变成“程序能持续、可恢复、可控制地干活”的执行系统。** |

---

## 0. 先用一个类比

```text
模型（LLM）        ≈ CPU / 大脑：会推理，但自己不接触文件和进程
工具（tools）      ≈ 系统调用：读写文件、跑命令、查网页
Agent runtime      ≈ 操作系统：调度、状态、权限、中断、恢复、资源管理
Agent 应用         ≈ 运行在系统上的程序：coding agent、客服 agent、数据分析 agent
```

模型负责“下一步做什么”，runtime 负责“把这一步安全地做掉，并记住发生了什么”。

没有 runtime，你只有：

```text
while True:
    response = call_model(messages)
    messages.append(response)
```

这能聊天，但不能叫 agent：它不会执行工具、不会审批、不会恢复、不会压缩上下文，也不知道自己做到哪一步了。

---

## 1. Runtime 到底指哪一层

“Runtime”这个词经常被混用。先拆成三层：

| 层 | 负责什么 | 生命周期 | 例子 |
|---|---|---|---|
| **Turn runtime（回合运行时）** | 一次“模型 → 工具 → 观察”的循环 | 一个 turn | thincoder 的 `turn-loop` |
| **Session runtime（会话运行时）** | 多轮对话、状态、审批、持久化、恢复 | 一个 session | 会话管理器 + 事件日志 |
| **Host runtime（宿主运行时）** | 进程、工作区、插件、沙箱、调度、资源 | 一个进程/服务 | DSH host、Claude Code 进程 |

大多数人说“agent runtime”，指的是 **Turn runtime + Session runtime**；平台型产品还会再加 Host runtime。

### 1.1 Runtime 不是什么

| 常见误解 | 实际情况 |
|---|---|
| Runtime 是模型 | 不是。模型只负责推理和生成，runtime 负责执行 |
| Runtime 是框架 | 不完全是。框架提供抽象，runtime 提供执行；LangGraph 是“框架 + 图运行时” |
| Runtime 是 CLI | 不是。CLI 只是入口；runtime 在 CLI 后面 |
| Runtime 是沙箱 | 不是。沙箱是 runtime 可能使用的一个执行后端 |
| Runtime 是 prompt | 不是。prompt 是输入，runtime 决定何时、如何组织输入 |
| 用了 LangGraph 就自动有 runtime | 你有了图执行器，但工具权限、审批、恢复语义仍要自己定义 |

### 1.2 一句话边界

> **Runtime 决定“怎么执行”，不决定“为什么执行”。**

它不应该包含：

- 业务目标（“修哪个 bug”“写什么文案”）
- 具体领域工具的实现（“如何部署”“如何查订单”）
- UI 长什么样
- 模型训练

它应该包含：

- 循环与终止
- 上下文组装与压缩
- 工具注册、校验、执行
- 权限与审批
- 状态、事件、检查点、恢复
- 模型 provider 适配
- 日志、指标、审计

---

## 2. Runtime 的六个核心职责

| 职责 | 具体做什么 | 缺失后会怎样 |
|---|---|---|
| **控制流** | 驱动 turn loop，决定继续、暂停、结束 | agent 跑飞、死循环、无法停止 |
| **状态管理** | 保存消息、工具结果、计划、审批、检查点 | 重启即失忆，无法恢复 |
| **上下文管理** | 预算、裁剪、外部化、压缩、检索 | 上下文溢出，或关键信息被挤掉 |
| **工具执行** | 注册、校验、派发、超时、取消、结果归一化 | 工具乱调、并发冲突、进程残留 |
| **策略与安全** | 路径边界、权限模式、审批、危险命令 | 误删文件、越权访问、无法审计 |
| **可观测与恢复** | 事件日志、指标、错误分类、悬挂调用识别 | 出问题无法定位，崩溃后状态未知 |

可以记成一个公式：

```text
Agent Runtime =
    Turn Loop
  + State Store
  + Context Manager
  + Tool Runtime
  + Policy Engine
  + Recovery / Observability
```

---

## 3. 一次请求的 12 个步骤

用一个具体任务走一遍：

> 用户说：“登录接口报 500，帮我修一下。”

### Step 0：启动 runtime

**输入**：配置文件、环境变量、CLI 参数。

**Runtime 做什么**：

1. 读取 provider、model、API key。
2. 加载工具注册表。
3. 加载权限策略、deny 路径、危险命令规则。
4. 确定 workspace root。
5. 打开事件存储，获取会话锁。
6. 做环境自检：provider 是否可用、shell 是否存在、存储是否可写。

**产出**：一个可工作的 runtime context。

**失败时**：启动失败，明确告诉用户缺什么；不要进入“半初始化”状态。

```text
[config] provider=anthropic model=claude-sonnet-5-5
[workspace] root=E:\repo
[tools] read_file, edit_file, run_shell, grep
[policy] mode=ask, deny=.git/**, .env
[store] .agent/sessions/
```

---

### Step 1：创建或恢复会话

**输入**：新任务，或 `resume <session_id>`。

**Runtime 做什么**：

1. 生成 `session_id`。
2. 记录 cwd、workspace root、权限模式、模型选择。
3. 如果是恢复：加载事件日志，重建消息与状态。
4. 如果发现悬挂工具调用：标记为 `unknown`，等待确认。

**产出**：`Session` 对象。

**失败时**：会话损坏则回放到最后一条完整事件，明确告知丢失范围。

```json
{"type":"session_started","session_id":"s_01","cwd":"E:/repo","mode":"ask"}
```

---

### Step 2：接收用户输入

**输入**：CLI 参数、交互输入、ACP 请求、HTTP 请求。

**Runtime 做什么**：

1. 归一化输入（文本、图片、附件）。
2. 写入 `user_message` 事件。
3. 分配 `turn_id`。
4. 检查是否与当前运行中的 turn 冲突。

**产出**：一条持久的用户消息。

**失败时**：输入为空、超长、格式不支持 → 直接拒绝，不调用模型。

---

### Step 3：组装上下文

这是 runtime 最容易被低估的一步。

**输入**：系统提示、历史消息、工具 schema、计划状态、检索结果、token 预算。

**Runtime 做什么**：

1. 放入稳定的系统提示和工具 schema。
2. 选择历史消息（保留最近、保留关键）。
3. 注入当前计划、TODO、审批状态。
4. 按需检索 artifact（大工具输出的原文）。
5. 估算 token，超预算则裁剪/外部化/压缩。
6. 保持前缀稳定，避免破坏 prompt cache。

**产出**：一次模型请求的 `messages` + `tools`。

**失败时**：预算仍超 → 返回明确的“上下文不足”，而不是静默截断关键内容。

```text
system prompt        ~2k
tool schemas         ~3k
history              ~40k
retrieved artifacts  ~10k
output reserve       ~8k
--------------------------
total                ~63k / 128k
```

---

### Step 4：调用模型

**输入**：上下文、工具 schema、流式开关、取消信号。

**Runtime 做什么**：

1. 通过 provider adapter 发请求。
2. 处理认证、超时、重试、限流。
3. 流式转发文本和工具调用增量。
4. 记录 provider-reported usage。
5. 把厂商格式归一化成统一响应。

**产出**：`ModelResponse`：

```python
@dataclass
class ModelResponse:
    """一次模型调用的归一化结果。"""
    text: str
    tool_calls: list[ToolCall]
    usage: Usage | None
    stop_reason: str
```

**失败时**：

- 429 / 5xx / 网络错误 → 有限重试。
- 4xx 参数错误 → 不重试，直接报错。
- 用户取消 → 中止流，保留已收到内容。
- 内容被截断 → 续写或明确告知。

---

### Step 5：解析模型响应

**输入**：模型返回的文本、tool_calls、finish_reason。

**Runtime 做什么**：

1. 判断是最终回答还是工具调用。
2. 解析 `tool_calls[].function.arguments`（通常是 JSON 字符串）。
3. 补齐缺失的 call id。
4. 校验工具名是否存在。
5. 保留原始响应，便于审计。

**产出**：结构化的 `ToolCall` 列表，或最终文本。

**失败时**：参数不是合法 JSON → 把错误作为工具结果回灌给模型，让它重试；不要直接崩溃。

```json
{
  "id": "call_1",
  "name": "read_file",
  "arguments": {"path": "src/auth.py"}
}
```

---

### Step 6：校验工具调用

**关键点：这一步绝对不能有副作用。**

**输入**：ToolCall 列表、当前权限模式、计划状态。

**Runtime 做什么**：

1. JSON Schema 校验参数。
2. 路径解析：必须位于 workspace 内，符号链接也不能逃逸。
3. 计划模式检查：只读工具才允许。
4. 危险命令检查：删除、提权、下载执行等。
5. 权限模式判断：`read-only / ask / auto-edit / full-auto`。
6. 会话授权检查：同类操作是否已批准。

**产出**：每个调用的决策：

```text
allow / deny / ask
```

**失败时**：拒绝也要作为结构化结果回灌，告诉模型“为什么不行、可以怎么做”。

---

### Step 7：审批 / 人工介入

**输入**：`ask` 决策、风险等级、操作详情。

**Runtime 做什么**：

1. 生成审批请求（操作、范围、理由、风险）。
2. 持久化 `approval_requested` 事件。
3. 暂停当前 turn，等待用户。
4. 用户批准后，记录 `approval` 事件，恢复执行。
5. 用户拒绝后，把拒绝结果回灌给模型。

**产出**：`Approval` 记录。

**失败时**：进程崩溃 → 重启后审批状态仍在；不能默认放行。

**关键设计**：审批是**会话状态**，不是异常。这样恢复后才能继续。

---

### Step 8：执行工具

**输入**：已批准的 ToolCall。

**Runtime 做什么**：

1. 只读工具并行执行。
2. 写工具串行执行，保证顺序。
3. 启动子进程，设置超时和取消。
4. 超时/取消时终止整个进程树。
5. 限制输出大小，超出部分写入 artifact。
6. 把异常转成结构化 `ToolResult`。

**产出**：`ToolResult`。

**失败时**：

- 工具抛错 → `ok=false` + 错误信息，回灌给模型。
- 超时 → 杀进程树，返回 timeout。
- 用户取消 → 中止，记录取消原因。
- 输出过大 → 原文入 artifact，返回引用。

```python
@dataclass
class ToolResult:
    """一次工具执行的归一化结果。"""
    call_id: str
    ok: bool
    output: str
    error: str | None
    truncated: bool
    artifact_ref: str | None
```

---

### Step 9：记录观察结果

**输入**：ToolResult。

**Runtime 做什么**：

1. 写入 `tool_result` 事件。
2. 更新 token/字节统计。
3. 更新计划/TODO 状态。
4. 更新审批使用记录。
5. 如果结果被截断，确保原文可通过 artifact 取回。

**产出**：持久的观察记录。

**失败时**：存储失败 → 不能假装工具成功；标记为 `unknown` 并停止，避免状态错乱。

---

### Step 10：更新会话状态

**输入**：模型响应、工具结果、审批结果。

**Runtime 做什么**：

1. 追加事件。
2. 更新内存中的消息列表。
3. 必要时写检查点。
4. 更新重试计数、步数、预算。
5. 触发指标/日志。

**产出**：一致的会话状态。

**失败时**：事件写失败 → 回到上一个检查点，明确告知。

---

### Step 11：继续循环或结束

**输入**：当前状态。

**Runtime 做什么**：

判断终止条件：

| 条件 | 行为 |
|---|---|
| 模型没有 tool_calls | 输出最终回答，结束 |
| 达到最大步数 | 停止，说明未完成 |
| 用户取消 | 停止，保留现场 |
| 审批被拒绝 | 把拒绝告诉模型，允许它换方案 |
| 不可恢复错误 | 停止，输出诊断 |
| 计划完成 | 输出结果与验证情况 |

**产出**：`TurnResult`。

**失败时**：任何终止都要有结构化原因，不能只打印“出错了”。

---

### Step 12：压缩、恢复与清理

这一步不是每次都在最后发生，而是贯穿 runtime：

**上下文压缩**：

- 超预算时，先外部化大输出，再压缩历史。
- 生成 ≤2 KB 状态块：未完成步骤、最近错误、关键文件。
- 长行变指针，不截断。
- 原文始终可从 artifact 取回。

**恢复**：

- 进程崩溃 → 重放事件。
- 悬挂工具调用 → 标记 `unknown`。
- 写操作悬挂 → 要求用户确认，不自动重放。

**清理**：

- 终止残留子进程。
- 释放会话锁。
- 关闭存储。
- 写 `session_ended` / `turn_ended` 事件。

---

## 4. Runtime 的内部组件图

```text
┌─────────────────────────────────────────────────────────┐
│                      Entry Layer                        │
│        CLI · IDE/ACP · HTTP · Cron/Trigger              │
└──────────────────────────┬──────────────────────────────┘
                           │
┌──────────────────────────▼──────────────────────────────┐
│                    Session Manager                       │
│  session lifecycle · turn queue · cancellation · resume  │
└───────┬─────────────┬──────────────┬──────────────┬──────┘
        │             │              │              │
┌───────▼──────┐ ┌────▼──────┐ ┌─────▼──────┐ ┌─────▼──────┐
│ Context      │ │ Provider  │ │ Policy     │ │ Event      │
│ Manager      │ │ Adapter   │ │ Engine     │ │ Store      │
│ budget       │ │ stream    │ │ allow/deny │ │ append-only│
│ compact      │ │ retry     │ │ ask        │ │ replay     │
│ artifacts    │ │ usage     │ │ plan mode  │ │ checkpoint │
└───────┬──────┘ └────┬──────┘ └─────┬──────┘ └─────┬──────┘
        │             │              │              │
        └─────────────┴──────┬───────┴──────────────┘
                             │
                    ┌────────▼────────┐
                    │   Turn Loop     │
                    │ state machine   │
                    └────────┬────────┘
                             │
                    ┌────────▼────────┐
                    │  Tool Runtime   │
                    │ registry        │
                    │ validate        │
                    │ execute         │
                    │ timeout/cancel  │
                    └────────┬────────┘
                             │
              ┌──────────────┼──────────────┐
              │              │              │
        ┌─────▼─────┐  ┌─────▼─────┐  ┌─────▼─────┐
        │ FS tools  │  │ Shell     │  │ MCP tools │
        │ read/write│  │ process   │  │ external  │
        └───────────┘  └───────────┘  └───────────┘
```

---

## 5. Turn 状态机

Runtime 的核心是一个状态机，不是一段 `while` 循环那么简单。

```text
IDLE
  │ user input
  ▼
BUILD_CONTEXT
  │
  ▼
MODEL_REQUEST
  │
  ▼
PARSE_RESPONSE
  ├── no tool calls ──────────────► DONE
  │
  └── tool calls
        │
        ▼
     VALIDATE
        ├── deny ─────────────────► OBSERVE
        ├── ask ──► WAIT_APPROVAL ─┬─ approve ─► EXECUTE
        │                          └─ deny ────► OBSERVE
        └── allow ─────────────────► EXECUTE
                                        │
                                        ▼
                                     OBSERVE
                                        │
                                        ▼
                                  BUILD_CONTEXT
```

| 状态 | 何时进入 | 是否持久化 | 失败恢复 |
|---|---|---|---|
| `IDLE` | 等待输入 | 是 | 无 |
| `BUILD_CONTEXT` | 有新消息 | 可重建 | 重新组装 |
| `MODEL_REQUEST` | 上下文就绪 | 记录请求头 | 可重试 |
| `PARSE_RESPONSE` | 收到响应 | 记录响应 | 可重放 |
| `VALIDATE` | 有工具调用 | 记录决策 | 重新校验 |
| `WAIT_APPROVAL` | 需要人工 | 是 | 恢复后继续等待 |
| `EXECUTE` | 已批准 | 记录 intent | 悬挂则标记 unknown |
| `OBSERVE` | 工具完成 | 记录结果 | 可重放 |
| `DONE` | 终止 | 是 | 无 |

**关键原则**：

- 每个状态转换都要有事件。
- 审批不是异常，是可恢复状态。
- 写操作之前先写 intent。
- 任何“未知”都不要伪装成“成功”。

---

## 6. Runtime 怎么保证可恢复

### 6.1 事件日志

最小事件集：

```json
{"seq":1,"type":"session_started","session_id":"s_01","cwd":"E:/repo"}
{"seq":2,"type":"user_message","text":"登录接口报 500，帮我修一下"}
{"seq":3,"type":"model_response","text":"","tool_calls":[{"id":"c1","name":"read_file","arguments":{"path":"src/auth.py"}}]}
{"seq":4,"type":"tool_call","call_id":"c1","name":"read_file","args":{"path":"src/auth.py"}}
{"seq":5,"type":"tool_result","call_id":"c1","ok":true,"output_ref":null}
{"seq":6,"type":"approval","call_id":"c2","decision":"allow","scope":"once"}
{"seq":7,"type":"tool_call","call_id":"c2","name":"edit_file","args":{"path":"src/auth.py"}}
```

### 6.2 崩溃场景

| 崩溃发生在 | 恢复后怎么处理 |
|---|---|
| 模型调用前 | 重新组装上下文，重新请求 |
| 模型流式返回中 | 有部分内容则标记 partial；没有则重试 |
| 写完 `tool_call`，工具还没执行 | 只读可重放；写操作标记 `unknown`，询问用户 |
| 工具执行中 | 标记 `unknown`；检查文件/进程状态 |
| 工具执行完，`tool_result` 还没写 | 标记 `unknown`；不要重复写入 |
| 压缩过程中 | 保留旧上下文；下次重新压缩 |
| 审批等待中 | 恢复审批，继续等待 |
| 进程被杀 | 释放锁；下次 `resume` 从事件日志重建 |

### 6.3 幂等

- 文件写入：可以用内容哈希判断是否已经写过。
- shell 命令：通常不幂等，悬挂时只能询问用户。
- MCP 工具：看具体工具是否支持幂等键。

**不要自动重放有副作用的操作。**

---

## 7. Runtime 怎么管理上下文

### 7.1 预算

```text
system_prompt + tool_schemas + history + retrieved + output_reserve <= window
```

### 7.2 处理顺序

```text
超预算
  → 淘汰最旧、最低价值的工具输出
  → 大输出写入 artifact，只留引用
  → 仍超 → compaction
  → 生成状态块（≤2 KB）
  → 状态块里长内容变指针
```

### 7.3 失败语义

| 失败 | 行为 |
|---|---|
| hook 基础设施失败 | fail-open：放行原操作，保证 agent 可用 |
| 压缩失败 / 原文存不下 | fail-closed：返回原文，保证不丢信息 |
| 检索不到 | 返回“未找到”，不伪造内容 |
| token 估算不可靠 | 标注 `estimated`，有 provider usage 时校准 |

### 7.4 为什么 runtime 要做这件事

因为上下文不是“聊天记录”，而是**有限的执行资源**。Runtime 的职责是让模型在有限窗口里看到最相关的信息，同时保留取回原文的路径。

---

## 8. Runtime 怎么做权限

判定顺序：

```text
1. 硬拒绝：路径逃逸、保护路径、明确禁止的命令
2. 计划模式：写操作/命令 → 拒绝
3. 工具约束：只读、大小上限、参数 schema
4. 权限模式：read-only / ask / auto-edit / full-auto
5. 会话授权：本会话是否已批准同类操作
6. 默认：ask
```

### 8.1 权限模式

| 模式 | 读取 | 写入 | 命令 | 适用 |
|---|---|---|---|---|
| `read-only` | 允许 | 拒绝 | 拒绝 | 审查、解释代码 |
| `ask` | 允许 | 每次询问 | 每次询问 | 默认 |
| `auto-edit` | 允许 | 工作区内允许 | 危险命令询问 | 日常开发 |
| `full-auto` | 允许 | 允许 | 白名单内允许 | 受控环境 |

### 8.2 一个必须说清楚的真相

> **路径检查不是沙箱。**

- 路径检查只能防止工具通过 `../` 或符号链接逃逸。
- 它不能阻止 shell 命令访问网络、读环境变量、提权、写工作区外。
- 真正的隔离要靠容器、虚拟机、独立 OS 用户、网络策略。

Runtime 必须在 UI 和文档里明确这一点，不能给用户虚假的安全感。

---

## 9. Runtime 在不同项目里分别是谁

| 项目 | Runtime 在哪 | 说明 |
|---|---|---|
| **thincoder** | 自己的 `thincoder-core` | 自研 turn loop、tool dispatch、provider、compaction；CLI/IDE/ACP 只是入口 |
| **dsh-superagent** | DSH host / DSH Agent | 它本身是 bundle，调用 `ctx.llm`、`sessionController`、`agentDelivery`；模型 HTTP 在 DSH 内部 |
| **dots-agent** | LangGraph runtime + deepagents harness | `create_deep_agent` 组装，LangGraph 提供图执行、checkpointer、interrupt；worker tick 是应用自己的调度 |
| **claude-code** | 闭源核心 | 公开仓库主要是插件/hooks/settings，看不到完整 runtime |
| **caveman** | 不是 runtime | 本地 proxy + compressor，挂在别的 runtime 上 |
| **context-mode** | 不是 runtime | hooks + MCP + SQLite，挂在别的 runtime 上 |

一句话：

- **thincoder**：runtime 是自己写的。
- **dsh-superagent**：runtime 是宿主 DSH 提供的。
- **dots-agent**：runtime 是 LangGraph 提供的，应用只做 tick 和业务。
- **caveman / context-mode**：它们是 runtime 的“外挂”，不是 runtime 本身。

---

## 10. Runtime vs SDK vs Framework vs Harness

| 概念 | 提供什么 | 例子 | 你可以自己控制什么 |
|---|---|---|---|
| **SDK / client** | 传输层：认证、HTTP、流式、重试 | `openai`、`anthropic`、`urllib` | 请求参数 |
| **Framework** | 抽象：消息、工具、图、状态 | LangChain、LangGraph、AutoGen | 图结构、节点逻辑 |
| **Harness** | 组装：prompt、工具、子代理、技能、约定 | deepagents、DSH、Claude Code | 配置、扩展点 |
| **Runtime** | 执行：循环、状态、工具、权限、恢复 | LangGraph runtime、thincoder core、DSH host | 执行语义 |
| **Agent 应用** | 业务：为谁、做什么 | dsh-superagent、dots-agent、coding CLI | 目标、领域工具、体验 |

可以这样理解：

```text
SDK        → 怎么把字节发出去
Framework  → 怎么组织代码
Harness    → 怎么把零件装起来
Runtime    → 怎么让 agent 真正跑起来
App        → 跑起来干什么
```

---

## 11. 自己写 runtime 的最小实现

### 11.1 最小循环

```python
async def run_turn(session: Session, user_input: str) -> TurnResult:
    """执行一轮用户请求，直到最终回答、需要审批或触发终止条件。"""
    session.append(UserMessage(user_input))

    for step in range(session.config.max_steps):
        if session.cancelled:
            return TurnResult.cancelled()

        context = context_builder.build(session)
        response = await provider.complete(
            messages=context.messages,
            tools=registry.schemas(),
            stream=session.emit,
        )
        session.append(ModelResponse(response))

        if not response.tool_calls:
            return TurnResult.done(response.text)

        results = await dispatch(response.tool_calls, session)
        session.append(ToolResults(results))

    return TurnResult.max_steps()
```

### 11.2 两阶段派发

```python
async def dispatch(calls: list[ToolCall], session: Session) -> list[ToolResult]:
    """先串行校验，再并行只读，最后串行写入。"""
    validated = [validate(call, session) for call in calls]

    readonly = [v for v in validated if v.allowed and v.tool.readonly]
    writes = [v for v in validated if v.allowed and not v.tool.readonly]

    read_results = await asyncio.gather(
        *[execute(v, session) for v in readonly]
    )

    write_results = []
    for v in writes:
        write_results.append(await execute(v, session))

    return merge_in_original_order(validated, read_results, write_results)
```

### 11.3 建设顺序

| 阶段 | 目标 | 退出标准 |
|---|---|---|
| **M0** | 单轮循环 + 假 provider + 5 个工具 | 脚本模型下完成“读 → 改 → 跑测试” |
| **M1** | 路径检查、权限模式、审批、计划模式 | 逃逸/越权测试全过 |
| **M2** | 事件日志、恢复、悬挂调用识别 | 强杀后能恢复 |
| **M3** | 输出外部化、artifact、compaction | 1 MB 输出不整块进上下文 |
| **M4** | 子代理、MCP、ACP、hooks | 外部工具可用，IDE 能接 |

顺序不要倒：

> **M0/M1 没稳，M3 的压缩只会把错误藏得更深；M2 没做，M4 的扩展只会放大不可恢复的副作用。**

---

## 12. 常见误区

1. **“Runtime 就是 LangGraph。”**  
   不准确。LangGraph 是框架，带图运行时；你的工具权限、审批、恢复语义仍然要自己定义。

2. **“用了 deepagents 就不需要 runtime。”**  
   deepagents 是 harness，底下仍然跑在 LangGraph runtime 上。

3. **“Runtime 会替模型思考。”**  
   不会。Runtime 只执行和约束，决策仍来自模型。

4. **“多 agent 是 runtime 的必需品。”**  
   不是。单 agent 循环 + 可靠 runtime 已经能解决大多数任务。

5. **“上下文压缩是模型的事。”**  
   不是。压缩、淘汰、检索、状态块都是 runtime 的职责。

6. **“路径检查就是安全隔离。”**  
   不是。它只防工具层面的路径逃逸，防不了 shell 的网络、环境变量和提权。

7. **“崩溃后重跑一遍就行。”**  
   写操作和 shell 命令不幂等，重跑可能造成二次副作用。必须先识别悬挂状态。

8. **“审批是异常处理。”**  
   审批是可恢复的会话状态，不是异常。恢复后要能继续等待或继续执行。

---

## 13. 一页总结

### 13.1 Runtime 是什么

```text
Agent Runtime =
    控制流（turn loop / state machine）
  + 状态（session / event log / checkpoint）
  + 上下文（budget / compaction / artifact）
  + 工具（registry / validate / execute）
  + 策略（path / mode / approval）
  + 恢复（replay / dangling call / idempotency）
  + 观测（logs / metrics / audit）
```

### 13.2 一次请求的 12 步

```text
0  启动 runtime
1  创建/恢复会话
2  接收用户输入
3  组装上下文
4  调用模型
5  解析响应
6  校验工具调用
7  审批 / 人工介入
8  执行工具
9  记录观察结果
10 更新会话状态
11 继续循环或结束
12 压缩 / 恢复 / 清理
```

### 13.3 最该记住的三句话

1. **模型决定“做什么”，runtime 决定“怎么安全地做、做完怎么记住”。**
2. **能恢复的 runtime，比聪明的 prompt 更重要。**
3. **先有单 agent 循环和权限边界，再谈多 agent 和上下文优化。**

---

## 附录 A：术语

| 术语 | 含义 |
|---|---|
| **Turn** | 一次“模型响应 + 工具执行 + 结果回灌”的循环 |
| **Session** | 跨多个 turn 的会话，包含消息、审批、计划、事件 |
| **Event log** | 追加式事件记录，runtime 的事实源 |
| **Checkpoint** | 某个步骤的轻量状态快照，用于加速恢复 |
| **Compaction** | 上下文超限时的压缩与状态重建 |
| **State block** | compaction 后注入的 ≤2 KB 会话状态摘要 |
| **Artifact** | 存在本地、可检索、可按块取回的工具输出原文 |
| **Hanging call** | 有 `tool_call` 但没有 `tool_result` 的调用 |
| **Policy** | 路径、命令、模式、审批的判定规则 |
| **Sandbox** | 真正的隔离执行环境；路径检查不是 sandbox |

## 附录 B：相关文档

- [`code-agent-comparison.md`](./code-agent-comparison.md)：六个项目的对比、框架关系、ReAct 与 Plan
- [`coding-agent-requirements.md`](./coding-agent-requirements.md)：自研 coding agent 的需求、架构、里程碑
- `thincoder-core/agent/turn-loop.mjs`：自研 turn loop 的实现
- `thincoder-core/provider/core.mjs`：provider 适配、请求、重试、SSE
- `dsh-superagent-prototype/src/app/sessions.ts`：应用如何把消息交给 DSH runtime
- `dsh-superagent-prototype/src/app/role-models.ts`：应用如何选择 DSH 模型
