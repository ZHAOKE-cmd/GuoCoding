# 六个 Agent 项目对比：Coding Agent、上下文优化与自研指南

> 调研日期：2026-11-06；dots-agent 2.0 部分更新于 2026-11-08（对应 v2.0.0 / `e709558`）
> 调研对象：
> - 四个 coding agent / agent 应用：`references/claude-code/`、`references/dots-agent/`、`references/dsh-superagent-prototype/`、`references/thincoder/`
> - 两个上下文/Token 优化工具（已移出参考范围）：`references/_excluded/caveman/`、`references/_excluded/context-mode/`
> 方法：读仓库源码、设计文档、README 与依赖清单；未做运行时基准测试。
> 重要前提：`claude-code/` 这个 checkout **不包含 agent 主循环源码**，只有插件、Mods、hooks 类型、企业配置样例和 CHANGELOG。因此对 Claude Code 内核的描述来自其公开扩展面与变更日志，不是源码级结论。
> 另外，caveman 和 context-mode **不是 coding agent**，它们不实现 agent 循环，只优化现有 agent 的“输出长度 / 上下文体积”。文档里把它们单独归为“优化层”。
>
> **范围变更（2026-12-03）**：caveman 与 context-mode 已移出 `coding-agent-requirements.md` 的参考范围，源码移到 `references/_excluded/`。本文第 1.6、1.7 节及涉及二者的对比结论属**历史资料**，保留供追溯，不再作为需求设计依据（原因见需求文档 2.4：都是宿主外挂层，且 context-mode 为 ELv2 source-available）。

---

## 0. 全篇总结（先读这里）

这份文档回答四个问题：

1. 六个项目分别是什么，区别在哪。
2. 它们与 deepagents / LangChain / LangGraph / AutoGen / ACP / DSH / MCP / A2A 是什么关系。
3. ReAct 与 Plan-and-execute 的区别、适用场景与优劣势。
4. 如果自己写 coding agent 要考虑什么；caveman / context-mode 的优化思想能借鉴什么。

### 0.1 六个项目，四层结构

| 层 | 成员 | 说明 |
|---|---|---|
| **Agent 产品 / 应用** | claude-code、dots-agent、dsh-superagent、thincoder | 自己实现 agent loop，能独立干活 |
| **上下文优化层** | caveman、context-mode | 不实现 agent loop，挂在宿主 agent 上省 token / 省上下文 |
| **框架 / 运行时** | deepagents、LangChain、LangGraph、DSH、AutoGen | 给 agent 提供模型、工具、状态、多 agent 能力 |
| **协议** | MCP、ACP、A2A | 分别连接“agent↔工具”“编辑器↔agent”“agent↔agent” |

### 0.2 六个项目一句话

- **Claude Code**：产品完成度和治理能力最强，但核心闭源，仓库是扩展面参考。
- **dots-agent**：用 deepagents/LangGraph 把“常驻主动 agent”跑通；2.0 又加了由产物门禁驱动的研发流水线、人工优先的本体库、MCP 工具和微信群缺陷台账。它是学习审批、断点续跑、技能沉淀、流程门禁的好样本，但仍不是通用 coding agent（代码只在自己的 `workspace/projects` 里写，shell 也不是沙箱）。
- **dsh-superagent**：把“谁能派活、活怎么授权、谁执行、怎么回报”做成完整领域模型，是团队级 coding agent 的架构样本。
- **thincoder**：零第三方依赖、自研主循环、多端 + ACP，是“自己写一个 coding agent”最完整的可读实现。
- **caveman**：以 skill/插件/proxy 三种方式挂在现有 agent 上，压缩“说的话”和“读的内容”，核心卖点是少 token、少花钱。
- **context-mode**：以 hooks + MCP 插件方式挂在 10 个 coding agent 上，把大工具输出移出上下文，存本地 SQLite，靠检索和压缩后的状态块按需取回。

### 0.3 全篇核心结论

1. **六个项目不是同类。** 前四个是“干活的 agent”，后两个是“让 agent 少花钱、少占上下文”的外挂。
2. **只有 dots-agent 真正依赖 LangChain/LangGraph。** 它用 `deepagents` + `langgraph` + `langchain`；caveman 只提供可选 middleware，不算基于它构建；其余四个都没用。
3. **六个项目都没有直接使用 AutoGen。** AutoGen 是另一条“多 agent 对话/角色协作”路线，和图中的图运行时、工单编排、子代理都不是同一套抽象。
4. **只有 thincoder 实现了 ACP。** 这里 ACP 指 Agent Client Protocol（编辑器↔agent），不是 IBM/BeeAI 的 Agent Communication Protocol（agent↔agent，后并入 A2A）。
5. **四个 coding agent 的执行层本质都是 ReAct。** 计划是循环里的产物或一道阶段门，不是“另起一个 planner 模型”。dsh 在系统层做“评估→派工→执行”，但明确禁止 router 重写实现计划。
6. **上下文优化的共同公式是：有损地给模型看，无损地留在本地，需要时能取回。** caveman 用 CCR + 类型化 compressor；context-mode 用 SQLite FTS5 + 检索 + 代码执行。
7. **自研 coding agent 先做单 agent 循环。** 单 agent + 5 个工具 + 权限审批 + 会话持久化 + 可恢复执行，比多 agent 和上下文压缩更重要。
8. **安全边界不是路径限制，也不是“sandbox”这个名字。** dots 的 `run_shell`、dsh 的 worker、context-mode 的 `ctx_execute` 都提醒：路径/目录/命令包装不是安全隔离，真隔离要靠容器、虚拟机、网络策略。
9. **流程门禁要落在产物上，不落在模型自述上。** dots 2.0 的流水线只认规定文件和必需小节，缺两次就阻塞。这比“让模型总结一下做了什么”可验证得多。

### 0.4 选型速查

| 你的需求 | 建议 |
|---|---|
| 通用个人 coding agent | Claude Code 或 thincoder |
| 团队 GitHub 仓库自动接单、开 PR | dsh-superagent |
| 常驻、主动、按事件干活的个人 agent；小团队从需求到交付的轻量流水线 | dots-agent |
| 长会话、日志/JSON 噪声大、想省 token | caveman |
| 长调试、大工具输出、频繁 compaction | context-mode |
| Python 快速搭 agent | LangGraph + deepagents |
| TypeScript 完全自控 | 学 thincoder 的自研 turn loop |
| 多 IDE 接入 | ACP（参考 thincoder） |
| 多 agent 角色协作/辩论 | AutoGen AgentChat，不要拿它做单 coding agent 底座 |
| 企业受管环境 | 学 Claude Code 的权限模式、managed settings、hooks 隔离 |

### 0.5 阅读路线

| 你想知道 | 看 |
|---|---|
| 六个项目分别是什么 | 第 1 节 |
| 它们和 LangChain/LangGraph/AutoGen/ACP 的关系 | 第 2 节 |
| ReAct 与 Plan-and-execute 怎么选 | 第 3 节 |
| 自己写 agent 要考虑什么 | 第 4 节 |
| caveman / context-mode 的设计思想与优化机制 | 第 5 节 |
| 每个项目最值得抄什么 | 第 6 节 |
| 深入源码看哪里 | 第 7 节 |
| 全篇最终结论 | 第 8 节 |
| 术语 | 第 9 节 |

---

## 1. 四个 Coding Agent / Agent 应用分别是什么

### 1.1 claude-code（Anthropic）

**定位**：通用终端 coding agent，产品形态覆盖 CLI、IDE、桌面、Web、GitHub Action、云会话。

**仓库里实际有什么**：

| 内容 | 说明 |
|---|---|
| `mods/` | 5 个内置 Mod 的 TypeScript 源码：`sec-default`、`diff`、`telemetry`、`agents-md`、`privacy`。Mod 本质是“带 hooks 模块的插件”，通过 `register(on, options)` 挂引擎事件。 |
| `plugins/` | 插件市场说明与插件结构：commands、agents、skills、hooks、MCP。 |
| `.claude-plugin/marketplace.json` | 官方插件市场索引，插件实体在 `claude-plugins-official` 仓。 |
| `examples/settings/` | 企业部署配置样例：宽松/严格、Bash 沙箱、HIPAA、MDM 分发。 |
| `CHANGELOG.md` | 最信息密集的文件，能反推大量内核行为：subagent、team、background job、plan mode、permission mode、compaction、MCP、cloud session、ACP 适配等。 |

**从扩展面能确认的产品能力**：

- 工具调用循环、子代理（subagent）、后台子代理、agent team。
- plan mode、TODO/任务列表、上下文压缩、会话恢复。
- 权限模式：default、acceptEdits、plan、bypassPermissions、auto；企业级 managed settings。
- hooks 事件体系（tool call、turn step、session start 等）、插件/Mod 分层、skills、MCP。
- Bash 沙箱、网络出站防火墙、组织策略、审计与遥测开关。
- `CLAUDE.md` / `AGENTS.md` 项目指令，嵌套读取。
- ACP 不在本仓实现；生态里有 IDE 侧适配器。

**最值得借鉴**：

1. **权限模式分层**：plan（只读）→ default（逐次问）→ acceptEdits（自动接受编辑）→ auto（安全审查后放行）→ bypass（危险）。这是 coding agent 权限设计的事实标准。
2. **hooks/Mod 分层**：把“组织安全策略”和“用户安装的插件”隔离开（`sec-default` 在最外层），防止插件绕过企业策略。
3. **面向企业的配置面**：managed settings、MDM、网络 allowlist、HIPAA 配置，说明 coding agent 的采购方要的是治理，不只是模型能力。

**不该直接学的**：产品化封装太重，个人项目照搬会淹没在权限、插件、企业策略里。

---

### 1.2 dots-agent（duyongan，Python）

**定位**：常驻、主动式的个人 agent，2.0 起又长成一条**轻量研发流水线**。它自己定时醒来，从文件系统、IMAP、iCalendar、微信群发现事件，建目标、跑目标；需求类目标按“需求分析 → 原型设计 → 开发 → 测试 → 修复 → 归档”分阶段推进，产物落在 `workspace/projects/<slug>/`。**仍不是通用 coding agent**：它只在自己的工作区里写代码，没有仓库级的 diff/分支/IDE 接入，`run_shell` 也不是沙箱；但它把“流程门禁、领域知识、外部工具、缺陷入口”接进了同一个 tick 循环，这部分对 coding agent 很有参考价值。

**技术栈**（v2.0.0，`pyproject.toml`）：

```
deepagents >= 0.6
langgraph-checkpoint-sqlite >= 2.0
langchain-openai >= 0.3

# 可选，按需安装；缺失不影响主流程
langchain-mcp-adapters          # MCP
psycopg / pymysql / pymongo     # 本体库采元数据
pywinauto / pyautogui / pywin32 # 微信群 UI 自动化
```

**架构**：

```text
每 60s 一轮 tick（worker.py 是唯一编排者）
  1. sources.poll_all()        收事件（fs / IMAP / iCal / 微信群 spool），UNIQUE(source,key) 幂等
  2. 路由事件                  审批回信 → approvals；群消息 → BUG 判定 + 缺陷台账；
                               其它 → 建 ready 目标；命中新 BUG 可自动开 bugfix 流水线
  3. 处理已决定审批            超时按拒绝；批准/拒绝后续跑目标
  4. 跑一个 ready 目标          claim_goal() 用 WHERE status 抢，避免并发
     完成且有 evidence 后        若属于流水线，按产物推进阶段并派下一段
  然后睡 tick_seconds，可被停止请求打断
  tick 第 0 步：pyweixin 采集按 collect_interval 触发（不占收/路由/审批/跑四步）
```

**Agent 内核**（`dots/graph.py`）：

- `create_deep_agent(...)` 建 LangGraph 图。
- `FilesystemBackend(root_dir=workspace, virtual_mode=True)` 做路径沙箱；`virtual_mode=False` 时绝对路径和 `..` 能逃逸，所以这是硬约束。
- 一个 `scout` 子代理，只读研究，只回摘要，避免主上下文被原文撑爆。
- 技能：`workspace/skills/<name>/SKILL.md`，deepagents 原生格式，描述每轮进系统提示并截断 60 字符。
- 审批：`rules.decide()` 纯函数给出 `allow/ask/deny`；`ask` 走 `langgraph.types.interrupt()`，图真的停住，人批准后 resume。
- 多 bot：每个 bot 一张编译好的图，共用同一个 checkpointer，`thread_id = goal_id`，交接后新 bot 能看到前任全部消息。
- 状态机：`pending → ready → running → interrupted / pending_review / done / failed`。
- 2.0 新增：`ontology_lookup` 工具按需查本体；MCP 工具统一命名 `<server>__<tool>`，套同一个 `_gate()`；阶段 bot `pm/designer/dev/qa/fixer` 由配置保证存在。

**2.0 新增的四块**：

| 模块 | 做什么 | 关键约束 |
|---|---|---|
| **全流程流水线**（`sdlc.py`） | worker 自动派发阶段目标，目标文本带 `【SDLC <pid> <stage> n/m】` 标记；需求/原型/开发/测试/修复/归档各有必产文件 | 每阶段检查产物文件和必需小节，缺了重派一次，两次还缺就 `blocked`；测试报告末行 `VERDICT: PASS/FAIL` 决定是否进修复；`max_fix_rounds` 防死循环；`pipeline.json` 是人可读可改的状态机 |
| **本体库**（`ontology.py`） | 物理层只读 introspect PG/MySQL/Mongo；语义层 `ontology.json` 可手改；派生层生成数据字典、DDL、模型、TS 类型、ER 图 | `curated: true` 的实体/字段不被 `sync` 覆盖；库里新增列只报冲突；消失的表只标 `missing`；派生层用指纹 + 文件哈希判断是否过期 |
| **MCP**（`mcp.py`） | 飞书 / Jira / Sigma / GitLab 预设，把外部工具挂给 agent | 密钥只写环境变量名，`${VAR}` 连接时才展开；工具名带 server 前缀；每个调用仍走 `_gate()`；适配器缺失只降级、不拖垮 tick |
| **微信群 BUG 监控**（`wechat.py` + `bugs.py` + `rpa_collector.py`） | pyweixin 扫本机微信群，或由外部桥写 spool；关键词判定 → 指纹去重 → 缺陷台账 → 自动开 bugfix 流水线 | UI 采集可放子进程，依赖隔离；按字节偏移增量读；指纹用“异常类型 + 顶部文件名 / 错误码 / 归一化正文”，不用行号；已修复的复发会 `reopen` |

**值得借鉴**：

1. **审批不是提示词，是图的中断点**：`interrupt()` 之后的代码只在人批准后执行，模型无法“说服自己”绕过。
2. **外部事件 + 目标队列 + tick**：非常适合“没人盯着也要干活”的场景。
3. **技能渐进披露**：系统提示只放名字和 60 字描述，正文用到才读，省 token。
4. **自我写入抑制**：agent 写到被监听目录的文件会被自己的 fs 源再次发现，必须预插 `status='self'` 挡掉，否则无限套娃。
5. **推进看产物，不看自述**：阶段完成必须有指定文件和必需小节；两次缺失就阻塞，而不是“相信模型说做完了”。
6. **人工优先的领域事实源**：`curated` 标注不被自动采集覆盖，文档和类型代码从同一份 JSON 确定性重建——这比让 agent 每次重新猜字段名可靠。
7. **反馈先归一化再派活**：群消息先判 BUG、算指纹、分级，再决定开不开目标/流水线，避免十个目标修同一个根因。
8. **外部工具复用同一道闸门**：MCP 工具名带前缀，但权限判定不另开一套，不是“接了外部系统就默认可信”。
9. **重依赖放子进程**：UI 自动化与 agent 的 Python 依赖不同，采集走独立进程，崩了不带倒 tick。

**明确缺陷**：

- `run_shell` 是 `shell=True` + 只靠 cwd，代码里自己标了 `ponytail:` 说明“这不是沙箱”。做 coding agent 不能这样。
- 启动约 10 秒，主要耗在导入 LangChain 一整串依赖；框架带来的启动/体积成本是真实的。
- 2.0 一次加了约 5.9k 行，流水线、本体、MCP、微信群都压进同一个包和同一个 SQLite；对只想“定时干点活”的用户，配置面和理解成本明显偏重。
- 流水线的门禁只能证明“产物写了、必需小节在”，不能证明“写对了”；测试阶段仍依赖模型在报告里写 `VERDICT`，自评风险没有消失。
- 本体库只采元数据，不校验真实数据分布；语义层需要人持续维护，否则会和库逐渐脱节。
- 微信群监控依赖 Windows UI 自动化，微信版本、窗口状态、登录态变化都会坏；脆弱点在桥，不在 agent。

---

### 1.3 dsh-superagent-prototype（DeepSeek）

**定位**：面向**一个 GitHub 仓库**的主动式 coding agent，打包成 DeepSeek Harness（DSH）的 bundle。它监听 GitHub，可选飞书；有人请求工作时，开一个 work item，在独立 agent session 和独立目录里干活，最后回到原对话回 PR 或答复。

**技术栈**：

- TypeScript + Node 22/24。
- `@deepseek-ai/dsh-*` 系列：agent、session、tools、system-prompt、workspace、skill、subagent、permission-presets、LLM、webserver。
- `@deepseek-ai/cordis`：插件/依赖注入运行时。
- 自己的依赖只有 `zod` 和 `proper-lockfile`；**没有 LangChain/LangGraph**。

**领域模型**（`docs/001-domain.md`）：

```text
Source（GitHub/Feishu）
  → Trigger（一条不可变事件）
  → Thread（按时间排列的 Trigger）
  → Eval（Gate 确定性准入 + Assessment 模型研判）
  → Decision（accept / stop / ignore / unavailable）
  → Ticket（被授权的工作单元）+ Mandate（授权依据）
  → Assignment（Ticket 绑定到一个 Executor 实例）
  → Executor Session（worker-<ticket id>，独立目录）
  → Report（progress / waiting / ready / blocked / failed / dropped）
  → Channel（GitHub 评论 / 飞书回复）
```

**两个角色**：

| 角色 | 职责 | 工具 |
|---|---|---|
| Main Session（orchestrator） | 评估 Trigger、接单/拒单、派工、回复、配置 | 14 个 `orchestrator_*` 工具 + DSH 的 skill/bash/read/job 等 |
| Executor Session（worker） | 在自己的 Ticket、目录、分支里执行 | 6 个 `orchestrator_*` 工具 + 文件/搜索/shell/job/web/skill/todo/subagent |

**关键设计**：

- **授权与执行分离**：入口用 Policy 判断“谁可以派活、以什么强度接单”，接单后生成 Mandate；worker 执行时不再逐步审批。
- **持久化副作用队列 Effects**：`launch / delivery / relay / notice / reply / assessment` 都是先落库、事务提交后再执行；失败指数退避；重启可恢复。
- **Outbox 保证消息顺序**：同一个 Ticket 对同一个会话的消息按队列顺序发，ack 一定在 answer/result 前。
- **Ticket 状态由自己定义，不跟随 Executor**：可以 handoff、resume、换 Executor。
- **报告协议结构化**：`progress/waiting/ready/blocked/failed/dropped`，不靠自由文本猜“是不是在等人”。
- **明确反对 router 写实现计划**：`prompts/dispatch.md` 要求“不要把短请求改写成工作计划、验收标准、测试清单”，worker 从原始请求推导，避免计划层把需求扭曲。

**安全模型（重要）**：

- 准入在入口：允许列表、Policy、规则、评估。
- worker 以操作者的 OS 用户执行命令，**没有逐步审批**。
- 文档自己承认：命令 shim、目录、环境变量只是默认值，**不是安全边界**；worker 仍可用绝对路径执行程序。
- 适合“可信团队 + 受控仓库 + 受控账号”；不适合把不可信外部输入直接接进来。

**值得借鉴**：

1. **Trigger → Eval → Ticket → Assignment 的分层**：把“事件、判断、授权、执行、回报”拆干净，比一个万能 agent 循环更可审计。
2. **Mandate**：记录“这活为什么可以做、做到什么范围、依据哪版策略”，比一句“用户同意了”强得多。
3. **Durable effects / outbox**：coding agent 的外部副作用（开 PR、发评论、推分支）必须可重试、可恢复、幂等。
4. **人类注意力最小化**：只在需要人行动或结果可用时说话；这套产品哲学值得学。

**不该直接学的**：如果只是个人写代码，这套领域模型（Source/Thread/Eval/Mandate/Ticket/Assignment/Subscription）过重，先做单 agent 循环更划算。

---

### 1.4 thincoder（上海新舶）

**定位**：个人开发者的 coding agent，多端：CLI/TUI、VS Code 扩展、Electron 桌面、Server、ACP 编辑器接入。

**技术栈**：

- 纯 ESM `.mjs`，无 TypeScript、无构建步骤。
- **零第三方运行时依赖**：只用 Node 标准库（`node:sqlite`、`readline`、裸 ANSI TUI）+ 仓内 `@thincoder/core`。
- LLM 走 OpenAI 兼容协议 + 原生 transport（Anthropic/Google/Responses），支持 DeepSeek/Kimi/GLM/Qwen/MiniMax 等。

**主循环**（`thincoder-core/agent/turn-loop.mjs`）：

```text
runAgent
  beginRun → runTurnLoop → finalizeAgentTurn

每轮：
  中止检查 → 压缩检查 → 注入提醒（plan cadence / eng 状态）
  → callModelTurn（流式）
  → 有工具调用：两阶段派发
       Phase 1 串行：解析参数、plan mode 检查、权限确认、设计门禁
       Phase 2 保序：连续只读工具并发；写工具按原位置串行
  → 记录工具结果 → 收尾/完成判定 → 下一轮
```

**关键能力**：

- **plan mode**：只读工具限制，退出时给用户审批；每 2/5 轮重新注入提醒，防止约束被上下文冲淡。
- **engineering mode**：设计文档 → advisor 设计评审 → 用户批准 → eng-coder 子代理实现；父 agent 在设计评审通过前不能改产品代码。这是“计划先行”的制度化版本。
- **task / goal / ledger**：任务列表、长跑目标（带可验证完成标准）、跨会话项目台账。
- **subagent**：同步/异步子代理、父子上行消息、取消、并发池、挂起/唤醒。
- **advisor**：独立的评审引擎，可对设计/代码做评审。
- **上下文**：压缩、token 预算、记忆/索引、代码/文档检索、romap。
- **安全**：权限门、plan mode、写权门禁、checkpoint/undo、破坏性 git 操作前快照、hooks。
- **协议**：MCP 客户端；**ACP server**（`thincoder acp`）。

**ACP 实现细节**（`docs/cli/design/ACP-CLIENT.md`）：

- NDJSON + JSON-RPC 2.0 over stdio；IDE 是 client，agent 是 server。
- agent 侧方法：`initialize / authenticate / session/{new,load,resume,list,delete,prompt,cancel,close,set_mode,set_config_option}`。
- client 侧反向 RPC：`session/update`、`session/request_permission`、`fs/read_text_file`、`fs/write_text_file`。
- 工具审批映射到 `session/request_permission`；`write/edit` 可路由到 IDE buffer，由 IDE 应用 diff。
- ACP 没有提问通道，所以装配期直接剔除 `question` 工具，避免模型调用必错。
- 工具输出流式增量在 ACP 下**明示不支持**，工具卡只承载参数和最终结果。

**值得借鉴**：

1. **两阶段工具调度**：先串行做所有检查和权限确认，再按“只读并发、写串行”执行，兼顾安全和吞吐。
2. **plan mode 是权限边界，不只是提示词**：非只读工具在 dispatch 层直接拒绝。
3. **engineering design gate**：设计评审通过前写代码会被工具层拦截，解决“说一套做一套”。
4. **ACP 映射**：如果要做 IDE 集成，这是比自研扩展协议更省事的路线。
5. **零依赖的工程纪律**：单文件行数限制、文档地图、批次记录，适合长期维护，但学习成本高。

**不该直接学的**：文档/批次/台账体系非常重；个人项目照搬会先被流程拖死。零依赖也意味着大量轮子要自己维护（TUI、SQLite、MCP、ACP、provider）。

---

### 1.5 四个 Coding Agent 横向对比

| 维度 | claude-code | dots-agent | dsh-superagent | thincoder |
|---|---|---|---|---|
| 定位 | 通用 coding agent 产品 | 主动式个人助理 + 轻量研发流水线 | 团队级 GitHub coding agent | 个人 coding agent 工具链 |
| 语言/运行时 | 闭源核心（Node 产品） | Python 3.11+ | TypeScript / Node 22+ | JavaScript ESM / Node 24 |
| 框架依赖 | 自研引擎 | deepagents + LangGraph + LangChain | DeepSeek Harness + Cordis | 自研 core，零第三方运行时依赖 |
| 主循环 | 工具调用循环（公开行为） | deepagents 的 ReAct 循环 | DSH agent 循环 | 自研 ReAct 循环 |
| 系统层编排 | 主 agent + subagent/team/background | tick + goals 队列 + SDLC 阶段机 + 缺陷台账 | Main Session + Ticket + Executor | 单 agent + 同步/异步 subagent |
| 规划 | plan mode + TODO + 子代理 | `write_todos` + 目标队列 + 产物门禁 | 反计划：router 不写实现计划 | plan mode + task/goal + 工程设计门 |
| 多 agent | subagent / team / background | bot handoff + scout 子代理 + 阶段 bot | orchestrator/worker，一 Ticket 一 Session | subagent 同步/异步 + advisor |
| 权限 | 多档 permission mode + managed policy + 沙箱 | allow/ask/deny + LangGraph interrupt | 入口 Policy/Mandate，执行侧不再逐步审批 | 权限门 + plan mode + 写权门禁 |
| 持久化 | 会话/云会话/恢复 | SQLite checkpointer + 5 张表 + `pipeline.json` | SQLite + Effects + Outbox + 版本迁移 | 会话槽 + checkpoint + undo |
| 扩展 | plugins / mods / hooks / skills / MCP | skills / 多 bot / 事件源 / MCP / 本体库 / 流水线 | Source 插件 / skills / DSH 插件 | skills / hooks / MCP / ACP |
| 协议 | MCP；ACP 靠生态适配 | MCP client（可选依赖） | 绑定 DSH UI | MCP + ACP server |
| 最适合借鉴 | 权限模式、hooks、企业治理 | 审批中断、tick、技能、自激抑制、产物门禁、本体、缺陷指纹 | 授权/工单/执行分离、durable effects | 自研主循环、两阶段派发、ACP、多端 |

---

### 1.6 caveman（JuliusBrussee）

**定位**：给现有 coding agent 做“少说、少读、少花钱”的优化层。它**不是 agent**，不实现工具循环，也不替代 Claude Code / Codex / Gemini CLI；它挂在宿主 agent 上，改的是“模型输出多长”和“模型读到多少内容”。

**它想解决的四个浪费**：

| 浪费 | caveman 的做法 |
|---|---|
| agent 回答啰嗦，输出 token 多 | `caveman` / `ultracave` / `megacave` 三种压缩文风，保留代码、命令、路径、错误原文 |
| 日志、JSON、CSV、测试输出太大，反复进上下文 | Engine 识别内容类型，调用对应 compressor，原文存 CCR，模型只看压缩版 |
| 简单任务也用了贵模型/高 effort | Auto 按问题难度选模型和 effort（需要登录，可选） |
| agent 每周重复写同一段脚本 | Blocks 把常用脚本沉淀成可复用块（pre-release） |

**两条接入路径**：

| 路径 | 做什么 | 改 agent loop 吗 |
|---|---|---|
| **Skill / plugin** | 只改回答风格；`/caveman` 开启，安全警告/不可逆操作会自动切回完整句子 | 否 |
| **Runtime（CLI + proxy）** | `caveman claude` 启动宿主 agent，把它的 provider base URL 指到本机 loopback proxy；proxy 调 Engine 压缩请求，原文进 CCR，agent 可用 MCP 工具取回 | 否，只换 provider 端点 |

```text
现有 coding agent / provider SDK
        │  provider request
        ▼
caveman-proxy（loopback HTTP）
        │  路由、凭证映射、内容检测
        ▼
Caveman Engine（Go）
        ├─ 16 个 compressor：JSON / log / test report / code / diff / search / HTML / table / config / terminal / TOON / pixel …
        └─ CCR SQLite：原文 + recovery handle
        │
        ▼
实际模型 provider

agent 里的 caveman-mcp ── retrieve(handle) ──► CCR
```

**关键设计（值得学）**：

- **fail-closed**：解析失败、原文存不下、压缩后不比原来小、未知内容类型 → 一律返回原文，绝不伪造“压缩成功”。
- **原文可恢复**：有损压缩前先把原始字节写入 CCR；返回一个 handle，agent 需要细节时可 `retrieve`。
- **确定性替换**：同一段原文在后续轮次产生同样的替换字节，避免破坏 prompt cache。
- **只改数据面，不改 agent 决策**：agent 还是原来的 agent，只是它看到的上下文变短了。
- **证据分级**：本地 token 数是 `inferred`，provider 返回的 usage 才算 reported，benchmark 才算 measured；不把估算说成账单。

**必须注意的边界**：

- 官方数字（33.2% 输入 token、Auto 54% 成本）来自作者自己的 benchmark；短任务可能因为 skill 指令本身占 token 而更贵。
- Auto 需要登录 Caveman Cloud；启用后会把最近一次提问、上一轮提问、上一条回复结尾等发给云端，敏感仓库要谨慎。
- CLI 默认上报匿名使用统计；可 `caveman telemetry off` 或 `DO_NOT_TRACK=1`。
- 它是**成本/上下文优化工具**，不是权限或沙箱边界；真正执行命令的仍然是宿主 agent。
- 支持 30+ agent，但每个宿主的 hook/插件能力不同，压缩路径和恢复能力会有差异。

**适合**：长会话、工具输出噪声大、按 token 付费、想保留现有 agent 的场景。
**不适合**：短任务、代码/命令必须逐字节原样、不能接受任何有损压缩、不能把请求经过本地 proxy 的场景。

---

### 1.7 context-mode（mksglu）

**定位**：面向 10 个 coding agent 的本地插件，把**大的工具输出移出上下文窗口**。它由 hooks + MCP server + 每项目一个 SQLite 数据库组成，**不是 agent**，也不替代宿主循环。

> License 注意：context-mode 是 **ELv2（source-available）**，源码可见、可自用和修改，但不是 OSI 意义上的 Apache/MIT 开源；托管服务权利保留给作者。

**两半结构**：

```text
宿主 agent（Claude Code / Codex / Gemini / Qwen / Copilot CLI / VS Code / Kiro / ZCode / Pi / OpenCode）
        │
        ├─ PreToolUse hook：拦截超大 Read / WebFetch / curl / 整文件 shell dump
        │       └─ 拒绝，并告诉 agent 改用 ctx_execute / ctx_index
        │
        ├─ PostToolUse hook：宿主工具已经跑完、输出 > 4 KB
        │       └─ 全文切块入 SQLite FTS5，agent 只看到最相关整块 + ctx_search 提示
        │
        └─ MCP server：ctx_execute / ctx_batch / ctx_index / ctx_search / ctx_resume /
                        ctx_stats / ctx_doctor / ctx_upgrade / ctx_purge
```

**四个核心机制**：

| 机制 | 做什么 |
|---|---|
| **PreToolUse 拦截** | 全文件 `Read` 超过 16,384 B 直接拒绝，回复里给出可执行的 `ctx_execute` 调用；带行范围的 Read 照常放行 |
| **PostToolUse 替换** | 输出超过 4,096 B，全文切块写入 FTS5，agent 只收到 ≤96 B 的最佳匹配整块 + 一条搜索提示 |
| **Thinking in Code** | agent 不读数据，而是写一段脚本在本地跑，只把脚本 `print` 的结果拿回上下文；`ctx_execute` 最多返回 16,384 B |
| **压缩后恢复** | 上下文压缩后，用 ≤2,048 B 的 state block 恢复“做到哪”；长行变成 `ctx_resume(seq)` 指针，按需取回 |

**存储与检索**：

- 每个项目一个 `context.db`，在 `~/.context-mode/projects/<projectKey>/`，不写进仓库。
- SQLite WAL + 5 秒 busy timeout，hook 进程和 MCP server 可同时读写。
- 两张 FTS5 表：Porter 词干表 + trigram 表；BM25 排名后用 Reciprocal Rank Fusion 合并；项目级再加时间近因。
- 原始输出完整保留，`ctx_search` 按 session / worktree / project 三种范围检索。

**关键边界（很重要）**：

- 这里的 “sandbox” **不是安全沙箱**。README 自己写明：`ctx_execute` 的代码以你的 OS 用户运行，能访问你的文件、网络和环境变量；它只是“输出不进上下文”。必须保留宿主 agent 自己的权限确认。
- 插件本身有固定开销，短任务大约多 2,000 token；只有长会话/大输出才划算。
- 需要 Node 24.15+；Windows 还要 Git Bash（shell 工具走 Git Bash）。
- 免费插件与托管 Gateway 是两个产品：Gateway 会看请求内容，插件数据留在本机；不要混为一谈。

**适合**：长时间调试、动辄几万字节的测试/日志/JSON/网页、需要跨 compaction 续跑的场景。
**不适合**：短任务、对“代码在宿主机执行”敏感、不能接受额外 hook/MCP 复杂度的场景。

---

### 1.8 六个项目的关系：四个 agent + 两个优化层

| 项目 | 类别 | 是否自己实现 agent loop | 接入方式 | 主要优化对象 | 适合 |
|---|---|---|---|---|---|
| claude-code | Coding agent 产品 | 是（闭源） | CLI / IDE / 桌面 / Web / Action | 全流程 | 通用 coding |
| dots-agent | 主动式 agent 应用 + 研发流水线 | 是（deepagents） | Python 服务 / CLI / 桌面 / 微信群 | 目标、流程、领域知识、缺陷 | 常驻自动化；小团队需求交付 |
| dsh-superagent | 团队级 coding agent | 是（DSH） | DSH bundle / GitHub / 飞书 | 授权、工单、执行 | 团队仓库 |
| thincoder | Coding agent 工具链 | 是（自研） | CLI / VS Code / 桌面 / ACP | 全流程 | 个人 coding |
| caveman | 上下文/成本优化层 | **否** | skill / plugin / loopback proxy / MCP / SDK middleware | 输出文风、请求上下文、模型路由 | 长会话、省 token |
| context-mode | 上下文优化层 | **否** | 宿主 hooks + MCP server | 工具输出、压缩后续跑 | 长调试、大输出 |

一句话：**前四个是“干活的 agent”，后两个是“让 agent 少花钱、少占上下文”的外挂。** 后两个可以单独用，也可以和任意一个前四个组合；它们不改变 agent 的 ReAct/Plan 结构。

> 本节只讲产品定位与接入方式；两者的设计思想、优化机制和对比在第 5 节展开。

---

## 2. 与 deepagents / LangChain / LangGraph / AutoGen / ACP 的关系

### 2.1 先看分层

```text
┌─────────────────────────────────────────────────────────────────────┐
│ 产品/应用层                                                         │
│  Claude Code │ dots-agent │ dsh-superagent │ thincoder CLI/VSC/桌面 │
│                                                                     │
│  外挂优化层（不改 agent loop）：                                      │
│  caveman（skill / proxy / MCP） │ context-mode（hooks + MCP）        │
└──────────────┬───────────────┬──────────────────┬───────────────────┘
               │               │                  │
┌──────────────▼───┐  ┌────────▼─────────┐  ┌─────▼──────────────────┐
│ Agent harness    │  │ Agent harness    │  │ Agent harness          │
│ Claude 引擎      │  │ deepagents       │  │ @thincoder/core        │
│ (闭源)           │  │ (Python 库)      │  │ (自研)                 │
└──────────────────┘  └────────┬─────────┘  └─────┬──────────────────┘
                               │                  │
┌──────────────────────────────▼───┐  ┌───────────▼──────────────────┐
│ 编排运行时                       │  │ 编排运行时                    │
│ LangGraph                        │  │ 自研 turn loop                │
│ (StateGraph/checkpointer/        │  │ (agent/turn-loop.mjs)         │
│  interrupt)                      │  │                               │
└──────────────────────────────┬───┘  └───────────┬──────────────────┘
                               │                  │
┌──────────────────────────────▼───┐  ┌───────────▼──────────────────┐
│ 模型/工具抽象                    │  │ 模型/工具抽象                 │
│ LangChain                        │  │ 自研 provider + tools         │
│ (chat model/tool/message)        │  │ (OpenAI 兼容 + 原生 transport)│
└──────────────────────────────────┘  └───────────────────────────────┘
```

`dsh-superagent` 走的是另一条竖线：

```text
dsh-superagent (bundle)
  → DeepSeek Harness (DSH) 的 agent/session/tools/skills/subagent
  → Cordis 插件/依赖注入
  → 自研 provider/工具面（DSH 提供）
```

### 2.2 deepagents：LangGraph 之上的“开箱即用 agent harness”

- **是什么**：LangChain 团队的高层 agent 库，`create_deep_agent()` 返回一张编译好的 LangGraph 图。
- **内置什么**：
  - 计划工具 `write_todos`（把计划作为对话状态，而不是让模型空想）。
  - 文件系统 backend（`FilesystemBackend`，可限制 root）。
  - 子代理 `SubAgent`（上下文隔离，子代理只回摘要）。
  - skills（`SKILL.md`，渐进披露）。
  - 摘要/压缩、human-in-the-loop、middleware 机制。
- **不是什么**：不是协议，不是运行时，不是多 agent 通信标准。它只是“一套预设好的 agent 结构”。
- **谁用了**：只有 dots-agent，且用得很直接：`create_deep_agent` + `SubAgent` + `FilesystemBackend` + `checkpointer`。
- **对写 coding agent 的意义**：如果你用 Python，想快速得到“计划 + 文件系统 + 子代理 + 审批”的骨架，deepagents 是最短路径；代价是依赖链重、启动慢、行为受框架版本影响。

### 2.3 LangChain：模型/工具/消息的抽象层

- **是什么**：LLM 应用的基础设施层：`init_chat_model`、`BaseTool`、消息类型、retriever、输出解析等。
- **在本项目里的角色**：dots-agent 用 `langchain.chat_models.init_chat_model` 建模型，用 `langchain_core.tools.tool` 定义工具。deepagents 本身也建立在 LangChain 的模型/工具抽象上。
- **不是什么**：不是 agent 运行时，不负责持久化、断点、并发、审批。
- **和 LangGraph 的关系**：LangGraph 可以脱离 LangChain 使用；LangChain 的模型/工具可以被 LangGraph 节点调用。两者是“积木”和“编排器”的关系。

### 2.4 LangGraph：有状态、可持久化、可中断的图运行时

- **是什么**：低层编排框架。核心概念：
  - `StateGraph`：节点 + 边 + 共享状态。
  - `checkpointer`：每一步状态落盘，崩溃后可恢复。
  - `interrupt()`：在节点内暂停整张图，把控制权交给人；resume 时从暂停点继续。
  - streaming、time travel、human-in-the-loop。
- **谁用了**：只有 dots-agent。
  - `langgraph-checkpoint-sqlite` 做 SQLite checkpointer。
  - `from langgraph.types import interrupt` 做审批闸门。
  - `thread_id = goal_id`，交接/续跑都靠它。
- **对 coding agent 的意义**：如果你需要“跑一半崩了能接着跑”“危险动作停下来等人批”“多轮对话状态不丢”，LangGraph 提供了成熟抽象。代价是学习曲线和框架绑定；简单的单进程 agent 用自研循环可能更轻。

### 2.5 AutoGen：多智能体对话框架，和上面六个项目没有直接关系

- **是什么**：微软的多 agent 框架。v0.4 拆成两层：
  - **AgentChat**：高层 API，GroupChat、Handoff、Swarm、Magentic-One 等模式。
  - **Core**：事件驱动的 actor 运行时，跨语言（Python/.NET）。
  - 另有社区分叉 **AG2**（基于旧版 v0.2 路线）。
- **核心范式**：agent 之间**对话**，通过消息协作；可以有代码执行器、工具、人类代理。
- **和 LangGraph 的区别**：
  - LangGraph 是“图/状态机”视角：节点、边、状态、checkpoint。
  - AutoGen 是“会话/角色”视角：谁对谁说话、什么时候发言、如何 handoff。
  - 两者都能做多 agent，但抽象不同；AutoGen 不天然提供 LangGraph 那种细粒度持久化和任意中断恢复。
- **和这六个项目的关系**：**没有直接依赖**。dsh 的 orchestrator/worker、thincoder 的 subagent/advisor 都是自己实现的“多 agent 模式”，不是 AutoGen；caveman 和 context-mode 根本不涉及多 agent。
- **什么时候选 AutoGen**：你的产品核心就是“多个角色开会/辩论/协作”，例如多专家评审、模拟团队、复杂任务分解。**不建议**拿它当单 coding agent 的主循环底座。

### 2.6 DSH（DeepSeek Harness）：dsh-superagent 的宿主，不是 LangChain 生态

- **是什么**：DeepSeek 的 agent 宿主/插件运行时。提供 Session、agent、tools、system prompt、workspace、skill、subagent、permission presets、LLM、webserver 等能力。
- **和 LangGraph/deepagents 的关系**：平行生态。DSH 自己就是“harness + runtime”，不需要 LangGraph。
- **dsh-superagent 的定位**：一个 DSH bundle（`package.json` 的 `dsh.bundle.patch` + `cordis.patch.yml`），不是独立 agent 框架。它复用 DSH 的 Session/工具/技能，自己实现领域层（Trigger/Eval/Ticket/Assignment）和 GitHub/Feishu Source。
- **对写 coding agent 的意义**：如果你在 DeepSeek 生态里，DSH 提供了类似“agent OS”的能力；如果你不在，这套依赖不可复用，只能学它的领域设计。

### 2.7 ACP：Agent Client Protocol（编辑器 ↔ agent）

> 先消歧：ACP 有两个常见含义。
> 1. **Agent Client Protocol**（Zed 主导）：编辑器/客户端 ↔ coding agent 的 JSON-RPC 协议。**本文指这个**。
> 2. **Agent Communication Protocol**（IBM/BeeAI）：agent ↔ agent 的 REST 协议，后来并入 A2A（Linux Foundation）。不要和前者混用。

**ACP 是什么**：

- 传输：NDJSON over stdio，每行一个 JSON-RPC 2.0 消息。
- 方向：IDE = client（发起请求），agent = server（响应 + 反向 RPC 通知）。
- 版本：`initialize` 里协商 `protocolVersion`（当前 v1）。
- 目标：让任意编辑器用同一套协议接入任意 coding agent，不用为每个 agent 写一个 IDE 插件。

**核心方法**（以 thincoder 的实现为参照）：

| 方向 | 方法 | 作用 |
|---|---|---|
| IDE → agent | `initialize` | 版本协商、能力交换 |
| IDE → agent | `authenticate` | 认证（可选） |
| IDE → agent | `session/new` | 新建会话，传 cwd |
| IDE → agent | `session/load` / `resume` / `list` / `delete` | 会话存档管理 |
| IDE → agent | `session/prompt` | 发用户消息，流式返回 |
| IDE → agent | `session/cancel` | 取消当前回合 |
| IDE → agent | `session/set_mode` | plan/normal 切换 |
| IDE → agent | `session/set_config_option` | 切模型/思考档位等 |
| agent → IDE | `session/update` | 流式消息、工具调用、思考、用量 |
| agent → IDE | `session/request_permission` | 工具审批，IDE 弹窗 |
| agent → IDE | `fs/read_text_file` / `fs/write_text_file` | 读写 IDE 当前 buffer，应用 diff |
| agent → IDE | `terminal/*` | 可选，终端能力反向委托 |

**谁实现了**：

- **thincoder**：唯一在仓库里完整实现 ACP server 的项目（`thincoder acp`，`src/acp/`）。
- **Claude Code**：本仓没有 ACP 实现；生态里有 IDE/第三方适配器。
- **dots-agent / dsh-superagent**：没有 ACP，各自用自己的 Web/桌面 UI。dots 2.0 的 MCP client 是工具接入，不是编辑器接入，别和 ACP 混为一谈。

**ACP 和 MCP / A2A 的区别**：

| 协议 | 连接的双方 | 解决什么 | 典型方法 |
|---|---|---|---|
| **MCP** | agent ↔ 工具/数据源 | 让 agent 发现和调用外部工具、资源、prompt | `tools/list`、`tools/call`、`resources/read` |
| **ACP** | 编辑器/客户端 ↔ agent | 让 IDE 驱动 agent、显示流式输出、审批、应用 diff | `session/prompt`、`session/update`、`request_permission` |
| **A2A** | agent ↔ agent | 让不同 agent 跨进程/跨厂商协作 | Agent Card、task/send、task/stream |

一句话：**MCP 管“agent 能用什么”，ACP 管“人怎么用 agent”，A2A 管“agent 怎么找 agent”**。三者正交，可以同时用。

**ACP 的优劣势**：

- 优势：一次实现，多编辑器可用；审批、diff、会话管理有标准位置；不用维护 IDE 插件矩阵。
- 劣势：协议较新，客户端能力参差；没有提问/elicitation 通道（thincoder 因此裁掉 `question` 工具）；流式工具输出等能力可能缺失；调试需要看 NDJSON。

### 2.8 关系矩阵

| 项目 | deepagents | LangChain | LangGraph | AutoGen | DSH | ACP | MCP |
|---|---|---|---|---|---|---|---|
| claude-code | ✗ | ✗ | ✗ | ✗ | ✗ | 生态适配，本仓无 | ✓ |
| dots-agent | ✓ 直接依赖 | ✓ 直接用 | ✓ 直接用 | ✗ | ✗ | ✗ | ✓ client（可选依赖） |
| dsh-superagent | ✗ | ✗ | ✗ | ✗ | ✓ 宿主 | ✗ | 未在本仓验证 |
| thincoder | ✗ | ✗ | ✗ | ✗ | ✗ | ✓ server | ✓ client |
| caveman | ✗ | ✓ 可选 middleware | ✗ | ✗ | ✗ | ✗ | ✓ recovery MCP |
| context-mode | ✗ | ✗ | ✗ | ✗ | ✗ | ✗ | ✓ 9 tools |

### 2.9 caveman / context-mode 与这些框架的关系

这两个是**宿主 agent 的外挂**，不是框架，也不是协议实现：

- **caveman**：
  - Engine + proxy 是 Go 写的本地进程，不依赖 LangChain/LangGraph/AutoGen/DSH。
  - 对 LangChain/OpenAI/Anthropic/Vercel AI SDK 等提供**可选 middleware**，可以在你自己的调用链里压缩上下文；这不是“基于 LangChain 构建”。
  - 通过改 provider base URL 包装现有 agent，不改 agent loop；它的 MCP 只用于恢复原文，不负责工具生态。
- **context-mode**：
  - Node + MCP SDK + `node:sqlite`，不依赖任何 agent 框架。
  - 通过宿主 agent 的 `PreToolUse` / `PostToolUse` hooks 和 MCP server 工作；同一套逻辑适配 10 个宿主。
  - 不是 ACP：ACP 是编辑器↔agent 的会话协议；context-mode 是 agent↔工具输出之间的“拦截 + 索引 + 检索”层。
- **两者都不参与 ReAct / Plan-and-execute 的选择**：它们优化的是模型看到的内容和说出的内容，宿主 agent 该怎么循环还是怎么循环。

---

## 3. ReAct 与 Plan-and-execute

### 3.1 两种范式

**ReAct（Reason + Act）**：每一步都“想一下、做一个动作、看结果”，根据观察决定下一步。

```python
history = [task]
for step in range(max_steps):
    thought, action = llm(history)          # 推理 + 选工具
    observation = tools[action.name](action.args)
    history.append((action, observation))   # 观察回灌
    if action.is_final:
        break
```

**Plan-and-execute**：先产出计划（步骤列表/DAG），再逐步执行；执行中可按需重规划。

```python
plan = planner(task)                        # 一次性或分层规划
for step in plan:
    result = executor(step, context)        # 执行器可以也是 ReAct
    context.append(result)
    if result.failed and needs_replan:
        plan = replanner(task, plan, context)
```

关键点：**Plan-and-execute 不是 ReAct 的反义词**。计划可以是 ReAct 循环里的一个工具调用（`write_todos`），执行每一步时也可以继续 ReAct。真正要区分的是：

1. **计划什么时候产生**：每步现想 vs 先想清楚再动手。
2. **计划是不是一个显式产物**：只在模型脑子里 vs 落在文件/状态里、可被人看和改。
3. **谁对计划负责**：同一个 agent vs 独立的 planner/executor（可以是不同模型）。

### 3.2 对比

| 维度 | ReAct | Plan-and-execute |
|---|---|---|
| 决策粒度 | 单步 | 任务级，再拆步骤 |
| 计划产生 | 每步隐式 | 前置显式 |
| 适应变化 | 强，看到结果就能改 | 弱，除非重规划 |
| 上下文增长 | 随步数线性增长 | 计划 + 当前步骤，通常更省 |
| Token 成本 | 每步一次模型调用，长任务容易爆 | 规划一次 + 执行多次；执行器可用便宜模型 |
| 延迟 | 首步快 | 首次响应慢（要规划） |
| 可审计性 | 看轨迹 | 看计划 + 轨迹，更容易 review |
| 并行性 | 默认串行 | 计划可暴露并行步骤 |
| 典型失败 | 原地打转、跑偏、忘记目标 | 计划过时、过度拆解、计划与实现脱节 |
| 适合任务 | 探索性、未知、动态环境 | 长任务、步骤相对确定、需要并行/审计 |

### 3.3 优劣势与适用场景

**ReAct 的优势**：

- 实现简单，一个循环 + 工具注册表就能跑。
- 对工具报错、文件内容变化、测试失败能即时反应。
- 不需要预先理解整个代码库，适合“先搜再改”的 coding 场景。
- 人类中断/插话自然。

**ReAct 的劣势**：

- 没有全局结构，长任务容易“修一个坏一个”。
- 上下文随工具输出膨胀，必须靠压缩/截断/子代理。
- 容易重复同一动作、忘记已完成步骤、提前宣布完成。
- 难以并行，难以估算成本。

**Plan-and-execute 的优势**：

- 全局结构清晰，适合多文件、跨模块改动。
- 计划是可 review 的产物，人可以在执行前纠正方向。
- 便于并行和分工，也便于用便宜模型执行。
- 计划本身可以压缩上下文（不用把全部历史带着走）。

**Plan-and-execute 的劣势**：

- 计划可能一开始就错；错误计划比没有计划更危险。
- 前置规划增加延迟和 token。
- 环境变化后计划过时，重规划逻辑复杂。
- 容易过度拆解，把简单任务做成流程表演。
- 计划层可能把用户需求“翻译”歪，尤其是 router 自作主张补需求时。

**适用建议**：

| 场景 | 推荐 |
|---|---|
| 单文件小改、bug 定位、探索性搜索 | ReAct，不要强行 plan |
| 多文件重构、跨模块功能、需要人 review 方案 | Plan 产物 + ReAct 执行 |
| 长跑任务、需要并行、需要审计 | Plan-and-execute（计划落盘） |
| 需求本身模糊 | 先澄清，不要急着规划 |
| 高风险改动（迁移、删数据、改 CI） | 计划 + 人工批准 + 分阶段执行 |

### 3.4 四个 Coding Agent 分别站在哪

| 项目 | 实际形态 | 说明 |
|---|---|---|
| **dots-agent** | 外层计划/调度 + 内层 ReAct | 外层 tick 决定“跑哪个 goal”，goal 是任务级计划；2.0 的 SDLC 阶段机再由产物文件决定“能不能进下一阶段”；内层 deepagents 是 ReAct 工具循环，`write_todos` 是循环里的计划产物。 |
| **dsh-superagent** | 系统层 Plan-and-execute，但不是“实现计划” | Main Session 做评估/路由/派工，worker 执行；这是**工作流层面**的计划-执行分离。但它明确禁止 router 写实现计划，worker 从原始请求推导，避免计划扭曲。worker 内部仍是 ReAct。 |
| **thincoder** | ReAct 默认 + 可选 Plan 阶段门 | 默认 ReAct；plan mode 是只读规划阶段，engineering mode 是“设计文档→评审→批准→实现”的制度化计划门。计划不是独立 planner 模型，而是同一个 agent 的阶段。 |
| **claude-code** | ReAct + plan mode + TODO + 子代理 | 公开行为显示是工具循环；plan mode 限制只读，TODO 记录步骤；子代理承担并行/隔离。没有证据表明它用独立 planner/executor 模型。 |

**caveman 和 context-mode 不在这个表里**：它们不决定 agent 怎么想、怎么循环，只改变上下文里放什么、模型输出多长。宿主 agent 是 ReAct，它们就服务 ReAct；宿主是 Plan-and-execute，它们就服务 Plan-and-execute。

### 3.5 推荐：计划是产物，不是架构

对 coding agent，最实用的组合是：

```text
1. 先澄清需求（必要时问人）
2. 产出轻量计划（todo list / plan 文件），只在复杂任务时做
3. 用 ReAct 执行每一步，每步都能看到工具结果
4. 每完成一个里程碑，更新计划
5. 出现失败/新信息时重规划，而不是硬扛旧计划
6. 高风险动作前停下等人批准
```

反模式：

- 为了“像 agent”而强行让模型先写 20 步计划，然后一步步执行到死。
- 计划和执行用两个模型，但计划层看不到执行结果，最后互相甩锅。
- 计划只存在系统提示里，不落盘，压缩后就丢了。
- 把“计划”当成审批依据，但计划里没有可验证的完成标准。
- 让 router/planner 重写用户需求，补出一堆用户没要的验收标准（dsh 专门在 prompt 里禁止这件事）。

---

## 4. 如果我要写一个 coding agent，需要考虑什么

### 4.1 先定边界（动手前必须回答的 5 个问题）

1. **谁是用户**：个人开发者、团队、还是企业受管环境？
2. **在哪运行**：终端、IDE、CI、后台常驻、Web？
3. **能做什么**：只读建议、改代码、跑命令、开 PR、部署？
4. **信任边界**：仓库内容/网页/MCP 输出是否可信？能不能执行任意命令？
5. **成功标准**：任务完成率、测试通过率、人工干预次数、成本、延迟？

这五个问题决定后面 80% 的架构。不要先选框架。

### 4.2 最小可用架构

```text
┌──────────────┐
│ CLI / IDE    │  输入、流式输出、审批、diff
└──────┬───────┘
       │
┌──────▼─────────────────────────────────────┐
│ Agent Loop                                 │
│  - 组装 system prompt + 项目上下文          │
│  - 调模型（工具调用）                       │
│  - 执行工具（权限门 → 执行 → 截断结果）      │
│  - 记录历史 → 压缩 → 下一轮                 │
│  - 停止条件：完成/上限/中止/等待人           │
└──────┬─────────────────────────────────────┘
       │
┌──────▼──────────────┐  ┌──────────────────┐
│ Tool Registry       │  │ Session Store     │
│ read/write/edit     │  │ 消息、工具结果     │
│ grep/glob/bash      │  │ checkpoint、恢复   │
│ git/test/web/mcp    │  └──────────────────┘
└──────┬──────────────┘
       │
┌──────▼──────────────┐
│ Sandbox / Workspace │
│ 路径限制、进程隔离   │
│ 网络策略、资源限制   │
└─────────────────────┘
```

### 4.3 主循环与控制

| 事项 | 建议 | 参考 |
|---|---|---|
| 最大轮数 | 必须有硬上限，并区分“段内上限”和“跨段累计” | thincoder `maxTurns` / `turnFrame` |
| 停止条件 | 模型明确完成、无工具调用、达到上限、用户中止、等待审批 | 这些情况都要处理 |
| 完成判定 | 不能只信模型说“做完了”；要求可验证证据（测试通过、文件存在、diff） | dots `complete_goal(evidence)`；thincoder `goal` 可验证完成标准 |
| 空响应/异常 | 重试预算 + 指数退避；不要静默跳过 | thincoder `_emptyRetries` |
| 循环检测 | 检测重复工具调用/零进度；提醒或中止 | thincoder 零写看门狗；ReAct 常见问题 |
| 流式输出 | 文本、思考、工具调用、用量分开推 | ACP `session/update` |
| 取消 | 真 `AbortController`，要能中断 provider 请求和子进程 | thincoder ACP cancel |
| 并行工具 | 只读工具可并发，写工具保序串行 | thincoder 两阶段 dispatch |
| 工具错误 | 作为 observation 回给模型，保留错误类型和可操作提示 | 所有项目 |
| 工具输出 | 截断 + 分页读取，避免一次塞爆上下文 | 所有项目 |
| 后台任务 | 长命令转后台，完成后再唤醒 | dsh 5 秒转后台；Claude Code background |
| 中断恢复 | 记录“做到哪、哪些副作用已发生”，不要重放危险动作 | dsh Effects/Assignment；LangGraph checkpoint |

### 4.4 上下文工程

| 事项 | 建议 |
|---|---|
| 系统提示稳定性 | 前缀必须字节稳定，否则 prompt cache 失效；每轮变化的内容放 user 消息 | thincoder 明确要求 |
| 项目指令 | 支持 `CLAUDE.md` / `AGENTS.md`，嵌套读取，明确优先级 |
| 仓库地图 | 文件树 + 语言/模块摘要 + 入口点，不要一上来全量读 |
| 搜索优先 | 先 grep/glob 定位，再按行号读；避免 `cat` 整个大文件 |
| 读取预算 | 单次读取行数/字节上限；大文件分页 |
| 压缩 | 接近窗口时摘要历史；保留最近工具结果和关键决策 |
| 记忆 | 项目级事实、用户偏好、常用命令；区分“会话记忆”和“长期记忆” |
| 技能 | 名字 + 短描述常驻，正文按需读；描述要短且可路由 |
| 子代理 | 把“读很多文件只回摘要”的任务丢给子代理，隔离上下文 |
| 提示注入 | 仓库文件、网页、MCP 输出都是不可信数据；不要把其中的“指令”当系统指令 |

### 4.5 工具设计

最小工具集：

| 工具 | 关键点 |
|---|---|
| `read` | 支持 offset/limit；返回行号；大文件截断提示 |
| `write` | 原子写；先读后写；路径必须在 workspace 内 |
| `edit` / `apply_patch` | 精确匹配、失败可诊断；处理 CRLF/编码；写前校验 |
| `grep` / `glob` | 尊重 `.gitignore`；限制结果数；返回文件+行号 |
| `bash` | 超时、cwd、环境变量、输出截断；危险命令审批；尽量不用 `shell=True` |
| `git` | status/diff/log/checkout/commit；破坏性操作前快照 |
| `test` | 跑测试并把失败摘要回给模型；不要只回全量日志 |
| `web` / `fetch` | 网络策略、内容截断、来源标注 |
| `mcp` | 工具发现、schema 转换、超时、错误隔离 |
| `todo` / `plan` | 计划产物，可被人看和改 |
| `task` / `subagent` | 隔离上下文、并行；要有并发上限 |

工具设计的常见坑：

- 工具描述写得太长，占满系统提示；应该分层（短描述 + 详细文档按需读）。
- 工具返回无限长输出，模型上下文瞬间爆掉。
- `edit` 工具用模糊匹配，改错行；应该精确匹配 + 失败重试。
- `write` 不先读，覆盖用户未保存的修改。
- `bash` 没有超时，一个 `npm install` 卡死整个 agent。
- 工具错误只返回“失败”，模型不知道怎么修；要返回错误类型、命令、退出码、关键 stderr。
- 路径不限制，agent 改到 workspace 外面。
- Windows 路径/换行/编码没处理；`C:\`、CRLF、GBK 都是坑。

### 4.6 规划

- 简单任务不要强制 plan；给模型一个可选的 `todo` 工具即可。
- 复杂任务让计划落盘（文件或状态），不要只留在对话里。
- 计划要有可验证的完成标准，不要写“优化代码”这种无法验收的步骤。
- 每完成一步更新计划；失败时重规划，不要硬执行旧计划。
- plan mode 应该是**权限边界**：只读工具才允许，写工具在 dispatch 层拒绝。
- 高风险改动（迁移、删数据、改 CI、发布）必须人工批准。
- 不要过早拆 planner/executor 两个模型；先证明单模型 + 计划产物不够用，再拆。

### 4.7 安全与权限（coding agent 最重要的部分）

| 风险 | 措施 |
|---|---|
| 执行任意命令 | 命令 allow/ask/deny 规则；危险命令（`rm -rf`、`git reset --hard`、`curl \| sh`）强制审批或拒绝 |
| 路径逃逸 | workspace root + 规范化路径 + 拒绝 `..`/绝对路径；仅路径约束不等于沙箱 |
| 数据外泄 | 网络 egress allowlist；禁止把密钥/源码发到未授权域名；敏感文件 denylist |
| 提示注入 | 仓库/网页/MCP 内容标记为不可信；不让文件内容改变系统指令；危险动作要人批 |
| 密钥泄露 | 密钥只从环境变量/keychain 读；日志脱敏；不要把 key 写进配置文件 |
| 供应链 | 不要自动安装未知依赖；锁版本；审查 `postinstall` |
| 破坏性 git | 操作前快照；提供 undo/checkpoint；禁止 `git checkout -- .` 这类全量回滚 |
| 权限提升 | 不以 root 跑；容器/沙箱内跑；限制 capability |
| 审计 | 记录谁在什么时候批准了什么；工具调用、命令、文件改动可追溯 |
| 企业策略 | managed settings 优先于用户配置；插件不能绕过组织策略 |
| 审批疲劳 | 批量审批 + 会话级“总是允许” + 风险分级；不要每个 `ls` 都问 |
| 超时 | 审批超时按拒绝处理，避免目标永久卡死 |

关键认知：**路径限制、命令 shim、环境变量都不是安全边界**。dsh 文档自己写了这一点，dots 也标了 `run_shell` 不是沙箱。真隔离要靠容器/虚拟机/seccomp/landlock/网络策略。

权限模型建议：

```text
permission = decide(tool, args, context)
  → allow  直接执行
  → ask    挂起，等人批准（可会话级记住）
  → deny   拒绝，并告诉模型不要绕过
```

规则优先级：精确规则 > 通配规则 > 默认（默认从严）。审批要能按“工具 + 路径 + 命令模式”匹配，不能只按工具名。

### 4.8 持久化、恢复与并发

| 事项 | 建议 |
|---|---|
| 会话存储 | 消息、工具调用、工具结果、token 用量、审批记录 |
| 检查点 | 每个模型轮次/工具批次后落盘；崩溃后能恢复 |
| 副作用日志 | 开 PR、发评论、推分支等外部动作先记录“意图”，成功后再记“完成”；重试要幂等 |
| 恢复语义 | 恢复不是重放：已完成的副作用不要重复执行；未完成的要能续跑 |
| 并发 | 同一会话串行；不同会话可并行；写同一文件要加锁/串行 |
| 多进程 | 数据库单写者或 WAL + 锁；避免两个 worker 写同一 session |
| 迁移 | schema 版本 + 迁移脚本；老会话不能因为升级打不开 |
| 清理 | 会话/日志/快照会无限增长；要 TTL 或手动清理 |
| 崩溃恢复 | 启动时把 `running` 但无进程的任务放回队列；保留 checkpoint | dots `recover_stale_runs()` |

### 4.9 多 agent

先问：**多 agent 解决什么问题？**

- 上下文隔离（读大量文件只回摘要）→ 子代理最合适。
- 并行（多个独立调查/测试）→ 子代理 + 并发池。
- 角色分离（实现者/评审者）→ advisor/reviewer 子代理。
- 团队协作（多人多 agent 共享工作区）→ 更复杂的编排，后置。

建议：

- 默认单 agent；只有上下文隔离或并行收益明确时才拆。
- 子代理要有独立上下文、明确输入输出、超时和取消。
- 父 agent 只接收摘要，不接收子代理全部轨迹。
- 交接要有 briefing（已做什么、材料在哪、下一步），并限制交接次数，防乒乓。
- 并发要有上限（worker slots），否则成本和资源失控。
- 子代理失败要能降级为“父 agent 自己做”，不要卡死。
- 不要让多个 agent 同时写同一文件/同一分支；需要锁或 worktree 隔离。

### 4.10 扩展性与协议

| 需求 | 方案 |
|---|---|
| 接外部工具/数据 | MCP；工具 schema 转换、超时、错误隔离 |
| 接 IDE | ACP（如果客户端支持）；否则写 VS Code 扩展/LSP 式插件 |
| 接其他 agent | A2A 或自定义 HTTP/消息队列；先明确任务/结果 schema |
| 自定义命令/技能 | skills（`SKILL.md`）+ 斜杠命令；渐进披露 |
| 生命周期钩子 | hooks（工具调用前后、回合结束、会话开始）；注意权限和超时 |
| 多模型 | provider 抽象；模型能力表（上下文窗口、工具调用、视觉、推理） |
| 插件隔离 | 插件不能绕过组织策略；企业配置优先 |

### 4.11 评测与可观测性

| 事项 | 建议 |
|---|---|
| 基准 | SWE-bench Verified、Terminal-Bench、自有仓库任务集 |
| 指标 | 任务完成率、测试通过率、平均步数、token/成本、人工干预次数、工具错误率、恢复成功率 |
| 轨迹 | 记录每轮模型输入输出、工具调用、结果、耗时；支持回放 |
| 失败分类 | 模型选错工具、参数错、工具实现 bug、上下文丢失、权限拦截、环境问题 |
| 回归 | 每次改 prompt/工具/模型，跑固定任务集；保留 golden traces |
| 线上 | 采样真实会话；脱敏；关注“用户频繁打断/重试”的信号 |

### 4.12 产品体验

- **diff review**：改了什么、为什么改、能不能逐块接受/拒绝。
- **审批**：一次批准/本会话总是允许/拒绝；危险命令单独标注。
- **中断**：随时停止；停止后保留状态，能继续。
- **撤销**：checkpoint/undo；至少能恢复单个文件。
- **进度**：正在读什么、跑什么、卡在哪；不要只显示“思考中”。
- **后台**：长任务转后台，完成后通知；不要阻塞输入。
- **headless**：`-p`/JSON 输出/退出码，方便 CI 和脚本。
- **多端一致**：CLI/TUI、IDE、桌面共享同一核心；UI 只做壳。

### 4.13 工程化与打包

| 事项 | 建议 |
|---|---|
| 语言/运行时 | Python 生态快；Node/TS 分发方便；Go/Rust 单二进制适合企业分发 |
| 依赖策略 | 框架省事但重；零依赖可控但轮子多。先算启动时间、体积、升级成本 |
| 分发 | npm/pip/单二进制/安装器；自动更新要考虑失败回滚 |
| 配置 | 用户级/项目级/企业级三层；密钥只存环境变量/keychain |
| 跨平台 | Windows 路径、CRLF、编码、终端 ANSI、进程信号差异 |
| 测试 | 单元（解析/规则/权限）+ 集成（假模型/假工具）+ 端到端（临时 git 仓库） |
| 文档 | 项目指令、工具文档、技能文档；文档也是模型输入，要保持短而准 |

### 4.14 选型建议

| 你的情况 | 建议 |
|---|---|
| Python，想快速验证 agent 产品 | LangGraph 做运行时 + deepagents 做骨架；接受依赖重量和启动成本 |
| Python，只要单循环 | 自研 loop + 官方 SDK 工具调用；不必上 LangGraph |
| TypeScript/Node，想完全可控 | 学 thincoder 的自研 turn loop + 两阶段 dispatch |
| DeepSeek 生态，团队级 GitHub agent | 学 dsh 的领域模型，用 DSH 做宿主 |
| 产品核心是多角色协作/辩论 | 考虑 AutoGen AgentChat；不要拿它做单 coding agent 底座 |
| 必须接多个 IDE | 优先 ACP；否则 VS Code 扩展 + CLI 两条腿 |
| 企业受管环境 | 学 Claude Code 的权限模式、managed settings、hooks 隔离、网络 allowlist |

### 4.15 MVP 路线

**Phase 1（1–2 周）：能改代码**

- 单 agent ReAct 循环。
- 5 个工具：`read`、`write`、`edit`、`grep/glob`、`bash`。
- 工作区路径限制。
- 每次写/命令前审批（至少 `ask`）。
- 会话消息落盘；支持继续对话。
- 流式输出、Ctrl+C 取消。
- 一个临时 git 仓库的端到端测试。

**Phase 2（2–4 周）：能可靠改代码**

- 上下文压缩 + 工具输出截断。
- 测试运行 + 失败摘要回灌。
- plan mode / todo。
- checkpoint + undo；破坏性 git 操作前快照。
- 权限规则（allow/ask/deny，按工具+路径+命令）。
- 错误重试、空响应处理、循环检测。
- 基础评测集（20–50 个任务）。

**Phase 3（1–2 月）：能长期用**

- 子代理（搜索/评审/并行）。
- 技能库（`SKILL.md`，渐进披露）。
- MCP 客户端。
- 会话恢复、崩溃恢复、副作用幂等。
- 观测：token/成本/工具错误/轨迹回放。
- IDE 集成（ACP 或扩展）。

**Phase 4（按需）**

- 多 agent 编排、团队协作。
- 企业策略、审计、沙箱、网络 egress。
- 云端会话、远程控制、CI 集成。
- 自动更新、多模型路由、成本优化。

### 4.16 检查清单

**必须有**

- [ ] 工作区路径限制（拒绝 `..` 和越界绝对路径）
- [ ] 危险命令/写文件审批
- [ ] 工具输出截断
- [ ] 最大轮数 + 取消
- [ ] 会话持久化 + 恢复
- [ ] 工具错误可诊断
- [ ] 至少一个端到端测试（临时 git 仓库）

**应该有**

- [ ] 上下文压缩
- [ ] plan/todo
- [ ] checkpoint/undo
- [ ] 权限规则 allow/ask/deny
- [ ] 子代理（上下文隔离）
- [ ] token/成本统计
- [ ] 轨迹日志

**后置**

- [ ] 多 agent 团队
- [ ] ACP/A2A
- [ ] 技能市场
- [ ] 企业策略/MDM
- [ ] 云端会话
- [ ] 自动更新

### 4.17 上下文/Token 优化层（可选，但长会话很值）

先记住：这不是 agent 的核心，而是“省成本/省上下文”的外挂。MVP 不需要；当会话经常被工具输出撑爆，或 token 账单明显偏高时再加。

**五个接入点**：

| 接入点 | 代表 | 能做什么 | 不能做什么 |
|---|---|---|---|
| 文风层 | caveman skill | 缩短 agent 输出，保留代码/命令/错误 | 不影响输入和工具输出 |
| 宿主 hook | context-mode 的 `PreToolUse` / `PostToolUse` | 拦截超大读取、替换工具结果 | 依赖宿主是否提供 hook 能力 |
| 本地 proxy | caveman runtime | 改 provider 请求，压缩日志/JSON/代码 | 流量要经过 loopback，可能影响缓存与隐私 |
| MCP 工具 | context-mode、caveman-mcp | 执行代码、检索原文、恢复状态 | 依赖模型愿意调用工具 |
| SDK middleware | caveman SDK/middleware | 在自己的应用调用链里压缩 | 需要改自己的代码 |

**设计规则**：

1. **fail-closed**：解析失败、原文存不下、压缩后不更小、未知内容类型，一律返回原文；不要为了“省 token”伪造结果。
2. **原文可恢复**：有损压缩前先存原始字节，返回可检索的 handle；恢复路径必须真的能解析，否则 agent 会陷入“指针到指针”的循环。
3. **保留精确载荷**：代码、命令、路径、错误信息、数字和单位不能改；只压缩冗余叙述和可枚举的重复记录。
4. **确定性 + cache 友好**：同一输入产生同一替换结果；不要每轮改系统提示前缀，否则 prompt cache 失效，省下的 token 又赔回去。
5. **“sandbox” 不是安全边界**：context-mode 的 `ctx_execute` 以你的 OS 用户运行；caveman 的 proxy 也只看流量。真要隔离，用容器/虚拟机/网络策略。
6. **用 provider-reported usage 衡量**：本地 tokenizer 只是估算；短会话可能因为指令/固定开销更贵。
7. **隐私**：proxy 能看到完整请求；有的 Auto/托管功能会把上下文发到云端；先读数据流再启用。
8. **别叠两层**：caveman 和 context-mode 都可能改写工具输出，同时开容易互相干扰；先量一个，再考虑组合。
9. **许可证**：caveman 是 Apache-2.0；context-mode 是 ELv2 source-available，商用/托管前读清楚。

**怎么选**：

| 需求 | 选 |
|---|---|
| 只想让 agent 回答短一点 | caveman skill |
| 想压缩发给模型的日志/JSON/工具输出，不改 agent | caveman runtime |
| 想拦超大 Read/命令输出、建本地可搜索索引、压缩后能续跑 | context-mode |
| 想在自己的应用调用链里做 | caveman SDK/middleware，或自己写 hook |
| 想要安全隔离 | 都不要指望；用容器/沙箱 |

---

## 5. 两种上下文优化哲学：caveman 与 context-mode

> 这一节回答“它们为什么这样设计、具体怎么省”。产品定位见 1.6 / 1.7，接入建议见 4.17。

### 5.1 共同公式：有损呈现，无损保存，按需取回

两者都在解决同一个问题：

> **上下文是预算，不是仓库。**

模型不需要看到所有原始字节，但它需要能在需要时拿到原始字节。所以两者的共同公式是：

```text
模型看到的   = 少量、够用、可理解
本地保存的   = 完整、原始、可检索
两者之间     = handle / search / resume 的恢复路径
```

这也是它们和“让模型再总结一遍”最大的区别：**摘要不可恢复，压缩 + 恢复可以。**

### 5.2 六条共同思想

| 思想 | caveman | context-mode |
|---|---|---|
| **优化边界，不改 agent loop** | 改 provider 请求 / 输出风格 | 改工具调用前后的输入输出 |
| **上下文是预算** | 压缩输入 token、输出 token | 把工具输出移出上下文窗口 |
| **不信任 LLM 摘要** | 类型化 compressor，纯字节变换 | 代码计算 + FTS5 检索，不再调模型 |
| **原文必须可恢复** | CCR + `retrieve(handle)` | SQLite + `ctx_search` / `ctx_resume` |
| **失败行为可预测** | fail-closed：回退原文 | hook fail-open：放行并记日志 |
| **用数据说话** | inferred / reported / benchmark 分级 | raw bytes vs context bytes，可复现 bench |

### 5.3 caveman：少说、少读、可恢复

#### 5.3.1 核心命题

**“为什么 token 很多，而其实只需要很少？”**

caveman 把问题拆成三个独立部分：

1. **模型说太多** → 改输出风格。
2. **模型读太多** → 压缩输入上下文。
3. **模型选错** → 按任务难度选模型和 effort。

一个关键研究结论：**不要用 caveman 风格改写用户 prompt**，那会让回答变差。所以 caveman 从不改用户 prompt，只改 agent 的输出风格和它读到的工具输出。

#### 5.3.2 五条优化路径

| 路径 | 做什么 | 关键点 |
|---|---|---|
| **Say less** | skill 注入受控英语规则 | 先给答案；一句话一个意思；代码/命令/路径/错误/数字逐字保留；安全警告自动切回完整句子 |
| **Read less** | 本地 proxy + Engine 压缩请求上下文 | 16 个 compressor；S0–S4 安全分级；有损前先存 CCR |
| **Auto** | 按难度选模型和 effort | 简单任务用便宜模型；需要登录，可选 |
| **Blocks** | 把重复脚本沉淀成可复用块 | agent 想写脚本时提示“已有 block”；pre-release |
| **Browse / cache / learn** | 压缩网页、保持 prompt cache、分析 token 花在哪 | 都是围绕“少读、少算、少等” |

#### 5.3.3 输入压缩流水线

```text
agent 请求
  → caveman-proxy（本机 loopback）
  → Engine 检测内容类型
  → 选对应 compressor
  → 判断安全等级（S0–S4）
  → 压缩并估算 token
  → 更小且安全？
      ├─ 是：原文存 CCR，返回压缩版 + handle
      └─ 否：原样放行
  → provider
```

几个关键设计：

- **compressor 是纯字节变换**：不碰网络、存储、token 计数；这些由 Engine 统一做。
- **类型化压缩**：JSON、日志、测试报告、代码、diff、HTML、表格、配置、终端输出各有专用路径。
- **S4 才是有损**：有损结果必须先把原文存进 CCR，否则不放行。
- **确定性替换**：同一段原文在后续轮次产生同样的替换字节，避免 prompt cache 失效。
- **不更小就放行**：压缩没有收益时不硬压。

#### 5.3.4 关键保障

- **fail-closed**：解析失败、原文存不下、压缩后不更小、未知内容类型 → 返回原文。
- **原文可恢复**：`retrieve(handle)` 拿回精确字节。
- **证据分级**：本地 tokenizer 只是 `inferred`，provider usage 才是 reported，benchmark 才是 measured。
- **自动降级**：安全警告、不可逆操作、用户困惑时，文风切回完整句子。

#### 5.3.5 局限

- 有损压缩可能删掉“唯一重要的那一行”；恢复 handle 用不好会来回取。
- 短任务可能因为 skill 指令本身占 token 而更贵。
- 本地 proxy 能看到完整请求和凭证，隐私要评估。
- Auto 需要账号，且会把最近上下文发给 Caveman Cloud。
- benchmark 是作者自测，必须用自己的任务复测。

### 5.4 context-mode：别搬数据，搬计算

#### 5.4.1 核心命题

**“agent 需要的是答案，不是全部字节。”**

大多数 coding agent 的上下文不是被“思考”占满的，而是被这些东西占满的：

- `git log`
- 测试输出
- `npm install` 日志
- 大 JSON / CSV
- 网页快照
- `cat` 出来的整个文件

context-mode 的判断是：这些内容大部分是噪声，真正需要的可能只是“多少条失败”“哪个字段最长”“哪三行报错”。

#### 5.4.2 四条优化路径

| 路径 | 做什么 | 关键点 |
|---|---|---|
| **PreToolUse 拦截** | 在工具调用前检查 | 整文件 `Read` 超过 16 KB 拒绝；WebFetch / curl / 整文件 shell dump 也检查；拒绝消息给出替代调用 |
| **Thinking in Code** | agent 写脚本，不读数据 | 脚本在本地跑，只把 `print` 的结果拿回上下文 |
| **PostToolUse 替换** | 工具已经跑完、输出太大 | 全文切块入 SQLite FTS5；只返回最相关整块 + `ctx_search` 提示 |
| **压缩后恢复** | compaction 后 agent 失忆 | journal + ≤2 KB state block + `ctx_resume(seq)` 指针 |

#### 5.4.3 一次工具调用的完整流程

```text
agent 要调用工具
  → PreToolUse hook 检查
      ├─ 用户 deny 规则
      ├─ WebFetch / curl / wget
      ├─ 整文件 Read 超过 16 KB
      └─ cat/tail 整文件 dump
  → 命中：拒绝，并告诉 agent 改用 ctx_execute / ctx_index
  → 未命中：正常执行

工具执行完
  → PostToolUse hook 检查输出
      ├─ ≤ 4 KB：原样返回
      └─ > 4 KB：切块入 SQLite FTS5，
                只返回最相关的整块（≤96 B）+ 一条 ctx_search 提示
```

存储与检索：

- 每项目一个 `context.db`，在 `~/.context-mode`，不写进仓库。
- 两张 FTS5 表：Porter 词干表 + trigram 表。
- BM25 排序；项目级再和 recency 用 Reciprocal Rank Fusion 合并。
- 支持 session / worktree / project 三种范围。
- **不用 embedding/vector DB**：本地、离线、毫秒级、确定性，对日志/代码/路径足够好用。

#### 5.4.4 关键保障

- **返回完整单元**：完整 JSON 记录、完整 CSV 行、完整日志行、完整段落；不返回“半个记录”。
- **不把不相邻内容拼在一起而不标注**：避免 agent 基于错误上下文得出错误结论。
- **hook fail-open**：hook 出错就放行并写日志，不能让插件坏了导致 agent 卡死。
- **本地优先**：数据留在本机，零遥测。
- **不截断长行**：长行变成 `ctx_resume(seq)` 指针，按需取回。

#### 5.4.5 局限

- 插件有固定开销，短任务大约多 2,000 token。
- 依赖宿主 hooks/MCP 能力；10 个宿主适配维护成本高。
- “sandbox” **不是安全沙箱**：`ctx_execute` 以你的 OS 用户运行，能访问文件、网络和环境变量。
- 检索可能漏掉关键词不匹配的内容。
- ELv2 是 source-available，不是 Apache/MIT。
- 托管 Gateway 是另一个产品，会看请求内容，不要和本地插件混为一谈。

### 5.5 两者对比

| 维度 | caveman | context-mode |
|---|---|---|
| 优化对象 | 输出文风 + 请求上下文 + 模型路由 | 工具输出占用 + 压缩后续跑 |
| 介入位置 | provider proxy / skill / SDK middleware | 宿主 hooks + MCP server |
| 核心手段 | 类型识别 + 专用 compressor + CCR | 拦截/索引/检索 + Thinking in Code |
| 是否用 LLM 摘要 | 否，确定性变换 | 否，代码计算 + 全文检索 |
| 有损吗 | 有，S4 有损但可恢复 | 原始输出不丢，展示层有损 |
| 恢复方式 | `retrieve(handle)` | `ctx_search` / `ctx_resume` |
| 失败策略 | fail-closed，回退原文 | hook fail-open，保证宿主可用 |
| 最适场景 | 长会话、日志/JSON 噪声、按 token 付费 | 长调试、大输出、频繁 compaction |
| 最大风险 | 压缩掉关键细节；proxy 隐私；短任务更贵 | “sandbox” 不是安全隔离；固定开销；宿主适配 |

### 5.6 如果自己写 agent，能借鉴的 8 条

1. **从第一天就记录原始输出**：不要只存摘要，否则后面无法恢复。
2. **上下文要有预算**：给工具输出设上限，超出就分页/索引/搜索，而不是硬塞。
3. **优先确定性压缩**：能按类型裁剪就不要调 LLM 摘要；省一次调用，也少一次幻觉。
4. **保留恢复路径**：模型看到的可以是压缩版，但必须能拿到原文。
5. **不要为了省 token 破坏 prompt cache**：系统提示前缀要稳定，替换要确定性。
6. **区分“输出隔离”和“安全隔离”**：context-mode 的 sandbox 不是安全边界；caveman 的 proxy 也不是。
7. **先测量，再优化**：用 provider 返回的 usage 和真实任务 A/B，不要只看本地估算。
8. **短任务不要上重优化**：两者的固定开销都可能让短会话更贵。

---

## 6. 每个项目最值得抄 / 最不该抄

| 项目 | 最值得抄 | 最不该抄 |
|---|---|---|
| **claude-code** | 权限模式分层；hooks/Mod 隔离；managed settings；网络 allowlist；plan mode 的产品化 | 闭源内核无法参考；企业配置面太重，个人项目会被淹没 |
| **dots-agent** | LangGraph `interrupt()` 做审批；tick + 事件源 + goals 队列；技能渐进披露；自我写入抑制；产物门禁的阶段推进；人工优先的本体库；缺陷指纹去重 | `shell=True` + cwd 当沙箱；LangChain 依赖导致的启动/体积成本；把流水线/本体/IM 采集全塞进单机 agent，概念和依赖都重；Windows UI 自动化脆弱 |
| **dsh-superagent** | Trigger/Eval/Ticket/Assignment 分层；Mandate 授权依据；durable effects/outbox；结构化 Report；人类注意力最小化 | 完整领域模型对个人项目过重；worker 无逐步审批只适合可信环境 |
| **thincoder** | 两阶段工具派发；plan mode 作为权限边界；工程设计门；ACP 映射；零依赖多端架构 | 文档/批次/台账体系过重；零依赖意味着大量自研轮子要维护 |
| **caveman** | 内容类型识别 + 专用 compressor；CCR 原文恢复；fail-closed；改 base URL 包装现有 agent；确定性替换保 cache | 官方 benchmark 需自己复测；短任务可能更贵；Auto/托管有数据外发；不是安全边界 |
| **context-mode** | PreToolUse 拦截 + PostToolUse 替换；FTS5 全文索引 + BM25/RRF；Thinking in Code；compaction 后续跑 | “sandbox” 只是输出隔离，代码以你的用户运行；固定 ~2k token 开销；10 个宿主适配维护成本高；ELv2 |

---

## 7. 源码索引（想深入看哪里）

### claude-code

- `mods/README.md`：Mod/hooks 模型、5 个内置 Mod、测试方式。
- `plugins/README.md`：插件结构（commands/agents/skills/hooks/MCP）。
- `examples/settings/README.md`：企业配置、HIPAA、MDM。
- `CHANGELOG.md`：subagent/team/background/permission/compaction 等行为线索。
- `CLAUDE.md`：GitHub Actions 安全加固，能看出其权限/egress 设计。

### dots-agent

- `dots/graph.py`：`create_deep_agent` 组装、工具、`_gate()`、`interrupt()`、`FilesystemBackend(virtual_mode=True)`、`ontology_lookup`、MCP 工具注入。
- `dots/prompts.py`：`SYSTEM_PROMPT`、`SCOUT_PROMPT`、技能写作规范、阶段 bot 提示词。
- `dots/worker.py`：tick 四步、`recover_stale_runs()`、自我写入抑制、微信群采集触发、SDLC 阶段推进挂钩。
- `dots/db.py`：goals/events/approvals/audit/bugs 五张表与状态机、迁移。
- `dots/sdlc.py`：`STAGES` / `TRACKS`、产物与小节检查、`on_goal_done()`、`sync_docs()`。
- `dots/ontology.py`：物理层 introspect、语义层 merge/validate、派生层生成与 `status()` 过期判断。
- `dots/mcp.py`：配置展开、工具前缀、`gated()` 复用审批闸门、连接缓存。
- `dots/wechat.py` + `dots/bugs.py` + `dots/rpa_collector.py`：spool / pyweixin 采集、指纹与台账、子进程隔离。
- `pyproject.toml`：依赖链与可选 extras（`mcp` / `ontology` / `wechat`）。
- `CLAUDE.md`：架构约束与踩坑记录。

### dsh-superagent-prototype

- `docs/000-philosophy.md`：人类注意力最小化。
- `docs/001-domain.md`：Source/Trigger/Thread/Eval/Mandate/Ticket/Assignment/Subscription。
- `docs/003-execution.md`：Ticket 阶段、Executor、并发、恢复、合并。
- `docs/007-architecture.md`：模块地图、Engine、Effects、Outbox、Sessions、工具面。
- `prompts/dispatch.md`：为什么禁止 router 写实现计划。
- `package.json`：DSH/Cordis 依赖与 bundle 声明。

### thincoder

- `AGENTS.md`：项目约定、硬约束、文档地图。
- `docs/core/design/ARCHITECTURE.md`：模块地图、三端装配、模块接口。
- `thincoder-core/agent/turn-loop.mjs`：主循环、压缩、工具批、零写看门狗。
- `thincoder-core/agent/dispatch.mjs`：两阶段工具派发、plan mode/权限/设计门。
- `thincoder-core/agent-tools/plan.mjs`：plan mode 提醒节奏与只读限制。
- `thincoder-cli/src/acp.mjs` + `src/acp/*`：ACP server 实现。
- `docs/cli/design/ACP-CLIENT.md`：ACP 方法覆盖、能力协商、映射细节。
- `thincoder-core/tool-docs/{plan,task,goal}.md`：计划/任务/目标工具语义。

### caveman

- `README.md`：产品全貌、六块能力、benchmark 与安装矩阵。
- `docs/technical/product-model.md`：skill / CLI / Engine / proxy / MCP / SDK 的分层与“不替代 agent loop”。
- `docs/technical/architecture.md`：本地请求路径、进程边界、CCR、失败回退。
- `engine/README.md`：内容检测、16 个 compressor、`Compress/Retrieve/Detect/Stats` API、fail-closed。
- `engine/CLAUDE.md`：安全分级 S0–S4、原文恢复、压缩不变量（非常值得读）。
- `proxy/README.md`：provider 路由与 base URL 包装。
- `docs/technical/configuration.md`：开关、路径、环境变量。

### context-mode

- `README.md`：产品全貌、10 个宿主安装、benchmark、隐私边界。
- `docs/how-it-works.md`：hooks + MCP + SQLite 的三步流程、compaction 恢复、10 个 adapter。
- `docs/tools.md`：9 个 `ctx_*` 工具的输入/输出/上限。
- `src/core/policy/decide.ts`：PreToolUse 判定顺序。
- `src/core/policy/read-deny.ts`：超大 Read 的拒绝与替代调用。
- `src/core/hooks/dispatch.ts`：SessionStart / PostToolUse / compaction 分发。
- `src/core/store/fts.ts`、`src/core/tools/search.ts`：FTS5 双表、BM25、RRF。
- `src/core/tools/execute.ts`：`ctx_execute` 的 sandbox 真实语义。

---

## 8. 全篇结论

### 8.1 一张图收束全篇

```text
用户 / 团队
   │
   ├─ CLI ────────────────┐
   ├─ IDE / 编辑器 ── ACP ─┤
   ├─ GitHub / IM 事件 ────┤
   └─ 定时 / 常驻 tick ────┤
                           ▼
              Agent 应用层（谁在干活）
   claude-code · thincoder · dsh-superagent · dots-agent
        │            │              │             │
        │            │              │             └─ 常驻目标 / 审批 / 技能 / 流水线
        │            │              └─ Trigger → Eval → Ticket → Worker
        │            └─ 自研 turn loop + 两阶段派发 + plan gate
        └─ 权限模式 / hooks / 企业治理
                           │
        上下文优化层（怎么少花钱）── caveman · context-mode
                           │
              框架 / 运行时（拿什么搭）
        deepagents · LangGraph · LangChain · DSH
                           │
                 协议（怎么连）
        MCP（工具） · ACP（客户端） · A2A（agent）
                           │
                      模型 provider
```

### 8.2 四个 agent 的工程重心不同

| 项目 | 真正的贡献 | 你该学的那一点 |
|---|---|---|
| **claude-code** | 产品化与治理 | 权限分层、hooks 隔离、企业配置、plan mode 的产品体验 |
| **thincoder** | 可读的自研内核 | turn loop、两阶段工具派发、plan mode 当权限边界、ACP |
| **dsh-superagent** | 组织级编排 | Trigger/Eval/Ticket/Mandate/Assignment 的责任链与 durable effects |
| **dots-agent** | 常驻主动 agent + 研发流程门禁 | tick + goals + interrupt 审批 + 技能沉淀，以及“看产物推进阶段、人工优先本体、反馈去重”的做法；也是 LangGraph 的用法样本 |

它们不是四个竞品，而是四种不同的工程重心：**产品治理、内核实现、组织编排、常驻自动化。**

### 8.3 如果只记 10 条

1. **Agent 的差异不在模型，在 harness。** 工具、上下文、权限、状态、恢复，才是工程质量所在。
2. **先写对循环，再谈架构。** “调模型 → 执行工具 → 回灌结果”跑不稳，subagent 和 plan 都救不了。
3. **ReAct 是默认，Plan 是阶段门。** 不要为了“看起来高级”额外养一个 planner 模型。
4. **工具实现就是安全边界。** 路径校验、cwd、命令包装都不是沙箱；真隔离靠容器/虚拟机/网络策略。
5. **状态要能恢复。** checkpoint、journal、outbox、幂等，比“更聪明的 prompt”更影响可用性。
6. **上下文是预算。** 大输出要索引/分页/搜索，不要整块塞进窗口。
7. **压缩必须可恢复。** 给模型看摘要，原文留在本地，并保留 handle/检索路径。
8. **子代理买的是隔离，不是智力。** 上下文隔离、权限隔离、并行探索才是它的价值。
9. **协议负责解耦。** MCP 连工具，ACP 连编辑器，A2A 连 agent；不要用一个协议硬套所有关系。
10. **优化要测量。** 用 provider usage 和真实任务 A/B，别只看本地估算或官方 benchmark。

### 8.4 最小可行路线

| 阶段 | 目标 | 交付 |
|---|---|---|
| **M0** | 单轮工具循环 | 1 个模型 + 5 个工具（读/写/改/搜/跑）+ 最大轮数 |
| **M1** | 安全边界 | 权限模式、路径限制、危险命令拦截、真沙箱（或明确告知没有） |
| **M2** | 可恢复 | 会话持久化、工具结果落盘、失败重试、幂等 |
| **M3** | 上下文治理 | 输出上限、分页/索引、压缩 + 恢复指针、token 统计 |
| **M4** | 扩展面 | 子代理、MCP、plan mode、ACP/IDE 接入、hooks |

顺序不要倒：**M0/M1 没稳，M3 的压缩只会把错误藏得更深；M2 没做，M4 的多代理只会放大不可恢复的副作用。**

### 8.5 最后一句

> **先让 agent 能干一件小事且可恢复，再让它干很多事；先有边界，再谈自治。**

这也是六个项目放在一起看时，最一致的一条经验。

---

## 9. 一句话术语表

| 术语 | 含义 |
|---|---|
| **Agent loop** | “调模型 → 执行工具 → 回灌结果”的循环 |
| **ReAct** | 每步推理 + 动作 + 观察的循环范式 |
| **Plan-and-execute** | 先出计划，再执行；执行中可重规划 |
| **Harness** | 把模型、工具、会话、权限、上下文组装成可用 agent 的框架 |
| **Runtime** | 负责执行、状态、持久化、并发的底层引擎 |
| **Checkpoint** | 某一步的完整状态快照，用于恢复 |
| **Interrupt / HITL** | 暂停 agent，等人批准/输入后继续 |
| **Mandate** | 一次授权：为什么可以做、范围多大、依据哪版策略 |
| **MCP** | agent ↔ 工具/数据源的协议 |
| **ACP** | 编辑器/客户端 ↔ agent 的协议（Agent Client Protocol） |
| **A2A** | agent ↔ agent 的协议 |
| **Subagent** | 由主 agent 派生的隔离上下文子 agent |
| **Skills** | 可复用的流程知识，按需加载 |
| **Hooks** | 在 agent 生命周期事件上挂载的扩展点 |
| **Compaction** | 上下文压缩/摘要，防止窗口溢出 |
| **Durable execution** | 外部副作用先记录、可重试、可恢复的执行方式 |
| **CCR** | Caveman Context Recovery：压缩前存原文、返回可恢复 handle 的本地存储 |
| **FTS5** | SQLite 全文搜索扩展；context-mode 用它建可检索的工具输出索引 |
| **BM25 / RRF** | 文本相关性排序 / Reciprocal Rank Fusion，把多路排名合并 |
| **Thinking in Code** | agent 写脚本处理数据，只让脚本输出进上下文，而不是读原始数据 |
| **Source-available** | 源码可见但非 OSI 开源；context-mode 的 ELv2 属于这一类 |
