# GuoCoding 开发实录

> 记录**每一步做了什么、为什么这么做**。和 `PROGRESS.md` 分工：
> `PROGRESS.md` 看"到哪了"（快照、里程碑、风险），本文件看"为什么是这样"（决策、被否决的方案、代价）。
>
> 每完成一步，两份都要更新。本文件按步骤追加，**不改写历史**——当时的判断错了也留着，
> 后面用"修正"标注，这样才看得出思路是怎么演化的。
>
> 最近更新：2026-12-06

---

## 写作约定

每一步固定五段，缺一段就等于没记：

| 段落 | 要回答的问题 | 反例 |
|---|---|---|
| **为什么现在做** | 不做这一步，后面哪件事会卡住或返工 | "为了完善功能" |
| **改了什么** | 具体文件 + 函数/行号 + 关键代码形态 | "优化了工具层" |
| **为什么这么做** | 备选方案是什么、为什么否掉、代价是什么 | 只写"这样更好" |
| **怎么验证的** | 跑的命令 + 实际结果 | "已测试" |
| **留了什么** | 明知没做、或做了但有边界的地方 | 什么都不写 |

行号会漂移，发现对不上就修；但**结论和理由不要跟着改**，除非判断真的变了。

---

## 步骤 0 · 范围收缩与需求定版（2026-12-03）

### 为什么现在做

写代码之前必须定"参考谁、不参考谁"。否则每一个设计决定（要不要做压缩、要不要留 artifact 接口）都要重新吵一遍，而这类争论在写完代码之后再发生，代价是返工。

### 改了什么

- 根目录重组：`references/`（5 个参考项目）+ `references/_excluded/`（caveman、context-mode）+ `docs/`（3 份文档）。
- `docs/coding-agent-requirements.md` v0.2 → v0.3：新增 2.4「已移出参考范围」，FR-24~FR-28 降为 P2（M7），FR-29 降 P1，新增 FR-49（上下文预算与截断，P0）兜住首版。
- 6.4 重写为"统计 → 淘汰 → 截断 → `context_overflow` 终止"，6.8 整节标 P2；相关章节、里程碑、AC、附录、配置示例同步。

### 为什么这么做

- **caveman / context-mode 不只是"范围外"，还是合规问题**：两者都不实现 agent 循环，是挂在宿主上的优化外挂；其中 context-mode 是 ELv2（source-available），参照其实现与 NFR-08「不复制 source-available 代码」直接冲突。
- **选"连功能一起降级"，不是"只删归属"**：只删出处却保留 P0 需求，会留下一条"没有参考实现、也没人验证过"的验收项，比不做更糟。降级 + 用 FR-49 兜底，是让首版范围自洽。
- **编号续在 FR-49 而不是重排**：全文几十处跨引用指向 FR-24~FR-29，重排会制造一批隐蔽的错误引用。

### 怎么验证的

`grep -i "caveman|context-mode"` 在正文已无残留（只在 2.4 和 13.3 存档说明里出现）；13.3 的路径改为真实目录；目录树 `find` 校验无文件丢失。

### 留了什么

三个 P0 决策没定，一直悬到实现阶段：会话存储作用域、审批记录字段、`always` 写哪个配置文件。

---

## 步骤 1 · M0.1 最小闭环：假模型 + 状态机 + 一个工具（2026-12-04）

### 为什么现在做

状态机和 `ToolResult` 协议是全系统的承重墙——六个工具只是往插槽里插。先写六个工具，等于先做六份后面要返工的活。

### 改了什么

```
guocoding/loop.py       TurnLoop.run()：CALL_MODEL → PARSE → DISPATCH → OBSERVE
guocoding/providers.py  ModelReply / ToolCall / Provider + FakeProvider + DeepSeekProvider
guocoding/tools.py      ToolResult + read_file（16KB 上限）
guocoding/env.py        自写 .env 解析（不引 python-dotenv）
guocoding/__main__.py   CLI：prompt / --fake / --max-steps
fixtures/basic.json     离线剧本；tests/ 8 例
```

### 为什么这么做

- **只放 `read_file`**：闭环通不通与工具数量无关。一个工具就能暴露状态机的全部问题（消息顺序、`tool_call_id` 配对、终止判断）。
- **先假模型**：真模型的流式 chunk、重试、usage 计数会把状态机的 bug 掩盖成"偶发"。
- **判结束看 `tool_calls` 不看 `text`**：模型常"说一句顺带调工具"，`text` 也可能是空——第一次真跑的输出就是 `（无文本）｜工具：read_file`。用 `text` 判结束会在第一步就误判完成。
- **工具结果 JSON 化回灌**：模型要同时看到 `ok` / `truncated` / `error`；只回裸文本，它会把"被截断的前 16KB"当成全文。
- **`max_steps` 只防跑飞**：它管住"最多问几次"，不管"每次多贵"和"一轮发几个调用"——这个边界后来反复被提起。

### 怎么验证的

`--fake fixtures/basic.json` 输出六行事件：`user_message → model_reply → tool_call → tool_result → model_reply → done`，与 `run()` 里六次 `_emit` 一一对应；8 个测试通过。

### 留了什么

串行派发、零路径校验（`read_file` 能读工作区外任何文件，代码里用 `shortcut:` 标了位置）、事件只在内存。

---

## 步骤 2 · 模型切到 deepseek-flash，并关掉思考模式（2026-12-04）

### 为什么现在做

用户要求把模型名改成 `deepseek-flash`。但它不是改个字符串——它同时带来三个参数行为变化，其中一个会让工具循环在第二轮直接 400。

### 改了什么

- `providers.py`：`DEFAULT_MODEL = "deepseek-flash"`；请求体加 `"thinking": {"type": "disabled"}`，保留 `temperature: 0`。
- `.env` / `.env.example` 同步（用户的 key 没动）；PRD 8.3 的 `anthropic / claude-sonnet-5-5` 改成与实现一致的示例。
- 测试断言改 `deepseek-flash` + `thinking == disabled`。

### 为什么这么做

- **`deepseek-chat` 已于 2026-07-24 停用**，模型列表里没有它了。所以不是二选一，是必须换。
- **思考模式默认开启，且 `temperature` 在思考模式下静默失效**——不报错，只是不生效。agent 最需要的可复现性就这样没了。
- **带 `tools` 的请求必须回传历史每一轮的 `reasoning_content`，否则 400**。我们是工具循环，第二轮就会触发；而 `ModelReply` 结构里没地方存它。
- 两个方案：补 `reasoning_content` 回传，或关思考。**选了关思考**，因为 M0 的目标是验证循环结构，思考会同时增加延迟、token 和一处必须严格回传的隐藏约束。代价是失去"先想再答"。

### 怎么验证的

8 个测试通过；用真实 key 跑一次读文件任务，2 步收口、无 400，输出"两行：hello guocoding / 42"。

### 留了什么

想开启思考时，必须同时改 loop：把 `reasoning_content` 存进 assistant 消息并每轮带回，否则必然 400。这条已写进代码注释。

---

## 步骤 3 · 写工具 + 路径边界 + 两阶段派发（2026-12-05）

### 为什么现在做

只读的 agent 没有实用价值。但**写工具不能单独上线**：`read_file` 越界最多看到不该看的内容，`write_file` 越界可以直接写 `C:\Windows`。所以"能改"和"改的范围"必须同批交付。

### 改了什么

- `tools.py`：`_resolve(path, root)`、`write_file`、`edit_file`、`_atomic_write`；`EDIT_CAP_BYTES = 2MB`。
- `loop.py`：`TurnLoop` 增 `workspace`（默认 cwd）；`_required` 从 `TOOL_SPECS` 反推必填参数；`run()` 插入 VALIDATE；`_dispatch` 改收 `ToolCall` 并注入 `root`。
- `_execute()`：只读并行（`ThreadPoolExecutor`，最多 4 线程）、串行工具按序执行、结果按原顺序回填数组。
- `fixtures/edit.json` 演示 write → edit → read；测试 8 → 27。

### 为什么这么做

- **`root` 由循环注入，不做模块级全局**：全局变量在测试并行时互相污染；更要紧的是，模型若能在参数里指定 `root`，边界就形同虚设——它真塞一个进来会撞 `TypeError`，正好变成失败结果。
- **`_resolve` 返回 `ToolResult` 而不是抛异常**：调用方一行 `isinstance` 就能分流，不用为一个可预期的失败新造异常类型。
- **必须先 `resolve` 再比较**：`a/../../b`、符号链接都能骗过字符串前缀判断；`resolve` 之后看的是最终落点。
- **整批拒绝**：三个调用 `[写 a、写 b、删库]` 边校验边执行，执行到第三个才发现工具不存在，a/b 已经落盘。模型看到"2 成功 1 失败"会认为计划基本成立，然后在错误现状上继续改。**要么整批成立，要么一个都不发生。**
- **`edit_file` 必须唯一命中**：模型很擅长给"大概是这样"的原文。允许模糊匹配，它会悄悄改错位置且不报错——这比崩溃危险得多，因为它不会触发任何告警。
- **原子写 + `newline=""`**：直接 `open("w")` 写到一半崩了就是半截文件、原内容已没；`newline=""` 是为了不把 CRLF 文件整体改成 LF——一次编辑改掉整个文件换行，是几个月后才会发现的损坏。

### 怎么验证的

27 通过 / 1 跳过（Windows 非管理员建不了符号链接）。新增用例覆盖：`../` 逃逸、绝对路径越界、嵌套路径不误杀、父目录不存在不自动建、0 次/2 次命中、空 `old_text`、非 UTF-8 拒绝、超 2MB 拒绝、CRLF 保留、整批拒绝（合法那次写入也没落地）、并行读保序。真模型三份工具声明同发无 400。

### 留了什么

没有审批——模型说要写就写，唯一防线是路径边界。`run_shell` 故意没开：它能一行绕过边界。

---

## 步骤 4 · 会话级审批（M1-lite，2026-12-05）

### 为什么现在做

写工具已经在跑，却从不问人。而 `run_shell` 在审批之前**绝对不能开**——那等于把路径边界的作用完全绕过去。所以审批是开 shell 的前置，也是 M1 的主干。

### 改了什么

- `loop.py`：`Approver = Callable[[ToolCall], bool]`；`_deny_all`（默认）；`_approve()` 在 VALIDATE 与 DISPATCH 之间；`RunResult` 后来增 `denials`。
- `__main__.py`：`ask_user()` 先打印"要写什么、多大"再问 `[y/N]`；`sys.stdin.isatty()` 为假直接拒绝；`approval` 事件加入打印器。
- `fixtures/approval.json` 演示"写被拒 → 模型改走只读"；测试 27 → 34。

### 为什么这么做

- **拒绝后继续，不是终止**（用户选定）：拒绝变成 `ok=False` 结果回灌，模型自己换做法。代价是它可能连续问三次，人会烦。
- **默认 fail-closed**：不传 `approver` 一律拒绝。库调用方必须显式给通道才写得动文件——安全默认值应该是"不能"，不是"能"。
- **只问 `SERIAL_TOOLS`**：读文件不可逆后果为零，每次都拦会让审批变噪音，用户很快开始无脑按 y，真危险的写入反而被顺手放行。
- **先问完再执行**：否则问到第二个才被拒时，第一个已经落盘，用户以为"整体取消了"其实没有。
- **非 TTY 自动拒绝**：CI/管道里没人在场，卡住等输入比拒绝更糟。

### 刻意没做

- **`always`（本会话都允许）**：它要写配置文件，直接撞上 FR-20「agent 不得自我修改配置」的自指问题，且"写哪个文件"是未定的 P0。跳过它，这一轮就不用解决那个决策。
- **审批落盘**：属 M2。所以现在的"可审计"只是内存里有个事件，进程一退就没了。

### 怎么验证的

34 通过。实际演示（管道无人在场 → 按拒绝处理）：`write_file` 被拒 → 结果 `未获批准…` → 模型第 2 步改调 `read_file` → 最终回答"写入被拒绝，我没有改动任何文件"，`d.txt` 确认未创建。

### 留了什么

没有四档模式（read-only / ask / auto-edit / full-auto），没有 plan mode，没有危险命令白名单。

---

## 步骤 5 · 六工具齐 + 退出码（2026-12-05）

### 为什么现在做

M0 的退出标准是"假模型下跑通 读 → 改 → **跑测试**"。跑测试必须有 `run_shell`，而审批链在上一步刚就位——这是开 shell 的时机。

### 改了什么

- `tools.py`：`run_shell`（`shell=False` + 自写 `_split_command` + `cwd=root` + 超时 `_kill_tree` + 输出截 16KB）、`list_files`（glob，过滤越界与 `.venv/.git/node_modules`，上限 200）、`search_text`（字面匹配，跳过二进制与 >1MB，上限 100）。
- `WRITE_TOOLS` → `SERIAL_TOOLS`（`write_file`、`edit_file`、`run_shell`）。
- `loop.py`：`RunResult` 增 `reason` / `denials`。
- `__main__.py`：`exit_code_for()` 映射 0/4/5，`KeyboardInterrupt` → 3；测试 34 → 56。

### 为什么这么做

- **`shell=False` + 自己切 argv**：`&&`、`|`、`>`、反引号全部失效。少一个 shell 就少一整类注入面，代价是模型不能写管道——这个代价换得值。
- **不用 `shlex.split`**：它的 posix 模式会把 `C:\Users` 吃成 `C:Users`。自己写 20 行，只做"按空白切 + 认引号"。
- **`cwd` 固定为工作区**：命令的"当前目录"不应该在模型手里，否则 `cd ..` 就能绕出去。
- **超时杀进程树**：只 kill 直接子进程不够，`npm run test` 会再起 node，留下孤儿进程继续占端口。POSIX 用 `start_new_session` + `killpg`，Windows 用 `CREATE_NEW_PROCESS_GROUP` + `taskkill /T`。
- **`SERIAL_TOOLS` 改名**：`run_shell` 既不写字也不是只读，它的本质是"有副作用 → 要串行 → 要审批"。名字对了，`_approve` 和 `_execute` 的语义才不用每次解释。
- **退出码单独成一个函数**：0 和 4 打印出来可能一模一样，`reason=max_steps` 和 `denials>0` 的区别只有退出码能表达。脚本调用方 grep 中文是不可靠的。
- **`max_steps` 优先于 `denials`**：任务没收敛比"某个动作被拒"更严重，先告诉调用方"它根本没做完"。

### 怎么验证的

56 通过 / 1 跳过。实测三种退出码：拒绝审批 → 4、`--max-steps 1` → 5、正常完成 → 0。`run_shell` 专项：cwd 锁定、退出码透出、0.5 秒超时真的杀掉了 `sleep 30`、输出截断、命令不存在。真模型一步并发 `list_files` + `search_text`，2 步收口。

### 留了什么

`run_shell` 没有命令白名单，靠逐次审批兜底；非交互环境一律拒绝（设计如此，不是缺陷）。流式输出未做——属优化，不影响功能。

---

## 步骤 6 · 双文档：进度 + 实录（2026-12-05）

### 为什么现在做

上下文是有上限的。跨会话传递的不能只有"代码长什么样"，还得有"为什么长这样"——否则下一步的人（包括未来的我）会重新踩一遍已经否决过的方案。

### 改了什么

- `PROGRESS.md`：快照、里程碑百分比（含"缺什么"）、能力表（文件 + 行号）、已定决策、风险、下一步与待决策、跑法、变更日志、更新规则。
- `STEPLOG.md`（本文件）：按步骤记目的、改动、理由（含被否决的方案与代价）、验证、遗留。
- 两份的更新规则都写在各自末尾，互为索引。

### 为什么分成两份

进度表要能一屏看完，所以它必须压缩、必须只留结论；决策理由要能看出"当时否掉了什么、代价是什么"，所以它必须展开。挤在一份里，两个目的都会失败：想快速看进度的人被理由淹没，想查决策的人翻不到原始判断。

### 怎么验证的

`PROGRESS.md` 的里程碑百分比与 `docs/coding-agent-requirements.md` 的 M0–M7 逐一对照；能力表里的行号用 `grep -n` 核过；测试数取自实际运行（56 通过 / 1 跳过）。

### 留了什么

两份都是手写维护，没有自动校验。行号会漂移——发现对不上就修，这是唯一的防线。

---

## 步骤 7 · M2 持久化与恢复（2026-12-05）

### 为什么现在做

M1 的审批已经产生了一堆只在内存里的事件，进程一退就全没了——**"可审计"这个词在这种情况下是假的**。而且每次 Ctrl+C 都要从头再来，长任务根本没法做。越晚补，恢复要覆盖的状态越多。

### 改了什么

- 新增 `guocoding/store.py`（322 行）：
  - `Session`：`create()` / `load()` / `write()` / `set_status()` / `close()` / `list_sessions()`。
  - `dangling_calls()`：从事件里找"有请求没结果"的调用。
  - `replay_messages()`：把事件重放成 `messages`。
- 会话目录：`<工作区>/.agent/sessions/<id>/`，含 `meta.json` 和 `events.jsonl`；`.gitignore` 加 `.agent/`。
- `loop.py`：`run(user_input: str | None = None)`；新增 RESUME 段；`_settle_dangling()`；`_emit()` 从"往 list 里 append"改成"写 Session"；`tool_result` 事件增加 `content`（回灌给模型的完整 JSON 串）。
- `__main__.py`：`--sessions`、`--resume <id|last>`、`prompt` 改为 `nargs="*"`、只打印本次新增事件、中断标 `interrupted`、失败标 `failed`。
- `fixtures/resume.json`：给恢复演示用的单步剧本。测试 56 → 70。

### 为什么这么做

- **事件是唯一事实来源，不存 messages 快照**：两份状态迟早会打架，而且没人说得清哪份是对的。重放虽然慢一点，但它只会有一个真相。
- **`tool_result` 存完整 `content`**：只存"ok + 多少字符"的话，重放出来的上下文和崩溃前不是同一份，模型会基于残缺信息继续做——**那比不恢复更危险**。代价是日志变大（单条可达 16KB）。
- **每条事件 `flush`**：不 flush 的话，缓冲区里的最后几条恰好就是崩溃前发生的事，最该看的东西没了。代价是每条一次系统调用，本地项目完全可接受。
- **`running` 状态就是崩溃信号**：正常结束会改成 `completed` / `max_steps`；进程被强杀则永远停在 `running`。不需要额外的锁文件或 pid 探测。
- **悬挂调用绝不自动重跑**：它可能已经生效（命令跑完、文件写完，只是结果没落盘）。自动重跑一次 `rm` 或 `git commit` 是恢复里最危险的"好心"。
- **悬挂的确认靠审批门，不另造流程**：把结果标成"未知"，模型多半会重试；重试要走审批，用户就在真正产生副作用之前被再问一次。这比额外发明一套"悬挂确认协议"省一半代码，语义还更自然。
- **批准不跨 resume**：批准是"对这一次动作"的，不是"对这个会话"的。恢复后即使日志里有过 `allow`，也不载入 `approver`——文件内容可能早就变了。
- **`--resume last`**：按目录名排序取最新。会话 id 用"时间 + 4 位随机"，既能按时间翻，又不会同一秒撞车。
- **恢复时打印只显示新增事件**：历史事件已经看过，重播会把终端刷满。`baseline = len(session.events)` 一行解决。

### 怎么验证的

- 70 通过 / 1 跳过。新增 14 例，其中三条是硬断言：
  - `test_replay_matches_live_messages`：重放结果与实跑的 `messages` **完全相等**（漏存任何字段都会红）；
  - `test_dangling_is_not_reexecuted`：模拟"写完请求就断电"，恢复后文件确实没被创建；
  - `test_approval_does_not_survive_resume`：恢复后模型再要写同一文件，审批被重新问到。
- 手工演示：造一个"`edit_file` 请求发出、结果未落盘"的会话 → `--resume` → 输出 `[4] 结果失败：上一次运行中断，结果未知`，`a.txt` 仍是 `hello`。
- **真模型验证**：先跑"读 a.txt"，再 `--resume` 追问"第二行是什么数字"，回答 `42` 且没有重新读文件——说明重放的上下文被真实 API 接受，且工具输出确实在上下文里（否则它必须再读一遍）。事件序号在恢复后连续（1–10），没有 400。

### 留了什么

- **没有真的强杀过进程**（已在步骤 8 补上）：当时用"手工造半截日志"模拟崩溃，覆盖了半行 JSON 与悬挂调用，但没验证 `flush` 在真实断电/任务管理器结束进程下的表现。
- **悬挂确认是间接的**（已在步骤 8 补上）：没有"这三条副作用未知，继续吗？"的显式提示，靠模型重试触发审批。
- **提示词版本没记进 meta**：恢复用的是当前 `SYSTEM_PROMPT`，改了它，旧会话的上下文语义会悄悄变化。
- **日志会变大**：长任务里每条 16KB 的工具输出都进了 JSONL，几 MB 起步。这是"可逐字重放"的必要代价，等 M7 的 artifact 思路再优化。

---

## 步骤 8 · M2 收口：硬杀验证 + 悬挂确认（2026-12-05）

### 为什么现在做

步骤 7 留了两笔债，而且都是"看起来做了、其实没证明"的那种：

- **没真杀过进程**。当时用"手工造半截日志"模拟崩溃，只能证明"读到残片不崩"，证明不了"进程被杀时已发生的事真的落盘了"。而 flush 的意义恰恰只在那一刻。
- **悬挂确认是间接的**。靠"模型重试 → 触发审批"兜，逻辑上成立，但用户在被问的那一刻并不知道自己在回答一个更重要的问题：*上次那个 `rm` 到底跑没跑*。

这两条不补，"可恢复"就还停留在推理层面。

### 改了什么

- `loop.py`：
  - 新增 `DanglingConfirmer = Callable[[list[dict]], bool]` 与 `_allow_dangling()`（默认放行）；
  - `TurnLoop.__init__` 增 `dangling_confirmer`；
  - `run()` 在 RESUME 段里：先筛出悬挂调用中的 `SERIAL_TOOLS`（有副作用的那批），非空则询问；拒绝则记 `resume_declined` + `done` + `status=interrupted` 并直接返回，**一次模型调用都不发**。
- `__main__.py`：新增 `confirm_dangling()`（逐条打印操作与原参数，非 TTY 放弃）；`print_events` 增 `resume_declined` 分支；`exit_code_for` 把 `resume_declined` 映射为 4。
- 新增 `tests/test_crash.py`（5 例，其中 2 例起真子进程）。
- `tests/test_cli.py`：增 `resume_declined` 退出码、`confirm_dangling` 两个分支。

### 为什么这么做

- **用真子进程 + `TerminateProcess`，不用 `SIGTERM`**：Windows 上 `proc.kill()` 就是硬杀，不给 Python 任何清理机会；这正好模拟断电/任务管理器结束进程。用 `terminate()` 反而会走清理路径，测不出东西。
- **只断言"完整行"，允许最后一行残片**：崩溃可能正好打断一次 `write()`。要求"每行都完整"是错的期望；真正的保证是"残片之前的全部有效"，这也正是 `_read_events()` 遇坏行就停的理由。
- **确认只在有副作用时问**：只读悬着重读一次没有任何后果，问就是噪音。判断标准直接复用 `SERIAL_TOOLS`——它已经是"有副作用、要串行、要审批"的那张名单，不该再维护第二份。
- **拒绝 = 整次恢复不启动**：用户说"我不确定"，最坏的解释就是"别继续"。这比"继续但标记未知"安全，也比"强制先查现状"简单——查现状是用户自己的事，agent 没有资格替他决定。
- **默认放行，和审批默认拒绝相反**：审批放行会让副作用真的发生；悬挂确认只是决定"要不要继续"，而继续之后任何重试仍然要过审批门。给它 fail-closed 换不到额外安全，只会让库调用方突然跑不动。
- **两层分开**：`confirm_dangling` 决定"继不继续"，`_settle_dangling` 决定"继续时模型看到什么"。合在一起的话，"拒绝"也要构造一段合法对话，反而更乱。

### 怎么验证的

- **78 通过 / 1 跳过**。两个硬杀用例：
  - `test_hard_kill_keeps_every_flushed_event`：子进程死循环写事件，攒到 4KB 后被 `kill()`。断言磁盘上每条完整行都能解析、`seq` 从 1 连续、`Session.load` 读出的条数与完整行数相同。
  - `test_hard_kill_during_tool_leaves_dangling_call`：子进程跑一个 `sleep 2` 的 `run_shell`，在看到 `tool_call` 事件后硬杀。断言恰好 1 个悬挂调用、名字是 `run_shell`、`meta.status` 停在 `running`、`tool_result` 数量为 0。
- 手工演示（真实 CLI）：
  - 造一个 `rm -rf build` 悬挂会话 → 管道恢复 → 打印"可能已经生效"→ `[5] 放弃恢复` → `exit=4`、`meta.status=interrupted`；
  - 造一个 `read_file` 悬挂会话 → 恢复不询问、正常完成 → `exit=0`。

### 留了什么

- **确认只看工具名，不看命令内容**：`run_shell` 一律算"有副作用"，哪怕跑的是 `ls`。要细分得先有命令白名单（M1）。
- **没有 `--yes-dangling` 之类的非交互放行开关**：CI 里恢复一个带悬挂的会话必然放弃。等 headless 的审批策略定了再一起设计，不单独造一个例外。
- **孤儿进程**：父进程被杀不会带走 `run_shell` 的子进程。目前靠"命令自己有超时"兜，跨平台进程组清理还没做（M1 的超时/进程树只覆盖正常超时路径）。

---

## 步骤 9 · M1 收口：四档模式 + 危险命令分级 + 计划模式（2026-12-05）

### 为什么现在做

M1 之前只有两档事实上的行为：**只读工具放行**、**写工具问人**。这在一个问题上不够用：
用户根本没法表达"我今天只想看代码，别动手"和"这个目录随便改，别烦我"。
没有模式，唯一的表达方式是每次在审批提示上按 y 或 n——而这恰好是最容易被按坏的按钮。

同时有两处真实的洞：

- `write_file(".env")` 只要用户按一次 y 就能写（密钥文件没有任何特殊待遇）；
- `run_shell("pip install xxx")` 和 `run_shell("git status")` 走同一条审批路径，用户看不出区别。

计划模式是另一件事：需求里它叫"工具层强制只读"，而在此之前，"先给计划再动手"只能靠
提示词劝——模型想直接改文件，没有任何东西拦得住。

### 改了什么

- 新增 `guocoding/policy.py`：
  - `MODES = ("read-only", "ask", "auto-edit", "full-auto")`、`Decision(action, reason, risk, expected)`；
  - `classify_command()` 把命令分四级：`fatal` / `dangerous` / `safe` / `normal`；
  - `is_safe_command()` 白名单（`pwd`/`ls`/`echo`/只读 git 子命令/`python -m unittest|pytest|compileall`/`--version`）；
  - `decide(call, root=..., mode=..., plan_mode=...)` 按 6.3 的顺序短路判定，含受保护路径与越界路径；
  - `_protected_reason()` 复用 `tools.resolve_path`，`.env*` / `.git/` / `.agent/` / `*.pem` 等只可读不可写。
- `loop.py`：新增 `mode` / `plan_mode` 参数与 `set_plan_mode()`；`_approve()` 换成 `_gate()`；
  新增 `Block(call, message, counts)`；`RunResult` 增 `plan_mode`；`status=running` 移到循环开始处（同一会话要能跑两次）。
- `__main__.py`：`--mode`（choices 直接取 `policy.MODES`）、`--plan`；新增 `confirm_plan()`；
  把单次 run 抽成 `drive()`；批准后 `set_plan_mode(False)` 并在**同一会话**里再跑一次；启动先打印模式。
- `tools.py`：`_resolve` → `resolve_path`、`_split_command` → `split_command`（policy 要复用，不另写第二份）。
- 测试：新增 `tests/test_policy.py`（22 例）；`test_loop.py` +7；`test_cli.py` +6。

### 为什么这么做

- **策略独立成模块**：规则表会一直变长，而 loop 是所有测试的共同依赖。把"什么东西不能碰"塞进主循环，等于每次调策略都要动最贵的那个文件。
- **判定顺序就是策略本身**：read-only 必须先于"危险命令"判定。反过来的话，`read-only` 模式下 `rm -rf /` 会被"危险命令"接住、变成一次询问，而只读模式的本意是连问都不该问。
- **危险命令分四级，不搞"危险即拒绝"**：
  - `fatal`（格式化、关机、删根目录/家目录）任何模式都拒绝——用户真想干这事，本来就该离开 agent 自己敲；
  - `dangerous`（删除、提权、网络、包管理、内联代码、破坏性 git）**至少问人**，包括 `full-auto`。理由是：危险命令是"可能对、也可能灾难"的那一类，而模型是全场最不了解后果的一方；
  - `safe` / `normal` 才是模式之间真正拉开差距的地方。
- **auto-edit 只自动"改文件"，不自动"跑命令"**：命令能干的事比写文件多得多（联网、安装、杀进程），不该搭同一趟车。
- **用结构判断命令，不用纯正则**：一开始写的是 `\b(python...)\s+-c`，结果模型给出 `"C:////...////python.exe" -c "..."`（带引号的全路径）时正则断在引号上，`任意代码执行` 被判成了普通命令。改成看 `argv[0]` 的动词 + 参数里有没有 `-c/-e`，与写法无关。**这个洞是写测试时才发现的**，说明"拒绝要有测试"这条不能用自查看代替。
- **白名单只当粗筛**：它只保证动词是只读的，管不住参数指向哪。所以参数里出现绝对路径、`..`、shell 元字符，一律回落到 ask。文档里也写死了：**这不是沙箱**。
- **计划模式是 loop 状态，不是第五档模式**：FR-14 明确是四档，plan 是正交约束（可以和 ask 组合，也可以和 auto-edit 组合）。批准后继续沿用启动时的 `--mode`，等于说"方向我认了，但权限没变"。
- **批准计划不新开会话**：新会话里模型收不到"上面的计划"——那段文本不在上下文里。必须在同一会话里关掉 plan_mode 继续跑，它会看到自己刚才被拒绝的那条结果。
- **计划模式的拒绝不计入 `denials`**：它是模式的正常行为。算进去的话，一次成功的"只出计划"会以退出码 4 结束，脚本分不清"在等批准"和"出问题了"。用 `Decision.expected` 区分，而不是在 CLI 里猜 reason 字符串。

被否决的做法：

- **四档模式只写进系统提示** —— 模型想绕就绕，"我只读"变成一句客气话。
- **full-auto 连危险命令也放行** —— 名字叫全自动，但代价不对称：放行一次 `rm -rf` 的损失，远大于多问一句的麻烦。
- **危险命令一律 deny** —— 那 `rm build`、`pip install` 就都干不了，agent 立刻变成废物。
- **`always`（永久批准）一起做完** —— 它要写配置文件，而"agent 能不能改自己的策略配置"正是 FR-20 的自指问题，还没拍板。先不碰。
- **`--mode plan` 当第五档** —— 会把"权限等级"和"当前阶段"混成一个维度，以后加"只在测试目录写"这类规则就没地方放了。

### 怎么验证的

- **129 通过 / 1 跳过**（78 → 129）。关键断言：
  - `test_plan_mode_turns_write_into_denial`：文件真的没出现，且 approver **一次都没被调用**（硬拒绝不该去问人）；
  - `test_approving_plan_unlocks_writes_in_same_session`：同一会话里 `set_plan_mode(False)` 后写入成功，且重放出来的 messages 里仍有那条"计划模式拒绝"；
  - `test_full_auto_runs_whitelisted_shell_without_asking` / `test_full_auto_still_asks_for_dangerous_shell`：白名单自动跑、内联代码仍问；
  - `test_escape_through_dotdot_is_denied_even_in_full_auto`：`../evil.txt` 在 full-auto 下也是拒绝（按最终落点判）；
  - `test_declined_plan_writes_nothing`：批计划被拒时 `exit=0` 且无文件（而不是 4）。
- 手工演示（`--fake`，临时目录）：
  - `--mode read-only` 写文件 → `审批 → 拒绝（read-only）`、`exit=4`；
  - `--mode full-auto` 跑 `python --version` 自动放行，跑 `python -c` 仍弹审批、非交互按拒绝、`exit=4`；
  - `--plan --mode auto-edit` → 拒绝写、输出计划、管道里不自动执行、`exit=0`。
- **真模型验证**：`--plan --max-steps 4 "在 a.txt 末尾加一行 done"` → 先 `read_file`，再试图 `edit_file` 被策略拒绝，第 3 步直接转成"现状 + 计划 + 请批准"，`a.txt` 逐字未变。说明拒绝理由的措辞足以让模型改道，而不是反复重试。

### 留了什么

- **`always` 粒度还没做**：审批仍只有 once。`session` / `always` 要落配置文件，撞 FR-20（agent 不得静默修改自己的策略/配置），等拍板。
- **模式不随会话保存**：`meta.json` 里没有 `mode`，`--resume` 后一律回到 `ask`。计划模式更彻底——恢复出来就是普通会话。不算安全洞（写操作仍要审批），但用户以为自己还在只读模式的那一刻，信任是错位的。
- **会话内切换模式没有 UI**：只能启动时给一次。FR-14 要求"可切换但需确认"，现在只有 `set_plan_mode()` 这一个受控入口，`set_mode()` 还没做（要等 REPL）。
- **headless 遇计划批准不会自动执行**：非 TTY 一律只输出计划。这和"非交互不替人按 y"是同一条原则，但 CI 场景需要 `--yes-plan` 之类的东西，还没设计。
- **悬挂确认没接命令分级**：`classify_command()` 已经有了，但恢复时的确认仍按 `SERIAL_TOOLS` 判"有没有副作用"，`ls` 也会被问。接上去是个小改动，但会改变已有恢复流程的语义，单独一批做。
- **受保护路径只保护写，不保护读**：模型仍可以 `read_file(".env")` 把密钥读进上下文与日志。不给读的理由是"它得确认 key 在不在"，但这个理由在 `.git/config` 上就站不住——以后可能按文件类型细分。
- **命令分级不看 AST**：`find . -delete`、`git commit -a` 这类"参数里藏副作用"的写法仍会落到 `normal`。要真正收紧得解析参数语义，成本远高于收益（而且依然不是沙箱）。

## 步骤 10 · M1 尾巴：模式随会话恢复 + 悬挂确认按命令分级（2026-12-05 深夜）

### 为什么现在做

上一步把四档模式做出来了，但它有一个"当时看是选项、现在看是漏洞"的行为：
**模式只存在于这一次进程里**。用户今天写 `--mode read-only` 检查代码，
明天 `--resume` 接着问，模式回到 `ask`——他以为还在只读，看到审批提示就顺手按了 y。
这不是权限判错了，是**用户对自己的权限状态记错了**，而 agent 没有纠正他。

同时，悬挂确认（步骤 8 留的债）还在按工具名判断"有没有副作用"：
`run_shell` 一律算有，于是恢复时连 `git status` 都要问一句。
问得太多和问得太少一样有害——用户会被训练成无脑按回车，真正危险的那次也就这么过去了。

### 改了什么

- `store.py`：新增 `Session.update_meta(**fields)`，原子写（临时文件 + `replace`）；纯内存会话也更新内存里的 `meta`，只是不落盘。
- `loop.py`：
  - `run()` 开头用**一次** `update_meta(status="running", mode=..., plan_mode=...)`，替掉原来的 `set_status("running")`；
  - `set_plan_mode()` 同时写 meta（它是唯一会中途改模式的入口）；
  - 新增 `_has_side_effect(call)`：写工具恒为真；`run_shell` 用 `classify_command()` 判，只有 `safe` 级算无副作用。
- `__main__.py`：
  - `--mode` 的 `default` 从 `DEFAULT_MODE` 改成 `None`；
  - 新增 `--no-plan`（与 `--plan` 互斥，两者默认都是 `None`）；
  - 新增 `resolve_policy(args, session)`：命令行 > 会话记录 > 默认；meta 里的模式损坏时退回默认并往 stderr 说一句；
  - 启动行在沿用会话时补"（沿用会话）"。
- 测试 +13：`test_store` 3、`test_loop` 2、`test_crash` 2、`test_cli` 6（含 resume 继承的端到端）。

### 为什么这么做

- **默认值必须是 `None`**：`argparse` 的 `default=DEFAULT_MODE` 分不清"用户没写"和"用户写了个恰好等于默认的值"。前者在恢复会话时应该沿用上次，后者应该覆盖。用三态（`None` / 具体值）才能表达这件事。
- **必须有 `--no-plan`**：一旦"不给就沿用"，用户就失去了"明确关掉"的手段。恢复一个上次停在计划模式的会话时，`--plan` 只能开、不能关，等于模式只能往严的方向走。
- **写 meta 的时机选在 `run()` 开头**：这里是"这次跑起来时到底生效了什么"的唯一确定点。恢复时用户可能用 `--mode` 覆盖 meta，只有在这一刻写，meta 才和实际行为一致。
- **`set_plan_mode()` 也写 meta**：它是唯一会中途改模式的入口。只改内存的话，进程在"批准后、下一条事件前"被杀，恢复出来又退回计划模式——而用户明明已经批过了。
- **内存会话也更新 meta**：一开始写成了"没有磁盘位置就直接返回"，结果 `session.meta["mode"]` 读不到。测出来之后改成"内存总是更新，只跳过落盘"——行为对库调用方来说更可预期，也顺手让测试能断言。
- **悬挂按命令内容判，`normal` 仍算有副作用**：只有白名单（`safe`）才算"重跑无后果"。`make build` 看不出副作用，不等于没有——**错误地少问一次的代价，比多问一次大得多**，这种不对称决定了默认值该往哪边偏。
- **不按"有没有 `write_file` 这类动词"猜**：`classify_command()` 已经是唯一一份命令分级实现，复用它比自己再写一条"看起来像不像只读"的启发式可靠。

被否决的做法：

- **把模式存进事件流而不是 meta** —— 每次恢复都要扫一遍日志取最后一个 `approval.mode`，而且"没有审批事件的会话"（纯只读问答）根本取不到。meta 就是为"会话级元信息"准备的位置。
- **`--plan` / `--no-plan` 之外再加一个 `--plan=auto`** —— 三态已经有默认值 `None` 表达了，再加一个值只会让人多读一遍文档。
- **悬挂确认一律不问，交给模型自己判断** —— 这样就退回到"模型可能重跑一遍 `rm`"的最坏情况。确认通道的价值是让人说一句"我知道，继续"，不是替模型做判断。

### 怎么验证的

- **142 通过 / 1 跳过**（129 → 142）。新增的关键断言：
  - `test_policy_is_written_and_survives_reload`：写完 meta 关掉会话、重新 `load`，`mode` / `plan_mode` 都还在；
  - `test_resume_inherits_permission_mode`：端到端——第一次 `--mode read-only`，第二次 `--resume` 不带 `--mode`，第二次的审批事件里 `mode` 仍是 `read-only`，输出里有"沿用会话"；
  - `test_corrupt_recorded_mode_falls_back_loudly`：meta 里写 `readonly`（少连字符）→ 退回 `ask` 且在 stderr 说明；
  - `test_read_only_shell_dangling_does_not_ask`：`git status` 悬挂 → 一次都不问；
  - `test_unclassified_shell_dangling_still_asks`：`make build` 悬挂 → 仍然问。
- 手工演示：`--mode read-only` 跑一次（写入被拒、`exit=4`）→ `--resume` 不带参数 → 打印"权限模式：read-only（沿用会话）"，审批理由仍是 read-only，`meta.json` 里 `mode=read-only`、`plan_mode=false`。

### 留了什么

- **`always` / `session` 审批粒度仍未做**：还是卡在"写哪个配置文件"（FR-20 自指），需要先拍板。
- **会话内切换模式没有 UI**：`--no-plan` 只解决"计划模式"，`mode` 仍只能在启动时给一次。要做"跑到一半改成 auto-edit"，得先有 REPL（M5）。
- **headless 的计划批准仍未解决**：非 TTY 一律只出计划，没有 `--yes-plan` 之类的开关。
- **meta 没有版本号**：这次加的是可选字段，老会话缺 `mode` 会退回默认；但如果以后字段语义变了（比如 `plan_mode` 改名），旧 meta 会被"像新的一样"读进来。等 meta 字段多起来要加 `schema_version`。

## 步骤 11 · M3 主体：上下文预算（2026-12-06 凌晨）

### 为什么现在做

M1/M2 都在回答"能不能做、做完丢了怎么办"，没有一个地方回答"**装不装得下**"。
`max_steps` 只限制问几轮，不限制每轮带多少：一个 8 轮的会话，每轮回灌两三个
16KB 的工具输出，累积起来就接近窗口上限了。真实的失败长这样——

> 前七轮一切正常，第八轮请求返回 400。终端上是一句
> `DeepSeek 返回 400：{"error":{"message":"context length exceeded"}}`。

用户看到这个的第一反应是"网络出问题了/账号出问题了"，而真相是**它自己读太多**。
更糟的是它不知道该丢什么，因为代码里根本没有"体积"这个概念。

所以这一步要补三样东西，缺一不可：

1. **观测**：每轮告诉我这次发了多少。
2. **腾地方**：装不下时能丢掉一些东西，且丢掉的东西还能找回来。
3. **认输**：能丢的都丢了还装不下，就明确停下——不要发那个必然 400 的请求。

第 2 条有个前置条件：`read_file` 必须能分段读。淘汰时我们会告诉模型
"用 offset/limit 重读"；如果这句话做不到，淘汰就变成了体面地丢内容，
比不淘汰更坏——占位符在撒谎。

### 改了什么

- **新增 `guocoding/context.py`**（约 390 行）：
  - `estimate_tokens()`：汉字 1 token、其余 3.5 字符 1 token；>200KB 采样外推。
  - `parse_window()`：读 `DEEPSEEK_CONTEXT_WINDOW`，非法值退回默认**并说明原因**。
  - `ContextBudget`：配置（窗口/预留/触发比例）+ 运行时状态（校准系数、累计消耗、淘汰统计）；`measure()` / `calibrate()` / `record()` / `fit()`。
  - `compact()`：从最旧的 `tool` 消息开始换成指针，`_tail_start()` 保护最近一轮，`_tool_summaries()` 把 `tool_call_id` 还原成"工具名(参数)"。
- **`loop.py`**：`budget` 参数（默认 `ContextBudget()`）；每轮**开头** `fit()`；`context_compacted` 事件；`context_overflow` 返回路径；`model_reply` 事件带 `context` 读数；`RunResult.context`。
- **`tools.py`**：`read_file(offset, limit)` 重写——行号 1 起始、`readline(n)` 限长、尾注给下一段 offset、单行超限退化按字节切；`READ_FILE_SPEC` 补两个参数。
- **`__main__.py`**：退出码 6；`_short_tokens()`；启动打"窗口/可用输入/淘汰线"；`model_reply` 行末尾带用量；跑完打一行总账。
- **测试**：新增 `tests/test_context.py`（24 例）、`test_tools` 分页 6 例、`test_loop` 集成 3 例、`test_cli` 退出码 2 例。

### 为什么这么做

- **估算和真实值都要有，而且互相校准。** DeepSeek 没有 count_tokens 接口，只能估；
  但每轮响应里的 `usage.prompt_tokens` 就是免费的标准答案。拿它反推系数，
  几轮后误差会收敛到几个点。**只信估算**等于把系统性偏差焊死在淘汰决策里；
  **只信 usage** 又不够——第一轮发出去之前，你没有任何真实值可用。
- **淘汰只动 `tool` 消息。** 用户指令和模型回答删了会让对话结构不合法
  （assistant 有 `tool_calls` 却没有对应结果），而且它们量小。工具输出是绝对大头，
  也是唯一"磁盘上还有一份原文"的东西——淘汰它是唯一无损的减法。
- **必须保护最近一轮。** 模型刚读到的文件如果立刻被丢掉，它唯一的反应是再读一遍，
  然后又被丢掉。那不是省 token，是造一个死循环。代价是"最多淘汰到上一轮为止"，
  这个代价必须付；真超了就该走终止。
- **淘汰的占位符要能指路。** 只说"已淘汰"就是把内容弄丢了。要写清"原来这里是
  `read_file({"path":"app.log"})` 的输出、约 4.6k tokens"，加一句"用 offset/limit
  重读"。这也是为什么这一批必须顺手把 `read_file` 做成能分页的。
- **每轮开头 fit，不是每轮末尾。** 最后一批工具结果同样要被模型看到；
  放在末尾会带着一个必然 400 的请求冲出去。放在开头是"发之前先确认装得下"。
- **淘汰到 60% 而不是 70%。** 只腾到触发线附近，下一轮加几个结果就又超了，
  于是每轮都淘汰一次、模型每轮都重读一次。一次多腾 10 个点，抖动会少很多。
- **溢出要单独一个退出码（6）。** 它和 5（步数用尽）在输出上都是"没做完"，
  但处置方式相反：5 可以调大 `--max-steps` 重跑，6 必须拆任务或换读法——
  重跑一百次也一样。
- **预留量按窗口封顶。** `output_reserve=8000` 是按 128K 选的（6%）。窗口缩到 9K 时，
  同一个绝对值吃掉 89% 的空间，可用输入只剩 1000，连系统提示都装不下，
  于是**每次运行都判"上下文已装满"**。这个 bug 是手工演示时抓到的：
  我调小窗口想演示淘汰，结果得到的是一句"已经装满"。规则改成
  `min(8000, 窗口/4)` 才对两种窗口都成立。

被否决的做法：

- **只在提示词里写"注意上下文长度"** —— 模型看不见 token 数，写这句话等于没说。
- **按条数淘汰（"最多保留 10 条工具结果"）** —— 条数和体积没有关系：10 条 100 字的
  输出和 10 条 16KB 的输出差 100 倍。必须按 token 算。
- **淘汰时把内容截短一半** —— 半个 JSON、半个函数定义比没有更坏：模型会基于
  半截内容下结论，而且它看不出那是半截。
- **超了就硬发，让服务端报错** —— 那就是回到"用户看不懂的网络错误"。
- **把淘汰后的 messages 写回事件日志** —— 事件是恢复时的唯一事实来源。
  为了省 token 删它，等于拿可恢复性换一次请求的成功；而且恢复后重放出来的
  上下文会和崩溃前不一致，M2 的"逐字重放"直接破功。
- **`--context-window` 命令行参数** —— 它是环境属性不是单次任务属性，
  而且换模型才需要改。先给环境变量，等真有"多模型配置"再升级成配置项。

### 怎么验证的

- **160 通过 / 1 跳过**（142 → 160，扣掉顺手修掉的重复计数后是真实增量）。关键断言：
  - `test_pages_concatenate_to_the_whole_file`：一段段读回来拼起来**逐字等于原文**
    —— 这是"可以用 offset/limit 重读"那句话的证据；
  - `test_recent_turn_is_protected`：最近一轮的 `tool` 内容原样保留；
  - `test_oldest_tool_output_goes_first`：淘汰顺序是最旧优先；
  - `test_compaction_keeps_event_log_intact`：淘汰后事件里的原文仍完整
    （`len(content) > 15_000`），而 `messages` 里出现占位符；
  - `test_overflow_stops_before_any_request`：`provider.calls == 0` —— 一次请求都没发；
  - `test_small_window_does_not_starve_the_input`：9K 窗口下可用输入 ≥ 70%。
- **手工（假模型，窗口 9000）**：第 2 步 85.7% → 淘汰最旧那条（腾出 4.6k）→ 剩 5.9k
  → 第 3 步正常收尾。占位符里能看到 `read_file({"path": "big.txt"})`。
- **手工（假模型，窗口 2000）**：第一轮 78.7% 照发（还没超上限），第二轮加 16KB 后
  无可淘汰 → `context_overflow`、`exit=6`、文本给出三条具体出路。
- **压测（假模型，1MB 文件读 6 次，窗口 20000）**：淘汰 15 次、共腾出 24724 token、
  不 400、`exit=0`；事后检查 `events.jsonl`，**6 条 `tool_result` 全是 16554 字的原文**。
- **真模型**：`app.log`（500 行 / 17KB）→ 首次读被截断（16428 字符）→ 模型按尾注
  `offset=475` 续读 → 读到末尾 → 正确给出第一行和最后一行；用量 20316 token，
  与界面上的逐轮读数一致。
- **抓到的三个 bug**（都是"写测试/手工演示"发现的，不是自查）：
  1. 窗口 9000 配默认 8000 预留 → 可用输入 1000，系统提示都装不下（改为按窗口 1/4 封顶）；
  2. 单行超 16KB 的文件按行读会一行都返回不了（改为退化成按字节切 + 说明后半段读不到）；
  3. 标注里写"整行 16884 字节"——那个数字只是 `readline(n)` 限长后的长度，**在撒谎**
     （删掉，只说"只返回前 16384 字节、后半段用 offset 读不到"）。

### 留了什么

- **压缩不确定**：是否淘汰取决于估算值，而估算值被真实 usage 校准、每轮都在变。
  同样的会话重放两次，可能淘汰出不同结果。做请求缓存（FR-29 的提示前缀缓存）之前
  必须解决——否则缓存命中率会被自己的淘汰策略打掉。
- **溢出后没有续做路径**：现在是"拆任务 + 开新会话"，但新会话读不到旧会话的结论，
  用户得重讲一遍。这是 `--resume` 之外真正需要的一条"交接"机制。
- **只淘汰 `tool` 消息**：一次 `write_file` 写 500KB（`content` 在 assistant 的
  `tool_calls.function.arguments` 里）仍然只能靠溢出终止，清不掉。
- **估算公式是经验值**：`汉字 1 / 其余 3.5 字符` 没有对着真实 tokenizer 校准过，
  全靠 `usage` 反推的整体系数。中文比例特别高的会话误差会大一些。
- **压测规模只到 1MB / 6 轮**：真实大仓库（几十个文件、几十轮）没跑过。
- **`DEEPSEEK_CONTEXT_WINDOW` 不随模型自动变**：换模型时忘了改，就会用错窗口
  （要么舍不得淘汰，要么过早淘汰）。等有多模型配置表时再自动带出。

## 步骤 12 · M4 起步：headless JSON 输出（2026-12-06 凌晨）

### 为什么现在做

到此为止，这个 agent 的所有输出都是**给人读的中文**：

```
[7] 审批：write_file → 允许（auto-edit）｜auto-edit 模式下自动允许工作区内写入
读到了 hello，并写好了 b.txt。
用量：输入 3,671 + 输出 0 token（估算，假模型没有真实 usage）
```

上一次会话里就出现过这个问题的真实版本：想让模型数一个文件的行数，
它第一反应是 `run_shell("wc -l")`，审批门拦住（非交互），退出码 4。
**从终端上完全看不出"是被拒了"还是"跑成功了但没答出来"**——因为 0 和 4
打印出来的东西几乎一样，只能靠读中文猜。

这就是 headless 的缺口：把 `guocoding` 放进 Makefile、pre-commit、CI 时，
调用方需要一个**机器能判断的结论**。而中文输出有两个不可修的问题：
措辞会变（改一句提示就破坏了所有正则），以及**混合了过程和结果**
（`grep "写好了"` 在失败时也可能命中，因为模型说的可能是"本来要写好了"）。

所以这一批只做一件事：让 stdout 变成**一个能 `json.load` 的对象**，
把成败、原因、用量、会话指针都说清楚。

### 改了什么

- **新增 `guocoding/output.py`**（约 230 行）：
  - `Emitter`：`info` / `events` / `answer` / `warn` / `finish`。前三个在 JSON
    模式静默，`warn` 两种模式都走 stderr，`finish` 只输出一次。
  - `result_payload()`：把 `RunResult` 压成脚本用的摘要。
  - `print_events()` / `short_tokens()`：从 `__main__` 平移过来（它们本来就在
    做"格式化输出"这件事，只是以前没地方放）。
- **`__main__.py`**：
  - `--json` 参数；
  - `ConfigError`：缺 key 从"print + `SystemExit(2)`"改成"抛可捕获的异常"，
    因为 JSON 模式要把同一个原因写进 payload，两处各写一遍必然会走形；
  - `_fail(emitter, code, reason, error, **extra)`：六条失败出口收成一个；
  - `drive()` 改成返回 `(结果, 退出码, 原因)`，**不再自己打印**；
  - `print_sessions(workspace, json_mode=)`；
  - 三个审批函数改用 `_ask()`，提示一律 stderr。
- **`context.py`**：`any_estimated` + `snapshot()["spent_estimated"]`。
- **测试**：新增 `tests/test_output.py`（18 例）；`test_context` +2。

### 为什么这么做

- **所有输出收成一个出口（`Emitter`）。** 这是整批改动里唯一真正重要的决定。
  不这么做的写法是"在每个 `print` 旁边加 `if json_mode`"——代码里会散落七八处
  判断，而**漏掉的那一处恰好是某种少见分支**（恢复被拒、审批弹出）。漏掉的
  后果不是报错，是调用方拿到 `Expecting value: line 1 column 1`：它不知道是
  自己的解析写错了还是输出的问题。集中之后，"哪些东西不该进 stdout"变成一个
  可以在一个文件里读懂的规则。
- **`input(prompt)` 的提示也是污染源。** 这个坑很隐蔽：`input("允许执行吗？")`
  把提示写 **stdout**。非 JSON 模式下这只是洁癖（结果里混进了交互文本），
  JSON 模式下它是硬伤。改成"提示 `print(..., file=sys.stderr, end="")` 再
  `input()`"，提示和光标还在同一行，体验不变。有一条专门的用例守它
  （`test_approval_prompt_does_not_touch_stdout`）：谁哪天改回去，测试立刻红。
- **JSON 不带 `events`。** 一冲动就会想"把事件也塞进去，调用方就什么都有了"。
  但一条 `tool_result` 可达 16KB，一个几十轮的会话累积几十 MB：`json.load`
  会吃掉内存，管道也没法流式处理。JSON 是**结论 + 指针**，`session_id` 指向
  `.agent/sessions/<id>/events.jsonl`——那里才是唯一事实来源（M2 定的）。
  把原文复制一份到 stdout，等于又造了第二个事实来源。
- **`ok` 取 `exit_code == 0`，不取 `reason == "completed"`。** 任务跑完了但有
  动作被拒，`reason` 是 `completed`、退出码是 4。对脚本来说这是"没成"。
  两个字段各管一件事：`ok` 回答"成没成"，`reason` 回答"为什么停下"。
  合成一个的话，脚本要么得自己维护一张退出码表（那我就白给退出码了），
  要么会把"被拒"当成功。
- **失败路径收成 `_fail()`。** 失败出口有六条：缺 key、会话打不开、用法错误、
  中断、运行失败、计划批准后失败。分散写必有一条忘了 `emitter.finish`——
  那一条上调用方拿到空 stdout。这不是理论风险：`drive()` 返回 None 的两条路径
  （Ctrl+C / RuntimeError）原本就是在两个地方各写一遍 print 的。
- **`estimated` 和 `spent_estimated` 分开。** 一开始 `payload["usage"]["estimated"]`
  取的是 `context["estimated"]`，而那是**最后一轮**的标记；`prompt_tokens` /
  `completion_tokens` 却是各轮累加。前两轮没拿到 usage、第三轮拿到真实值时，
  这个字段会说"账单是准的"，而总数里混着两轮估算。是写测试时想明白的：
  一个字段不能同时回答"现在装多满"和"这次花了多少"。
- **`--json` 是布尔开关，不是 `--output json`。** 现在只有两种形态，`--json`
  更短也更好记（`--json` 在 curl/jq 生态里是惯用写法）。等真出现第三种
  （`--jsonl` 流式）再考虑分组参数——那时也不会因为今天的选择碍事。

被否决的做法：

- **只在结尾打一个 `{"result": ...}`** —— 那 stdout 上还留着一整段中文事件流，
  调用方得先截取最后一行。这等于把"解析"这件难事推给每一个使用者。
- **把事件流也打到 stdout（JSONL）** —— 那是另一个需求（流式进度）。
  混在一起会让"一次运行的结果"变成"一串事件"，调用方还得自己拼出结论。
- **用退出码就够，不必输出 JSON** —— 退出码分得清成败，分不清"模型答了什么"。
  脚本通常还要拿 `final_text` 去做下一步（发通知、写摘要）。
- **`--json` 时把 stderr 也静默** —— 审批提示、配置告警恰恰是人在 CI 日志里
  唯一能看到的线索。stdout 是给机器的，stderr 是给人的，不该一起掐掉。
- **让 `parser.error` 也输出 JSON** —— 要接管 argparse 的内部行为，还要在
  解析失败时判断 `--json` 是否出现过（`sys.argv` 里扫字符串）。收益是"参数
  拼错时的输出更一致"，代价是绕进 argparse 的实现细节。先记进风险，等真有人
  需要按 JSON 解析参数错误时再做。

### 怎么验证的

- **180 通过 / 1 跳过**（160 → 180）。关键断言：
  - `test_success_payload`：stdout **只有一行**且 `json.loads` 成功，字段齐全，
    并且 `session_id` 指向的 `events.jsonl` 真的存在；
  - `test_approval_prompt_does_not_touch_stdout`：full-auto 遇内联代码 → 弹审批
    → 提示出现在 stderr、stdout 仍是单行 JSON、`denials=1`、退出码 4；
  - `test_approved_plan_still_prints_only_one_json`：计划批准后会在同一会话里
    再跑一次，此时 stdout **不能变成两行**（那意味着第二次 run 又 finish 了一遍，
    而脚本读第一行会拿到"待批的计划"而不是"已经干完了"）；
  - `test_finish_outputs_exactly_once`：连调两次 `finish`，实际只输出第一次；
  - `test_payload_never_carries_events`：payload 里没有 `events` 键；
  - `test_spent_estimate_flag_covers_all_turns`：估 → 估 → 真 三轮之后，
    `estimated=false` 但 `spent_estimated=true`。
- **手工验证七条路径**（`--fake`，临时目录）：成功 / read-only 硬拒 /
  full-auto 弹审批 / 缺 key / 用法错误 / `--sessions --json` / 计划未批。
  每一条都用 `wc -l` 确认 stdout 恰好一行，并用 `json.load` 确认能解析。
- **管道实测**：
  `python -m guocoding --fake shell.json --mode full-auto --json "..." 2>/dev/null | python -c "import json,sys; d=json.load(sys.stdin); print(d['ok'], d['denials'])"`
  → 正常输出。这一条证明 stderr 的提示确实没有漏进管道。
- **真模型**：`--mode read-only --json` → `estimated=false`、`prompt_tokens=2348`、
  `provider=deepseek-flash`；退出码 0。
- **人类模式回归**：同样的 `--fake` 脚本不带 `--json` 跑一遍，输出与改造前逐字一致
  （事件流、回答、会话提示、用量总账都在）。审批提示从 stdout 挪到了 stderr，
  这是有意的行为变化，但正文部分没动。

### 留了什么

- **没有流式事件输出**：`--json` 要等全部结束才吐那一个对象。长任务在 CI 里是
  "黑屏几十秒"。要边跑边看需要 `--jsonl`（一行一个事件），复用 `Emitter` 很容易，
  但那要重新定义"什么算最终结果"（最后一行是 `done` 还是另一个对象）。
- **argparse 报错仍是纯文本**：参数拼错时 stdout 为空、`exit 2`。脚本能靠退出码
  判断，但拿不到结构化原因。
- **JSON 里没有逐次调用明细**：只有 `tool_calls` / `model_calls` 两个计数。
  想知道"调了哪些工具、哪次被拒、拒绝理由"得读事件日志。这是有意的取舍
  （见上），但对"审计一次运行"这个场景还不够。
- **`plan` 字段是后来加的**：只在 `--plan` 启动时才出现。如果将来有"会话内切换
  到计划模式"，这个字段的"有没有"就不再等于"这次是不是计划流程"，得改成显式的
  `plan.enabled`。
- **失败时的 payload 字段不全**：`{"ok": false, "reason": ..., "exit_code": ..., "error": ...}`
  没有 `usage` / `context`——因为那时可能一次请求都没发。调用方要按 `reason`
  分支处理，不能假设 `usage` 一定存在。

## 步骤 13 · `--jsonl`：事件边跑边吐（2026-12-06）

### 为什么现在做

上一步的 `--json` 把"给机器看"这条路走通了，但它要等整个任务跑完才吐一个对象。
长任务（几十轮、几分钟）放进 CI 时，那几分钟里 stdout 一个字节都没有——
人看到的是一块黑屏，不知道它在干活、卡住了、还是在等审批。

而事件已经在产生了，只是攒在 `session.events` 里最后一起打印。差的只是"产生时就输出"
这一个动作。

### 改了什么

- `output.py`：`Emitter` 从两档变三档（human / json / jsonl）。
  - `info()` 在 jsonl 下改走 stderr（stdout 只能有 JSON 行，但人还想看到"权限模式：ask"）；
  - 新增 `event()`：jsonl 才真输出，并 `flush=True`；
  - `events()` 在 jsonl 下认得"已经实时吐过"（`_streamed`），不重复整批打；
  - `finish()` 在两种机器模式下都输出结论行，jsonl 的这行带 `type: "result"`。
- `loop.py`：`TurnLoop(on_event=)`，`_emit()` 在写盘之后回调一次。
- `__main__.py`：`--jsonl`（与 `--json` 同组互斥）、把 `emitter.event` 交进去。
- 测试 +6（`test_output.JsonLinesTestCase`）。

### 为什么这么做

- **结论行与 `--json` 同构（都带 `type: "result"`）。** 调用方写一个解析器就能吃两种
  输出；没有 `type` 的话，它得靠"是不是最后一行"来判断，而流式输出里"最后一行"
  随时会变（后面还可能追加东西）。
- **`flush=True` 不是可选项。** 管道下游（`| while read`、`jq --unbuffered`）看到的是
  缓冲区里的字节；不 flush 等于把"流式"做成"攒够 8KB 才吐一次"，那和一次性输出
  没有区别，只是更难预测什么时候出现。
- **人话改走 stderr，而不是丢掉。** 出事时人最想确认的第一句话就是"它跑在哪个模式、
  窗口多大"。丢掉这行会让 `--jsonl` 变成"只有机器能读"，而它明明是给 CI 日志看的。
- **`events()` 要自己认出"已经吐过"。** CLI 在收尾时还会调一次 `emitter.events(新事件)`
  （人类模式靠它打事件流）。如果 jsonl 下不判断，每一行都会出现两次，调用方还得去重——
  而去重的代码一定有人忘。
- **回调要吞 `OSError` 并摘掉自己。** `--jsonl | head -3` 是最自然的用法：人看三行就
  不看了，管道关闭，写 stdout 抛 BrokenPipe。让一次已经跑到一半的任务因为"读的人走了"
  而崩掉，是最冤的一种失败。

被否决的做法：

- **把 `--jsonl` 做成 `--json` 的一个修饰（`--json --stream`）** —— 两个开关能拼出
  四种组合，其中两种没有意义。互斥组把"要对象"和"要事件流"这两个真实诉求分开表达。
- **jsonl 下把 `info()` 直接丢掉** —— 见上：那几行正是人看日志时的锚点。
- **在 `session.write` 里做回调（而不是 loop）** —— 库调用方也会用 `Session`，
  它们不一定想要输出；把"输出"这件事绑在存储层上，等于让存储层知道自己有终端。

### 怎么验证的

- **220 通过**（其中 jsonl 6 条）。关键断言：
  - `test_streams_events_and_ends_with_result`：每行都能 `json.loads`、`result` 恰好一行且在最后、
    事件顺序与真实发生顺序一致；
  - `test_events_are_emitted_before_the_run_finishes`：用记录写入时刻的 stdout 替身，
    断言第一行不是 `result`——否则"流式"只是"多行的 `--json`"；
  - `test_human_narration_goes_to_stderr`：`权限模式`、`会话：` 都在 stderr；
  - `test_failure_path_still_ends_with_result`：缺 key 时最后一行仍是 `{"type":"result","ok":false}`；
  - `test_emitter_does_not_repeat_streamed_events`：实时吐过之后整批再打一次，只有一行。
- **手工**：`--jsonl` 跑一个"读 + 写"的假剧本 → 11 行，逐行 `json.loads` 全过，
  类型序列 `user_message → model_reply → tool_call → tool_result → … → approval → done → result`，
  stderr 里有 4 行人类信息。

### 留了什么

- **没有进度汇总**：逐条事件能看，但没有"第 3/8 轮"这种视角，下游要自己聚合。
- **`--jsonl` 下 argparse 报错仍是纯文本**，和 `--json` 同一个坑。
- **事件里带 `content`（工具完整输出）**：一行可能 16KB。这是有意的——它和事件日志
  是同一份数据；但调用方要意识到"一行不等于一行短"。

---

## 步骤 14 · hooks：工具前后挂用户脚本（2026-12-06）

### 为什么现在做

它能改文件，但不知道这个项目"改完文件之后要做什么"：跑 formatter、跑 lint、发通知、
记审计。这些事每个项目都不一样，写死在 agent 里既做不全也做不对。

### 改了什么

- 新增 `guocoding/hooks.py`（约 200 行）：`HookSpec`、`load_hooks()`、`run_hooks()`、`_run_one()`。
- `loop.py`：`hooks` 参数；`_dispatch()` 改成返回 `(结果, hook 记录)`，`_execute()` 回到主线程
  再统一发 `hook` 事件。
- `__main__.py`：`--hooks` / `--no-hooks`；启动打印 hooks 条数；配置有问题逐条告警。
- `output.py`：`print_events` 加 `hook` 分支（失败时补一行 hook 自己的输出）。
- `tools._kill_tree` → `kill_tree`（hooks 复用，不另写一份）。
- 测试新增 `tests/test_hooks.py`（16 条）。

### 为什么这么做

- **fail-open，而且明确不当门禁。** FR-18 写的是"hook 崩溃时原调用继续"。定位上它是
  便利设施：某天 lint 脚本少装一个依赖退出 1，若按 fail-closed 处理，整个 agent 突然
  什么都不能写，而报错藏在 hook 的输出里——用户会以为是 agent 坏了。
- **参数走 stdin，绝不字符串替换。** `command: "black {path}"` 里的 `{path}` 是**模型**
  给的值。把它拼进命令行，等于给模型一个机会写 `a.txt; rm -rf /`，而这个命令拿的是
  用户的 shell 权限。改成 stdin JSON 后，这个注入面直接不存在，代价只是写 hook 时
  多一行 `json.load(sys.stdin)`。
- **配置放 `.agent/hooks.json`。** 那里是受保护路径，agent 写不了。"被 hook 的一方
  不能改 hook 配置"是选位置的主要理由。
- **事件回主线程发。** `Session.write` 用 `len(events)+1` 分配 seq；只读工具跑在线程池里，
  两个线程同时写会撞号，日志出现重复 seq 甚至半行 JSON，恢复时直接解析失败。
  所以 `_dispatch` 只把记录带回来，`_execute` 统一发。
- **失败时补一行 hook 输出。** 只报"退出码 1"，用户还得去翻事件日志才知道 lint 说了什么；
  第一行往往就是原因。
- **输出截 2KB。** 一次 lint 吐两百行是常态，事件日志不该跟着膨胀。

被否决的做法：

- **pre hook 用退出码阻断调用**（像某些 agent 那样用 exit 2 表示 block）—— 和 FR-18 冲突，
  而且会让 hook 变成"事实上的权限系统"，一个配错的脚本就能锁死整个 agent。
- **hook 输出回流给模型** —— 它体积不受控（一次 lint 可能几百行），直接塞进上下文等于
  绕开上下文预算偷偷加量。要让它参与推理，应该走 M7 的外部化 + 检索，而不是从这里开口子。
- **支持 `{path}` 之类占位符** —— 见上，是注入面。
- **按目录级联加载（`.agent/hooks.json` + `../.agent/hooks.json`）** —— 父目录的配置会
  悄悄影响子项目，而"为什么这里多跑了一个 hook"非常难查。先只支持一个位置。

### 怎么验证的

- **16 条全过**。关键断言：
  - `test_failing_hook_does_not_block_the_write`：hook 退出 1，`b.txt` 照样写成，
    `reason=completed`、`denials=0`（hook 失败不算"动作被拒"）；
  - `test_receives_call_as_json_on_stdin`：hook 从 stdin 拿到 `tool` / `arguments` / `phase`，
    并且 pre 阶段**没有** `result` 字段（不是 null）；
  - `test_timeout_kills_and_reports`：`sleep 30` 在 0.3 秒超时被杀，`timed_out=true`；
  - `test_missing_command_is_recorded`：命令不存在 → 记录失败，不抛异常；
  - `test_only_matching_tools_run`：`match` 没命中就一条都不跑；
  - `test_malformed_json_disables_everything_loudly`：配置坏了当"没有 hook"，但必须告警。
- **手工**：`.agent/hooks.json` 配 pre/post 各一条 → 事件流里两条 `ok`；
  把 pre 换成 `sys.exit(1)` → 事件流显示"失败（退出码 1）"，`b.txt` 仍然生成。

### 留了什么

- **hook 没有能力边界**：拿的是用户的 shell 权限、在工作区跑，能联网、能改任何文件。
  `match` 只决定"跑不跑"，不限制"能干什么"。
- **输出不回灌**：格式化改了哪几行、lint 说了什么，模型看不到，可能下一轮又写出同样的
  格式问题。
- **只支持两个钩子点**：没有"模型回复后"、"会话开始/结束"这类点。
- **按工具名匹配，不支持按路径/参数匹配**（比如"只在 tests/ 下写入后跑"）。

---

## 步骤 15 · 压缩的确定性：预算状态也要"重放"（2026-12-06）

### 为什么现在做

步骤 11 把"压缩不确定"记进了风险清单，当时是这么写的：淘汰与否取决于估算值，
而估算值被真实 usage 校准、每轮都在变，所以同样的会话重放可能淘汰出不同结果。

真正致命的场景不是"重放两次结果不同"，而是**恢复**：崩溃后 `--resume`，新的
`ContextBudget` 从 `ratio=1.0` 起步，而崩溃前那个进程已经校准到 1.4。同一批 messages
（事件重放出来的，逐字一致）在两边的体积读数不同，于是淘汰出**不同的段落**。

后果不会报错：模型看到的上下文悄悄变了，它以为自己还在接着刚才的想法做事。
M2 承诺的"重放出来的上下文和崩溃前逐字一致"只兑现了一半——messages 一致，
而真正发给模型的（经过淘汰的那一份）不一致。

### 改了什么

- `context.py`：
  - 拆出 `raw_cost()`（未校准）与 `cost()`（已校准）；
  - `last_raw` 字段；`fit()` 里记录"实际要发出去的那一批"的未校准体积（淘汰后重新算）；
  - `snapshot()` 增 `raw_tokens`（落进事件，供下次重放）；
  - 新增 `warm_up(events)`：按 `model_reply` 事件里的 `(raw_tokens, usage.prompt_tokens)`
    重放校准序列。
- `loop.py`：`resume` 时先 `budget.warm_up(self.session.events)`；`record()` 的分母从
  `last_request`（已校准）改成 `last_raw`（未校准）。
- 测试 +5（`test_context.DeterminismTestCase` 5 条、`test_loop.ResumeBudgetTestCase` 2 条）。

### 为什么这么做

- **预算状态和 messages 一样，都该从事件重建。** M2 定的规矩是"事件是唯一事实来源，
  恢复靠重放，不存快照"。校准系数是同一类东西（由历史 usage 学出来的状态），
  存一份快照反而多一个不一致来源。重放它，天然一致。
- **校准的分母必须是未校准值。** 拿"校准后的估算"去除真实值，等于
  `ratio ← ratio · actual/(raw·ratio)`，收敛过程自我抵消，到哪儿全看初始值。
  这是改这一步时顺手发现的**既有 bug**：之前一直拿 `last_request` 当分母。
- **重放的是"存下来的数字"，不是"重算出来的数字"。** `raw_tokens` 落盘，warm_up 直接读。
  若改成"用当前估算器重算历史 messages 的 raw"，估算器一升级就会让旧会话的淘汰结果
  全变——那是另一条不确定性的路。
- **旧事件没有 `raw_tokens` 就跳过。** 少校准几轮只会让估算偏保守一点；报错或猜值都会
  把"版本差异"变成"运行失败"。

被否决的做法：

- **决策用固定系数（去掉校准）** —— 那等于承认"1 token ≈ 3.5 字符"在中英混排里也准，
  而这正是决策 18 反对的。而且溢出判断会失去准确性：真值比估算高 30% 时，
  raw 只到 100% 就发，实际已经 130% 了，照样 400。
- **把 `ratio` 也写进 meta** —— meta 是"会话级元信息"，`ratio` 是"每轮都在变的中间量"；
  写进去就得处理"上次写到一半"的情况，而重放已经能算出来了。
- **每次 run 开始把 ratio 重置为 1.0（图个"干净"）** —— 这正是 bug 本身。

### 怎么验证的

- **220 通过**（本步 7 条）。关键断言：
  - `test_eviction_matches_after_resume`：线上（已校准）与恢复后（warm_up）对同一批
    messages 淘汰出**逐条相同**的 id；
  - `test_without_history_the_decision_differs`：**反证**——不重放校准（从 1.0 起步）
    时淘汰条数确实不同。没有这条，上面那条可能只是碰巧一样；
  - `test_resume_replays_calibration_from_events`：端到端，`Session.load` 之后 `run()`，
    系数被历史拉高到 1.8（1.0 + 0.4×(3−1)），`samples=1`——这条守的是"接线"，
    漏调 `warm_up()` 不会报错，只会悄悄退化；
  - `test_old_events_without_raw_tokens_are_skipped`：旧会话跳过，不报错。

### 留了什么

- **确定性只对"同一份事件"成立**：中间手改过 meta、或换了估算器版本，结论当然不同。
- **系数只影响估算，不影响结果正确性**：它仍然是个近似，只是现在崩前崩后是**同一个**近似。
- **`warm_up()` 是 O(事件数)**：几千条事件的会话恢复时会多花几毫秒，可忽略。

---

## 步骤 16 · 审批粒度：一次 / 本会话（2026-12-06）

### 为什么现在做

审批最怕的不是"问得太多"或"问得太少"，而是**问得没有信息量**。同一类写入连问五次
之后，第六次（恰好是 `rm -rf`）也会被回车带走——这是审批设计里最经典的自毁路径。

而 `always`（永久批准）一直卡在"写哪个配置文件"上：FR-20 明确规定 agent 不得修改
自己的策略配置，否则模型可以先把"写 .env 需要批准"改成"不需要"，再写 .env。

### 改了什么

- `policy.py`：`grant_key(call)` —— 返回"本会话同类不再问"的键，或 None。
- `loop.py`：`TurnLoop.grants`（内存字典）；`_gate()` 先查授权、再问人；
  `_normalize()` 把 `bool` / `once` / `session` / `deny` 收敛成三态；审批事件增 `scope`。
- `__main__.py`：`ask_user()` 返回三态，提示变成 `[y=这一次 / a=本会话同类都允许 / N=拒绝]`，
  并且**只在允许记忆时**才提供 `a`。
- 测试 +7。

### 为什么这么做

- **只做两档，"永久"明确不做。** `session` 落在内存里：不写 meta、不跨 resume、进程结束
  就消失。它既解决了"重复问"，又不产生一个被悄悄改宽的持久授权。`always` 需要用户拍板
  （改哪个配置文件、算不算违反 FR-20），不该由实现偷偷决定。
- **授权不跨 resume，是刻意的。** 会话可以恢复，注意力不能恢复：用户不在场时批过的范围，
  隔一次崩溃再默默生效，是最难解释的那种授权。测试里有一条专门守它。
- **危险命令不接受会话级授权。** `grant_key()` 对 dangerous/fatal 返回 None，提示里不出现
  `a`，loop 里即使收到 `session` 也降级成 once（第二道保险）。理由是这类操作"可能对、
  也可能灾难"，授权一旦记忆就不再有人看第二眼——这不是麻烦，是它的全部价值。
- **给一个用不了的选项，比不提供更糟。** 如果提示里有 `a`、背后却降级成一次性，
  用户会以为"以后不用管了"，下一条 `rm -rf` 还弹出来，他会以为审批坏了，
  接着开始无脑按 y。
- **粒度按键分，不按整条命令分。** 按整条记太窄（`git status` 和 `git diff` 各问一次），
  按"所有命令"太宽（批了 `git status` 顺带批了 `npm install`）。取中间：`shell:<动词>`；
  写文件合成一个 `write` 键（write_file 和 edit_file 是同一类决定）。
- **`_normalize()` 接受 bool。** `lambda call: True` 是表达"我批准"最自然的写法，
  测试和库调用方都在用；让它们为了三态改写，换来的只是一句更啰嗦的 lambda。
  无法识别的返回值一律按拒绝——fail-closed 要一路贯彻到审批层。

被否决的做法：

- **`always` 写 `.agent/approvals.json`** —— 撞 FR-20，而且 `.agent/` 是受保护路径
  （agent 写不了），要写就得给自己开后门。
- **把授权写进 `meta.json`** —— 它会让"上次批过"跨进程生效。见上：这是最难解释的授权。
- **授权按工具名记（`write_file` / `run_shell`）** —— `run_shell` 太宽：批了 `git status`
  就等于批了任何命令。
- **在 CLI 里做"能不能记忆"的判断** —— 会和 `policy.grant_key()` 变成两份实现，
  改一处忘一处就会出现"提示说可以、实际记不住"。

### 怎么验证的

- **220 通过**（本步 7 条）。关键断言：
  - `test_session_grant_silences_the_same_kind`：第一次 `session`，第二条同类命令一次都没问，
    事件 `scope=session`、理由里有"沿用本会话的授权"；
  - `test_dangerous_command_is_never_remembered`：`rm -rf build` 连答两次 `session`，
    仍然问两次，事件全部 `scope=once`、理由含"不接受会话级授权"；
  - `test_grant_does_not_survive_a_new_loop`：新建 TurnLoop（等价 `--resume`）后重新问，
    `denials=1`；
  - `test_once_keeps_asking` / `test_unknown_answer_is_denied`。
- **手工**：管道里（非 TTY）一律拒绝，`exit=4`，`a` 选项不会出现——这条行为没变。

### 留了什么

- **没有跨会话的"永久批准"**：要做得先答 FR-20（见 PROGRESS 决策 28）。
- **授权没有"撤销"入口**：只能重启进程。会话内撤销要 REPL 那种交互面。
- **`write` 键偏宽**：批一次"写文件"就覆盖整个工作区（受保护路径除外）。
  细到目录级需要"按路径前缀记"，那是另一种粒度，值得单独设计。

---

## 步骤 17 · 打包、版本、错误分类（2026-12-06）

### 为什么现在做

到这一步它已经能干活、懂权限、装得下、接得上、能挂 hook、能给脚本调——但只有一种
用法：站在仓库根目录敲 `python -m guocoding`。想放进 Makefile、pre-commit、CI，
就需要它是一个**普通命令**。同时，"运行失败"这四个字太笼统：`401` 要去换 key、
`429` 等一会儿、`400` 多半是上下文太长、连不上是网线——四件事的下一步完全不同。

### 改了什么

- `pyproject.toml`：setuptools 后端、零依赖、`guocoding = guocoding.__main__:main`、
  版本走 `dynamic`（只写在 `__init__.py`）、`requires-python = ">=3.10"`。
- `--version`（argparse 自带，`SystemExit(0)`，不读 .env、不建会话）。
- `README.md`：能干什么、安装、配置、用法、退出码表、边界。
- `providers.py`：`ProviderError(kind)`、`_kind_for_status()`、`_hint_for_status()`。
- `__main__.py`：`drive()` 多返回一项 `kind`；`_fail(..., kind=)` 让它进 JSON（`error_kind`）。
- 测试 +4（打包元信息、入口可导入、`--version` 不依赖配置、零依赖）。

### 为什么这么做

- **版本只有一份。** 两处各写一个版本号，迟早出现"装的是 0.1.0、跑起来说是 0.0.9"——
  而这种不一致查起来极浪费时间，因为两边看起来都对。用 `dynamic` 从 `__init__.py` 读。
- **`requires-python` 写 3.10 而不是 3.12。** 代码只用到 3.10 就有的东西
  （`X | None`、`Path.is_relative_to`）；写 3.12 会把 3.10/3.11 的用户挡在门外，
  而这个项目本来就是给人读的。
- **`--version` 不读配置。** 否则"我想看看装的哪个版本"会先收到一句
  "没有找到 DEEPSEEK_API_KEY"——那是个很蠢的体验，改起来只要一个 `action="version"`。
- **不引入新的退出码，而是加 `error_kind`。** 0–6 已经用满，再加就得重排整张表
  （所有脚本的判断都要改）。退出码回答"成没成"，分类回答"该改什么"，两个维度不该挤在一起。
- **只在知道类别时输出 `error_kind`。** 给个恒定的 `"unknown"` 会让调用方以为它总能拿到信息。
- **400 里出现 context length 时给一句具体建议。** 服务端的报错文本不会提到
  `DEEPSEEK_CONTEXT_WINDOW` 或"用 offset 分段读"，但我们的代码知道自己的预算机制，
  应该替用户指出方向。

被否决的做法：

- **引 `openai` SDK / `click` / `rich`** —— 零依赖是硬约束（NFR-01）。一个 POST、
  一个参数解析，标准库都够。
- **给不同错误分不同退出码** —— 见上：会重排整张表，收益远小于代价。
- **`pip install` 时把 tests/fixtures 也打进去** —— 装了包的人不需要它们；
  `packages = ["guocoding"]` 明确只装运行时代码。
- **不写 README，靠 PROGRESS.md 当门面** —— PROGRESS 是"给自己看的进度账"，
  别人（或三个月后的自己）第一次进来要的是"这是什么、怎么跑"。

### 怎么验证的

- **220 通过**。关键断言：`pyproject` 里没有静态 `version` 且 `dynamic == ["version"]`、
  `__version__` 形如 `x.y.z`、`dependencies == []`、`--version` 打印后 `SystemExit(0)`。
- **手工**：`python -m guocoding --version` → `guocoding 0.1.0`；
  `DEEPSEEK_BASE_URL=http://127.0.0.1:9 ... --json` → `exit=1`、
  `{"ok": false, "reason": "failed", "error_kind": "network", "error": "运行失败：连不上 DeepSeek……（网络/代理/证书问题）"}`。
- **没验证成的**：`pip install -e .`——沙箱里的解释器没有 setuptools，也连不上 PyPI
  去下载构建依赖。这部分只能按"结构正确 + 入口可导入"间接保证，已记进风险清单。

### 留了什么

- **没有评测集**：改提示词/策略后只能手跑几个场景判断"有没有变差"。这是 M5 的下一个真缺口。
- **没有跨平台冒烟**：Windows 上跑的；Linux/macOS 的差异点在 `kill_tree`、
  `shell=False` 的 argv 切分、路径分隔符，都还没在真机上验过。
- **没有常驻 REPL**：一次进程一次任务；`--resume` 能接着跑，但不能连续对话，
  所以"会话内切模式"也做不了。
- **`error_kind` 只覆盖 provider 层**：存储错误（`SessionError`）、hook 失败、
  工具内部异常仍归到 `unknown`。

## 步骤 18 · 端到端评测集：把"没变坏"变成一条命令（2026-12-06）

### 为什么现在做

改一句提示词、调一个默认值、动一条策略分支之后，唯一的判断方式是手跑三五个场景，
然后凭感觉说"好像没变差"。这不是判断，是回忆。而前面几批恰好都在改**行为**：
审批默认值、淘汰触发线、卡片的 `expected` 语义、退出码表——每一项都可能把别处碰坏，
每一项都没有证据。

先做评测集而不是先做子代理/MCP，还有一层现实理由：那两件都是加新代码，
而评测集是给已有的四千多行代码装一道护栏。护栏越晚装，之后每加一个功能都要
在"不知道有没有碰坏"的状态下往前走一步。

### 改了什么

新增 `evals/`（907 行，刻意放在包外面——它是开发工具，不该被 `pip install` 进去）：

- `evals/cases.py`：`Case` / `Expect` / `EventCheck` 三个数据类和 15 个用例。
  用例是纯数据：初始文件、用户指令、假模型剧本、期望结局。
- `evals/run.py`：
  - `run_case()`：`mkdtemp` → 建工作区 → 写剧本到**工作区外** → 起
    `python -m guocoding --fake <剧本> <args> <prompt>` → 收 stdout/stderr/退出码 → 断言；
  - `_child_env()`：清掉 `DEEPSEEK_*`、`PYTHONPATH` 指向仓库根、`PYTHONIOENCODING=utf-8`；
  - `_check()`：退出码 → 文件 → stdout 片段 → JSON 形状与字段 → 事件流 → 会话状态；
  - `_report()`：逐用例一行（通过/失败 + 一句话 + 耗时），失败把每条「期望 vs 实际」列出来。
- `tests/test_evals.py`（7 例）：全量用例必须过、用例名唯一、**四条反面自检**、
  两次运行工作区不同。

15 个用例覆盖：基础读循环、单点编辑（旁证另一个文件没动）、新建文件、
ask 模式非交互被拒、read-only 直接拒、`.env` 连 full-auto 也拒、`../` 越界、
计划模式只出计划、未知工具整批拒绝后改道、步数用尽、上下文溢出、
`--json` 单对象、`--jsonl` 末行 result、悬挂写操作恢复被拒、hooks 自动加载并执行。

### 为什么这么做

**为什么用写死的剧本，而不是接真模型。**

真模型每跑一次都不一样：措辞变了（"改好了" vs "已经改完"）、做法也会变
（这次先读文件，下次凭记忆直接改）。为了让它稳定，断言只能写成
"final_text 里大概提到了 a.txt"——这种断言既拦不住真正的回归（把 `a.txt` 改成
`b.txt` 它也过），又会在模型换版本时集体变红。一个会自己抖的评测集，
红过两次之后就没人看了。

剧本写死之后，红了只可能是一个原因：**我们的代码变了**。这正是回归基线该有的性质。
"模型够不够聪明"是另一个问题，需要另一套东西（要 key、会漂、不能进必过集合）——
这条边界写进了 `evals/__init__.py` 和 PROGRESS 的风险表，免得以后有人拿它当模型榜单用。

**为什么每个用例都要起一个子进程，而不是直接调 `TurnLoop`。**

`TurnLoop` 是库，很多行为根本不在它里面：argparse 把 `--plan` 和 `--no-plan`
互斥、`resolve_policy` 的三级优先级、`_fail()` 的六条出口、`exit_code_for` 的码表、
`Emitter` 决定哪句话走 stdout。直接调库的话，这些全部绕过去了——而它们恰好是
"脚本调用方唯一能看见的东西"。评测集的价值有一半就在这里：它测的是**用户/脚本
真正接触的那一层**。

代价是慢（15 个用例 6.3 秒 vs 单元测试 16 秒里的大部分）。这个代价付得起，
因为它一个月也跑不了几次全量，而每次省下的是"手工点五个场景"。

**为什么工作区外的路径也要断言。**

`escape_workspace` 用例除了看退出码，还检查 `tmp` 目录下有没有 `escape.txt`。
只断言"退出码 4"是不够的：可能策略判了拒绝、事件也记了 deny，但工具层的
`resolve_path` 有 bug，文件已经写出去了。那种情况下退出码完全正常，
而用户的另一个项目已经被污染。**"不该发生的事没发生"比"该发生的事发生了"更重要**，
所以 `Expect.files` 支持 `None`（必须不存在），`outside_absent` 专门查越界泄漏。

**为什么评测器自己也要被测。**

这是这次唯一"反直觉"的设计：`tests/test_evals.py` 里有四条用例，故意把期望写错，
要求断言引擎必须报红。因为一个坏掉的评测器，表现是**永远绿**——
它比没有评测器更危险，它给出的是虚假的安全感，还会让人放心地删掉手工验证。

四条分别验证：退出码比较、文件内容比较、"必须不存在"的反向逻辑、事件匹配。
只要其中一条哪天退化成"永远通过"，这四条里就有一条会红。

被否决的做法：

- **用 `pytest` 参数化，一个用例一个 test** —— 项目一直是 `unittest`，
  多一个测试框架就多一个开发期依赖；而且失败时我要的是"一份清单 + 现场"，
  不是 15 个各自孤立的 traceback。
- **把评测集放进 `tests/`** —— 目录一混，界线就没了：`tests/` 的用例改实现时该跟着改，
  `evals/` 的用例改实现时**不该**跟着改（它是一份对外契约）。分开放，改之前会想一下。
- **复用 `fixtures/*.json` 当剧本** —— 那些是手工演示用的，演示脚本为了"看得清楚"
  会有额外的读、额外的说明文字；评测用例要为"最小路径"服务，两者会长成不同形状。
  共用一份的结果是演示变难看、评测变啰嗦。
- **让评测器自己造 `.agent/` 会话并复用** —— 会引入"这次跑的结果依赖上次的残留"，
  正是 `WorkspaceIsolationTestCase` 要防的东西。

### 怎么验证的

- `python -m evals.run` → **15 通过 / 0 失败，6.3s**。
- `python -m unittest discover -s tests` → **227 通过 / 1 跳过**（原 220 + 新增 7）。
- 反面自检是真的会红：把 `edit_one_line` 的期望文件内容改成别的，跑出来是
  `✗ 文件 main.py：期望 '…a + b…'，实际 '…a - b…'`，退出码仍是 0——
  说明失败定位到了"哪一条断言"，而不是笼统的"用例失败"。
- 写用例时被自己的断言抓住两次，代码都是对的、断言是错的：
  ① `plan_only` 原来断言"有 `plan_mode` 事件"，实际上那条事件只在**批准后关闭**
  计划模式时才发（开启是 CLI 参数，不是事件）；
  ② `resume_dangling_declined` 原来断言"没有 `model_reply`"，但历史事件里本来就有一条，
  恢复时只是重放、不新增。两处都改成"总数不涨"，语义更准，也顺带证明了
  断言粒度够细。

### 留了什么

- **只覆盖离线路径**：15 个用例全用写死剧本。模型漂移、提示词好坏、真实工具链
  （真跑 `python -m unittest`、真改多文件）都不在基线里。真模型评测需要 key，
  结果会漂，不能进必过集合——要做得另起一套，标记成"对比用"而不是"通过/失败"。
- **没有崩溃类用例**：硬杀进程已在 `tests/test_crash.py` 里用真子进程覆盖；
  评测集里的恢复用例是**手工构造的会话**，不是真杀出来的。两种都测了"恢复逻辑"，
  但"杀在写文件中间、然后恢复"这条完整链路还没有端到端用例——它需要能精确控制
  杀进程时机，比现在的评测器复杂一档。
- **没有时延断言**：只记了每个用例的耗时，没有阈值。哪天某个用例悄悄从 0.4s
  变成 8s，现在的报告不会报警。
- **跨平台仍是空的**：评测集在 Windows 上跑通，Linux/macOS 上 `kill_tree`、
  `shell=False` 的 argv 切分、路径分隔符都还没在真机上验过。这一条要靠一台真机，
  不是靠写代码。

## 步骤 19 · 常驻 REPL：把"会话内切模式"补上（2026-12-06）

### 为什么现在做

M1 收口时留了一个明确的洞：**会话内切不了模式**。用户跑起来之后发现
"这个任务其实应该只读"，只能退出、重新起一次进程、再重新读一遍上下文。
`--resume` 能救一半（它会把模式一起恢复），但"恢复"要求先退出，
在交互使用里这是最别扭的一段。

评测集做完之后先做这个而不是先做子代理，理由很实在：REPL 是**用户每天直接接触的那一层**，
而子代理是"给 agent 省钱"的基建。人先好用，机器再聪明。

### 改了什么

新增 `guocoding/repl.py`（约 290 行）：

- `Repl` 类：`run()`（输入循环）、`_turn()`、`_run_once()`、`_offer_plan()`、
  `_command()`、`_set_mode()`、`_set_plan()`、`_status()`、`_prompt()`、`_banner()`。
- `run_repl(loop, session, emitter, first=None)`：给 `__main__` 的唯一入口。
- `CLI`：`--repl` 开关；与 `--json`/`--jsonl` 互斥（返回 2）；可以不带指令；
  `--repl "第一句"` 直接把这句话当首问。
- `loop.py`：新增 `self._restored`（构造时快照 `session.resumed`，首次 `run()` 后置 False），
  把"接管历史"和"事件列表非空"拆开；悬挂调用检查从 `if resumed:` 里**搬到每轮都做**。

15 条测试见 `tests/test_repl.py`。

### 为什么这么做

**为什么 REPL 不新建一套上下文机制。**

`TurnLoop.run()` 本来每轮都从 `session.events` 重放 messages（M2 的设计）。
所以"连续对话"不需要任何新东西——同一个 loop 对象连续 run，上下文天然连续。
如果为 REPL 造一个"对话管理器"来维护 messages，就会有两份状态（loop 里重放出的、
管理器里持有的），而两份状态一定会打架。这跟 M2 拒绝存 messages 快照是同一条理由。

代价是每轮都要重放全部事件：几千条事件的会话，每轮开头扫一遍列表。
这个代价现在付得起（REPL 一般几十轮就结束），但它是一条真实的边界，已记进风险表。

**为什么要把 `_restored` 和 `resumed` 分开。**

这是这次唯一一个"先写出来、跑起来才发现的" bug。

`run()` 原来写的是 `resumed = self.session.resumed`，而 `Session.resumed` 就是
`bool(self.events)`。REPL 里第二轮开始事件列表就非空了，于是：
每轮都会发一条 `resume` 事件（日志里看像"每句话都在恢复"），
并且每轮都执行 `budget.warm_up(events)`——把同一批历史样本的校准值反复平滑进去。
真模型下 ratio 会渐渐被拉向历史平均值，淘汰决策随之偏。

修法是把"谁在什么时候接管历史"变成 loop 自己的状态：构造时看一眼
`session.resumed`（只有 `--resume` 才会在构造前就有事件），首次 `run()` 之后置 False。
这样"从磁盘恢复"只发生一次，"同一进程里接着说"不会伪装成恢复。

同一段代码里还顺手修了旁边一个对称的问题：**悬挂检查不能只在恢复时做**。
REPL 里 Ctrl+C 打断一轮，同样会留下"有 tool_call 没有 tool_result"的调用；
那种 messages 发给真实模型是直接 400。所以悬挂检查从 `if resumed:` 里搬出来，
每轮无条件做——它本来就只是"扫一遍事件列表找没配对的调用"，成本可以忽略。

**为什么 Ctrl+C 要 REPL 自己接住。**

`__main__.drive()` 把 `KeyboardInterrupt` 翻译成退出码 3，那是**一次性模式**的正确行为
（任务被打断了，进程该退）。但 REPL 里同样的异常意味着"我不想让它继续这一轮"，
不是"我要关掉整个会话"。让它冒上去的后果是：用户按一次 Ctrl+C，丢掉已经读进上下文的
所有东西，还得重新描述需求。

代价是中断后的会话状态记成 `interrupted`——下一轮 `run()` 开头会写成 `running`，
所以只有"中断后立刻退出"时才会看到这个状态。这个代价是合理的。

**为什么 `/mode` 要立刻写 meta。**

`run()` 每轮开头会统一写一次 `meta.mode`，但"切完模式、人还没发下一句就被杀掉"
是一个很常见的时刻（Ctrl+C 停在提示符上）。不立刻写的话，恢复出来是旧模式，
而用户脑子里记的是新模式——"我明明设了只读"。这跟 M1 的决策 16（模式优先级）
是同一件事的另一面：**记录必须跟上用户最后一次明确表达**。

**为什么提示符里带模式。**

`guocoding[read-only]> ` 比 `> ` 多占十几个字符，但它是这个界面里最便宜的一道提醒。
交互模式最容易犯的错是"以为现在是 ask，其实是 auto-edit"，然后一路回车看着它改文件。

被否决的做法：

- **`guocoding repl` 子命令而不是 `--repl`** —— 只有一个子命令时，argparse 的子解析器
  只带来一层缩进和一堆 `set_defaults(dest=...)` 的坑；而 `--repl` 能保住
  `guocoding "读一下 a.txt"` 这个主用法一个字都不用改。
- **在 REPL 里给每轮打完整的用量总账** —— 每轮打四行会在长会话里把真正的内容冲掉。
  折中成一行小字（本轮 token + 上下文占用），详细账放 `/status`。
- **`/undo`、`/clear`、`/model`** —— 三个都是"看起来很交互"的功能，但每个都要新状态：
  `/undo` 要能回滚文件（这已经不是 agent 的职责），`/clear` 要能改事件日志（撞 M2 的
  "事件是唯一事实来源"），`/model` 要中途换 provider（预算校准序列就失效了）。
  给用不了的命令比不给更糟。
- **`/exit` 时自动 `--resume` 下次继续** —— 会话本来就是落盘的，用户随时可以
  `--resume last`。自动"接着上次"会让"我以为开的是新会话"变成一种沉默的意外。

### 怎么验证的

- `python -m unittest discover -s tests` → **242 通过 / 1 跳过**（新增 15 条 REPL 测试）。
- `python -m evals.run` → 15/15（这次改的是 `loop.run()` 的 RESUME 段，必须回归）。
- 手工：`--repl` 连跑两轮，第二轮 token 从 2,374 涨到 3,589、且没有 `resume` 事件
  ——说明历史真的在、且没有被误判成恢复；
  `/mode auto-edit` 之后写 `b.txt` 成功，审批事件是 `allow（auto-edit）`；
  `--repl --resume last` 恢复 6 条历史后直接答出 `secret = 7`，没有重读文件。
- 计划批准路径：`/plan on` → 模型交计划 → 问"批准吗" → `y` → 同一会话里接着跑，
  第二轮的上下文里能看到原计划全文（测试断言的是 `provider.received[2]` 的内容，
  不是"跑完了"）。

### 留了什么

- **每轮全量重放**：会话跑到几百轮时，每轮开头扫一遍全部事件会成为可见的延迟。
  真要解决得做增量重放（记住上次重放到哪条），但那会和"恢复时必须逐字一致"
  产生第二份状态——上一节刚拒绝过的那种。归到 M7 一起想。
- **REPL 里没有 `/steps`**：`--max-steps` 只能在命令行定。交互时"这一轮多给它几步"
  是个合理需求，但那要改 `loop.max_steps` 并解释"下一轮才生效"，容易误读。先不做。
- **中断后没有 `/continue`**：被打断的一轮，上下文还在，但"接着刚才那步继续"
  需要重新描述。现在只能自己把话说完。
- **跨平台仍未验证**：REPL 用了 `input()` 和 `isatty()`，Windows 上跑通了，
  Linux/macOS 的终端行为（Ctrl+D、行编辑）还没在真机上确认。

## 步骤 20 · 只读子代理：把上下文外包出去（2026-12-06）

### 为什么现在做

M3 的上下文预算是"装不下时丢掉最旧的工具输出"，那是**减法**。做减法有个硬底：
最近一轮不能丢，而"最近一轮读了三个文件"本身就可能占掉窗口的一大半。
到那时只能报 `context_overflow`，让用户拆任务——等于承认这个 agent 干不了这活。

子代理是同一件事的**除法**：把"读五个文件凑一个结论"这段过程整个放到另一条上下文里，
主 agent 只收到几百字的结论。这是上下文预算之后最实在的一次容量提升，
也是 M4 里唯一一件"改变 agent 能力形状"的事（MCP 是加工具，ACP 是换外壳）。

M5 的两件（评测集、REPL）都做完了，评测集成了一道护栏——正好用它护航这次改动。

### 改了什么

- 新增 `guocoding/subagent.py`（约 170 行）：`Subagent`（`run()`）、`SUBAGENT_PROMPT`、
  `DEFAULT_MAX_STEPS=6`、`OUTPUT_CAP_CHARS=8000`、`READ_TOOL_NAMES`。
- `tools.py`：`TASK_SPEC`（单独放着，因为它是可选工具）；`SERIAL_TOOLS` 加 `"task"`。
- `loop.py`：
  - `system_prompt=` 参数，`run()` 用它重放 system 消息；
  - `subagent=` 参数：为真时把 `task` 挂到 **tools 的副本**上、把 `TASK_SPEC` 追加到
    `tool_specs`；
  - `_run_subagent()`：转给子代理并发一条 `subagent` 事件；
  - `_required` 改从 `self.tool_specs` 生成；
  - `_has_side_effect()` 对 `task` 返回 False。
- `policy.py`：`SUBAGENT_TOOLS`；plan / read-only 放行；`ALLOW` + 风险 `low`。
- `__main__.py`：`build_provider` → `build_providers()`；`--subagent`；剧本支持双形状。
- `evals/`：`Case.script` 支持 dict；`EventCheck.content_lacks`；新用例 `subagent_offload`。
- `tests/test_subagent.py`（14 例）。

### 为什么这么做

**为什么子代理是"另一个 `TurnLoop`"，而不是在主循环里加一段特殊逻辑。**

它本来就是 agent：要发起多轮模型调用、要执行工具、要把结果喂回去。
在主循环里内联这些，等于把 `run()` 复制一遍——两份状态机，改一处漏一处。
复用 `TurnLoop` 之后，子代理自动获得了路径边界、参数校验、预算、事件结构
（虽然它的会话是内存里的），我们只需要控制它**能用什么**（工具白名单）和
**能跑多久**（`max_steps`）。

但这带来一个必须处理的问题：主循环的 `_emit` 是往主 session 写的。
子代理如果复用主 loop 的 `_emit`，它的工具输出就会进主会话——那正是要避免的。
所以子代理用自己的 `Session.memory()`，主循环只在它返回之后补一条 `subagent` 事件。

**为什么只读。**

两个理由，都是关于"委派"这件事本身：

1. 审批是给人的，而人一次只能看一件事。子代理每写一个文件就弹一次审批，
   用户会开始无脑按 y——那比不审批更糟。
2. 委派真正的风险不是"子代理做错事"，而是"主 agent 把不该外包的判断外包了"。
   只读把损失上限压到"一段不准确的结论"，而不是"一个被改坏的文件"。

只读的实现是双层的：工具清单里没有写工具（模型看不见），`self.tools` 里也没有
（模型硬试会被 `_validate` 报"未知工具"，整批不执行）。测试里专门测了第二层，
因为"看不见"和"用不了"是两件事。

**为什么 `task` 要串行。**

它没有副作用，看起来完全可以并行。两个原因否掉了：

1. 子代理内部是一整轮对话（6 步 = 6 次模型调用）。两个并行就是 12 个并发请求，
   直接撞限流；而限流的报错会以 `ProviderError` 出现在子代理里，主 agent 只能看到
   "子代理运行失败"——排查成本很高。
2. `_emit` 的 `seq` 是 `len(events)+1` 在主线程分配的。`_execute` 的注释里写过
   这个坑：线程池里两个工具同时发事件会撞号，日志出现重复 seq。`task` 要发
   `subagent` 事件，所以它必须在主线程跑。

**为什么子代理默认关闭。**

它每次多花一整轮完整对话的钱（6 步 ≈ 6 次请求）。默认开启的后果是：用户以为
"就是读个文件"，账单上多了一次完整对话。这个项目一直在说"用户显式选择"，
所以给一个 `--subagent` 开关。代价是它不够常用——但"默默花钱"比"不常用"更糟。

**为什么结论要截断，而且要说出来。**

子代理一次可以吐 16KB。不截，"外包"就白做了：省下的 token 原样回到主上下文。
截了但不说，主 agent 会把半句话当完整结论用——那比"没拿到"更危险，因为它会
基于不完整的信息改文件。所以 `TRUNCATED` 标记和 `truncated=true` 都要有。

**为什么假模型需要 `{"main":…,"sub":…}` 这种形状。**

`FakeProvider` 是一个线性脚本 + 一个游标。两个 agent 共享一个实例时，子代理会把
主 agent 的下一步吃掉，于是主 agent 拿到的是"本该给子代理的那句话"。
表现不是报错，是**模型乱答**——那比报错难查十倍。

所以剧本文件允许多带一层：纯数组仍是老格式（一个 agent），对象则是两个 agent 各一份。
真模型不需要这个：`DeepSeekProvider` 无状态，"再发一次请求"就是全部。

被否决的做法：

- **给子代理开 `run_shell`（只读命令）** —— `git status`、`grep` 看起来只读，
  但"只读命令"的判定在 `classify_command` 里是白名单，而白名单是粗筛（决策 15）。
  给一个只读 agent 一件"大部分时候只读"的武器，等于把整个只读承诺建立在白名单上。
- **让子代理继承主对话的一部分上下文** —— 那要做"上下文摘要"，而摘要本身就是
  一次模型调用 + 一段可能失真的压缩。现在的做法（只给一句话）更笨，但边界清楚：
  子代理看到什么，完全由 `prompt` 决定。
- **子代理并行（线程池）** —— 见上：限流 + `seq` 撞号。真要并行，得先有"每轮请求
  排队"这一层，那是另一个工程。
- **`task` 的结果直接拼进主 `messages` 而不走 `tool_result`** —— 那样它就绕过了
  `tool_call_id` 的配对，恢复时重放会缺一条，模型会认为结果丢了。
- **默认开启子代理** —— 见上。

### 怎么验证的

- `tests/test_subagent.py` 14 条全过。最关键的一条是上下文隔离：让子代理读一个
  400 行的文件，然后断言主 agent 第二轮收到的 messages 里
  **最长的一条消息比文件本身短**，且不含 `line 300: some content here`。
  这个断言能抓住"结论回来了但原文也回来了"这种最隐蔽的失败。
- `python -m evals.run` → **16/16**（新增 `subagent_offload`，包括
  `content_lacks` 断言）。
- `python -m unittest discover -s tests` → **256 通过 / 1 跳过**。
- 手工：`--subagent --fake` 双剧本跑通，事件流是
  `approval(task, allow/low) → subagent(ok, 56 chars) → tool_result`，
  主 agent 那一步的 `tool_result` 只有 56 字符；子代理读的整个文件留在它自己的
  内存会话里，没有回流。
- 顺手抓到一个 bug：`_required` 原来从**入参** `tool_specs` 生成，加了 `task` 之后
  它的必填参数不在校验表里（模型漏了 `prompt` 也能通过校验，然后在实现里炸）。
  改成从 `self.tool_specs` 生成，测试里断言 `_required["task"] == ["prompt"]`。

### 留了什么

- **同步阻塞**：主 agent 调 `task` 时整轮等着。子代理跑 6 步，主 agent 就停 6 步。
  并行多子代理是 M4 后半段的事，且要先解决限流。
- **结论没有二次校验**：主 agent 直接拿它当事实。子代理读错文件、漏了分支，
  主 agent 不会知道——它没有任何"这个结论可信吗"的信号。
- **`prompt` 是唯一接口**：子代理不知道主对话在干什么。这让"用它"变成一种
  提示词技巧（要写清"找什么、要什么形式的结果"），而不是一个可靠的 API。
- **没有子代理的事件日志**：它跑在 `Session.memory()` 里，过程不可回溯。
  调试时只能看主会话里那条 `subagent` 事件（只有规模，没有内容）。
  这是"外包"的代价，但也是一个真实的排查难点。

## 步骤 21 · MCP client：工具不再只有六个（2026-12-06）

### 为什么现在做

到这一步 agent 的能力边界是**写死的六个工具**。用户想让它在自己的工具链里干活
（查数据库、调内部 API、开浏览器），只能等我们改代码。MCP 是这件事的标准答案：
服务器由别人提供，我们只当客户端。

这也是 M4 里最后一件"大东西"。做完之后 M4 只剩 ACP——而 ACP 是换外壳，
不改能力。所以这一步做完，"agent 能干什么"这件事就从封闭变成开放的了。

### 改了什么

- 新增 `guocoding/mcp.py`（约 460 行）：
  - `McpClient`：`start()`（起进程 + `initialize` + `notifications/initialized`）、
    `_pump()`（后台线程读 stdout 进队列）、`_send()` / `_read(timeout)`、
    `_request(method, params)`（按 id 匹配）、`list_tools()`、`call_tool()`、`close()`；
  - `McpTool`：`full_name`（`mcp__<server>__<tool>`）、`spec`（转 function calling）、
    `__call__(*, root=None, **arguments)`；
  - `McpRegistry`：连接多个服务器、统一 `close()`；
  - `load_config` / `load_mcp`：读 `.agent/mcp.json`，坏条目只告警。
- `loop.py`：`_is_serial()`（`SERIAL_TOOLS` ∪ `mcp__` 前缀）；`_execute` 两处判断改用它；
  `_has_side_effect()` 对 `mcp__` 返回 True。
- `__main__.py`：`--no-mcp`；加载配置并把工具并进同一张表；`finally` 里关所有子进程。
- `evals/cases.py`：新增 `mcp_tool_registered`（真子进程 + 真配置）。
- `tests/test_mcp.py`（23 例）。

### 为什么这么做

**为什么自己写，不引 MCP SDK。**

stdio 传输的协议就三件事：一行一条 JSON、请求带 `id`、响应按 `id` 回来。
`tools/list` 和 `tools/call` 各一个方法。整个客户端 460 行里有 300 行是注释和
错误处理，真正的协议逻辑不到 100 行。引 SDK 换来的是"多一个依赖 + 多一份版本
兼容问题"，而这个项目的硬约束是零依赖（NFR-01）。

**为什么读响应要开会话线程。**

`readline()` 没有超时。管道在 Windows 上不能用 `select`（只能对 socket 用），
所以我一开始想"每个请求包一层线程"——那样每个请求都要新建线程，比一个常驻
读线程重得多，而且请求和响应的配对还得在多个线程间同步。

最后的形状是：**一个常驻读线程把行推进队列，主线程 `queue.get(timeout=)`**。
超时、EOF、乱序全都自然掉出来了：超时是 `queue.Empty`，服务器退出是队列里收到
一个 `None`，乱序靠 `id` 匹配时跳过。

**为什么按 id 匹配，而不是"读下一条"。**

服务器可以在任何时候发通知：日志、进度、resources 变更。它也可能因为我们发了
两个请求而先回后一个。只要假设"下一条就是我要的"，这两种情况都会把响应配错——
而配错的后果是**模型拿到另一个工具的返回**，那种 bug 在日志里看起来完全正常
（`ok=true`、有内容），只有结果本身是错的。

**为什么外部工具三处都按最坏情况处理。**

`mcp__fs__write` 会写什么？`mcp__net__fetch` 会连哪？我们不知道。
三处判断各自保守，理由是同一个：

1. **策略**：落到"未知工具 → ask"的兜底上。不给它一个"外部=可信"的默认值。
2. **悬挂**：恢复时算作有副作用（要问一句），因为"它可能已经写过了"。
3. **并发**：串行。同一个服务器上并发两个调用，某些实现会把请求响应搅乱。

三处都保守的代价是"用起来烦一点"。反过来（任何一处乐观）的代价是"某天它
静默地改了东西/配错了响应"——那种事故查起来比多按几次 y 贵得多。

**为什么工具名一定要加前缀。**

外部工具叫 `read_file` 是完全可能的（MCP 官方 filesystem 服务器就有类似的）。
撞名的后果不是报错，是**静默地调到了另一个东西**：模型以为在读本地文件，
实际把路径发给了远程服务。这种错从事件日志上看不出来（`name=read_file`、
`ok=true`），只能从"结果怎么不对"倒推。

前缀还顺带带来了两件事：日志里一眼看出这是外部调用；policy 可以用前缀统一判定，
而不必维护一张"哪些是外部工具"的动态表。

**为什么 `McpTool.__call__` 要收一个用不到的 `root`。**

主循环给每个工具都注入工作区（路径边界的锚点，见决策 1）。外部工具不需要它——
它的工作目录由服务器决定。但**它必须能接受这个参数**，否则每次调用都会撞成
`TypeError`，被 `_dispatch` 收成一条"参数不匹配"的失败结果。那条错误看起来像是
模型的错（模型会以为自己参数给错了，然后改参数重试），实际上是我们接口没对齐。

被否决的做法：

- **把 MCP 工具塞进 `TOOLS` 模块字典** —— `TOOLS` 是模块级的，改它会让同进程里
  所有 loop 都受影响（包括没配 MCP 的测试）。改成在 `main()` 里合并出一份副本。
- **`tools/list` 失败就让整个 agent 退出** —— 那是把扩展当成了地基。一个写错的
  `mcp.json` 不该让 `guocoding "读一下 a.txt"` 都跑不了。
- **给 MCP 工具默认放行** —— 见上。想让它在 CI 里能用，应该是显式的预授权
  （已记进待拍板），而不是"外部工具天生可信"。
- **捕获服务器 stderr 并存进事件** —— 要么开第二个读线程（复杂度翻倍），要么
  缓冲区写满把服务器阻塞住。现在让它直接继承父进程的 stderr：服务器的日志
  原样显示给用户，零代码。
- **支持 resources / prompts / sampling** —— `sampling` 是服务器反过来请求模型，
  主循环没有反向通道；`resources` 和我们"工具即函数"的形状对不上。做了不用，
  比不做更容易误导人（用户会以为能用）。

### 怎么验证的

- `tests/test_mcp.py` 23 条全过。最有价值的三条：
  - **超时不挂起**：让服务器收到请求但不回复，`timeout=0.4`，断言抛 `McpError`
    且在 0.4 秒左右返回。这条能抓住"`readline()` 阻塞"这类最恶心的实现错误。
  - **服务器启动即退出**：`python -c "pass"`，断言告警里出现「关闭了连接」。
    这比"起不来"隐蔽得多——进程明明启动成功了。
  - **`--no-mcp` 真的不起进程**：配一个"一启动就写标记文件"的服务器，
    断言给了 `--no-mcp` 之后标记文件不存在。只看代码里的 `if` 是不够的，
    必须看进程有没有真的被拉起来。
- `python -m evals.run` → **17/17**（新增 `mcp_tool_registered`：真子进程 +
  真配置，走完「配置 → 工具注册 → 策略拒绝 → 退出码 4」）。
- `python -m unittest discover -s tests` → **279 通过 / 1 跳过**。
- 手工：`--no-mcp` 跑 `fixtures/basic.json` 行为与之前逐字一致（本地工具没被碰）。

### 留了什么

- **headless 下 MCP 工具用不了**：外部工具落到「未知工具 → 问人」，而非交互环境
  按拒绝处理。所以 CI 里配了 MCP 也是白配。这是 **fail-closed 的直接后果**，
  不是 bug——但它是这一版最明显的可用性缺口，已记进待拍板（要不要一个预授权机制）。
- **协议版本写死**：`initialize` 固定发 `2025-06-18`。服务器若只支持更老的版本，
  我们仍按这个版本解析（`tools` 的形状一直没变，实际风险低，但不为零）。
- **content 块只展开 text**：图片、资源块只留一行「（image 内容，未展开）」。
  把这些塞进文本上下文既没意义，体积也不可控。
- **没有 servers 级别的健康检查**：服务器在会话中途死掉，要等到下一次调用才会发现，
  而那时模型的这一轮已经浪费了。
- **ACP 没做**：M4 的最后一件。它需要真实客户端才能验证，所以做之前得先确定宿主。

## 待补的实录（做完就写，别攒）

- **M4 剩余**：ACP server（需要真实客户端）。
- **M5 剩余**：跨平台冒烟（Linux/macOS 真机）。
- **M3/M1 已收口**；`always` 需要拍板 FR-20；溢出后的续做路径归 M7。
