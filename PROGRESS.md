# GuoCoding 开发进度

> 自研 coding agent 的学习项目。
>
> **两份文档分工，缺一不可：**
> - `PROGRESS.md`（本文件）—— 看**到哪了**：快照、里程碑百分比、能力表、风险、下一步。
> - `STEPLOG.md` —— 看**为什么是这样**：每一步的目的、改动、被否决的方案、代价、验证。
>
> 每完成一步，两份都更新。需求与验收标准在 `docs/coding-agent-requirements.md`（v0.3）。
>
> 最近更新：2026-12-06

---

## 一、当前快照

| 项 | 值 |
|---|---|
| 代码量 | `guocoding/` 5292 行，`tests/` 4626 行，`evals/` 1003 行 |
| 测试 | 279 通过 / 1 跳过（Windows 非管理员建不了符号链接）；含真子进程硬杀、四档模式矩阵、命令分级、模式继承、预算淘汰、分页续读、JSON/JSONL 不污染 stdout、hook 失败不阻断、授权的两种粒度、17 个端到端评测用例 + 评测器自检、REPL 的连续性与切模式、子代理的上下文隔离、**MCP 协议（真子进程）** |
| 外部依赖 | 无（纯标准库；HTTP 用 `urllib`，`.env` 自己解析） |
| 模型 | DeepSeek `deepseek-flash`，思考模式关闭，`temperature=0` |
| 工具数 | 6 个常驻（read_file / write_file / edit_file / list_files / search_text / run_shell）+ 1 个可选（`task`，`--subagent` 时才有）+ N 个外部（`.agent/mcp.json` 里的服务器，前缀 `mcp__`） |
| 会话 | 事件落盘 `.agent/sessions/<id>/events.jsonl`；`meta.json` 记模式与状态；可 `--resume` 恢复（连权限模式一起恢复）、`--sessions` 查看 |
| 调用方式 | 一次性：事件流 + 中文回答；交互：`--repl` 常驻对话 + `/mode` 当场切权限；脚本：`--json` 出单个对象、`--jsonl` 出实时事件流（过程与提示全走 stderr） |
| 回归基线 | `python -m evals.run`：17 个固定任务（真 CLI 子进程 + 写死的模型剧本），逐条断言文件内容、退出码、事件流、JSON 契约 |
| 能干什么 | 读写文件（可分页）、找文件、搜文本、跑命令；四档权限模式 + 计划模式；危险命令与受保护路径拦截；审批可选"本会话同类不再问"；工具前后可挂 hook（格式化/lint）；跑不出工作区；上下文有预算（估量、淘汰最旧工具输出、装不下就停、恢复后结果一致）；崩了能接着做，且问你敢不敢接着做；能被脚本稳定调用（退出码 + JSON/JSONL + 错误分类），可 `pip install -e .` 成命令；能在一个进程里连续对话、随时切权限；改完之后能一条命令验证「没把用户文件改坏」 |

**一句话**：M0–M3 完成，M1/M3 到 100%，M4 过半、M5 近半——agent 能干活、权限由用户显式选择、装不装得下自己知道、崩了接得上、能挂进项目的工具链（hooks）、能被脚本稳定调用（退出码 + JSON/JSONL + 错误分类），并且可以装成一条普通命令。剩余缺口只有两块：ACP server（M4 的最后一件）、Linux/macOS 真机冒烟（M5）。

---

## 二、里程碑进度

| 里程碑 | 内容 | 进度 | 说明 |
|---|---|---|---|
| **M0 循环骨架** | turn loop、provider、假模型、6 个工具、CLI | **100%** | 两条退出标准都已满足；只剩流式输出未做（优化项，非功能） |
| **M1 安全边界** | 路径检查、四档权限、审批、危险命令、计划模式、shell 超时 | **100%** | 已齐：路径边界、四档模式、危险命令四级分类、命令白名单、受保护路径、计划模式（含批准后继续）、shell 超时杀进程树、审批事件落盘、模式随会话恢复、悬挂确认按命令分级、**审批两档粒度（一次 / 本会话同类）**。`always` 明确不做（撞 FR-20，见决策 28）；会话内切模式已由 M5 的 `--repl` + `/mode` 补上 |
| M2 可恢复 | JSONL 事件、resume、会话管理、悬挂调用识别 | **100%** | 逐行落盘 + flush（已用真子进程硬杀验证）、重放恢复、`--sessions`/`--resume`、悬挂调用不重跑、恢复时显式确认副作用 |
| M3 上下文兜底 | token 统计、预算淘汰、`context_overflow`、read 范围读 | **100%** | 已齐：真实 `usage` + 本地估算（互相校准）、70% 触发淘汰最旧的工具输出（事件日志不删）、淘汰到极限报 `context_overflow`（退出码 6）、`read_file` 的 `offset/limit` 分页、**压缩的确定性（校准序列随事件重放，恢复前后淘汰结果一致）**。溢出后的续做路径归 M7（外部化） |
| M4 扩展面 | MCP、子代理、hooks、headless JSON、ACP | **95%** | 已完成 **headless JSON**、**hooks**、**只读子代理**、**MCP client**（stdio JSON-RPC、`initialize`/`tools/list`/`tools/call`、超时、fail-open、工具前缀、串行 + 按副作用处理、外部工具默认要审批）；缺 ACP server（需要真实客户端才能验） |
| M5 加固 | 评测集、跨平台、错误分类、打包 | **85%** | 已有：退出码表、**错误分类**（`error_kind`）、**打包**（pyproject + `guocoding` 命令 + `--version`，零依赖）、README、**评测集**（15 个端到端用例，真 CLI 子进程 + 写死剧本，断言文件内容/退出码/事件/JSON 契约，评测器自带反面自检）、**常驻 REPL**（连续对话 + `/mode` 切权限 + `/plan` + 计划批准后续跑 + Ctrl+C 只断当前轮）；缺：跨平台冒烟（Linux/macOS 真机，需要一台机器，不是代码） |
| M6 交付流程（P2） | 阶段机、产物门禁、领域本体、缺陷台账 | 0% | 可选 |
| M7 上下文外部化（P2） | artifact、检索、compaction、确定性压缩 | 0% | 可选 |

---

## 三、已实现的能力

| 能力 | 落点 | 要点 |
|---|---|---|
| 主循环 | `loop.py:96` `run()` | 一次循环 = 一次模型调用；`CALL_MODEL → PARSE → VALIDATE → APPROVE → DISPATCH → OBSERVE`；`max_steps` 兜底 |
| Provider 抽象 | `providers.py` | `ModelReply(text, tool_calls, usage)`；DeepSeek 与假模型共用同一接口，换厂商不动 loop |
| 假模型 | `providers.py` `FakeProvider` | 按 JSON 脚本回放，完全离线，测试与演示都靠它 |
| 工具协议 | `tools.py` `ToolResult` | `ok / output / error / truncated`；工具失败永不抛异常，一律变失败结果 |
| 分页读 | `tools.py:136` `read_file(offset, limit)` | 行号 1 起始；尾注写"第 A-B 行 / 续读用 offset=B+1"；单行超 16KB 时按字节切并说明"后半段读不到"（不撒谎说给了整行） |
| 上下文估算 | `context.py:60` `estimate_tokens()` | 汉字 1 token、其余 3.5 字符 1 token；>200KB 采样外推；同一文本结果稳定——估算抖会让淘汰决策自己抖 |
| 用量校准 | `context.py` `ContextBudget.calibrate()` | 每轮用真实 `usage.prompt_tokens` 反推系数（指数平滑 + 夹在 [0.5, 8]）；假模型没有 usage 时标 `estimated`，不冒充账单 |
| 预算淘汰 | `context.py` `compact()` | 超 70% 时从**最旧**的 `tool` 消息开始换成指针（说清"原是哪次调用"+"用 offset/limit 重读"）；**保护最近一轮**；只改 messages，事件日志一字不删 |
| 溢出终止 | `loop.py:275` + `__main__.py` | 可淘汰的都淘汰完仍超 → `reason=context_overflow`、退出码 6、不发那个必然 400 的请求；文本给出三条具体出路 |
| 用量总账 | `__main__.py` 末尾 | 跑完打印"输入 N + 输出 M token"，是各轮 `prompt_tokens` 相加（最后一轮大 ≠ 这次便宜）；淘汰次数与腾出的量也报 |
| 路径边界 | `tools.py:74` `resolve_path()` | `resolve()` 后 `is_relative_to(root)`，挡 `../` 与符号链接；root 由 loop 注入，模型给不了；policy 复用它判受保护路径，不另写一份 |
| 原子写 | `tools.py` `_atomic_write()` | 临时文件 + `os.replace`；`newline=""` 保留 CRLF |
| 精确编辑 | `tools.py` `edit_file` | `old_text` 必须唯一命中，0 次/多次都失败；拒绝非 UTF-8；2MB 上限 |
| 两阶段派发 | `loop.py:294` `_execute()` | 先整批校验 → 整批审批 → 只读并行 / 串行工具排队 → 按原顺序回灌 |
| 权限策略 | `policy.py:382` `decide()` | 判定顺序短路：受保护路径 → 计划模式 → read-only → 模式默认 → 危险命令；返回 `allow/ask/deny` + 理由 + 风险 + `expected`；认不出的工具一律 ask |
| 四档模式 | `policy.py` `MODES` + `__main__.py --mode` | read-only 只读；ask 写/命令逐次问；auto-edit 写文件自动、命令仍问；full-auto 白名单命令自动、危险命令仍问 |
| 危险命令分级 | `policy.py:317` `classify_command()` | fatal（格式化/关机/删根目录，四档都拒绝）/ dangerous（删除、提权、网络、包管理、内联代码、破坏性 git，至少问人）/ safe（白名单）/ normal；看 argv 而非纯正则 |
| 命令白名单 | `policy.py:267` `is_safe_command()` | full-auto 用：`pwd`/`ls`/`echo`/`git status|diff|log|...`/`python -m unittest|pytest|compileall`/`--version`；参数含绝对路径、`..`、shell 元字符一律回落到 ask |
| 受保护路径 | `policy.py:382` `decide()` 第 1 段 | `.env*`、`.git/`、`.agent/`、`*.pem/.key/.p12` 只可读不可写；越界路径同样直接拒绝，连问都不问 |
| 计划模式 | `loop.py:413` `set_plan_mode()` + `__main__.py:107` `confirm_plan()` | 工具层强制只读（不是靠提示词）；交计划后 CLI 展示全文并问"批准吗"，批准才在同一会话里继续跑 |
| 审批门 | `loop.py:512` `_gate()` | 按策略判定；deny 不问人直接拦、ask 才问；每次放行/拒绝都落 `approval` 事件（含 mode/reason/risk/**scope**）；拒绝仍整批不执行 |
| 审批粒度 | `policy.py:464` `grant_key()` + `loop.py` `grants` | 两档：`y` 只这一次 / `a` 本会话同类不再问。粒度按键分：写文件一个键、命令按**动词**（`shell:git`）；dangerous/fatal 的 key 为 None——提示里不给 `a`，loop 也拒绝记住。授权只在内存，不写 meta、不跨 resume |
| shell 执行 | `tools.py` `run_shell` | `shell=False` + 自写 argv 切分（保 Windows 反斜杠）、`cwd=root`、超时杀进程树、输出截 16KB |
| 会话存储 | `store.py:60` `Session` | 一元事件落盘 + `flush`；`meta.json` 原子写（含 `mode` / `plan_mode` / `status`）；事件是唯一事实来源，不存第二份 messages 快照 |
| 策略持久化 | `store.py:168` `update_meta()` + `__main__.py:163` `resolve_policy()` | 每轮开始把生效模式写进 meta；恢复时按「命令行 > 会话记录 > 默认」决定；`--no-plan` 才能明确关掉计划模式；meta 里模式损坏时退回默认并告警 |
| 悬挂分级 | `loop.py:109` `_has_side_effect()` | 恢复确认按命令内容判：`run_shell` 跑白名单只读命令（如 `git status`）不问人，写工具与 `dangerous/normal` 命令仍问 |
| 崩溃恢复 | `store.py:256` `replay_messages()` | 按事件重放出逐字一致的 messages；容错最后半行 JSON；`running` 状态即"上次没跑完" |
| 悬挂调用 | `store.py:244` `dangling_calls()` + `loop.py:313` `_settle_dangling()` | 有 `tool_call` 无 `tool_result` 的调用；补一条"结果未知"（`synthetic=true`），绝不自动重跑 |
| 恢复确认 | `loop.py:174` + `__main__.py:76` `confirm_dangling()` | 悬挂里有副作用工具时，先问「上次那批结果未知，还继续吗」；拒绝则整次恢复不启动、状态记 `interrupted`、退出码 4；只读悬挂不打扰 |
| 会话 CLI | `__main__.py` | `--sessions` 列表、`--resume <id|last>` 恢复、只打印本次新增事件 |
| 退出码 | `__main__.py:263` `exit_code_for()` | 0 成功 / 1 运行失败 / 2 参数或配置缺失 / 3 取消 / 4 有动作被拒 / 5 步数用尽 / 6 上下文装满（能淘汰的都淘汰完了） |
| CLI | `__main__.py` | `prompt`、`--fake`、`--max-steps`、`--mode`、`--plan`、`--json`、`--jsonl`、`--hooks`、`--no-hooks`、`--version`；事件流 + 最终回答分开打印；启动先打模式与 hooks 条数 |
| 输出分流 | `output.py:190` `Emitter` | 三档：人类（stdout 打全）、`--json`（stdout 只有一个对象）、`--jsonl`（stdout 逐行事件，人话转 stderr）；提示与告警一律 stderr（审批问句也不例外） |
| 事件流输出 | `output.py:220` `Emitter.event()` + `loop.py` `on_event` | 主循环每产生一条事件就回调一次；`--jsonl | head` 断管道时吞掉 OSError 并摘掉回调——读进度的人看够了不该让任务崩 |
| hooks | `hooks.py:77` `load_hooks()` / `hooks.py:139` `run_hooks()` | `.agent/hooks.json`：`pre_tool_use` / `post_tool_use`，按工具名或 `*` 匹配；调用信息走 **stdin JSON**（不做字符串替换，杜绝把模型给的 path 拼进命令行）；超时杀进程树；**失败 fail-open**，只落事件不拦调用；输出截 2KB；hook 输出不回流给模型 |
| JSON 输出 | `output.py:120` `result_payload()` | `ok / reason / exit_code / final_text / session_id / provider / mode / plan_mode / denials / tool_calls / model_calls / usage / context / plan`；**不带 events**（按 session_id 去读日志）；`ok` 取 `exit_code == 0` 而非 `reason`；两种机器模式的结论行同构（都带 `type: "result"`） |
| 错误分类 | `providers.py:47` `ProviderError` | `kind` = `auth` / `network` / `rate_limit` / `bad_request` / `server` / `script` / `unknown`；401/403→auth、429→rate_limit、4xx→bad_request、5xx→server；400 里出现 context length 时额外给出"调窗口或用 offset 分段读"的建议；`--json` 输出 `error_kind` |
| 打包 | `pyproject.toml` | setuptools 后端、零依赖、`guocoding = guocoding.__main__:main`、版本只写在 `__init__.py`（`dynamic`）、`--version` 不需要读 .env |
| 评测集 | `evals/cases.py` + `evals/run.py` | 15 个固定任务；每个用例一个全新临时工作区，起真 `python -m guocoding --fake 剧本` 子进程（stdin 关掉 → 审批必然拒绝），断言文件内容、退出码、事件流、JSON/JSONL 契约、会话状态；断言失败逐条列「期望 vs 实际」；`tests/test_evals.py` 会用「故意写错的期望」反过来验证评测器真能报红 |
| 交互模式 | `repl.py` `Repl` / `run_repl()` | `--repl` 常驻：同一个 loop 反复 run，上下文靠事件重放天然连续；`/mode` 当场切权限（同时写 meta，被杀也不丢）；`/plan` 开关计划模式；计划交出后展示全文问批准，批了**在同一会话里**接着执行；Ctrl+C 只打断当轮（不让它变成退出码 3）；`/status` 报模式/事件数/上下文/累计用量 |
| 只读子代理 | `subagent.py` `Subagent` + `loop.py` `_run_subagent()` | `--subagent` 时多出 `task` 工具；子代理是新起的 `TurnLoop`（`Session.memory()`），自己的预算与 `max_steps=6`，工具只有 read_file/list_files/search_text；结论截 8KB 并标截断；主会话只多一条 `subagent` 事件 + 一条 `tool_result`——**读过的原文不进主上下文**；失败（步数用尽/网络）收成 `ToolResult`，不拖垮主 agent |
| MCP client | `mcp.py` `McpClient` / `McpRegistry` / `McpTool` | stdio JSON-RPC 2.0（一行一条消息）；`initialize` 握手 + `tools/list` + `tools/call`；后台线程读 + 队列超时（不靠 `readline()`）；按 id 匹配响应、跳过通知；`isError` → `ok=False`（协议错误才抛）；工具名 `mcp__<服务器>__<工具>`；配置 `.agent/mcp.json`；单个服务器失败只告警（fail-open）；`--no-mcp` 关闭 |
| 可换系统提示 | `loop.py` `system_prompt=` | 子代理用自己那份（只读、只给结论）；主 agent 的提示词不必为子代理做妥协 |

---

## 四、已定的设计决策

这些是踩过或推演过的坑，改之前先看理由：

1. **root 由循环注入，不做模块级全局** —— 全局变量会让测试并行互相污染，也给了模型覆盖边界的机会。
2. **一批调用里有一个非法，整批都不执行** —— 只执行一半会让模型以为计划成立，然后在错误现状上继续改。
3. **审批先问完再执行** —— 否则问到第二个才被拒时，第一个已经落盘了，"整体取消"是假的。
4. **只问写类工具** —— 读文件也拦，用户很快开始无脑按 y，审批失去意义。
5. **默认 fail-closed** —— `TurnLoop` 不传 `approver` 时一律拒绝，库调用方必须显式给通道。
6. **深思熟虑地关掉思考模式** —— `deepseek-flash` 带 tools 时必须回传每轮 `reasoning_content`，否则 400；当前结构没地方存，故 `thinking: disabled`。
7. **`shell=False` 换掉管道与重定向** —— 少一个 shell 就少一整类注入面，这是有意的取舍。
8. **不用 `shlex.split`** —— posix 模式会把 `C:\Users` 吃成 `C:Users`，自己写 20 行切分器。
9. **悬挂确认默认放行，审批默认拒绝** —— 两个默认值相反，因为风险位置不同：审批放行会让副作用真的发生；悬挂确认只是决定「要不要继续」，而继续后任何重试仍要过审批。给它 fail-closed 只会让库调用方突然跑不动，换不到额外安全。
10. **确认与"结果未知"分两层** —— `confirm_dangling` 决定「继不继续」，`_settle_dangling` 决定「继续时模型看到什么」。混在一起会让"拒绝"也需要构造对话，反而更乱。
11. **策略独立成 `policy.py`，不塞进 loop** —— 策略是会不断变长的规则表，loop 是所有测试的共同依赖；每次调策略都改主循环，代价最贵。
12. **危险命令分四级，不搞"危险即拒绝"** —— `rm build`、`pip install` 可能正是用户想做的事，能问一句就问一句；只有"按下去就挽不回"的（格式化、关机、删根目录）才硬拒。
13. **计划模式的拒绝不算"动作被拒"** —— 它是模式的正常行为。算进去的话，一次成功的"只出计划"会以退出码 4 结束，脚本分不清"在等批准"和"出问题了"。用 `Decision.expected` 区分。
14. **批准计划 ≠ 放开审批** —— 批准后仍按启动时的 `--mode` 跑，写文件照旧过审批门。想一路放开得显式换 `--mode`，不能让"批一次计划"顺带获得全部权限。
15. **白名单只当粗筛，不当安全边界** —— 它只保证动词只读，管不住参数指向哪（绝对路径、`..`、`--output=/tmp/x`）。所以参数里出现绝对路径/`..`/元字符就回落到 ask。
16. **模式优先级：命令行 > 会话记录 > 默认** —— `--mode` 的 argparse 默认值改成 `None`，因为默认值分不清"用户没写"和"写了个恰好等于默认的值"。前者该沿用上次，后者该覆盖。恢复会话时悄悄从 read-only 变回 ask，是那种"用户按 y 之前不会发现"的错误。
17. **"没副作用的命令"按内容判，不按工具名判** —— `run_shell` 既跑 `rm` 也跑 `git status`。悬挂确认若按工具名一律算有副作用，用户每次恢复都会被问一次本不需要回答的问题，真正的危险那次反而被按成了回车。看不出的（normal 级）仍按有副作用处理。
18. **估算必须能校准，不能拍一个固定系数** —— "1 token ≈ 4 字符"在中英混排的代码里能差三倍。每轮的真实 `prompt_tokens` 就是免费的标准答案，拿它反推系数，几轮就收敛。拍死系数等于把误差焊在淘汰决策里。
19. **淘汰必须保护最近一轮** —— 模型刚读到的文件如果立刻被丢掉，它唯一的反应是再读一遍，然后又被丢掉。那不是省 token，是造一个死循环。代价是"最多只能淘汰到上一轮为止"，这个代价必须付。
20. **输出预留按窗口封顶（1/4）** —— 8K 是为 128K 窗口选的绝对值。窗口一缩到 9K，同一句"留 8K 给输出"就吃掉 89% 的空间，每次运行都判"上下文已装满"。绝对值只在大窗口下成立，小窗口必须按比例。
21. **淘汰不动事件日志** —— 只改发给模型的 `messages`，`events.jsonl` 里的工具输出一字不删。事件是恢复时的唯一事实来源（M2），为了省 token 删它，等于拿可恢复性换一次请求的成功。压测里验证过：淘汰 15 次后，6 条 `tool_result` 的原文仍然完整。
22. **淘汰的占位符必须能指路** —— 只说"已淘汰"就是把内容弄丢了。占位符要写清"原来是哪次 `read_file(哪个路径)`"和"用 offset/limit 重读"，模型才知道怎么补回来。这也是 `read_file` 必须先支持分页的原因：占位符的话得真做得到。
23. **stdout 只放结果，提示一律 stderr** —— 连 `input()` 的提示也不放过。`input(prompt)` 把 prompt 写 **stdout**，非 JSON 模式下只是洁癖，JSON 模式下是硬伤：脚本 `json.load` 会因为多出一行"允许执行吗？"失败，而且只在真有调用要审批时才复现。
24. **JSON 输出不带 events** —— 一条 `tool_result` 可达 16KB，几十条就是几十 MB。塞进 stdout 会让调用方 `json.load` 吃掉内存，也让流式处理不可能。JSON 只给**结论 + 指针**（`session_id`），要细节去读事件日志——事件仍是唯一事实来源（M2）。
25. **`ok` 看退出码，`reason` 看语义** —— 任务跑完了但有动作被拒（exit 4），对脚本仍然是"没成"。`ok` 回答"这次成没成"，`reason` 保留"为什么停下"。合成一个字段，脚本要么分不清两者，要么得自己维护一张码表。
26. **`estimated` 和 `spent_estimated` 分开** —— 前者描述**当轮**读数（用来判断"现在装多满"），后者描述**累计**数字（用来对账）。共用一个标记的话，"前两轮估、第三轮真实"的会话会被标成完全真实。
27. **失败路径收成一个 `_fail()`** —— 失败有六条出口（缺 key、会话打不开、用法错误、中断、运行失败、计划批准后失败）。分散写必有一条忘了输出 JSON，而那一条上调用方拿到空 stdout，只看到 "Expecting value: line 1 column 1"。
28. **审批只做两档，不做"永久批准"** —— `always` 要写配置文件，而 FR-20 明确规定 agent 不得修改自己的策略配置；否则模型可以先把"写 .env 需要批准"改成"不需要"，再写 .env。`session` 落在**内存**里（不写 meta、不跨 resume），进程结束就消失——用户不在场时批过的范围，不该在崩溃后默默续权。
29. **危险命令不接受会话级授权** —— `grant_key()` 对 dangerous/fatal 返回 None，提示里不出现 `a`，loop 里即使收到 `session` 也降级成 once。理由是这类操作"可能对、也可能灾难"，而授权一旦记忆就不再有人看第二眼；这不是麻烦，是它的全部价值。
30. **授权粒度按键分，不按整条命令分** —— 按整条记太窄（`git status`/`git diff` 各问一次），按"所有命令"太宽（批了 `git status` 顺带批了 `npm install`）。取中间：`shell:<动词>`，写文件合成一个 `write` 键。
31. **压缩必须是纯函数（重放结果一致）** —— 淘汰与否取决于估算系数，而系数是从 usage 学出来的。恢复时若让它从 1.0 起步，同一个会话在崩溃前后会淘汰出不同段落，模型看到的上下文悄悄变了。因此 `raw_tokens` 随事件落盘，恢复时 `warm_up()` 重放校准序列——预算状态和 messages 一样，都是"重放"出来的，不是存快照。
32. **校准的分母必须是未校准值** —— 拿"校准后的估算"去比"真实 usage"，等于 `ratio *= actual/(raw*ratio)`，收敛过程自我抵消。这条是改确定性时顺手发现的既有 bug：之前一直在用 `last_request`（已校准）当分母。
33. **hook 失败 fail-open，且不当门禁** —— FR-18 要求"hook 崩溃时原调用继续"。定位上它是便利设施：某天 lint 脚本少装个依赖退出 1，若按 fail-closed 处理，整个 agent 突然什么都不能写，而报错还藏在 hook 里。
34. **hook 参数走 stdin，绝不字符串替换** —— `command: "black {path}"` 里的 `{path}` 是**模型**给的值，拼进命令行等于让它有机会写 `a.txt; rm -rf /`，而这个命令拿的是用户的 shell 权限。改成 stdin JSON 后这个注入面直接消失。
35. **hook 配置放 `.agent/hooks.json`** —— 那里是受保护路径（agent 写不了）。"被 hook 的一方不能改 hook 配置"是选位置的主要理由，而不是顺手。
36. **`--jsonl` 与 `--json` 互斥，结论行同构** —— 一个说"最后给我一个对象"，一个说"边跑边给事件"；同时开会让 stdout 二义。两者的结论行都带 `type: "result"`，调用方写一个解析器就能吃两种输出。
37. **错误分类只回答"下一步做什么"** —— auth 换 key、rate_limit 等一会、bad_request 改参数或窗口、network 查网线、server 重试。不引入新的退出码（0–6 已用完），而是给 `--json` 加 `error_kind`：退出码回答"成没成"，分类回答"该改什么"。
38. **评测集用写死的剧本，不测模型** —— 真模型每个用例的措辞、甚至做法都在变（这次读了文件，下次凭记忆就答），断言只能写成"大概对了"，而那种评测集一旦红过一次，就没人再信它。剧本固定之后，红了一定是**代码**变了，这正是回归基线该有的性质。测模型是另一套东西，要 key、会漂移、不能进必过集合。
39. **每个用例一个全新工作区，stdin 必须关掉** —— 共用目录时上一轮的 `.agent/` 会让下一次"看起来像恢复"，同一份剧本跑出不同结果；不关 stdin 时审批门会卡在等输入，表现为超时而不是"被拒绝"。两个都是"偶发红"，最耗时间。
40. **评测器要能证明自己会报红** —— 一个永远绿的评测器比没有评测器更糟：它给的是虚假的安全感。所以 `tests/test_evals.py` 里有四条反面用例，故意把期望写错（退出码、文件内容、"不该存在"、事件缺失），要求断言引擎必须报红。
41. **连续对话不新建上下文机制，只重复 run** —— 底座已经有：`run()` 每轮都从事件重放 messages。REPL 只是"换个输入循环"，同一个 loop 对象连续 run。多造一层"会话管理器"只会多一处状态，而它是最容易前后不一致的地方。
42. **`_restored` 和 `session.resumed` 必须分开** —— 前者是"从磁盘接管了历史，还没在本进程跑过"，后者只是"事件列表非空"。REPL 里第二轮同样非空，用 `resumed` 判会每轮发一条 resume 事件、并把校准序列重放一遍——预算系数被同一批样本反复平滑，会渐渐偏向历史值。悬挂调用的检查则相反：**每轮都要做**，因为 Ctrl+C 也会在进程内留下"有请求没结果"的调用，不补就会让下一次请求带着不合法的 messages 出去。
43. **REPL 里 Ctrl+C 只断当前轮** —— 让它冒到 `main` 会被翻译成退出码 3，用户按一次 Ctrl+C 就丢掉整段对话和已经读进上下文的全部东西。代价是"中断后会话状态是 interrupted"，下一轮开头会被 `run()` 重新写成 running，语义上没有损失。
44. **`--repl` 与 `--json` / `--jsonl` 互斥** —— 机器模式要的是"一次进程一个结论"，常驻进程恰好相反：它会一直占着 stdout，调用方会等一个永远不来的结果。在入口处直接返回 2，比让它挂着好。
45. **子代理只读，且不给它 `task`** —— 只读让它碰不到磁盘，主循环不必为它再走一遍审批（人一次只能看一件事）；工具清单是白名单，只读三件套里没有 `task`，递归天然不存在。委派真正危险的地方不是"子代理做错"，而是"主 agent 把不该外包的判断外包了"。
46. **子代理用独立的内存会话，不用主会话** —— 这正是"不占主上下文"的实现方式：它的工具输出写在 `Session.memory()` 里，主会话只留一条 `subagent` 事件和一条 `tool_result`。复用主 session 的话，外包省下的 token 会原样回到窗口里，"外包"就只剩一个名字。
47. **子代理默认关闭（`--subagent`）** —— 它每次多花一整轮子对话的钱。默认开启的后果是"用户以为只是读个文件，账单上多了一次完整对话"。能力可以很强，但不能在用户不知情时花钱。
48. **`task` 串行执行** —— 它没有副作用，但会发起一整个子对话；并发两个只会一起撞限流。而且它要发 `subagent` 事件，而事件 seq 由主线程分配（见 `_execute` 的注释），线程池里写会撞号。
49. **子代理的结论要截断并且说出来** —— 它一次能吐 16KB 原文，不截等于把外包白做；截了不说，主 agent 会把半句话当完整结论用——那比"没拿到"更危险。
50. **假模型剧本支持 `{"main":…,"sub":…}` 两种形状** —— 一份线性剧本同时喂两个 agent，步骤会互相吃掉，表现是"模型乱答"，比一条明确报错难查十倍。真模型不需要这个形状（provider 无状态，共享一个实例即可）。
51. **MCP 走 stdio、一行一条 JSON** —— MCP 的 stdio 传输不是 LSP 的 `Content-Length` 格式，是换行分隔的 JSON-RPC。照这个实现，标准库几十行就够，不用引 SDK（NFR-01）。
52. **MCP 服务器失败 fail-open** —— 和 hooks 同一个理由：它是扩展能力，不是地基。起不来就告警并跳过，本地六件套照常干活。若按 fail-closed 处理，一个写错的 `mcp.json` 会让整个 agent 拒绝启动。
53. **外部工具名必须加 `mcp__<服务器>__<工具>` 前缀** —— 外部工具叫 `read_file` 完全可能。撞名的后果是「模型以为在读本地文件，实际调了远程服务」，这种错从日志上几乎看不出来，所以要在命名上就不可能发生。
54. **外部工具默认要审批，且按「可能有副作用」处理** —— 我们不知道 `mcp__fs__write` 会写什么、`mcp__net__fetch` 会连哪。policy 里它落到「未知工具 → ask」那条兜底，悬挂时也算副作用，并发时也串行。三处保守，同一个理由。
55. **MCP 响应按 id 匹配，不按「读下一条」** —— 服务器可以在任何时候发通知（日志、进度），也可能因为我们发了多个请求而乱序回复。按 id 找、跳过其它消息，是唯一稳的做法。
56. **MCP 读响应走「后台线程 + 队列超时」** —— 管道上的 `readline()` 加不了超时（Windows 的 select 只对 socket 有效），而「服务器卡住 → 主进程永远卡住」是最不该有无响应的一种。线程推进队列，主线程 `queue.get(timeout=)` 就有了超时。

---

## 五、已知边界与风险

| 风险 | 现状 | 什么时候必须解决 |
|---|---|---|
| 叫"边界"不叫"沙盒" | 路径边界 + 危险命令拦截 + 受保护路径，但仍有硬链接、环境变量读取、`run_shell` 的任意读等旁路；命中的命令照样能联网 | 开放网络抓取前 |
| 命令白名单是粗筛 | 只按动词/子命令放行，不解析参数语义；`python -m unittest` 仍会执行项目里的测试代码（`full-auto` 是用户自选的受控环境） | 换容器隔离之前 |
| 会话日志会变大 | 为支持逐字重放，`tool_result` 存了完整输出（单条可达 16KB），长任务日志几 MB | 明显变慢或占空间时（M7 的 artifact 思路可解） |
| 恢复不校验提示词版本 | 重放用当前 `SYSTEM_PROMPT`，改了它，旧会话的上下文语义会悄悄变 | 做评测/长期会话前 |
| 没有"永久批准" | 只有一次 / 本会话；`always` 要写配置文件，撞 FR-20（见决策 28），需要用户拍板 | 想跨会话免问时 |
| 用量是估算或"上一轮的真实值" | 没有 count_tokens 接口；首轮只能估（可能差 20-30%）。有 `usage` 之后报的是真实值，但那是**上一轮请求**的大小 | 需要精确账单/配额时 |
| 淘汰会让模型"忘记" | 被淘汰的工具输出只剩一句指针；保住最近一轮，更早的内容没了 | 长任务需要连贯回忆时（M7 artifact） |
| 压缩只在"同一份事件"下确定 | 恢复会重放校准序列，所以崩溃前后的决策一致；但如果两份会话的事件不同（比如中间手动改过 meta），结论自然不同 | 想给请求加前缀缓存时（要更强的确定性） |
| 压测只到 1MB | 假模型验证了 6×16KB 累积淘汰（窗口 20k）；真模型只在 17KB 文件上验证过分页续读 | 接真实大仓库前 |
| `max_steps` 最后一轮浪费 | 第 N 轮的工具照常执行，但模型看不到结果 | 可接受，属设计取舍 |
| 符号链接用例被跳过 | Windows 非管理员建不了软链 | 换 CI 或 Linux 环境时验证 |
| `--json` 下 argparse 报错仍是纯文本 | 参数拼错（如 `--mode readonly`）时 argparse 直接往 stderr 打 usage 并 `exit 2`，stdout 为空、没有 JSON | 想让调用方统一按 JSON 解析错误时（要接管 `parser.error`） |
| `--jsonl` 没有进度百分比 | 逐条事件能看，但没有"第几轮/还剩多少"的汇总视角；下游要自己聚合 | 想做进度条时 |
| JSON 里没有逐次调用的明细 | 只有计数（`tool_calls` / `model_calls`）；想知道"调了哪些工具、被拒几次"得读事件日志 | 做审计/可视化时 |
| hook 能做的事没有边界 | hook 拿的是用户的 shell 权限、在工作区里跑，能联网、能改任何文件；`match` 只决定"跑不跑"，不限制"能干什么" | 接不可信配置前（比如团队共享的 hooks） |
| hook 输出不回灌给模型 | 格式化改了哪几行、lint 说了什么，模型看不到；它可能下一轮又写出同样的格式问题 | 想让 hook 结果参与推理时（要走上下文预算，不能偷偷塞） |
| 打包未在本机验证 | `pip install -e .` 需要 setuptools 或联网下载构建依赖，沙箱里两者都没有；只验证了 pyproject 结构、版本单一来源、入口可导入 | 第一次在真机上 `pip install -e .` 时 |
| 评测集只覆盖离线路径 | 15 个用例全用**写死的剧本**跑假模型，测的是代码接得对不对，不测模型聪不聪明；真模型的漂移（换个说法、换个做法）不在基线里 | 想做「换了模型/提示词有没有变好」的对比时（要另一套在线评测，需 key、结果会漂） |
| headless 下 MCP 工具一律用不了 | 外部工具落到"未知工具 → 问人"，而非交互环境按拒绝处理。结果是 CI 里配了 MCP 也调不动 | 想让 MCP 进 CI 时（要给外部工具一个预授权机制，见待拍板） |
| MCP 只实现了 tools | resources / prompts / sampling 都没做；`sampling` 需要服务器反过来请求模型，主循环没有反向通道 | 遇到只提供 resources 的服务器时 |
| MCP 协议版本写死 | `initialize` 固定发 `2025-06-18`；服务器若只支持更老的版本，我们仍按这个版本的形状解析（tools 的形状一直没变，所以实际风险低） | 遇到严格校验版本的服务器时 |
| MCP 的 content 块只展开 text | 图片/资源块只留一行"（image 内容，未展开）"——塞进文本上下文既没意义也体积不可控 | 要支持多模态结果时 |
| 子代理是同步的 | 主 agent 调 `task` 时整轮阻塞，子代理跑 6 步它就一直等；没法并行派两路调研 | 需要并行调研时（要线程/异步，且要先解决"多个子对话共用限流"） |
| 子代理只看得到那一句话 | 它不知道主对话的上下文，所以 `prompt` 必须写全（找什么、要什么形式的结果）；写含糊了它只能猜 | 想让子代理"继承部分上下文"时（那要传一段摘要，等于又回到上下文预算） |
| 子代理的结论没有二次校验 | 主 agent 直接拿它当事实用；子代理读错文件、漏了分支，主 agent 不会知道 | 对准确性要求高的场景（要让主 agent 至少复核关键结论） |
| REPL 每轮全量重放事件 | 上下文连续靠 `replay_messages` 重演全部事件，长会话（几千条）每轮都要扫一遍，而且 `messages` 会一直长到触发淘汰 | 交互会话跑到几百轮时（要么加增量重放，要么靠 M7 的 artifact） |

---

## 六、下一步

第一梯队（核心闭环）已经做完：M0/M1/M2/M3 全部 100%。剩下的是扩展面与加固，**没有一件是"它现在不能干活"的阻塞项**。

**建议顺序：ACP server → M5 的跨平台冒烟（需要有机器）。**

1. **ACP server** —— 让别的编辑器/前端能把 guocoding 当后端用。它依赖的东西（会话、事件流、审批、JSON/JSONL）都已经有了，主要工作是协议映射。风险是「没有真实客户端就验不了」，所以做之前最好先确定一个能对接的宿主。
2. **M5 剩下的**：Linux/macOS 冒烟——需要一台真机，写代码替代不了。
3. **M4/M5 收尾之后**：拿真模型跑一遍 `evals` 里的场景（现在是写死剧本），看提示词和子代理的配合有没有明显问题。

1. **M4 的 MCP client** —— stdio JSON-RPC，把外部工具接进来。工作量最大，但它是"工具不再只有六个"的分水岭，也是 M4 最后一件大东西。
2. **M5 剩下的**：Linux/macOS 冒烟——需要一台真机，写代码替代不了。
3. **ACP server** —— 让别的编辑器/前端能把 guocoding 当后端用。它依赖的东西（会话、事件流、审批）都已经有了，主要工作是协议映射；没有真实客户端之前，做了也验不了。


**等待拍板的决策（未定，勿自行假设）**

- `always`（跨会话免问）要不要做，以及写在哪（撞 FR-20「agent 不得自我修改配置」）
- CI 里想要"预授权"该怎么做：`--allow` 白名单参数 / 配置文件 / 保持一律拒绝
- `--json` 下 argparse 报错要不要也包成 JSON（现在 stdout 为空、`exit 2`）
- hook 的输出要不要（以及怎么）回流给模型——直接塞进去会绕开上下文预算
- MCP 工具在 **headless/CI** 里怎么预授权：`mcp.json` 里按工具标 `"allow": true` / `--allow-mcp` 白名单 / 继续一律拒绝（现在是一律拒绝，等于 CI 里 MCP 不可用）
- ACP 要对接哪个宿主——没有真实客户端，写了也只能靠自测
- ~~headless 遇审批~~ → 已定：非交互一律拒绝、退出码 4（fail-closed，和"没人能按 y"一致）
- ~~plan 批准后默认切哪个模式~~ → 已定：沿用启动时的 `--mode`，不额外放权（决策 14）
- ~~审批粒度~~ → 已定：两档（一次 / 本会话），`always` 不做（决策 28、29）

---

## 七、怎么跑

```bash
# 离线：读文件闭环（2 步）
.venv/Scripts/python.exe -m guocoding --fake fixtures/basic.json "读一下 fixtures/demo/a.txt"

# 离线：写 → 改 → 读（4 步，会生成 fixtures/demo/c.txt）
.venv/Scripts/python.exe -m guocoding --fake fixtures/edit.json "把 beta 改成 gamma"

# 离线：审批被拒 → 模型改走只读
printf 'n\n' | .venv/Scripts/python.exe -m guocoding --fake fixtures/approval.json "建个 d.txt"

# 测试（含 15 个端到端评测用例）
.venv/Scripts/python.exe -m unittest discover -s tests

# 交互模式：连续对话，随时切权限（Ctrl+D 或 /exit 退出）
python -m guocoding --repl
python -m guocoding --repl --resume last          # 接着上次的会话继续聊
# 进去之后：/mode read-only   /plan on   /status   /help   /exit
# 计划模式下模型交出计划后，会当场问"批准吗"；批了在同一会话里接着执行

# 只读子代理：把调研外包出去，读过的原文不进主上下文（默认关闭，多花一轮对话）
python -m guocoding --subagent "在 src 里找出所有读环境变量的地方，给路径和行号"
# 离线演示：剧本要写成两个 agent 各一份
#   {"main": [ {"tool_calls":[{"name":"task","arguments":{"prompt":"..."}}]}, {"text":"..."} ],
#    "sub":  [ {"tool_calls":[{"name":"read_file","arguments":{"path":"a.txt"}}]}, {"text":"结论：..."} ]}

# MCP：外部工具写在 .agent/mcp.json（agent 自己改不了这里）
#   {"servers": {"fs": {"command": "npx -y @modelcontextprotocol/server-filesystem ."}}}
python -m guocoding "用 mcp__fs__read_file 读一下 README.md"     # 启动会打 "MCP：N 个工具"
python -m guocoding --no-mcp "..."                             # 本次不连任何服务器

# 评测集：改完行为之后跑一遍，看有没有把别的地方改坏
python -m evals.run                    # 15 个用例，约 6 秒
python -m evals.run --filter edit      # 只跑名字含 edit 的
python -m evals.run --keep --verbose   # 失败时保留临时工作区并贴出 stdout/stderr
python -m evals.run --list             # 只列用例和它在防什么

# 会话：列表 / 恢复（恢复时可以只带新指令，不带就接着上次的上下文继续）
.venv/Scripts/python.exe -m guocoding --sessions
.venv/Scripts/python.exe -m guocoding --resume last "接着刚才的结论，再说一句"

# 恢复时若上次有副作用操作结果未知，会先问一句；管道里没人答就放弃（exit=4）
python -m guocoding --resume <id> < /dev/null

# 真实模型（需 .env 填 DEEPSEEK_API_KEY）
.venv/Scripts/python.exe -m guocoding "读一下 fixtures/demo/a.txt，一句话回答"

# 权限模式：只读 / 逐次问（默认）/ 自动改文件 / 白名单命令自动跑
python -m guocoding --mode read-only "这个项目是干什么的"
python -m guocoding --mode auto-edit "把 a.txt 里的 42 改成 43"
python -m guocoding --mode full-auto "跑一下测试"

# 计划模式：只读，先交计划；批准后在同一个会话里继续执行
python -m guocoding --plan --mode auto-edit "给 a.txt 加个标题"
# 管道里没人批 → 只输出计划，不动文件（exit=0）
python -m guocoding --plan "给 a.txt 加个标题" < /dev/null

# 上下文：每轮事件里都有 "上下文 12.3k/120.0k（10%）"；跑完有一行用量总账
# 调小窗口能看到淘汰与终止（9000 是能用淘汰演示的最小值）
DEEPSEEK_CONTEXT_WINDOW=9000 python -m guocoding "把 big.txt 读两遍"    # 会打印"上下文淘汰"
DEEPSEEK_CONTEXT_WINDOW=2000 python -m guocoding "..."                  # 装不下 → exit=6

# 给脚本调：stdout 只有一个 JSON，提示与告警全在 stderr
python -m guocoding --json "读一下 a.txt" | python -c "import json,sys; d=json.load(sys.stdin); print(d['ok'], d['final_text'])"
python -m guocoding --sessions --json                    # 会话列表也是 JSON
# 只看成败：退出码已表意（0 成功 / 4 有动作被拒 / 5 步数用尽 / 6 装不下）

# 分页读：看到 "[第 A-B 行；继续读用 offset=B+1]" 就按它往下读
python -m guocoding "app.log 一共多少行？需要就分段读"

# 流式：每行一个事件，最后一行 type=result（长任务在 CI 里不再黑屏）
python -m guocoding --jsonl "重构一下 utils.py" | while read -r line; do echo "$line" | head -c 120; echo; done

# hooks：放在 .agent/hooks.json（agent 自己写不了这里）
cat > .agent/hooks.json <<'JSON'
{"post_tool_use": [{"match": "write_file", "command": "python -m compileall -q .", "timeout": 20}]}
JSON
python -m guocoding --mode auto-edit "改点东西"     # 启动会打 "hooks：1 条"

# 安装（需要联网取 setuptools；或 python -m guocoding 直接用）
pip install -e . && guocoding --version
```

配置项（`.env`）：`DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` / `DEEPSEEK_MODEL`。
项目配置：`.agent/hooks.json`（可选，见 `hooks.py` 的模块注释）。
环境变量：`DEEPSEEK_CONTEXT_WINDOW`（默认 128000；预留输出 = min(8000, 窗口/4)；到 70% 开始淘汰）。

---

## 八、变更日志

新记录加在顶部，格式：日期 — 做了什么 — 影响哪些文件 — 验证结果。

### 2026-12-06（第十五批）M4：MCP client

- 新增 `guocoding/mcp.py`（约 460 行）：`McpClient`（起进程 / 握手 / 后台读线程 / 按 id 匹配 / 超时）、`McpTool`（`full_name` / `spec` / `__call__`）、`McpRegistry`（连接 + 统一关闭）、`load_config` / `load_mcp`、`ServerConfig`、`McpError`。
- `loop.py`：新增 `_is_serial()`（`SERIAL_TOOLS` ∪ `mcp__` 前缀）；`_execute` 两处判断改用它；`_has_side_effect` 对 `mcp__` 返回 True。
- `__main__.py`：`--no-mcp`；加载 `.agent/mcp.json`（fail-open，失败打 stderr）；工具合并进同一张表；`finally` 里 `mcp_registry.close()`（提前 return 的路径也要关子进程）。
- `evals/`：新增 `mcp_tool_registered`（真子进程 + 真配置，走完「配置 → 注册 → 策略拒绝」）。
- 新增 `tests/test_mcp.py`（23 例）：握手与列表、调用、`isError`、未知工具、**超时不挂起**、配置解析（字符串/数组命令、env、timeout、坏条目只告警）、服务器起不来/启动即退出（都只告警）、前缀命名、spec 形状、串行与副作用判定、策略（ask 下 ASK / read-only 与 plan 下 DENY）、主循环端到端调用、无审批时远程写被拒、`--no-mcp` 真的不起进程（用标记文件验证）。
- 测试 256 → **279**；评测集 16 → **17**（全过，约 7.5s）。
- 手工验证：`--subagent --fake` 与 `--no-mcp` 都跑通；本地 6 工具行为未变。

### 2026-12-06（第十四批）M4：只读子代理

- 新增 `guocoding/subagent.py`（约 170 行）：`Subagent`、`SUBAGENT_PROMPT`、`DEFAULT_MAX_STEPS=6`、`OUTPUT_CAP_CHARS=8000`。
- `tools.py`：新增 `TASK_SPEC`（可选工具，不放进 `TOOL_SPECS`）；`SERIAL_TOOLS` 加 `task`（子对话要串行，且事件 seq 只能主线程分配）。
- `loop.py`：`system_prompt=` 参数（子代理的提示词和主 agent 完全不同）；`subagent=` 参数（注册 `task` 到副本 dict，不污染模块级 `TOOLS`）；`_run_subagent()` 发 `subagent` 事件；`_required` 改从 `self.tool_specs` 生成（否则 `task` 的必填参数不校验）；`_has_side_effect` 对 `task` 返回 False。
- `policy.py`：`SUBAGENT_TOOLS={"task"}`；plan / read-only 模式放行；返回 `ALLOW` + 风险 `low`（它碰不到磁盘，唯一代价是 token）。
- `__main__.py`：`build_provider` → `build_providers()`（返回主 + 子两个）；`--subagent`；假模型剧本支持 `{"main":...,"sub":...}`，开了子代理却给纯数组时直接报 ConfigError。
- `evals/`：`Case.script` 支持两种形状；`EventCheck.content_lacks`（断言"原文没漏进主上下文"）；新增用例 `subagent_offload`。
- 新增 `tests/test_subagent.py`（14 例）：只读白名单、硬要写会被"未知工具"挡住、提示词独立、**上下文隔离**（400 行文件 → 主上下文最长消息 < 文件本身）、不开 `--subagent` 就没有 task、必填校验、策略放行、悬挂不算副作用、步数用尽/网络错误收敛成结果、结论截断并标注、空 prompt、CLI 双剧本报错。
- 测试 242 → **256**；评测集 15 → **16**（全过，约 7.1s）。
- 手工验证：`--subagent --fake` 双剧本跑通，事件流 `approval(task) → subagent → tool_result`，主 agent 那一步的 `tool_result` 只有 56 字符，子代理读的整个文件没有回流。

### 2026-12-06（第十三批）M5 主体：常驻 REPL + 会话内切模式

- 新增 `guocoding/repl.py`（约 290 行）：`Repl`（`/run` `_turn` `_run_once` `_offer_plan` `_command` `_set_mode` `_set_plan` `_status` `_prompt` `_banner`）、`run_repl()`、`HELP`。
- **连续对话**：同一个 `TurnLoop` 反复 `run()`，上下文靠 `replay_messages` 每轮重放——不引入新的上下文机制。
- **`/mode`**：切 `loop.mode` 并立刻 `session.update_meta(mode=...)`（进程被杀的瞬间也不丢）；提示符变成 `guocoding[read-only]>`，把"现在是什么权限"放在光标左边。
- **`/plan`**：`set_plan_mode()` 开关并落事件；计划模式下交出计划后展示全文问批准，批了在**同一会话**里接着跑。
- **Ctrl+C 只断当轮**：REPL 自己接住 `KeyboardInterrupt`，记 `interrupted` 后回到提示符；不改会造成"按一次 Ctrl+C 丢掉整段对话"。
- **`--repl`**：新开关；与 `--json/--jsonl` 互斥（返回 2）；允许不带指令；可以带一句首问。
- **修掉一个真的 bug**：`run()` 原来用 `session.resumed`（事件非空）判断恢复，REPL 里于是每轮都发 `resume` 事件 + 重放预算校准序列。改成 `TurnLoop._restored`（构造时快照 `session.resumed`，首次 run 后置 False）；悬挂调用的检查则改为**每轮都做**（Ctrl+C 也会在进程内留下悬挂）。
- 新增 `tests/test_repl.py`（15 例）：第二轮能看到第一轮 tool 输出、`/mode` 真改策略（断言文件未变 + 事件 reason 含 read-only）、`/plan` 批准后续跑且能看到原计划、拒绝批准不关计划模式、未知命令不退出、未知模式不改状态、Ctrl+C 存活、EOF 干净退出、空行忽略、`resume` 只发一次、CLI 冲突返回 2。
- 测试 227 → **242**；评测集仍 15/15（改动碰了 `loop.run` 的 RESUME 段）。
- 手工验证：`--repl` 连续两轮（第二轮 token 从 2,374 涨到 3,589，说明历史确实在）；`/mode auto-edit` 后写文件成功且审批事件为 allow；`--repl --resume last` 恢复 6 条历史后直接答出"secret = 7"、没有重读文件。

### 2026-12-06（第十二批）M5 起步：端到端评测集

- 新增 `evals/`（约 907 行）：`cases.py`（15 个用例的数据 + `Case`/`Expect`/`EventCheck`）、`run.py`（执行器 + 断言引擎 + 两种报告）。
- **驱动方式**：真 `python -m guocoding --fake <剧本>` 子进程，每个用例一个 `mkdtemp` 工作区，`stdin=DEVNULL`（审批必然拒绝）、清空 `DEEPSEEK_*`（防止误用真 key）、`PYTHONPATH` 指向仓库根。
- **15 个用例**：read_answer / edit_one_line / create_file / ask_denied_no_write / read_only_denies / protected_env / escape_workspace / plan_only / bad_tool_then_fix / max_steps / context_overflow / json_contract / jsonl_contract / resume_dangling_declined / hooks_ran。
- **断言维度**：退出码、文件最终内容（含"必须不存在"）、工作区外的泄漏、stdout 片段、事件流（类型/计数上下限/decision/ok/error/reason）、`--json` 与 `--jsonl` 的输出形状与顶层字段、`meta.status`。
- 新增 `tests/test_evals.py`（7 例）：全量用例必须通过、用例名唯一、**四条反面自检**（期望写错退出码/文件内容/"不该存在"/事件时必须报红）、两次运行工作区互不相同。
- 测试 220 → **227**；`python -m evals.run` → 15 通过 / 0 失败，约 6.3s。
- 写用例时被自己的断言抓住两次：`plan_only` 原来断言"有 plan_mode 事件"（实际只在**批准关闭**计划模式时才发），`resume_dangling_declined` 原来断言"没有 model_reply"（历史事件里本来就有一条，恢复时只重放不新增）。两处都是断言写错、代码是对的——正好说明这套断言够细。

### 2026-12-06（第十一批）M4/M3/M1/M5 四线并进：JSONL + hooks + 确定性 + 审批粒度 + 打包

- **`--jsonl`**：`Emitter` 三档（human/json/jsonl）；`TurnLoop(on_event=)` 每产生一条事件就回调；`Emitter.events()` 认得"已经实时吐过"不重复打；结论行 `type=result` 与 `--json` 同构；`--json` 与 `--jsonl` 互斥。`--jsonl | head` 断管道时吞 OSError 并摘回调。
- **hooks**（新增 `hooks.py`，约 200 行）：`pre_tool_use` / `post_tool_use`，`.agent/hooks.json`，按工具名或 `*` 匹配；调用信息走 **stdin JSON**（无字符串替换）；超时杀进程树；**失败 fail-open**；输出截 2KB；hook 记录在主线程统一发事件（`Session.write` 用 `len(events)+1` 分配 seq，多线程会撞号）。`--hooks` / `--no-hooks`；`tools._kill_tree` → `kill_tree`（复用）。
- **确定性压缩**：`cost()`（已校准）与 `raw_cost()`（未校准）分开；`snapshot` 增 `raw_tokens`；`ContextBudget.warm_up(events)` 在 resume 时重放校准序列；`record` 的分母改成 `last_raw`（**修掉一个既有 bug**：之前拿已校准的 `last_request` 当分母，系数自我抵消）。
- **审批粒度**：`policy.grant_key()`（写文件 → `write`；命令 → `shell:<动词>`；dangerous/fatal → None）；`TurnLoop.grants`（内存，不写 meta、不跨 resume）；`_normalize()` 接受 bool 或 `once/session/deny`；审批事件增 `scope`；`ask_user` 给出 `[y/ a=本会话同类/N]`，危险命令不提供 `a`。
- **打包与错误分类**：`pyproject.toml`（零依赖、entry point、`dynamic` 版本）、`--version`、`README.md`；`ProviderError(kind)` + `_kind_for_status` + `_hint_for_status`；`_fail(..., kind=)` 让 `--json` 输出 `error_kind`。
- **测试 180 → 220**：`test_output` +6（JSONL）、`test_hooks` 新增 16、`test_context` +5（确定性）、`test_loop` +7（授权粒度和 warm_up 接线）、`test_cli` +4（三态审批、打包）、`test_store` 等顺带调整。
- **手工验证**：`--jsonl` 11 行全合法且末行为 `result`、人话在 stderr；hooks 两条都跑、坏 hook 退出 1 时 `b.txt` 仍然写成；`DEEPSEEK_BASE_URL=http://127.0.0.1:9` → `error_kind=network`、`exit=1`；`python -m guocoding --version` → `guocoding 0.1.0`。
- 未验证：`pip install -e .`（沙箱无 setuptools 也连不上 PyPI），只验证了 pyproject 结构与入口可导入。

### 2026-12-06（第十批）M4 起步：headless JSON 输出
- 新增 `guocoding/output.py`：`Emitter`（`info`/`events`/`answer`/`warn`/`finish`）、`result_payload()`、`print_events()`、`short_tokens()`（后两个从 `__main__` 迁入）。
- `__main__.py`：`--json`；`ConfigError`（缺 key 从 `SystemExit(2)` 改成可捕获，好让 JSON 也带原因）；`_fail()` 统一六条失败出口；`drive()` 返回 `(结果, 退出码, 原因)` 三元组、不再自己打印；`print_sessions(json_mode=)`；三个审批函数改用 `_ask()`，提示全部走 stderr。
- `context.py`：新增 `any_estimated` 与 `snapshot()["spent_estimated"]`——累计数的"估/真"标记不能只看最后一轮。
- 测试 160 → **180**：新增 `tests/test_output.py`（18 例：Emitter 三档行为、payload 字段语义、端到端 stdout 只有一行 JSON、审批提示不污染、缺 key、用法错误、`--sessions --json`、计划未批/已批）；`test_context` +2（累计估算标记）。
- 手工验证：成功 / 策略硬拒 / 会问人的审批 / 缺 key / 用法错误 / `--sessions --json` / 计划未批 七条路径的 stdout 都是**单行合法 JSON**；真模型 `--json` 给出 `estimated=false`、`prompt_tokens=2348`、`provider=deepseek-flash`；人类模式输出与改造前逐字一致。

### 2026-12-06（第九批）M3 主体：上下文预算（估算 → 淘汰 → 终止 → 分页）
- 新增 `guocoding/context.py`（`estimate_tokens()`、`parse_window()`、`ContextBudget`、`compact()`、`_tail_start()`、`_tool_summaries()`）。
- `loop.py`：`budget` 参数；每轮开头 `fit()`（超 70% 淘汰最旧的工具输出）；`context_compacted` 事件；`reason=context_overflow`；`model_reply` 带 `context` 读数；`RunResult.context`。
- `tools.py`：`read_file` 加 `offset/limit` 分页（行号 1 起始、尾注给下一段 offset、单行超限退化按字节切）；`READ_FILE_SPEC` 补参数说明。
- `__main__.py`：退出码 6（`context_overflow`）、`_short_tokens()`、启动打窗口/可用输入/淘汰线、`model_reply` 行带用量、跑完打总账。
- 测试 142 → **160**：新增 `tests/test_context.py`（24 例）、`test_tools` 分页 6 例、`test_loop` 集成 3 例、`test_cli` 退出码 2 例；顺手修掉 `ModeGateTestCase` 继承 `LoopTestCase` 导致父类用例重跑、测试总数虚高的问题（抽出 `WorkspaceCase` 只放夹具）。
- 手工验证：窗口 9000 → 一次淘汰（85.7% → 淘汰最旧 → 5.9k）；窗口 2000 → `exit=6`；1MB 文件读 6 次（窗口 20000）→ 淘汰 15 次腾出 24724 token、不 400、`exit=0`，且事件日志里 6 条 `tool_result` 原文完整；真模型 `app.log`（500 行）→ 首次截断 → 按标注 `offset=475` 续读 → 正确给出首末行，用量 20316 token。
- **手工演示抓到两个 bug**：① 窗口 9000 配默认 8000 预留 → 可用输入只剩 1000，连系统提示都装不下，每次运行都判"已装满"（改为预留按窗口 1/4 封顶）；② 单行超 16KB 的文件按行读会一行都返回不了（改为退化成按字节切并说明"后半段读不到"）；另外标注里一度写"整行 N 字节"，但那个数字只是 `readline(n)` 限长后的长度，等于撒谎（删掉）。

### 2026-12-05（第八批）M1 尾巴：模式随会话恢复 + 悬挂确认按命令分级
- `store.py`：新增 `Session.update_meta(**fields)`（原子写；纯内存会话只改内存不落盘）。
- `loop.py`：`run()` 开始时把 `status/mode/plan_mode` 一次性写进 meta；`set_plan_mode()` 同步写 meta；新增 `_has_side_effect()`，悬挂确认改用"命令内容"判副作用。
- `__main__.py`：`--mode` 默认值改 `None`、新增 `--no-plan`、新增 `resolve_policy()`（命令行 > 会话记录 > 默认）；启动行在沿用会话时标注"（沿用会话）"。
- 新增测试 13 例：`test_store` +3（meta 落盘/时间戳/内存会话）、`test_loop` +2（策略入 meta、批准后持久化）、`test_crash` +2（`git status` 悬挂不问、`make` 仍问）、`test_cli` +6（优先级五例 + resume 继承端到端）。
- 测试 129 → **142**。手工验证：`--mode read-only` 跑一次 → `--resume` 不带 `--mode` → 打印"权限模式：read-only（沿用会话）"，审批事件里 `mode=read-only`，`meta.mode=read-only`。

### 2026-12-05（第七批）M1 收口：四档模式 + 危险命令 + 计划模式
- 新增 `guocoding/policy.py`（`Decision`、`MODES`、`classify_command()`、`is_safe_command()`、`decide()`、`_protected_reason()`）。
- `loop.py`：`mode`/`plan_mode` 参数、`set_plan_mode()`、`_approve()` → `_gate()`（deny 不问人、ask 才问、放行也落事件）、`Block`（带 `counts`，计划模式拒绝不计 denials）、`RunResult.plan_mode`。
- `__main__.py`：`--mode`、`--plan`、`confirm_plan()`（展示计划全文再问），把单次 run 抽成 `drive()`，支持"批准 → 同一会话再跑一次"；启动先打模式；`print_events` 增 `plan_mode` 分支与审批理由。
- `tools.py`：`_resolve` → `resolve_path`、`_split_command` → `split_command`（policy 复用，避免第二份路径/切分实现）。
- 新增 `tests/test_policy.py`（22 例）；`test_loop.py` +7（模式矩阵、计划模式批准后继续）；`test_cli.py` +6（`confirm_plan`、`--plan` 端到端两条路径、非法 `--mode`）。
- 测试 78 → **129**。真模型验证：`--plan` 下读 a.txt → edit_file 被策略拒绝 → 模型直接转成计划，文件未改动，`exit=0`。

### 2026-12-05（第六批）M2 收口：硬杀验证 + 悬挂确认
- `loop.py`：新增 `DanglingConfirmer` / `_allow_dangling`（默认放行）与 `dangling_confirmer` 参数；`run()` 在补"结果未知"前先确认，拒绝则记 `resume_declined`、`done`、状态 `interrupted`，且一次模型都不调。
- `__main__.py`：新增 `confirm_dangling()`（非 TTY 放弃）、`resume_declined` 事件打印、退出码 4。
- 新增 `tests/test_crash.py`（5 例）：两个真子进程用例（TerminateProcess 硬杀），验证「已 flush 的事件全部可解析、seq 连续」与「杀在工具执行中间留下悬挂调用 + 状态停在 running」。
- 测试 70 → 78。手工验证：非交互恢复含 `rm -rf build` 的悬挂会话 → 放弃、`exit=4`、`meta.status=interrupted`；只读悬挂恢复不询问、正常完成 `exit=0`。

### 2026-12-05（第五批）M2 持久化与恢复
- 新增 `guocoding/store.py`：`Session`（新建/加载/写入/列出）、`dangling_calls()`、`replay_messages()`。
- 会话落在 `<工作区>/.agent/sessions/<id>/`，`events.jsonl` 每条 `flush`，`meta.json` 原子写；`.gitignore` 加 `.agent/`。
- `loop.py`：`run(user_input=None)` 支持恢复；新增 RESUME 段与 `_settle_dangling()`；`_emit` 改为写 Session；`tool_result` 事件增 `content`（重放必需）。
- `__main__.py`：`--sessions`、`--resume <id|last>`、只打印本次新增事件、中断/失败时标记状态。
- 测试 56 → 70。真模型验证：恢复后追问"第二行是什么"直接答 42，未重读文件，未触发 400。

### 2026-12-05（第四批）双文档
- 新增 `STEPLOG.md`：按步骤记录目的、改动、理由、验证、遗留，含被否决的方案与代价。
- 本文件顶部改为双文档说明；第九节更新规则增加"同步 STEPLOG"一条。
- 修正 `loop.py` 模块 docstring 里过期的"没有权限门和审批门"（审批已实现）。

### 2026-12-05（第三批）六工具齐 + 退出码
- `tools.py` 增 `run_shell`（shell=False、argv 自切、cwd 锁定、超时杀进程树）、`list_files`、`search_text`。
- `WRITE_TOOLS` → `SERIAL_TOOLS`（写 + 改 + shell 同类：有副作用、要串行、要审批）。
- `RunResult` 增 `reason` / `denials`；CLI 增 `exit_code_for()`，退出码与文档 9.1 对齐。
- 测试 34 → 56。真模型一次并发 `list_files + search_text` 跑通。

### 2026-12-05（第二批）会话级审批
- `loop.py` 增 `Approver`、`_deny_all`（默认拒绝）、`_approve()`，派发前加 APPROVE 阶段。
- 拒绝语义：整批不执行，每个调用回 `未获批准`，模型自己换做法（用户选了"继续"而非"终止"）。
- `__main__.py` 增 `ask_user()`，非 TTY 自动拒绝。
- 测试 27 → 34。

### 2026-12-05（第一批）写工具 + 路径边界 + 两阶段派发
- `tools.py` 重写：`_resolve`、`write_file`、`edit_file`、`_atomic_write`。
- `loop.py` 增 `workspace` 与必填参数校验；`run()` 改为 VALIDATE → 整批拒绝 / 只读并行 + 写串行 → OBSERVE。
- 测试 8 → 27（1 跳过）。

### 2026-12-04 M0 骨架
- 建立 `guocoding/`：`loop.py`（状态机）、`providers.py`（Fake + DeepSeek）、`tools.py`（`read_file`）、`env.py`、`__main__.py`。
- 模型从 `deepseek-chat`（已于 2026-07-24 停用）切到 `deepseek-flash`，请求体加 `thinking: disabled`。
- 8 个测试；真实 DeepSeek 跑通读文件闭环。

### 2026-12-03 需求与资料整理
- 参考项目收进 `references/`，caveman / context-mode 移入 `references/_excluded/` 并整体降级出首版。
- 需求文档修订到 v0.3：FR-24~FR-29 降 P2，新增 FR-49 兜住首版上下文预算。

---

## 九、更新本文件的规则

每次交付后，按这个顺序改，别漏：

1. **第一节快照**：代码行数、测试数、工具数、一句话状态。
2. **第二节里程碑**：改百分比，并在说明里写清"缺什么"——只写百分比不算更新。
3. **第三节能力表**：新能力加一行，带文件与行号（行号变了就顺手修）。
4. **第五节风险**：新踩到的坑加一行；解决掉的删掉或标"已解决"。
5. **第六节下一步**：把做完的删掉，把新冒出的决策写进去。
6. **第八节变更日志**：顶部加一条，写清改了什么文件、测试从多少到多少。
7. **同步 `STEPLOG.md`**：加一节步骤实录，按"为什么现在做 / 改了什么 / 为什么这么做 / 怎么验证 / 留了什么"五段写。只记结论不记理由，等于没记。

行号会随改动漂移，**发现对不上就修**，别让文档变成过期地图。

---
