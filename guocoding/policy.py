"""权限策略：一次工具调用是「放行」「问人」还是「直接拒绝」。

为什么把这件事从 loop.py 里拆出来：loop 该关心的是"怎么串起一轮对话"，
而"什么东西不能碰"是一堆会不断变长的规则表。混在一起的话，以后每次调整
策略都要动主循环——主循环是所有测试的共同依赖，改它最贵。

判定顺序按需求文档 6.3 短路，理由记在 decide() 里：

    1. 硬拒绝：受保护路径、毁灭性命令（四档模式都不能放行）
    2. 计划模式：除只读工具外一律拒绝
    3. read-only：除只读工具外一律拒绝
    4. 权限模式：ask / auto-edit / full-auto 各自的默认
    5. 危险命令：至少问人，full-auto 也不跳过

两个必须说清楚的事实：

- **这不是沙箱。** 这里只拦"规则表里写得出来的东西"。`run_shell` 一旦放行，
  命令能读到工作区外的文件、能访问网络、能改环境变量。真正的隔离要靠
  容器/虚拟机/独立用户，见 docs/agent-runtime-explained.md 8.2。
- **拒绝只发生在派发之前。** 一旦命令开始跑，这里就管不着了。所以策略
  必须"宁严勿松"：不确定就 ask，而不是 allow。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .providers import ToolCall
from .tools import ToolResult, resolve_path, split_command

# 四档权限模式（FR-14）。顺序即从严到松，CLI 的 --mode 直接用这张表。
MODES = ("read-only", "ask", "auto-edit", "full-auto")
DEFAULT_MODE = "ask"

# 判定结果只有三种取值。用常量而不是 Enum：这三种值会原样写进事件日志，
# 字符串在 JSONL 里天然可读，不用再翻译一层。
ALLOW = "allow"
ASK = "ask"
DENY = "deny"

# 工具三分法。为什么不直接用 tools.SERIAL_TOOLS：
# 那张表回答的是"要不要串行执行"，这里回答的是"能不能不经过人"。
# 两件事今天恰好重叠，但它们会朝不同方向长——比如只读的 run_shell
# 仍要串行，而未来的 delete_file 要串行却未必算"写文件"。
READ_TOOLS = {"read_file", "list_files", "search_text"}
WRITE_TOOLS = {"write_file", "edit_file"}
SHELL_TOOLS = {"run_shell"}
# 只读子代理（M4）。它自己不能再改文件，所以对主 agent 来说它是"低风险"；
# 但它会多花一整轮子对话的钱，所以不是"免费"。这一行是那句判断的落点。
SUBAGENT_TOOLS = {"task"}

# 受保护路径：模型可以通过 read_file 看，但不能写。
# 为什么读放行、写拒绝：不给读，它没法确认 .env 里到底有没有那个 key，
# 会一直猜；但一旦能写，它就能把自己的规则、密钥、历史一起改掉。
PROTECTED_DIRS = {".git", ".agent"}
PROTECTED_NAMES = {".env", ".netrc", ".npmrc", ".pypirc"}
PROTECTED_SUFFIXES = {".pem", ".key", ".pfx", ".p12"}


@dataclass(frozen=True)
class Decision:
    """一次调用的判定结果。

    reason 必须能直接展示给用户看：审批提示里写"要写文件"等于没写，
    用户得知道"为什么这次需要他点头"才可能认真看。
    risk 目前只用于显示与审计（事件里带一条），不参与判定。
    expected 表示"这是当前模式的正常行为"——计划模式下被拒绝写文件就是这种情况。
    它不影响放不放行，只影响这次拒绝要不要算进"动作被拒"的计数：
    算进去的话，一次成功的"只出计划"会以退出码 4 结束，脚本分不清
    "计划在等你批"和"有动作被拦下来了"。
    """

    action: str
    reason: str
    risk: str = "low"
    expected: bool = False


# ── 命令分级 ─────────────────────────────────────────────────────
#
# 分四级而不是两级，是因为"危险"和"绝对不行"必须分开处理：
#   fatal     —— 按下去就挽不回（格式化、关机、删根目录）。为此拒绝，
#                四档模式没有例外；用户真想干这事应该离开 agent 自己敲。
#   dangerous —— 可能造成损失，但也可能正是用户要做的事（rm build 目录、
#                pip install）。能问一句就问一句，别替用户决定。
#   safe      —— 白名单内的只读命令，full-auto 下直接放行。
#   normal    —— 其余：auto-edit 下问，full-auto 下放行。
#
# 致命命令用"结构判断"（看 argv）而不是纯正则：`rm -rf /`、`rm -rf .`、
# `del /s /q C:\` 的写法太多，正则越写越长且总有漏网的。argv 反而稳定。

# 目标落在这些位置上时，删除类命令一律视为毁灭性操作
_ROOT_TARGETS = {"/", "/*", "~", "$home", "*", ".", "./*", "/dev/*", "c:\\", "c:/", "\\"}
_DRIVE_ROOT_RE = re.compile(r"^[a-z]:[\\/]?$")
_DESTRUCTIVE_VERBS = {"rm", "del", "rd", "rmdir", "remove-item", "ri", "unlink", "erase"}

# 动词级判断：命中即 dangerous。理由写清楚，因为这句话会原样出现在审批提示里。
DANGEROUS_VERBS = {
    # 删除类。这些动词同时出现在下面 _DESTRUCTIVE_VERBS 里（那份用来判 fatal）：
    # 删除本身是"可能对"的操作（清 build 目录是日常），所以默认只是危险；
    # 只有当目标是根目录/家目录/整块盘时，才升级成毁灭性。
    "rm": "删除文件或目录",
    "del": "删除文件",
    "rd": "删除目录",
    "rmdir": "删除目录",
    "erase": "删除文件",
    "remove-item": "删除文件或目录",
    "ri": "删除文件或目录",
    "unlink": "删除文件",
    # 文件增删移（写内容由 write_file 负责，这里管的是绕过它的方式）
    "mv": "移动或覆盖文件",
    "move": "移动或覆盖文件",
    "cp": "复制覆盖文件",
    "copy": "复制覆盖文件",
    "xcopy": "复制覆盖文件",
    "robocopy": "同步目录（会删除目标端多余文件）",
    "ren": "重命名文件",
    "rename": "重命名文件",
    "truncate": "清空文件",
    # 权限
    "chmod": "修改权限位",
    "chown": "修改所有者",
    "chgrp": "修改属组",
    "icacls": "修改访问控制列表",
    "takeown": "夺取文件所有权",
    "attrib": "修改文件属性",
    "sudo": "提权执行",
    "su": "切换用户",
    "doas": "提权执行",
    "runas": "以其他用户身份执行",
    # 网络：数据出得去，代码也进得来
    "curl": "网络请求（可下载并执行任意内容）",
    "wget": "网络下载",
    "ssh": "远程登录",
    "scp": "远程拷贝",
    "rsync": "远程同步（可删除目标端文件）",
    "nc": "网络连接",
    "telnet": "网络连接",
    "ftp": "网络传输",
    # 包管理：装包等于把第三方代码拉进来执行
    "pip": "包管理操作（安装会执行第三方代码）",
    "pip3": "包管理操作（安装会执行第三方代码）",
    "npm": "包管理操作（安装会执行第三方代码）",
    "yarn": "包管理操作（安装会执行第三方代码）",
    "pnpm": "包管理操作（安装会执行第三方代码）",
    "gem": "包管理操作（安装会执行第三方代码）",
    "cargo": "包管理操作（安装会执行第三方代码）",
    "uv": "包管理操作（安装会执行第三方代码）",
    "poetry": "包管理操作（安装会执行第三方代码）",
    "apt": "包管理操作（需要系统权限）",
    "apt-get": "包管理操作（需要系统权限）",
    "dnf": "包管理操作（需要系统权限）",
    "yum": "包管理操作（需要系统权限）",
    "brew": "包管理操作",
    "choco": "包管理操作（需要管理员权限）",
    "winget": "包管理操作",
    # 进程与系统
    "kill": "终止进程",
    "taskkill": "终止进程树",
    "pkill": "终止进程",
    "killall": "终止进程",
    "stop-process": "终止进程",
    "reg": "修改注册表",
    "sc": "修改系统服务",
    "systemctl": "修改系统服务",
    "service": "修改系统服务",
    "netsh": "修改网络配置",
    "iptables": "修改防火墙规则",
    "mount": "挂载文件系统",
    "umount": "卸载文件系统",
    # 把 shell 请回来的入口：本工具 shell=False，这些命令等于绕开这层设计
    "bash": "通过 shell 执行任意命令",
    "sh": "通过 shell 执行任意命令",
    "zsh": "通过 shell 执行任意命令",
    "cmd": "通过 cmd 执行任意命令",
    "powershell": "通过 PowerShell 执行任意命令",
    "pwsh": "通过 PowerShell 执行任意命令",
    "env": "读取全部环境变量（可能包含密钥）",
    "printenv": "读取全部环境变量（可能包含密钥）",
}

# 子命令级判断：光看动词不够，git 既能查状态也能毁工作区。
DANGEROUS_GIT = {
    "push": "推送到远端（会改变远端仓库）",
    "reset": "重置分支（--hard 会丢弃本地改动）",
    "clean": "删除未跟踪文件",
    "rebase": "改写提交历史",
    "checkout": "切换/覆盖工作区文件",
    "restore": "覆盖工作区文件",
    "filter-branch": "批量改写历史",
    "submodule": "管理子模块（会拉取外部代码）",
}

# 用解释器"当场执行一段代码"的入口。这类命令的危害不在动词上（python 本身
# 是很正常的东西），而在参数里——所以只能看 argv，不能看命令的字符串长相。
# 为什么不用正则：模型常常写全路径（`C:\...\python.exe -c`），
# 正则里那个 \b 一遇到引号就断了，于是"任意代码执行"被判成普通命令。
INLINE_CODE_FLAGS = {"-c", "-e", "--eval", "-E", "-Command", "--command"}

# 需要整串匹配的模式：这些写法的危害藏在命令串里，argv 看不出来。
DANGEROUS_PATTERNS = [
    (re.compile(r"(^|\s)(>|>>|\||&&|;|`|\$\()"), "命令里含 shell 元字符；本工具不经过 shell，这类写法通常是想绕开限制"),
    (re.compile(r"\.env\b|\.git[/\\]|\.agent[/\\]|\.ssh[/\\]"), "涉及受保护路径（.env / .git / .agent / .ssh）"),
    (re.compile(r"\b(del|rd|rmdir|erase)\b.*\s(/s|/q|/f)\b"), "递归或强制删除"),
]

# full-auto 下可以直接跑的白名单。
# 只收"没有副作用、且参数里不带任意路径"的命令——带了路径参数就等于
# 能把别处的文件读出来/写回去，那种必须回落到 ask。
SAFE_VERBS = {"pwd", "whoami", "hostname", "echo", "ls", "dir"}
SAFE_GIT_SUBCOMMANDS = {
    "status", "diff", "log", "show", "branch", "rev-parse", "remote",
    "ls-files", "blame", "stash", "describe", "shortlog",
}
SAFE_PY_MODULES = {"unittest", "pytest", "compileall", "json.tool"}
_SAFE_FLAGS = {"--version", "-v", "-V", "--help", "-h"}

# 参数里出现这些，说明命令要碰工作区外面的东西。
# 白名单只保证"动词是只读的"，但它管不住 `cat C:\Users\x\.ssh\id_rsa`
# 这种"只读地读走密钥"——所以路径本身也要挡一道。
_OUTSIDE_ARG_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|/|\\\\|\.\.(?:[\\/]|$))")


def _verb(argv: list[str]) -> str:
    """取命令的"动词"：去掉目录、扩展名、大小写。

    为什么不直接用 argv[0]：`C:\\Python312\\python.exe` 和 `python` 是同一条命令，
    按字面比较会漏掉一半。这里统一成 python。
    """
    name = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


def _is_interpreter(verb: str) -> bool:
    """解释器判定。带版本号的写法（python3.12、python3）也要认。"""
    return verb.startswith("python") or verb in {"py", "node", "nodejs", "perl", "ruby", "php"}


def _fatal_reason(argv: list[str]) -> str:
    """判断是不是"按下去就挽不回"的命令。

    只覆盖少数几种真·毁灭性操作。**刻意不扩大**：这条线一旦放宽，
    用户最常见的清理动作就会被硬拒，agent 也就没法干活了。
    """
    lowered = [item.lower() for item in argv]
    verb = _verb(argv)
    head = " ".join(lowered)

    if re.search(r"\bmkfs(\.\w+)?\b", head):
        return "格式化文件系统（数据不可恢复）"
    if re.search(r"\bdiskpart\b", head):
        return "磁盘分区操作（可能抹掉整块磁盘）"
    if re.search(r"\bformat\s+[a-z]:", head):
        return "格式化磁盘"
    if re.match(r"^(shutdown|reboot|halt|poweroff)(\.exe)?$", verb):
        return "关机或重启"

    if verb in _DESTRUCTIVE_VERBS:
        for arg in lowered[1:]:
            if arg in _ROOT_TARGETS or _DRIVE_ROOT_RE.match(arg):
                return "删除根目录、家目录或整块盘（数据不可恢复）"
    return ""


def is_safe_command(argv: list[str]) -> bool:
    """白名单判断：这条命令能不能在 full-auto 下不问直接跑。

    判定只看 argv，不看"看起来像不像"——因为 argv 才是真正会传给进程的东西。
    """
    if not argv:
        return False
    verb = _verb(argv)
    args = argv[1:]

    # 任何位置出现 shell 元字符都不算安全：即使 shell=False 让它无害，
    # 也说明这条命令不是"用户原本想的那条"，不该被自动放行。
    if any(ch in arg for arg in args for ch in ("|", "&", ";", ">", "<", "`", "$")):
        return False

    # 绝对路径和 `..` 一律回落到 ask：cwd 被钉在工作区根，但参数里的绝对路径
    # 照样能读到外面（读密钥、读别人的配置），而这不是"只读"两个字能担保的。
    if any(_OUTSIDE_ARG_RE.match(arg) for arg in args):
        return False

    if verb in SAFE_VERBS:
        # echo 的参数是任意文本，但写不出文件（没有重定向），放行
        return True

    if verb == "git":
        if not args:
            return False
        sub = args[0].lower()
        if sub not in SAFE_GIT_SUBCOMMANDS:
            return False
        # `git branch -D x` 是删除分支，`git branch` 只是列表
        if sub == "branch" and any(arg.startswith("-D") or arg.startswith("-d") for arg in args[1:]):
            return False
        if sub == "stash" and args[1:2] and args[1].lower() not in {"list", "show"}:
            return False
        return True

    if verb in {"python", "python3", "py"}:
        if args and args[0] in _SAFE_FLAGS:
            return True
        if len(args) >= 2 and args[0] == "-m" and args[1] in SAFE_PY_MODULES:
            # 只允许 -m 模块本身；后面的 -v、测试文件、-k 过滤等参数原样交给命令。
            # 注意 `python -m unittest` 仍会执行项目里的测试代码，理论上能写文件——
            # full-auto 是用户明确选择的"受控环境"，这条算在他头上。
            return True
        return False

    return bool(args and len(args) == 1 and args[0] in _SAFE_FLAGS)


def classify_command(command: str) -> tuple[str, str]:
    """把命令分到 fatal / dangerous / safe / normal 四级，附一句人话理由。

    顺序有讲究：fatal 先判，否则 `rm -rf /` 会先被"rm 是危险动词"接住，
    结果变成"问一句就能删根目录"。
    """
    argv = split_command(command or "")
    if not argv:
        return "normal", "空命令"

    fatal = _fatal_reason(argv)
    if fatal:
        return "fatal", fatal

    lowered = (command or "").lower()
    for pattern, reason in DANGEROUS_PATTERNS:
        if pattern.search(lowered):
            return "dangerous", reason

    verb = _verb(argv)
    if _is_interpreter(verb) and any(arg in INLINE_CODE_FLAGS for arg in argv[1:]):
        return "dangerous", "用解释器执行内联代码（等价于任意代码执行）"
    if verb in DANGEROUS_VERBS:
        return "dangerous", DANGEROUS_VERBS[verb]
    if verb == "git" and len(argv) > 1:
        sub = argv[1].lower()
        if sub in DANGEROUS_GIT:
            return "dangerous", f"git {sub}：{DANGEROUS_GIT[sub]}"
        if sub == "branch" and any(arg in {"-D", "-d", "--delete"} for arg in argv[2:]):
            return "dangerous", "git branch -D：删除分支（该分支上的提交会变成不可达）"

    if is_safe_command(argv):
        return "safe", "白名单内的只读命令"
    return "normal", "未列入白名单的命令"


# ── 受保护路径 ───────────────────────────────────────────────────

def _protected_reason(path: str, root: Path) -> str:
    """写入目标是否落在受保护位置。返回空串表示没问题。

    这里复用 tools.resolve_path，而不是自己拼字符串判断：`sub/../.env`、
    符号链接、大小写差异都能骗过朴素的 parts 比较，而 resolve_path 已经
    把"最终落点"算出来了。顺带把"越界"也一起判掉——写工作区外的东西，
    不管叫什么名字都不该放行。
    """
    resolved = resolve_path(path, root)
    if isinstance(resolved, ToolResult):
        # 越界或路径非法：直接把它当拒绝理由，原文已经写得够清楚
        return resolved.error

    try:
        relative = resolved.relative_to(root)
    except ValueError:
        return f"路径超出工作区：{path}"

    if relative.name in PROTECTED_NAMES or relative.name.startswith(".env"):
        return f"{relative.as_posix()} 是受保护文件（环境变量/凭据），agent 不得写入"
    if relative.suffix.lower() in PROTECTED_SUFFIXES:
        return f"{relative.as_posix()} 看起来是密钥文件（{relative.suffix}），agent 不得写入"
    if relative.parts and relative.parts[0] in PROTECTED_DIRS:
        return f"{relative.parts[0]}/ 归版本控制或 agent 自己所有，agent 不得写入"
    return ""


def decide(call: ToolCall, *, root: Path, mode: str = DEFAULT_MODE, plan_mode: bool = False) -> Decision:
    """判定一次调用。不执行、不碰磁盘，可以安全地在任何副作用之前跑完整批。

    每一段的"为什么排在这"都写在注释里，因为顺序本身就是策略的一部分：
    换个顺序，`read-only` 模式下 `run_shell rm -rf /` 就可能先被"危险命令"
    接住、变成一次询问，而只读模式的本意是"连问都不该问"。
    """
    if mode not in MODES:
        raise ValueError(f"未知权限模式：{mode!r}（可选：{'、'.join(MODES)}）")

    name = call.name

    # 1. 硬拒绝：受保护路径。放第一位是因为它连"问人"的机会都不给——
    #    用户手滑按 y 也不该让 agent 改掉 .env 或自己的策略。
    if name in WRITE_TOOLS:
        reason = _protected_reason(str(call.arguments.get("path", "")), root)
        if reason:
            return Decision(DENY, reason, "high")

    # 2. 计划模式：工具层强制只读（FR-17）。这里必须拒绝而不是"劝模型别写"，
    #    否则计划模式就只是提示词里的一句话，绕过去太容易。
    # 计划模式和 read-only 都放行子代理：它本来就只能读，
    # 在"只看不动"的场景里恰恰是最该用的东西。
    if plan_mode and name not in READ_TOOLS and name not in SUBAGENT_TOOLS:
        return Decision(
            DENY,
            "当前处于计划模式：只读。请先给出计划，等用户批准后再动文件或跑命令",
            "medium",
            # 这是计划模式该有的样子，不是"模型乱来"，不该计入拒绝次数
            expected=True,
        )

    # 3. read-only：同一个理由，只是换了个说法——模型看到的原因不同，
    #    下一步动作才不同（计划模式下它该去写计划，只读模式下它该解释现状）。
    if mode == "read-only" and name not in READ_TOOLS and name not in SUBAGENT_TOOLS:
        return Decision(DENY, "当前是 read-only 模式：只允许读取，不允许修改文件或执行命令", "medium")

    # 4. 只读工具到此为止。放在模式判断之后，是为了让"未知工具"仍然
    #    走下面的兜底——只读名单是白名单，不是黑名单。
    if name in READ_TOOLS:
        return Decision(ALLOW, "只读工具")

    if name in SUBAGENT_TOOLS:
        # 为什么风险记 low 而不是 medium：它碰不到磁盘，能造成的最大后果是
        # "给了一段不准确的调研结论"——而那段结论本身还要经过主 agent 的判断。
        # 唯一真实的代价是 token，那是预算层的事，不是权限层的事。
        return Decision(ALLOW, "只读子代理（只能读文件，不能改）", "low")

    if name in WRITE_TOOLS:
        if mode == "ask":
            return Decision(ASK, "写文件需要确认", "medium")
        # auto-edit / full-auto：工作区内写入直接放行。
        # 路径边界和受保护路径已经在上面判过了，所以这里的"自动"是有限度的。
        return Decision(ALLOW, f"{mode} 模式下自动允许工作区内写入", "medium")

    if name in SHELL_TOOLS:
        level, reason = classify_command(str(call.arguments.get("command", "")))
        if level == "fatal":
            return Decision(DENY, f"毁灭性命令：{reason}", "high")
        if mode == "ask":
            return Decision(ASK, f"执行命令（{reason}）", "medium" if level != "dangerous" else "high")
        if level == "dangerous":
            # 连 full-auto 也问。危险命令是"可能对，也可能灾难"的那一类，
            # 全自动放行等于把判断权交给模型，而它恰好是最不了解后果的一方。
            return Decision(ASK, f"危险命令：{reason}", "high")
        if mode == "auto-edit":
            # auto-edit 只自动接受"改文件"，命令仍然逐条问：命令能干的事
            # 比写文件多得多（网络、安装、杀进程），不该搭同一趟车。
            return Decision(ASK, f"执行命令（{reason}）", "medium")
        # full-auto：白名单直接跑，其余也放行（用户已经选了最松的一档）
        return Decision(ALLOW, f"full-auto：{reason}", "low" if level == "safe" else "medium")

    # 5. 兜底：认不出的工具一律问人。M3 之后会接 MCP 工具，那时会有
    #    一堆没进过上面任何一张表的工具名——默认放行等于给自己开后门。
    return Decision(ASK, f"未知工具 {name}，无法判断风险", "medium")


# ── 会话内授权（审批粒度）────────────────────────────────────────
#
# 为什么只有"一次"和"本会话"两档，没有"永久"：
# 永久批准要写配置文件，而 FR-20 明确规定 agent 不得修改自己的策略配置——
# 否则模型可以先把"写 .env 需要批准"改成"不需要"，再写 .env。
# "本会话"落在内存里，进程结束就消失，既不写盘也不跨恢复，
# 所以它不会变成一个被悄悄改宽的持久授权。

# 可以"记住"的适用范围键。同一个键 = 用户认为"这类事不用再问了"。
GRANT_WRITE = "write"
GRANT_SHELL_PREFIX = "shell:"


def grant_key(call: ToolCall) -> str | None:
    """返回"本会话内不再问"的适用范围；None 表示这类操作不接受记忆。

    粒度的两个选择，都是在"别太烦"和"别太宽"之间取平衡：

    - 写文件：一个键覆盖 write_file 和 edit_file。它们做的是同一件事
      （改工作区里的文件），分开问等于让用户为同一类决定签两次字。
    - 跑命令：按**动词**分（`git`、`python`、`npm`），而不是按整条命令。
      按整条记太窄（`git status` 和 `git diff` 会各问一次），按"所有命令"
      又太宽（批准 `git status` 顺带批准了 `npm install`）。
    - 危险命令（dangerous）与毁灭性命令（fatal）返回 None：
      它们"可能对，也可能灾难"，而授权一旦记忆就不再有人看第二眼。
      这类操作每次都要有人在场点头，这不是麻烦，是它的全部价值。
    """
    if call.name in WRITE_TOOLS:
        return GRANT_WRITE
    if call.name not in SHELL_TOOLS:
        # 未知工具一律不记忆：连它会干什么都不知道，遑论"同类"
        return None

    command = str(call.arguments.get("command", ""))
    level, _ = classify_command(command)
    if level in {"dangerous", "fatal"}:
        return None
    argv = split_command(command)
    if not argv:
        return None
    return GRANT_SHELL_PREFIX + _verb(argv)
