# guocoding

一个能读懂、能改、能恢复的本地 coding agent。**纯标准库，零第三方依赖**，用来学
agent 循环本身而不是学某个框架。

## 它能做什么

- 读写文件（大文件可分页读）、找文件、搜文本、跑命令
- 四档权限：`read-only` / `ask` / `auto-edit` / `full-auto`，外加**计划模式**
- 危险命令分四级：毁灭性（四档全拒）、危险（至少问人）、白名单、普通
- 上下文有预算：每轮报用量、超 70% 淘汰最旧的工具输出、装不下就明确停下
- 断了自己接得上：事件逐行落盘，`--resume` 重放恢复
- 能被脚本调用：退出码表意，`--json` 出单个对象，`--jsonl` 出事件流
- 能连续对话：`--repl` 常驻交互，`/mode` 当场切权限、`/plan` 切计划模式
- 能把调研外包：`--subagent` 给一个只读子代理，它读过的原文不占主上下文
- 能接外部工具：`.agent/mcp.json` 声明 MCP 服务器，工具以 `mcp__<服务器>__<工具>` 出现

## 安装

```bash
pip install -e .        # 装成命令 guocoding；也可以不装，用 python -m guocoding
```

Python 3.10+。没有任何第三方依赖。

## 配置

在项目根目录建 `.env`：

```
DEEPSEEK_API_KEY=sk-...
DEEPSEEK_MODEL=deepseek-flash
```

可选：`DEEPSEEK_CONTEXT_WINDOW`（默认 128000）。

## 用法

```bash
guocoding "读一下 a.txt，把里面的 TODO 列出来"
guocoding --mode read-only "这个项目是干什么的"
guocoding --plan --mode auto-edit "给 a.txt 加个标题"     # 先出计划，批了再动手
guocoding --resume last                                   # 接着上次的会话
guocoding --sessions                                      # 看有哪些会话
guocoding --json "..."                                    # 给脚本调：stdout 只有一个 JSON
guocoding --fake fixtures/basic.json "读一下 a.txt"         # 离线演示，不花钱
guocoding --repl                                          # 交互模式：连续对话
guocoding --repl --resume last                            # 接着上次的会话继续聊
guocoding --subagent "在 src 里找出所有读环境变量的地方"     # 调研外包给只读子代理
guocoding --no-mcp "..."                                  # 忽略 .agent/mcp.json
```

MCP 服务器写在 `.agent/mcp.json`（agent 自己改不了这里）：

```json
{
  "servers": {
    "fs": {"command": "npx -y @modelcontextprotocol/server-filesystem .", "timeout": 20}
  }
}
```

启动时会打印 `MCP：N 个工具（M 个服务器）`。外部工具默认要审批——我们不知道它会写什么。

交互模式里的命令：

```
/mode <档位>     read-only / ask / auto-edit / full-auto
/plan [on|off]   开关计划模式（开启后只读，先出计划，批了同一会话里接着做）
/status          当前模式、事件数、上下文用量
/exit            退出（Ctrl+D 也行；Ctrl+C 只打断当前这一轮）
```

跑评测集（15 个端到端用例，改完行为之后跑一遍）：

```bash
python -m evals.run
```

退出码：`0` 成功 / `1` 运行失败 / `2` 配置或参数缺失 / `3` 用户取消 /
`4` 有动作没获批准 / `5` 步数用尽 / `6` 上下文装满。

## 文档

- `PROGRESS.md` —— 进度、决策、风险、怎么跑
- `STEPLOG.md` —— 每一步做了什么、为什么这么做、怎么验证的
- `docs/` —— 需求文档与运行时说明

## 边界

它**不是沙箱**。路径边界、危险命令拦截、受保护路径挡得住常见误操作，
但硬链接、环境变量读取、`run_shell` 的任意读都能绕过。要真隔离，
用容器 / 虚拟机 / 独立用户。
