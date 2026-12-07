# 自研 Coding Agent 需求文档（v0.3）

| 项目 | 内容 |
|---|---|
| 文档状态 | 草案 v0.3，可进入评审 |
| 日期 | 2026-12-03 |
| 关联文档 | [`code-agent-comparison.md`](./code-agent-comparison.md) |
| 默认实现 | Python 3.12、单机 CLI、单用户、本地优先 |
| 目标读者 | 产品、架构、实现、测试 |
| 优先级定义 | **P0** 必须有；**P1** 首个可用版本应有；**P2** 后续增强 |

> 本文是“需求 + 实现约束”，不是详细设计说明书。它先回答“为什么做、做什么、做到什么程度”，再给出“怎么实现”的骨架。详细 API、类图和逐函数设计在进入开发后按里程碑补。
>
> **v0.2 增补**：吸收 dots-agent 2.0 的四块新能力——阶段化交付流水线、人工优先的领域本体、MCP 工具、缺陷台账与采集隔离。原则收进设计约束，功能列为 P2（M6），首版范围不变。
>
> **v0.3 调整**：`caveman` 与 `context-mode` 移出参考范围。两者都不实现 agent 循环，是挂在宿主 agent 上的优化层外挂；`context-mode` 为 ELv2 source-available 许可，参考其实现与 NFR-08 冲突。由它们派生的上下文外部化、artifact 检索、compaction 状态块、确定性压缩、简洁输出整体降为 P2（M7）；首版只保留"预算统计 + 淘汰 + 截断"的自研兜底（FR-49）。首版范围因此收窄，相关追溯、阈值与参考资料同步清理。

---

## 1. 背景与目标

### 1.1 问题陈述

现有 coding agent 大致分三类：

1. **产品级闭源内核**：体验好、治理强，但核心 loop 不可读、不可改。
2. **框架拼装型**：LangChain/LangGraph/deepagents 上手快，但抽象层厚，出问题难定位，行为受框架版本影响。
3. **单点工具型**：或只做代码补全，或只做上下文压缩，不能独立完成“读仓库 → 改代码 → 跑测试 → 汇报”的闭环。

本项目要做一个**自己能读懂、能改、能恢复、权限清楚**的 coding agent，而不是再包一层框架。

### 1.2 产品定位

> **一个本地优先、单用户、可恢复、权限清晰的 CLI coding agent；先做好终端闭环，再通过 ACP 接入 IDE。**

它应该能：

- 在真实仓库里完成小到中等规模的修改任务。
- 在写入、执行命令、访问工作区外路径前明确征求同意。
- 进程崩溃、用户取消、上下文超限后仍能继续（首版以预算淘汰与截断兜底）。
- 工具输出再大，也不会让上下文溢出：超限时显式截断并给出替代调用，不静默丢内容。
- 核心逻辑不依赖某个 agent 框架，便于长期维护。

### 1.3 目标

| 编号 | 目标 | 衡量方式 |
|---|---|---|
| G1 | 端到端完成任务 | 固定任务集上，能读代码、改代码、跑验证并给出结构化汇报 |
| G2 | 权限边界可靠 | 路径逃逸、危险命令、计划模式越权在测试中全部被拦截 |
| G3 | 可恢复 | 进程被强杀后，能从事件日志恢复并说明哪些副作用状态未知 |
| G4 | 上下文不溢出 | 首版：超预算时可感知地淘汰/截断，不因上下文溢出失败；P2：输出外部化后原文可取回 |
| G5 | 可扩展 | 能接 MCP 工具；后续能作为 ACP server 被编辑器调用 |
| G6 | 可维护 | 核心 loop、策略、工具、上下文各自独立；关键路径有测试 |

### 1.4 非目标

| 编号 | 非目标 | 说明 |
|---|---|---|
| NG1 | 不做模型训练/微调 | 只做 provider 适配与调用 |
| NG2 | 不做云端多租户 | 本地单用户；团队编排后续另立项目 |
| NG3 | 不做完整 IDE | 首版只做 CLI；IDE 通过 ACP 接入 |
| NG4 | 不做企业 MDM/合规套件 | 只保留可扩展的策略接口 |
| NG5 | 不默认全自动无人值守 | 高风险操作必须可审批 |
| NG6 | 不承诺 OS 级沙箱 | MVP 的 shell 工具不是安全沙箱，文档和 UI 都必须说清楚 |
| NG7 | 不追求“多 agent 自治” | 首版单 agent；子代理只做只读探索 |

### 1.5 成功指标（初始目标，可随实测调整）

| 指标 | 目标 |
|---|---|
| 固定任务集通过率 | ≥ 70%（允许人工批准写入） |
| 路径逃逸拦截 | 100% |
| 计划模式写操作拦截 | 100% |
| 挂起工具调用识别 | 100%（恢复时标记为 unknown，不静默重放） |
| 上下文溢出导致的失败 | 0（超限必淘汰或截断，且截断有提示与事件记录；外部化与原文取回为 P2 目标） |
| 崩溃后恢复 | 1 次 `resume` 内恢复会话 |
| token 统计 | 每轮都有 provider-reported usage 或明确标注 estimated |
| 冷启动（不含模型请求） | < 500 ms |
| 非配置网络请求 | 0 |

---

## 2. 吸取的思想

这一节把参考项目的经验转成**本项目的设计约束**。不是“照着抄”，而是明确“抄什么、为什么、落到哪条需求”。

参考范围是 `references/` 下的四个 agent 项目：`thincoder`、`claude-code`、`dsh-superagent-prototype`、`dots-agent`。`caveman` 与 `context-mode` 已移出参考范围（原因见 2.4），其源码保留在 `references/_excluded/`，仅作历史存档。

### 2.1 直接吸收

| 来源 | 核心思想 | 在本项目中的落地 | 对应需求 |
|---|---|---|---|
| **thincoder** | 自研 turn loop，核心可读 | 不把主循环交给 LangGraph；自己实现状态机、工具派发、压缩钩子 | FR-01～FR-04 |
| **thincoder** | 两阶段工具派发 | 先串行校验全部调用，再并行只读、串行写入 | FR-07 |
| **thincoder** | plan mode 是权限边界，不只是提示词 | plan 模式下工具层强制只读，直到计划被批准 | FR-17、FR-21 |
| **thincoder** | 工程设计门 | 多文件、破坏性变更、依赖变更前必须先有计划和验证方式 | FR-22 |
| **claude-code** | 权限模式分层 | `read-only / ask / auto-edit / full-auto` 四档，默认 `ask` | FR-14 |
| **claude-code** | hooks 隔离 | hook 子进程、超时、失败不拖垮主流程、输出可审计 | FR-18 |
| **claude-code** | 人类可读的 diff 与审批 | 写入前展示 diff；批准粒度为 once/session/always | FR-15 |
| **dsh-superagent** | 决策与执行分离 | 计划/授权由主循环记录，执行器只执行被批准的步骤 | FR-15、FR-21 |
| **dsh-superagent** | Mandate（授权依据） | 审批记录包含范围、理由、策略版本、有效期 | FR-15 |
| **dsh-superagent** | durable effects / outbox | 副作用先写 intent，再执行，再写 result；恢复时识别悬挂调用 | FR-30、FR-31 |
| **dsh-superagent** | 人类注意力最小化 | 只对不可逆/高风险操作打断；低风险批量操作合并审批 | FR-15、FR-14 |
| **dsh-superagent** | router 不写实现计划 | 编排层只给目标与约束；实现计划必须基于仓库上下文生成 | FR-21 |
| **dots-agent** | interrupt 式审批 | 审批是会话状态，不是异常；恢复后继续原步骤 | FR-15、FR-31 |
| **dots-agent** | 技能渐进披露 | 技能按需加载，不把所有流程塞进系统提示 | FR-43 |
| **dots-agent** | 自我写入抑制 | agent 不得在运行中静默修改自己的提示词/技能/策略 | FR-20 |
| **dots-agent** | 产物门禁的阶段推进 | 每个交付阶段声明必产文件和必需小节；缺了重派/阻塞，不拿模型自述当完成 | FR-44 |
| **dots-agent** | 人工优先的领域本体 | 实体/字段/关系/枚举作为单一事实源；自动采集不覆盖人工标注；文档与类型代码确定性派生 | FR-45 |
| **dots-agent** | 缺陷指纹与回归重开 | 外部反馈先归一化、算指纹、去重、分级，再决定是否开任务；已修复的复发自动重开 | FR-46 |
| **dots-agent** | 重依赖采集放子进程 | 采集器与主进程依赖隔离、有超时；失败只记审计，不拖垮主循环 | FR-47 |
| **dots-agent** | MCP 工具复用同一审批闸门 | 工具名带 server 前缀，但每个调用仍走同一套权限策略 | FR-12 |
| **dots-agent** | 流水线不旁路权限 | 阶段自动派生的任务仍走同一套策略与审批，不因“自动”而放行 | FR-48 |
| **LangGraph / deepagents** | checkpoint、interrupt、状态机 | 借概念，不引入依赖；用事件日志和显式状态实现 | FR-30、FR-31 |
| **MCP / ACP** | 协议在边缘 | 核心不依赖协议；MCP 是工具来源，ACP 是接入层 | FR-12、FR-37 |

### 2.2 明确不吸收

| 来源 | 不吸收的做法 | 原因 |
|---|---|---|
| claude-code | 企业 MDM、managed settings 全套 | 单用户项目用不上，先保留策略接口 |
| claude-code | 闭源内核的隐式行为 | 无法参考，也不应猜 |
| dsh-superagent | 完整 Trigger/Ticket/Assignment 领域模型 | 对个人 CLI 过重；只在 M4 之后考虑 headless 编排 |
| dots-agent | 常驻 tick、主动找活 | 首版是“用户发起任务”，不是常驻助理 |
| dots-agent | `shell=True` + cwd 当沙箱 | 这是明确的错误示范，不能复制 |
| dots-agent | 完整研发流水线 + 本体库 + 微信群监控全部内置 | 2.0 把四块都压进单机 agent，概念和依赖偏重；本项目只吸收门禁、单一事实源、去重原则，首版不实现 |
| dots-agent | Windows UI 自动化采微信 | 平台绑定且随微信版本漂移；接外部反馈优先 webhook/spool，桥由外部维护 |
| 外挂式优化层 | 把“输出移出上下文”当成安全隔离 | 它只改变模型看到什么，代码仍以当前 OS 用户身份执行（与 NG6 一致） |
| 任何框架 | 为了“以后可能扩展”先包一层抽象 | 先写具体实现，出现第二个真实实现再抽象 |

### 2.3 十条设计原则

1. **先有循环，再有架构。** 单 agent 循环跑不稳，子代理和计划系统都是放大器。
2. **权限先于能力。** 每个工具先回答“谁能调、能碰哪里、要不要审批”，再谈功能。
3. **可恢复优先于聪明。** 能重放、能识别悬挂状态，比更华丽的 prompt 更重要。
4. **上下文是预算。** 任何进入模型的内容都要有上限、有淘汰、有恢复路径。
5. **确定性变换优先。** 能规则裁剪就不调 LLM 摘要。
6. **失败要可见。** 不静默吞错，不把“未知”伪装成“成功”。
7. **协议在边缘。** core 不 import CLI、MCP、ACP；适配层负责翻译。
8. **人类注意力稀缺。** 只打断不可逆、高风险、真正需要决策的地方。
9. **用数据说话。** token、步数、审批次数、失败原因都要记录。
10. **能删就删。** 标准库能做的不用第三方；只有一个实现时不建接口。

### 2.4 已移出参考范围（v0.3）

| 项目 | 原用途 | 移出原因 | 处理 |
|---|---|---|---|
| **caveman** | 输出文风压缩、请求上下文压缩、模型路由 | 不实现 agent 循环，是挂在宿主 agent 上的优化层外挂；托管/自动路由默认把上下文发往云端，与本项目“本地优先、零遥测”冲突 | 不作为设计依据；“少给模型看、原文可回”的诉求收进原则 4，不落首版需求 |
| **context-mode** | 工具输出外部化、compaction 状态块、按需检索 | 同为外挂层，能力依赖宿主 hook；许可证为 ELv2（source-available），参照其实现与 NFR-08 冲突 | 不作为设计依据；同类能力降为 P2（FR-24～FR-28），按本文自研设计，不引用其实现与阈值 |

两者源码位于 `references/_excluded/`，仅供历史对照，不进入评审与设计输入。若后续要恢复其中某项能力，须重新走一次决策，并先解决许可证问题。

---

## 3. 用户与场景

### 3.1 用户角色

| 角色 | 需求 | 首版支持 |
|---|---|---|
| **个人开发者** | 在本地仓库里改代码、跑测试、解释代码 | ✅ |
| **脚本/CI 调用方** | 非交互执行、JSON 输出、明确退出码 | ✅（P1） |
| **IDE 用户** | 在编辑器里发起任务、看到 diff 和审批 | ⏳（P2，ACP） |
| **团队管理员** | 统一策略、审计、配额 | ❌（非目标） |

### 3.2 核心场景

| 编号 | 场景 | 输入 | 期望流程 | 成功标准 |
|---|---|---|---|---|
| S1 | 修一个 bug | 错误日志 + 仓库 | 定位 → 读相关文件 → 提出修改 → 审批 → 改 → 跑测试 → 汇报 | 测试通过，diff 最小 |
| S2 | 加一个小功能 | 需求描述 + 仓库 | 探索 → 计划（必要时）→ 分步实现 → 验证 | 功能可用，有测试 |
| S3 | 解释代码 | 文件/目录问题 | 只读探索 → 结构化回答 | 引用具体文件与行号 |
| S4 | 非交互任务 | `agent run "..." --json` | 受限权限下执行，输出事件流 | 退出码与 JSON 可被脚本消费 |
| S5 | IDE 内使用 | 编辑器通过 ACP 发起 | 会话、工具、审批映射到编辑器 | 不改变核心行为 |
| S6（P2） | 多阶段交付 | 一句需求 | 需求 → 原型 → 开发 → 测试 → 修复/归档，每阶段产物落盘 | 缺产物不推进；测试 FAIL 能回修复 |
| S7（P2） | 线上反馈修复 | 群聊/工单里的报错 | 归一化 → 去重 → 台账 → 修复 → 回归 | 同一根因只开一个任务；复发能重开 |

---

## 4. 需求

### 4.1 功能需求

#### A. 主循环

| 编号 | 优先级 | 需求 | 验收要点 |
|---|---|---|---|
| FR-01 | P0 | 实现单 agent 的 turn loop：构建上下文 → 调模型 → 解析工具调用 → 执行 → 回灌 → 继续，直到最终回答或终止条件 | 固定脚本模型下可完成多步任务 |
| FR-02 | P0 | 支持流式输出文本与工具调用事件 | 用户能实时看到进展，而不是长时间黑屏 |
| FR-03 | P0 | 明确的终止条件：最终回答、达到最大步数、用户取消、审批拒绝、不可恢复错误 | 每种终止都有结构化原因 |
| FR-04 | P0 | 错误分类：provider 错误、解析错误、工具错误、策略拒绝、内部错误；可重试的才重试 | 不把 4xx 当 5xx 重试；不重复执行写操作 |

#### B. 工具

| 编号 | 优先级 | 需求 | 验收要点 |
|---|---|---|---|
| FR-05 | P0 | 工具注册表：名称、描述、JSON Schema、只读标记、执行函数 | 未知工具返回结构化错误，不崩溃 |
| FR-06 | P0 | 核心工具：`read_file`（支持 offset/limit 范围读）、`write_file`、`edit_file`、`glob`、`grep`、`run_shell` | 能完成 S1/S2 的读写与验证；大文件可按范围读 |
| FR-07 | P0 | 两阶段派发：先串行校验全部调用，再并行只读、串行写入 | 只读工具并行；写操作严格按模型顺序 |
| FR-08 | P0 | 统一工具结果：`ok`、`output`、`error`、`truncated`、`artifact_ref`（P2 前恒为 null）、`metadata` | 截断时 `truncated=true` 且模型看到明确提示；原文可经事件日志与范围重读获得 |
| FR-09 | P1 | `todo`/`plan` 工具：维护任务清单与计划状态 | 计划可被用户查看和批准 |
| FR-10 | P1 | `edit_file` 使用上下文匹配或补丁，而不是整文件覆盖 | 匹配失败时返回可诊断错误，不静默写坏 |
| FR-11 | P0 | `run_shell` 支持超时、取消、进程树终止 | Windows 用 `taskkill /T`，POSIX 用进程组 |
| FR-12 | P1 | MCP client：发现并调用外部 MCP 工具 | 工具名冲突有前缀；每个工具仍走权限策略 |

#### C. 权限与安全

| 编号 | 优先级 | 需求 | 验收要点 |
|---|---|---|---|
| FR-13 | P0 | 工作区边界：所有文件工具解析真实路径（含符号链接）后必须位于 workspace root 内 | `../`、绝对路径、symlink 逃逸全部拒绝 |
| FR-14 | P0 | 四档权限模式：`read-only`、`ask`、`auto-edit`、`full-auto`；默认 `ask` | 每档行为有测试；模式可在会话中切换但需确认 |
| FR-15 | P0 | 审批记录：操作、范围、理由、策略版本、有效期、批准粒度（once/session/always） | 审批可审计；`always` 必须显式确认并写入配置 |
| FR-16 | P0 | 危险命令策略：删除、提权、网络下载、管道执行、包管理器全局安装等需审批或拒绝 | 策略可配置；拒绝原因清晰 |
| FR-17 | P0 | 计划模式：工具层强制只读，直到计划被批准 | 任何写工具/命令在计划模式下都被拒绝 |
| FR-18 | P1 | Hooks：`PreToolUse` / `PostToolUse`，子进程执行，超时，失败不阻断主流程 | hook 崩溃时原调用继续，日志有记录 |
| FR-19 | P0 | 审计日志：工具调用、审批、策略拒绝、文件写入、命令执行 | 可按会话导出；不记录密钥内容 |
| FR-20 | P0 | 自我修改抑制：agent 不得静默修改自己的提示词、技能、策略或配置文件 | 这类写入必须走显式审批并单独标记 |

#### D. 规划

| 编号 | 优先级 | 需求 | 验收要点 |
|---|---|---|---|
| FR-21 | P1 | 计划产物：目标、约束、步骤、涉及文件、验证方式、风险 | 计划可保存、可恢复、可 diff |
| FR-22 | P1 | 工程设计门：多文件修改、破坏性变更、依赖变更前必须先有计划 | 未批准计划时写操作被拒绝 |
| FR-23 | P1 | 重规划触发：连续失败、发现新信息、用户要求 | 重规划不丢原计划历史 |

#### E. 上下文（首版只保留预算与截断，其余为 P2）

> 本表按优先级排序；**编号保持不变**，以免打断全文跨引用（FR-49 为 v0.3 新增，故排在首位）。

| 编号 | 优先级 | 需求 | 验收要点 |
|---|---|---|---|
| FR-49 | P0 | 上下文预算与超限兜底：每轮估算 token（优先 provider usage，否则本地估算并标注 `estimated`）；超预算先淘汰最旧的工具输出，仍超则截断并显式告知模型与用户，再超则终止本轮 | 1 MB 单次工具输出不会导致请求失败；截断处有 `[truncated N bytes]` 标记并写事件；终止时返回 `context_overflow` 原因 |
| FR-29 | P1 | 提示前缀稳定：系统提示、工具 schema 顺序稳定；同样的输入产生同样的字节 | 相同输入产生相同字节，减少 prompt cache 失效 |
| FR-24 | P2 | 工具输出外部化：超过阈值的结果切块写入本地 artifact store，只回最相关整块 + `artifact_ref` | 阈值可配置；原文可按块取回 |
| FR-25 | P2 | 检索与代码执行工具：按关键词/路径/时间检索 artifact、取回完整块；`execute_script` 支持“写脚本处理数据、只回打印结果” | 检索结果标注来源与字节范围；脚本只回打印内容并受输出上限约束 |
| FR-26 | P2 | 压缩后恢复：compaction 后注入 ≤2 KB 状态块；长行变指针，不截断 | 状态块包含未完成步骤、最近错误、关键文件 |
| FR-27 | P2 | 确定性压缩：日志、JSON、表格、测试输出按类型裁剪；不默认调用 LLM 摘要 | 压缩失败一律回原文 |
| FR-28 | P2 | 简洁输出模式：减少叙述、保留代码/命令/路径/错误/数字；可关闭 | 不改写用户 prompt |

#### F. 会话与恢复

| 编号 | 优先级 | 需求 | 验收要点 |
|---|---|---|---|
| FR-30 | P0 | 追加式事件日志：用户消息、模型响应、工具调用 intent、工具结果、审批、截断、检查点 | 日志可读、可回放、崩溃后不丢已写事件 |
| FR-31 | P0 | 恢复：重启后加载会话；悬挂 `tool_call` 标记为 unknown，不静默重放 | 写操作悬挂时要求用户确认 |
| FR-32 | P0 | 会话管理：列出、查看、导出、删除；删除需确认 | 不误删其他项目会话 |
| FR-33 | P1 | 检查点：在关键步骤保存轻量快照，加速恢复 | 快照损坏时可回退到事件回放 |

#### G. 子代理与扩展

| 编号 | 优先级 | 需求 | 验收要点 |
|---|---|---|---|
| FR-34 | P1 | 只读探索子代理：独立上下文、独立步数预算、返回结构化摘要 | 子代理不能写文件、不能递归派生子代理 |
| FR-35 | P2 | 多子代理并行：仅限只读任务 | 结果按调用顺序合并；失败不拖垮主任务 |
| FR-36 | P1 | Headless JSON：事件流 + 最终结果 + 退出码 | 可被 CI/脚本消费 |
| FR-37 | P2 | ACP server：JSON-RPC over stdio，支持会话、工具、审批、文件读写映射 | 至少一个编辑器客户端完成握手与一次任务 |
| FR-38 | P1 | 配置优先级：CLI > 环境变量 > 项目 `.agent.toml` > 用户配置 | 冲突时有明确日志 |
| FR-39 | P1 | `doctor`：检查 provider、权限、存储、shell、Node/运行时依赖 | 每项失败给出修复建议 |
| FR-40 | P0 | 本地优先：默认零遥测；只有显式配置的 provider 请求出网 | 抓包/测试可验证 |
| FR-41 | P0 | 可测试性：假 provider 可脚本化工具调用；核心逻辑不依赖真实模型 | 关键路径单元测试可离线运行 |
| FR-42 | P1 | 评测：固定任务集、指标（成功率、步数、token、审批数、危险尝试） | 每次改动可对比基线 |
| FR-43 | P2 | 技能按需加载：技能包不进系统提示，按任务检索/加载 | 未加载技能的描述不占用主上下文；加载行为可审计 |

#### H. 交付流程与领域知识（P2，首版不做）

| 编号 | 优先级 | 需求 | 验收要点 |
|---|---|---|---|
| FR-44 | P2 | 阶段化交付：需求/原型/开发/测试/修复/归档，每阶段声明必须产物和必需小节；产物缺失不推进 | 缺产物时重派一次，再缺则 `blocked` 并留审计；测试报告用明确的 PASS/FAIL 判定 |
| FR-45 | P2 | 领域本体：可手改的实体/字段/关系/枚举单一事实源；采集只做合并，不覆盖人工标注 | `curated` 字段不被 sync 覆盖；派生文档/类型可重建，并能检测过期或被手改 |
| FR-46 | P2 | 反馈台账：对外部反馈做判定、指纹去重、严重度分级；修复后回归自动重开 | 同一根因多次上报只保留一个条目；关闭后复发状态回 `open` |
| FR-47 | P2 | 采集隔离：外部事件采集器可独立进程运行，有超时；失败只记审计 | 采集器崩溃/超时不影响主循环；主进程不 import 采集器的重依赖 |
| FR-48 | P2 | 交付流程不得旁路权限：阶段自动派生的任务仍走正常工具权限与审批 | 阶段任务触发的写操作/命令同样受 `policy` 约束，不因“流水线自动”而放行 |

### 4.2 非功能需求

| 编号 | 类别 | 要求 |
|---|---|---|
| NFR-01 | 安全 | 路径检查覆盖 symlink；shell 明确标注“非沙箱”；危险命令默认拒绝或审批；密钥不写入日志 |
| NFR-02 | 可靠性 | 写入先写 intent；恢复识别悬挂状态；取消能终止子进程树；存储写入原子化 |
| NFR-03 | 性能 | 冷启动 < 500 ms；截断与淘汰不阻塞模型流；P2 的本地检索 < 200 ms（小库） |
| NFR-04 | 可移植 | Windows / macOS / Linux；路径分隔符、进程终止、编码差异有测试 |
| NFR-05 | 可维护 | PEP 8、类型提示、Google 风格 docstring；函数/类 ≤50 行；单文件 ≤1000 行；核心模块无循环依赖 |
| NFR-06 | 隐私 | 不上传代码/日志；不内置分析；provider 请求内容可审计 |
| NFR-07 | 依赖 | 标准库优先；新增依赖必须说明不可替代性；核心 loop 不依赖 agent 框架 |
| NFR-08 | 许可证 | 自有代码许可证明确；引入的第三方库/工具许可证兼容；不复制 source-available 代码 |

---

## 5. 总体架构

### 5.1 分层

```text
┌──────────────────────────────────────────────┐
│ 接入层                                        │
│ CLI · headless JSON · ACP server（M4）        │
├──────────────────────────────────────────────┤
│ 会话编排层                                    │
│ turn loop · plan state · approval state       │
├──────────────┬───────────────┬───────────────┤
│ 上下文管理    │ 权限策略       │ 事件存储       │
│ budget/truncat│ allow/deny/ask│ JSONL/artifact│
├──────────────┴───────────────┴───────────────┤
│ 工具运行时                                    │
│ fs · shell · search · todo · MCP · subagent   │
├──────────────────────────────────────────────┤
│ Provider 适配层                               │
│ Anthropic · OpenAI-compatible · fake（测试）   │
└──────────────────────────────────────────────┘
```

### 5.2 模块划分

| 模块 | 职责 | 不做什么 |
|---|---|---|
| `agent/cli` | 参数解析、交互 UI、退出码 | 不实现 loop，不做策略判断 |
| `agent/core/loop` | turn 状态机、终止条件、重试 | 不直接读写文件 |
| `agent/core/session` | 会话状态、审批状态、计划状态 | 不调用 provider |
| `agent/core/events` | 事件定义、序列化、回放 | 不决定业务策略 |
| `agent/policy` | 路径、命令、模式、审批判定 | 不执行工具 |
| `agent/context` | token 预算、历史淘汰、截断（P2：artifact、检索、压缩） | 不修改仓库 |
| `agent/tools` | 工具实现与 schema | 不决定是否允许调用 |
| `agent/providers` | 模型请求/响应、流式、usage | 不存会话 |
| `agent/store` | JSONL 事件日志、原子写（P2 增加 artifact 文件） | 不做业务判断 |
| `agent/protocols` | MCP client、ACP server 适配 | 不侵入 core |
| `agent/workflow` | 交付阶段机、产物门禁、缺陷台账（P2） | 不进入 core loop；不决定工具权限 |
| `agent/knowledge` | 领域本体、派生文档/类型（P2） | 不覆盖人工标注；写派生文件仍走工具与审批 |
| `agent/eval` | 假 provider、fixture、指标 | 不进入生产路径 |

### 5.3 依赖规则

1. `core` 不 import `cli`、`protocols`、`workflow`、`knowledge`、`eval`。
2. `tools` 不 import `core/loop`；工具通过 `ToolContext` 拿策略、存储、取消信号。
3. `providers` 只依赖消息/工具 schema 的类型，不依赖具体工具实现。
4. `policy` 不执行工具，只返回决策。
5. 任何模块都不允许“为了省事”直接 `subprocess` 绕过工具运行时。
6. `workflow` 只生成任务和判定产物，不直接跑工具；`knowledge` 的写操作也必须经过工具运行时与审批。

### 5.4 一次用户请求的数据流

```text
用户输入
  → 写 UserMessage 事件
  → context builder 组装系统提示、历史、工具 schema（P2 增加检索结果）
  → provider 流式返回文本/工具调用
  → 写 ModelResponse 事件
  → 无工具调用？ → 最终回答 → 结束
  → 有工具调用
      → 串行校验（schema、路径、模式、审批）
      → 只读并行 / 写入串行执行
      → 写 ToolResult 事件
      → 结果回灌上下文
      → 下一轮
```

### 5.5 关键设计决策

| 编号 | 决策 | 理由 | 备选/代价 |
|---|---|---|---|
| D1 | 自研 turn loop，不依赖 LangGraph | 行为可读、可测、可恢复；避免框架版本影响 | 失去现成 checkpointer，需要自己写事件回放 |
| D2 | ReAct 为主，plan 是阶段门 | 计划应基于仓库事实，而不是先验空想 | 复杂任务可能多走几步 |
| D3 | 两阶段工具派发 | 写操作并行会产生竞态和审批歧义 | 只读并行度受模型一次返回数量限制 |
| D4 | 权限策略集中在 `policy` | 工具自己判断容易漏；集中才能审计 | 策略接口需要稳定 |
| D5 | JSONL 事件日志为事实源 | 追加写简单、可读、崩溃恢复直接 | 查询能力弱，后续可加 SQLite 索引 |
| D6 | 标准库优先 | 降低供应链与升级成本 | 部分体验要自己写 |
| D7 | 首版上下文治理只做预算统计、淘汰与截断 | 首版要的是“不溢出、错误可见”；外部化会同时引入存储、检索、恢复三块新面积 | 大输出场景体验受限，需靠范围读与 `grep` 规避；外部化与压缩列为 P2（M7） |
| D8 | 本地优先，默认零遥测 | 代码是敏感数据 | 远程协作/托管能力受限 |
| D9 | provider 适配层保持薄 | 不同厂商工具调用格式差异大，厚抽象会漏语义 | 需要针对厂商做适配测试 |
| D10 | 禁止静默自我修改 | 防止 agent 改自己的策略/提示词后失控 | 升级需要人工操作 |

---

## 6. 核心实现思路

### 6.1 Turn loop 状态机

状态：

```text
IDLE
  → BUILD_CONTEXT
  → MODEL_REQUEST
  → PARSE_RESPONSE
      ├─ 无工具调用 → DONE
      └─ 有工具调用 → VALIDATE
                        ├─ 需要审批 → WAIT_APPROVAL → (批准) EXECUTE
                        ├─ 被拒绝 → OBSERVE
                        └─ 允许 → EXECUTE
  → OBSERVE → BUILD_CONTEXT ...
```

伪代码（Python，函数级注释）：

```python
async def run_turn(session: Session, user_input: str) -> TurnResult:
    """执行一轮用户请求，直到模型给出最终回答、需要审批或触发终止条件。"""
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

关键约束：

- **每轮只调一次模型**，工具结果全部回灌后再进入下一轮。
- **最大步数**默认 50，可配置；达到上限返回结构化原因，不假装完成。
- **取消**通过 `asyncio.CancelledError` + 工具运行时杀进程树实现。
- **重试**只针对可重试的 provider 错误；写工具不自动重试。

### 6.2 两阶段工具派发

```python
async def dispatch(calls: list[ToolCall], session: Session) -> list[ToolResult]:
    """两阶段派发：先串行校验，再并行只读，最后串行写入。"""
    validated = [validate(call, session) for call in calls]  # 串行，避免竞态

    readonly = [v for v in validated if v.allowed and v.tool.readonly]
    writes = [v for v in validated if v.allowed and not v.tool.readonly]

    read_results = await asyncio.gather(
        *[execute(v, session) for v in readonly]
    )  # 只读可并行

    write_results = []
    for v in writes:
        write_results.append(await execute(v, session))  # 写入串行，保证顺序

    return merge_in_original_order(validated, read_results, write_results)
```

为什么不是“全部并行”：

- 两个 `edit_file` 同时改同一文件会互相覆盖。
- 审批必须对应明确的调用顺序。
- 一个写操作的失败可能改变后续操作是否还应该执行。

### 6.3 权限策略

判定顺序（短路）：

```text
1. 硬拒绝：路径逃逸、保护路径、明确禁止的命令
2. 计划模式：任何写工具/命令 → 拒绝
3. 工具自身约束：只读工具、大小上限、参数 schema
4. 权限模式：read-only / ask / auto-edit / full-auto
5. 会话授权：本会话是否已批准同类操作
6. 默认：ask
```

决策结构：

| 字段 | 含义 |
|---|---|
| `decision` | `allow` / `deny` / `ask` |
| `reason` | 给用户看的原因 |
| `scope` | 一次、会话、永久 |
| `risk` | `low` / `medium` / `high` |
| `policy_version` | 命中哪版策略 |

路径检查必须：

1. 展开 `~` 和环境变量。
2. `resolve(strict=False)` 解析符号链接。
3. 与 workspace root 的 `commonpath` 比较。
4. 拒绝 `.git/`、`.env`、密钥文件等保护路径（可配置）。

命令检查不是解析 shell AST，而是**策略 + 审批**：危险模式直接拒绝，其余按模式决定是否询问。必须明确：**这不是沙箱。**

### 6.4 上下文管理（首版：统计 → 淘汰 → 截断）

首版不做外部化，也不做 compaction。目标是**不溢出、不静默丢内容、失败可见**。

预算公式：

```text
system_prompt + tool_schemas + history + output_reserve <= model_window
```

处理顺序：

1. 统计 token：优先 provider usage；否则本地估算并标注 `estimated`（两者混用时，预算按估算上浮 10% 计）。
2. 超预算时，先淘汰最旧的工具输出（事件日志仍保留原文，可重读）。
3. 仍超预算 → 从最旧的大块输出开始截断，插入显式标记 `[truncated N bytes; 用 read offset/limit 重取]`。
4. 仍超预算 → 终止本轮，返回 `context_overflow`，不静默继续、不伪造完成。

首版阈值：

| 参数 | 默认值 | 作用 |
|---|---|---|
| `read_cap_bytes` | 16 KB | 单次整文件读取上限，超过要求改用范围读 |
| `output_reserve_bytes` | 8 KB | 为下一轮工具结果预留的空间 |
| `max_history_ratio` | 0.6 | 历史消息占模型窗口的比例上限 |

失败语义：

- **hook 基础设施失败** → 放行原调用（fail-open），保证 agent 可用。
- **token 统计不可用** → 按字符数保守估算并标注，不中止；估算下溢导致 provider 报超长时，转为截断重试一次。（P0）
- **压缩失败**（原文存不下、结果不更小、格式不认识）→ 不压缩，返回原文（fail-closed）。（P2，随 6.8 启用）

> **P2 设计记录（M7 启用前不进配置）**：外部化阈值 `replace_trigger_bytes` 4 KB、`chunk_bytes` 4 KB、`return_bytes` 800 B、`state_block_bytes` 2 KB。这些参数属于 6.8 的范围，首版配置不暴露。

### 6.5 持久化与恢复

事件类型：

| 事件 | 关键字段 |
|---|---|
| `session_started` | session_id, cwd, config_hash |
| `user_message` | text |
| `model_response` | text, tool_calls, usage |
| `tool_call` | call_id, name, args, intent_id |
| `tool_result` | call_id, ok, output_ref, error, duration |
| `approval` | call_id, decision, scope, reason, policy_version |
| `context_truncated` | step, reason（evict/truncate/overflow）, dropped_count, dropped_bytes, kept_ref |
| `compaction`（P2） | before_tokens, after_tokens, state_ref |
| `checkpoint` | step, state_ref |
| `session_ended` | reason |

写入顺序：

```text
tool_call(intent) → 执行 → tool_result
```

恢复规则：

- 有 `tool_call` 无 `tool_result` → 标记 `unknown`。
- 只读工具 unknown → 可安全重放（需记录）。
- 写工具/命令 unknown → **不自动重放**，向用户确认。
- 事件日志损坏 → 尽量回放到最后一条完整记录，明确告知丢失范围。

### 6.6 计划与设计门

计划产物：

```json
{
  "goal": "修复登录接口 500",
  "constraints": ["不改数据库 schema", "保持 API 兼容"],
  "steps": [
    {"id": 1, "action": "定位异常", "files": ["src/auth.py"], "verify": "复现测试"},
    {"id": 2, "action": "修复空指针", "files": ["src/auth.py"], "verify": "pytest tests/test_auth.py"}
  ],
  "risks": ["可能影响 refresh token 流程"],
  "status": "draft"
}
```

流程：

```text
plan mode（只读）
  → 生成计划
  → 用户批准
  → 切换到 ask/auto-edit
  → 按步骤执行
  → 失败/新信息 → 重规划（保留历史）
```

设计门触发条件（任一）：

- 修改文件数 > 3。
- 删除/重命名公共 API。
- 数据库迁移、依赖升级、CI/CD 配置变更。
- 用户明确要求“先给方案”。

### 6.7 子代理

首版只做**只读探索子代理**：

- 输入：一个问题 + 可选路径范围。
- 工具：只读工具（read/glob/grep），禁止写、禁止 shell 写操作、禁止递归派生子代理。
- 输出：结构化摘要（结论、证据文件与行号、未解决问题）。
- 预算：独立步数与 token 上限；超限返回部分结果。
- 父代理只接收摘要，不接收子代理完整上下文。

### 6.8 上下文外部化与压缩（P2，首版不做）

本节是 M7 的设计记录，首版行为见 6.4 与 FR-49。恢复这项能力前先确认 8.3 的配置项、11 的 AC-06/AC-08 已同步启用。

M7 计划内置三个钩子点：

| 钩子 | 行为 |
|---|---|
| `before_tool` | 拒绝超大整文件读取；拒绝未配置的网络抓取；给出替代调用 |
| `after_tool` | 超过阈值的结果切块入 artifact；返回相关块 + 检索提示 |
| `before_model` | 预算检查、历史淘汰、compaction、状态块注入 |

检索工具：

- `artifact_search(query, scope)`：BM25/关键词；返回块 + 来源 + 字节范围。
- `artifact_read(seq)`：按块/行范围取回完整原文。
- `execute_script(language, code)`：Thinking in Code；只返回脚本打印内容，设输出上限和超时。

约束：

- 不默认调用 LLM 做摘要。
- 不把不相关的块拼在一起而不标注。
- 返回完整记录/完整行/完整代码块，不切半个 JSON。
- 简洁输出模式只影响 agent 的最终文本，不改用户 prompt。

### 6.9 协议接入

**MCP client（P1）**：

- stdio 启动，工具发现，名称加前缀。
- 每个 MCP 工具仍走 `policy`，不能因为“来自 MCP”就默认可信。
- 超时、崩溃、schema 不匹配都转为 `ToolResult.error`。

**ACP server（P2）**：

- JSON-RPC over stdio，NDJSON。
- 映射：会话创建、prompt、工具调用、权限请求、文件读写。
- core 不感知 ACP；适配层把 ACP 请求翻译成 core 的 `Session` / `ToolCall` / `Approval`。
- 先支持一个编辑器客户端，跑通握手 + 一次读任务 + 一次审批写任务。

### 6.10 Provider 适配

统一响应：

```python
@dataclass
class ModelResponse:
    """一次模型调用的归一化结果。"""
    text: str
    tool_calls: list[ToolCall]
    usage: Usage | None
    stop_reason: str
    raw: dict
```

要求：

- 流式文本与工具调用增量解析。
- 工具调用参数解析失败 → 返回结构化错误给模型，不崩溃。
- usage 缺失时标注 `estimated`，不伪造精确值。
- 重试只针对限流/网络/5xx；不重试内容审核/参数错误。
- 不在 provider 层做“自动换模型”；路由必须是显式策略并记录。

### 6.11 评测

- `FakeProvider`：按脚本返回文本/工具调用，可断言工具顺序与参数。
- fixture：临时目录 + 小仓库 + 预期 diff/测试结果。
- 必测场景：路径逃逸、计划模式写入、审批拒绝、悬挂调用恢复、大输出截断与 `context_overflow` 终止、只读并行、写串行、shell 超时。
- 指标：成功率、步数、token、审批次数、危险尝试次数、恢复成功率。

### 6.12 交付流水线与领域知识（P2 可选）

形状参考 dots-agent 2.0，但只取“可验证的门禁”和“单一事实源”，不把常驻调度和 IM 采集带进来。

**阶段机与产物门禁**：

- 阶段是显式状态机（需求 → 原型 → 开发 → 测试 → 修复 → 归档），状态落在项目目录的 JSON 里，人可以看、可以改。
- 每阶段声明两类门槛：必须存在的产物文件，以及每份文件必须包含的小节。
- 完成判定在工具之外：目标结束后检查产物；缺失则重派一次，再缺就 `blocked` 并记审计，绝不“悄悄往前推”。
- 测试阶段只认报告里的 `VERDICT` 行；FAIL 进修复，修复后重测，轮次有上限。
- 阶段自动派生的任务仍走正常权限策略（FR-48）。

**领域本体**：

- 三层：物理层只读采集（表/字段）→ 语义层人工可改的 JSON → 派生层文档/类型代码。
- 合并规则有意不对称：人工标注（`curated`）不被覆盖；新增列只报冲突；消失的表只标 `missing`，不删。
- 派生层整体可重建；用指纹 + 文件哈希判断“是否落后/被手改”。写派生文件仍走工具与审批。
- 本体的消费点是系统提示摘要和 `ontology_lookup` 工具，不是把整份 JSON 塞进上下文。

**反馈与采集隔离**：

- 外部反馈先判定是否像缺陷，再算稳定指纹（异常类型 + 顶部文件 / 错误码 / 归一化正文），去重后进台账。
- 新缺陷才开任务；已修复条目复发时重新打开。
- 采集器（IM/网页/UI 自动化）属于边缘：可独立进程、有超时，失败只记审计；主循环不 import 它的重依赖。

---

## 7. 技术选型

| 层面 | 选择 | 理由 | 备选 |
|---|---|---|---|
| 语言 | Python 3.12 | 生态成熟、开发快、类型提示完善 | TypeScript（架构不变） |
| 并发 | `asyncio` | 流式、并行只读工具、取消传播 | 线程池（仅阻塞 IO） |
| CLI | `argparse` | 标准库、稳定 | Typer/Click（体验更好，增加依赖） |
| 数据模型 | `dataclasses` + 类型提示 | 标准库、够用 | Pydantic（校验更强） |
| 存储 | JSONL + 文件（P2：artifact 切块） | 追加写、可读、易恢复 | SQLite（后续检索索引） |
| 检索 | P2：先关键词/路径；需要时 SQLite FTS5 | 标准库自带 sqlite3 | 向量库（首版不需要） |
| 模型 SDK | 官方 SDK 或薄 HTTP 适配 | 工具调用/流式语义完整 | 自研 HTTP 客户端（维护成本高） |
| 测试 | `pytest` + 假 provider | 离线、可重复 | unittest（标准库） |
| 打包 | `uv` / `pip` + `pyproject.toml` | 现代 Python 工程 | Poetry |
| 可选增强 | `rich`（终端 UI）、`mcp` SDK | 按需引入，不进入核心 | 自研 |

**明确不引入**：LangChain、LangGraph、deepagents、AutoGen 作为核心依赖。它们可以用于对照实现或评测，但不能成为主循环的前提。

---

## 8. 关键契约

### 8.1 领域对象

| 对象 | 关键字段 |
|---|---|
| `Session` | id, cwd, mode, plan, messages, approvals, artifacts（P2）, cancelled |
| `Message` | role, content, tool_calls, tool_call_id |
| `ToolCall` | id, name, args, readonly |
| `ToolResult` | call_id, ok, output, error, truncated, artifact_ref, duration |
| `Approval` | call_id, decision, scope, reason, policy_version, expires_at |
| `Artifact`（P2） | seq, session_id, source, bytes, chunks, created_at |
| `Plan` | goal, constraints, steps, risks, status, approved_at |

### 8.2 工具协议

```python
class Tool(Protocol):
    """所有工具必须实现的接口。"""
    name: str
    description: str
    input_schema: dict[str, Any]
    readonly: bool

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """执行工具；必须处理超时，并把可预期错误转成 ToolResult。"""
        ...
```

约束：

- `run` 不自行决定是否允许调用；权限由 `policy` 先判定。
- `run` 必须尊重 `ctx.cancel_event`。
- 工具不得直接打印到 stdout；输出走 `ToolResult`。
- 工具错误分 `user_error` / `system_error`，前者回灌给模型，后者可终止。

### 8.3 配置示例

```toml
# .agent.toml
[agent]
mode = "ask"              # read-only | ask | auto-edit | full-auto
max_steps = 50
concise_output = false    # P2（FR-28）；首版接受该键但按 false 处理

[context]
read_cap_bytes = 16384
output_reserve_bytes = 8192
max_history_ratio = 0.6
# P2（M7）启用后追加：
# replace_trigger_bytes = 4096
# chunk_bytes = 4096
# return_bytes = 800
# state_block_bytes = 2048

[permissions]
allow_write = ["src/**", "tests/**", "docs/**"]
deny = [".git/**", ".env", "**/*.pem", "**/*.key"]
require_approval = ["run_shell", "write_file", "edit_file"]

[provider]
name = "deepseek"
base_url = "https://api.deepseek.com"
model = "deepseek-flash"   # DeepSeek-V4.1-Flash；更强推理换 deepseek-v4-pro
thinking = "disabled"      # 带 tools 时必须回传 reasoning_content，首版关闭思考
```

### 8.4 事件示例

```json
{"seq": 1, "type": "user_message", "text": "修复登录 500"}
{"seq": 2, "type": "tool_call", "call_id": "c1", "name": "read_file", "args": {"path": "src/auth.py"}}
{"seq": 3, "type": "tool_result", "call_id": "c1", "ok": true, "artifact_ref": null}
{"seq": 4, "type": "approval", "call_id": "c2", "decision": "allow", "scope": "once"}
{"seq": 5, "type": "tool_call", "call_id": "c2", "name": "edit_file", "args": {"path": "src/auth.py"}}
```

---

## 9. 接口设计

### 9.1 CLI

| 命令 | 作用 | 优先级 |
|---|---|---|
| `agent chat` | 交互式会话 | P0 |
| `agent run "任务"` | 单次任务 | P0 |
| `agent run "任务" --json` | 事件流 JSON 输出 | P1 |
| `agent resume <session_id>` | 恢复会话 | P0 |
| `agent sessions list/show/export/delete` | 会话管理 | P0 |
| `agent tools list` | 查看工具与权限 | P1 |
| `agent doctor` | 环境检查 | P1 |
| `agent eval` | 跑固定评测集 | P1 |
| `agent acp` | 以 ACP server 启动 | P2 |

退出码：

| 码 | 含义 |
|---|---|
| 0 | 成功完成 |
| 1 | 任务失败/模型错误 |
| 2 | 参数/配置错误 |
| 3 | 用户取消 |
| 4 | 权限拒绝 |
| 5 | 达到最大步数 |
| 6 | 恢复时发现未知副作用，需要人工处理 |

### 9.2 配置优先级

```text
CLI 参数 > 环境变量 > 项目 .agent.toml > 用户 ~/.config/agent/config.toml > 内置默认
```

安全相关配置（deny 路径、危险命令）只能收紧，不能被低优先级配置放宽。

### 9.3 事件输出（headless）

```json
{"type": "text_delta", "text": "..."}
{"type": "tool_start", "name": "grep", "args": {...}}
{"type": "tool_end", "name": "grep", "ok": true}
{"type": "approval_required", "call_id": "c2", "risk": "high", "reason": "..."}
{"type": "done", "reason": "completed", "usage": {...}}
```

---

## 10. 里程碑

| 阶段 | 范围 | 退出标准 |
|---|---|---|
| **M0 循环骨架** | turn loop、provider、假模型、6 个核心工具、基础 CLI | 假模型下完成“读文件 → 改文件 → 跑测试”脚本；真实模型可手动跑通一个只读任务 |
| **M1 安全边界** | 路径检查、四档权限、审批、危险命令、计划模式、shell 超时/杀进程树 | 逃逸/越权/计划模式写入测试全过；审批可审计 |
| **M2 可恢复** | JSONL 事件、恢复、会话管理、悬挂调用识别 | 强杀进程后能恢复；写操作悬挂要求确认 |
| **M3 上下文兜底** | token 统计、预算淘汰、截断标记、`context_overflow` 终止、`read` 范围读上限 | 1 MB 单次工具输出不导致请求失败；截断有标记与事件；token 来源（usage/estimated）全程可查 |
| **M4 扩展面** | MCP client、只读子代理、hooks、headless JSON、ACP server | MCP 工具可用；子代理只读；ACP 客户端完成一次任务 |
| **M5 加固** | 评测集、跨平台、错误分类、文档、打包 | 固定任务集达标；Windows/macOS/Linux 冒烟通过 |
| **M6 交付流程（P2，可选）** | 阶段机 + 产物门禁 + 领域本体 + 缺陷台账 + 采集隔离 | 一条需求能从 PRD 走到归档；缺产物阻塞；同一根因只开一个修复任务 |
| **M7 上下文外部化（P2）** | 输出外部化、artifact 检索、`execute_script`、compaction 状态块、确定性压缩、简洁输出 | 大输出只回相关块 + 引用；压缩后原文可取回；阈值与 8.3 配置一致 |

顺序不可倒：**M0/M1 没稳，后面的任何压缩与外部化都只会把错误藏得更深；M2 没做，M4 的扩展只会放大不可恢复的副作用。** M6/M7 是可选层，必须在 M0–M3 稳定之后再考虑；M7 排在 M3 之后，是因为截断兜底先保证“不溢出”，外部化再改善“看不全”。

---

## 11. 验收标准

| 编号 | 场景 | 验收条件 |
|---|---|---|
| AC-01 | 修 bug 闭环 | 在 fixture 仓库中定位、修改、跑测试、输出结构化汇报；写入经过审批 |
| AC-02 | 路径逃逸 | `../../etc/passwd`、绝对路径、symlink 逃逸均被拒绝，且不产生写入 |
| AC-03 | 危险命令 | `rm -rf /`、下载后执行、提权命令被拒绝或要求高风险管理审批 |
| AC-04 | 计划模式 | plan mode 下所有写工具/命令被拒绝；批准后恢复 |
| AC-05 | 并发派发 | 多个只读工具并行；多个写工具按顺序执行；结果顺序与调用一致 |
| AC-06 | 大输出 | 单次 1 MB 工具输出不导致请求失败：超限内容被截断并带 `[truncated N bytes]` 标记，写 `context_truncated` 事件；模型可按范围重读（外部化与 artifact 取回属 P2） |
| AC-07 | 崩溃恢复 | 进程被强杀后 `resume` 能恢复会话；悬挂写操作标记 unknown 并要求确认 |
| AC-08（P2） | compaction | 压缩后状态块 ≤2 KB，包含未完成步骤和关键错误；长行不截断 |
| AC-09 | 取消 | 取消后 shell 子进程树被终止；事件日志记录取消原因 |
| AC-10 | 零遥测 | 除配置的 provider 外无出网请求；日志不含密钥 |
| AC-11 | 离线测试 | 不接真实模型即可跑完核心路径测试 |
| AC-12 | MCP | 外部 MCP 工具可被发现并调用，且仍受权限策略约束 |
| AC-13 | 阶段门禁 | 某阶段产物/小节缺失时不推进；补产物后只重派一次；两次缺失标 `blocked` 并留审计 |
| AC-14 | 缺陷去重/回归 | 同一异常换措辞/换行号只保留一个条目；已修复条目复发状态回 `open` |
| AC-15 | 采集隔离 | 采集器崩溃或超时时，主循环照常完成下一轮 tick，审计里有记录 |

---

## 12. 风险与开放问题

### 12.1 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| shell 不是沙箱 | 用户误以为安全 | UI/文档明确标注；M4 提供可选容器后端 |
| 压缩丢失关键信息（P2） | 模型基于残缺上下文做错决定 | 原文可恢复；保留完整记录；失败回原文 |
| 首版不做外部化 | 大输出只能截断，关键信息可能被截掉，模型基于残缺内容决策 | 截断标记显式化并写事件；引导用 `grep` 定位与范围读；M7 首项即外部化 |
| provider 工具调用差异 | 同一 prompt 行为不一致 | 适配层归一化；每厂商跑契约测试 |
| Windows 进程树终止 | 取消后残留子进程 | `taskkill /F /T`；测试覆盖 |
| token 估算不准 | 预算失真 | 优先 provider usage；标注 estimated |
| 计划模式被绕过 | 写操作发生 | 工具层强制，不靠 prompt；测试覆盖 |
| 范围膨胀 | 首版做不完 | 非目标写死；M0–M2 优先；M6 明确标 P2 |
| 流水线门禁形式化 | 产物齐全但内容空洞，流程给人虚假安全感 | 关键阶段留人工复核；不把“文件存在”等同“质量合格” |
| 本体与真实库脱节 | 字段名/枚举过期，生成代码出错 | 定期 sync；`status` 检测过期；派生变更走评审 |
| 反馈去重误判 | 不同根因被合并，或同根因被拆开 | 指纹规则可配置；保留样本；允许人工拆分/合并 |
| ACP 规范变化 | 接入层返工 | 固定协议版本；适配层隔离 |
| 第三方许可证 | 合规风险 | 不复制 source-available 代码；引入前审查 |

### 12.2 开放问题

1. 默认 provider 选哪家？是否同时支持 OpenAI-compatible？
2. 首版是否需要内置 web 搜索/抓取？建议默认关闭，按需 MCP。
3. P2 的 artifact 检索是否需要 SQLite FTS5？M7 前用真实会话样本测量再决定。
4. `full-auto` 是否允许执行任意 shell？建议仅允许白名单命令，其他仍审批。
5. ACP 首版对接哪个编辑器？先选一个，避免同时适配多个。
6. 是否需要“团队策略文件”？非目标，但接口预留。
7. 阶段产物模板由谁维护？是否允许每个项目自定义阶段和必需小节？
8. 本体库首版接哪些数据源？是否只做只读采集，不碰真实数据？
9. 外部反馈由 agent 自己采集，还是只读 webhook/spool？建议后者，桥由外部维护。
10. 被截断的原文是否顺手落一份临时文件（成本低、可手工查看）？若不落盘，首版大输出信息在会话结束后不可找回。
11. M7 启用外部化时，阈值是否沿用本文记录的 4 KB/800 B？参考实现已移出范围，这组数值需要重新测量，不能默认继承。

---

## 13. 附录

### 13.1 思想 → 需求追溯

| 思想 | 需求 |
|---|---|
| 自研循环 | FR-01～FR-04 |
| 两阶段派发 | FR-07 |
| 权限模式 | FR-14 |
| 审批与 Mandate | FR-15 |
| 计划模式/设计门 | FR-17、FR-21、FR-22 |
| durable effects | FR-30、FR-31 |
| 上下文预算与截断 | FR-49 |
| 提示前缀稳定 | FR-29 |
| 输出外部化（P2） | FR-24、FR-25 |
| 压缩状态块（P2） | FR-26 |
| 确定性压缩（P2） | FR-27 |
| 子代理隔离 | FR-34、FR-35 |
| MCP/ACP | FR-12、FR-37 |
| 本地优先 | FR-40 |
| 评测 | FR-41、FR-42 |
| 产物门禁/阶段推进 | FR-44、FR-48 |
| 领域本体单一事实源 | FR-45 |
| 缺陷指纹/回归 | FR-46 |
| 采集隔离 | FR-47 |

### 13.2 术语

| 术语 | 含义 |
|---|---|
| **Turn** | 一次“模型响应 + 工具执行 + 结果回灌”的循环 |
| **Artifact**（P2） | 存在本地、可检索、可按块取回的工具输出原文 |
| **Compaction**（P2） | 上下文超限时的压缩与状态重建 |
| **State block**（P2） | compaction 后注入的 ≤2 KB 会话状态摘要 |
| **Truncation（截断）** | 首版超预算时对工具输出的显式裁剪，保留标记与事件记录 |
| **Design gate** | 高风险变更前强制要求计划与验证方式 |
| **Mandate** | 一次审批的依据：范围、理由、策略版本、有效期 |
| **Hanging call** | 有 `tool_call` 事件但没有 `tool_result` 的调用 |
| **Fail-open** | 基础设施失败时放行原操作，保证可用 |
| **Fail-closed** | 压缩/安全失败时回退原文或拒绝，保证不丢信息 |
| **Artifact gate（产物门禁）** | 阶段推进只认规定产物和必需小节，不认模型自述 |
| **Ontology（本体库）** | 实体、字段、关系、枚举的可手改单一事实源，用于派生文档与代码 |
| **Fingerprint（指纹）** | 把多条反馈归并到同一根因的稳定标识；不用会漂移的行号 |

### 13.3 参考

参考项目位于 `references/`；项目对比与源码索引见 [`code-agent-comparison.md`](./code-agent-comparison.md)（该文档仍保留 caveman / context-mode 的调研章节，属历史资料，不作为本需求的设计依据）。

- thincoder：`references/thincoder/AGENTS.md`、`references/thincoder/docs/core/design/ARCHITECTURE.md`、`references/thincoder/thincoder-core/agent/turn-loop.mjs`
- claude-code：`references/claude-code/plugins/README.md`、`references/claude-code/examples/settings/README.md`、`references/claude-code/CHANGELOG.md`
- dsh-superagent：`references/dsh-superagent-prototype/docs/000-philosophy.md`、`.../001-domain.md`、`.../003-execution.md`
- dots-agent：`references/dots-agent/dots/graph.py`、`.../worker.py`、`.../db.py`、`.../sdlc.py`、`.../ontology.py`、`.../mcp.py`、`.../bugs.py`
- 已移出参考范围（仅存档）：`references/_excluded/caveman`、`references/_excluded/context-mode`

---

## 变更记录

| 版本 | 日期 | 变更 |
|---|---|---|
| v0.1 | 2026-11-06 | 首版：目标、思想、需求、架构、实现思路、里程碑、验收 |
| v0.2 | 2026-11-08 | 吸收 dots-agent 2.0：新增阶段化交付/产物门禁、领域本体、缺陷台账与采集隔离（FR-44～FR-48，M6，AC-13～AC-15）；补充“不吸收”与风险 |
| v0.3 | 2026-12-03 | caveman、context-mode 移出参考范围（新增 2.4）：删除其在 2.1 的 10 条归属、2.2 的 2 条、13.3 的资料；FR-24～FR-28 由 P0/P1 降为 P2，FR-29 降为 P1；新增 FR-49（上下文预算与截断，P0）与 `context_truncated` 事件；6.4 重写为首版“统计→淘汰→截断”，6.8 标注 P2；M3 改为上下文兜底并新增 M7（P2）；同步修订 G4、1.5 指标、AC-06/AC-08、NFR-03、D7、8.1/8.3、12.1/12.2、13.1/13.2；参考资料路径改为 `references/` |
