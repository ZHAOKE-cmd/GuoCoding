"""工具：读、写、改、找文件、搜文本、跑命令。

工具的统一返回结构（对应需求文档 FR-08）是 ToolResult。模型看到的永远是它，
而不是裸字符串，这样「成功 / 失败 / 被截断」三种情况都能被模型和上层代码分辨。

为什么每个工具都强制要 root 参数：路径边界不是一个可选的安全检查，而是
「写工具能存在」的前提。root 由 loop 注入，模型在参数里给不出来——模型若能
自己指定工作区，边界就形同虚设。
"""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

# 单次读取上限（需求文档 6.4 的 read_cap_bytes）。M0 先写死常量，
# 等 M1 接配置系统时再改成从配置读。
READ_CAP_BYTES = 16 * 1024

# 编辑前要把整个文件读进内存做「唯一命中」计数，所以设个上限，
# 避免模型对一个大日志文件发起编辑把内存吃满。
EDIT_CAP_BYTES = 2 * 1024 * 1024

# 命令输出的上限，和读文件保持一致：工具的输出最终都要进上下文，
# 不设上限等于让一条 `cat 大文件` 把上下文撑爆。
OUTPUT_CAP_BYTES = 16 * 1024

# 命令默认超时。没有它，一条 `npm install` 或死循环会把整个 agent 拖住，
# 而用户只会看到「卡住了」，看不到卡在哪。
SHELL_TIMEOUT = 60.0

# 列出/搜索时跳过的目录。不跳过的话 `**/*` 会扫进 .venv 和 node_modules，
# 几万条结果里没有一条是模型真正想找的。
DEFAULT_IGNORE = {".git", ".venv", "__pycache__", "node_modules", ".idea", ".pytest_cache", ".mypy_cache"}

# 一次列出的文件数上限、一次搜索的命中数上限。
LIST_MAX_RESULTS = 200
SEARCH_MAX_HITS = 100
# 单个文件超过这个大小就不搜了（防止把 1 GB 日志读进内存）
SEARCH_FILE_CAP_BYTES = 1024 * 1024


@dataclass
class ToolResult:
    """一次工具调用的结果（FR-08）。

    字段刻意保持扁平：ok 表示成败，output/error 二选一，truncated 单独标记，
    避免上层用「output 是否为空」去猜成败这种脆弱的判断。
    artifact_ref 属于 P2（上下文外部化），这里先不出现。
    """

    ok: bool
    output: str = ""
    error: str = ""
    truncated: bool = False

    def to_payload(self) -> dict:
        """转成回灌给模型的结构。

        模型需要看到 ok 和 truncated，否则它会把「被截断的前 16KB」当成全文。
        """
        return {
            "ok": self.ok,
            "output": self.output,
            "error": self.error,
            "truncated": self.truncated,
        }


def resolve_path(path: str, root: Path) -> Path | ToolResult:
    """把模型给的路径解析成绝对路径，并确认它没有跑到工作区外面。

    为什么必须 resolve 之后再比较：`a/../../b`、`./x/../..`、符号链接都能骗过
    朴素的字符串前缀判断。resolve 之后看的是最终落点，逃逸路径无处可藏。

    返回值是「二选一」：合法时给 Path，非法时直接给失败的 ToolResult。
    这样调用方一行 isinstance 就能分流，不需要另造一个异常类型。

    为什么公开：policy 要判"这个路径是不是受保护的"（.env、.git 等），
    判断必须在派发之前完成，而它需要同一份路径归一化逻辑。让它再实现一遍
    `..` 和符号链接的处理，就等于给绕过边界留了第二个入口。
    """
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate

    try:
        # strict=False：文件还不存在时（write_file 新建）也要能解析
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        # RuntimeError 是符号链接成环时 resolve 抛的
        return ToolResult(ok=False, error=f"路径无法解析：{path}（{exc}）")

    if not resolved.is_relative_to(root):
        return ToolResult(ok=False, error=f"路径超出工作区：{path}（工作区是 {root}）")

    return resolved


def _atomic_write(target: Path, text: str) -> str:
    """原子写入：先写同目录临时文件，再 os.replace 换上去。

    为什么不用 open(target, "w")：写到一半崩溃/断电会留下半截文件，
    原内容已经没了——这是不可逆的数据丢失。replace 是原子操作，
    新内容完整落盘之后才顶替旧文件。

    成功返回空字符串，失败返回原因（不抛异常，保持工具层「失败也是结果」的约定）。
    """
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            # newline="" 表示不做换行符转换：否则 Windows 上会把 \n 写成 \r\n，
            # 一次编辑就把整个文件的换行改成 CRLF。
            newline="",
            dir=target.parent,
            prefix=".gc-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
        os.replace(tmp_path, target)
        return ""
    except OSError as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        return str(exc)


def read_file(
    path: str,
    *,
    root: Path,
    offset: int = 1,
    limit: int | None = None,
) -> ToolResult:
    """读文件内容，超过上限就截断并显式标注。支持 offset/limit 分页。

    为什么必须能分页：上下文预算淘汰时会告诉模型"用 offset/limit 分段重读"。
    如果这句话做不到，淘汰就等于把内容弄丢了——占位符在撒谎，比不淘汰更糟。
    分页也是大文件唯一可行的读法：16KB 的上限对一份 2000 行的日志，只能看到
    开头一小截（通常还是最没用的版权声明和 import）。

    offset 是 **1 起始的行号**，不是字节偏移：模型按行推理（"第 300 行那个函数"），
    按字节定位既切不了多字节字符，也对不上它心里的坐标。
    """
    target = resolve_path(path, root)
    if isinstance(target, ToolResult):
        return target

    try:
        size = target.stat().st_size
    except FileNotFoundError:
        return ToolResult(ok=False, error=f"文件不存在：{path}")
    except PermissionError:
        return ToolResult(ok=False, error=f"没有读取权限：{path}")
    except OSError as exc:
        # 目录、设备文件等都会落到这里，把系统原因原样带出去便于排查
        return ToolResult(ok=False, error=f"无法读取 {path}：{exc}")

    # 参数容错：模型偶尔给 0 或字符串。按 1 处理而不是报错——
    # "从第 0 行读"在它的意图里就是"从头读"，为这个失败一次纯属浪费一轮。
    start = max(1, int(offset or 1))
    max_lines = None if limit is None else max(1, int(limit))

    try:
        with target.open("r", encoding="utf-8", errors="replace", newline="") as handle:
            # 跳过 offset 之前的行。逐行 readline 而不是 seek：字节偏移会切在
            # 多字节字符中间，而且"第 N 行"本来就不是一个字节位置。
            for _ in range(start - 1):
                if handle.readline() == "":
                    return ToolResult(
                        ok=False,
                        error=f"offset 超出文件末尾：{path} 没有第 {start} 行（文件共 {size} 字节）",
                    )

            chunks: list[str] = []
            used = 0
            lines = 0
            # pending 是"读到了但没放进去的那一行"：它既是截断的证据，
            # 也说明下一段的起点在哪，所以不能读完就丢。
            pending: str | None = None

            while max_lines is None or lines < max_lines:
                # readline(n) 最多返回 n 个字符：不设上限的话，一行 100MB 的
                # 压缩 JSON 会把整行读进内存——分页本来就是为了不干这种事。
                line = handle.readline(READ_CAP_BYTES + 1)
                if not line:
                    break
                width = len(line.encode("utf-8"))
                if used + width > READ_CAP_BYTES:
                    # 这一行放不下就停在这里，不切一半塞进去：
                    # 半个 JSON、半个函数定义对模型是误导，不是帮助。
                    pending = line
                    break
                chunks.append(line)
                used += width
                lines += 1
            else:
                # while 正常结束（行数够了）才走这里：再看一眼后面还有没有内容。
                # 因 break 退出时不进 else——那时 pending 已经设好了。
                pending = handle.readline(READ_CAP_BYTES + 1) or None
    except OSError as exc:
        return ToolResult(ok=False, error=f"读取失败 {path}：{exc}")

    if lines == 0:
        if pending is not None:
            # 单行本身就超过上限：minified JS、压缩 JSON、单行大日志。
            # "什么都不返回"比"切一半"更糟——模型会完全无从下手。
            # 所以退回按字节切，但必须说清这是同一行的前半段：
            # 不说的话它会以为读到了完整一行，然后基于半行代码下结论。
            raw = pending.encode("utf-8")[:READ_CAP_BYTES]
            head = raw.decode("utf-8", errors="ignore")
            return ToolResult(
                ok=True,
                output=(
                    head
                    + f"\n[truncated：第 {start} 行单行就超过 {READ_CAP_BYTES} 字节上限，"
                    f"只返回该行前 {READ_CAP_BYTES} 字节；这一行的后半段用 offset 读不到，"
                    "这类文件请用 run_shell 配合 grep/findstr 定位到具体位置]"
                ),
                truncated=True,
            )
        return ToolResult(ok=True, output=f"（从第 {start} 行起没有内容，文件共 {size} 字节）")

    # errors="replace" 在 open 上已经设了：非 UTF-8 文件（二进制、GBK）不报错，
    # 替换成占位符。对 agent 来说「看到乱码」远好于「整个工具挂掉」。
    text = "".join(chunks)
    truncated = pending is not None
    end = start + lines - 1

    if truncated:
        # 尾注要回答两个问题：我看到了哪一段、下次从哪接着读（FR-49）。
        # 原来的"还剩 N 字节"对模型没用——它不知道那 N 字节是第几行。
        text += (
            f"\n[第 {start}-{end} 行；文件共 {size} 字节，后面还有内容。"
            f"继续读用 offset={end + 1}]"
        )
    elif start > 1 or max_lines is not None:
        # 只有分页读时才加范围注：整篇读时它只是噪音，还占 token。
        text += f"\n[第 {start}-{end} 行，已读到文件末尾]"

    return ToolResult(ok=True, output=text, truncated=truncated)


def write_file(path: str, content: str, *, root: Path) -> ToolResult:
    """整体覆盖写入一个文本文件。

    刻意不做两件事：
    - 不自动创建父目录。路径打错时静默建出一层目录，比报错更难发现。
    - 不回显写入内容。文件多长就回多长，等于把文件又塞回上下文。
    """
    target = resolve_path(path, root)
    if isinstance(target, ToolResult):
        return target

    if target.exists() and target.is_dir():
        return ToolResult(ok=False, error=f"目标是一个目录，不能写入：{path}")

    if not target.parent.is_dir():
        return ToolResult(ok=False, error=f"父目录不存在：{target.parent}（不会自动创建）")

    data = content.encode("utf-8")
    old_size = target.stat().st_size if target.exists() else 0

    error = _atomic_write(target, content)
    if error:
        return ToolResult(ok=False, error=f"写入失败 {path}：{error}")

    if old_size:
        return ToolResult(
            ok=True,
            output=f"已覆盖写入 {len(data)} 字节（原文件 {old_size} 字节）：{target.name}",
        )
    return ToolResult(ok=True, output=f"已新建文件 {len(data)} 字节：{target.name}")


def edit_file(path: str, old_text: str, new_text: str, *, root: Path) -> ToolResult:
    """把 old_text 替换成 new_text，要求 old_text 在文件里唯一命中。

    「唯一命中」是 edit_file 的核心纪律。模型很擅长给出「大概是这样」的原文，
    一旦允许模糊匹配，它会悄悄改错位置而且不报错——这比崩溃危险得多。
    所以命中 0 次和命中多次都返回失败，并要求它提供更长的上下文。
    """
    target = resolve_path(path, root)
    if isinstance(target, ToolResult):
        return target

    if not old_text:
        return ToolResult(ok=False, error="old_text 不能为空")

    if not target.is_file():
        return ToolResult(ok=False, error=f"文件不存在：{path}")

    try:
        size = target.stat().st_size
    except OSError as exc:
        return ToolResult(ok=False, error=f"无法读取 {path}：{exc}")

    if size > EDIT_CAP_BYTES:
        return ToolResult(
            ok=False,
            error=f"文件过大（{size} 字节，上限 {EDIT_CAP_BYTES}），拒绝整体编辑；请先缩小范围",
        )

    try:
        # 严格 UTF-8 + newline=""：既要拒绝二进制文件（读进来再写回去会静默损坏），
        # 也要保留原文件的换行符（CRLF 文件不能被悄悄改成 LF）。
        with target.open("r", encoding="utf-8", newline="") as handle:
            original = handle.read()
    except UnicodeDecodeError:
        return ToolResult(ok=False, error=f"不是 UTF-8 文本，拒绝编辑：{path}")
    except OSError as exc:
        return ToolResult(ok=False, error=f"读取失败 {path}：{exc}")

    hits = original.count(old_text)
    if hits == 0:
        return ToolResult(
            ok=False,
            error=f"没找到要替换的内容（缩进和空白必须完全一致）。请先 read_file 确认原文：{old_text[:80]!r}",
        )
    if hits > 1:
        return ToolResult(
            ok=False,
            error=f"这段内容在文件里出现 {hits} 次，无法确定改哪一处。请带上更多上下文让它唯一：{old_text[:80]!r}",
        )

    updated = original.replace(old_text, new_text, 1)
    error = _atomic_write(target, updated)
    if error:
        return ToolResult(ok=False, error=f"写入失败 {path}：{error}")

    return ToolResult(
        ok=True,
        output=f"已替换 1 处，文件现在 {len(updated.encode('utf-8'))} 字节：{target.name}",
    )


def _iter_files(pattern: str, root: Path):
    """按 glob 枚举工作区内的文件，跳过忽略目录和越界结果。

    glob 自己不做边界检查（`../*` 也能匹配到外面），所以逐个 resolve 再比。
    这是「每个入口都要自己守一遍」的地方，不能指望调用方替你做。
    """
    for candidate in root.glob(pattern):
        if not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root):
            continue
        relative = resolved.relative_to(root)
        if any(part in DEFAULT_IGNORE for part in relative.parts):
            continue
        yield relative.as_posix(), resolved


def list_files(pattern: str, *, root: Path) -> ToolResult:
    """按 glob 模式列出文件，只回相对路径。

    只回路径不回内容：列目录的目的是「知道有什么」，读哪个由模型自己决定。
    一次列 200 个文件的内容会把上下文直接塞满。
    """
    if not pattern:
        return ToolResult(ok=False, error="pattern 不能为空")

    try:
        matches = sorted(name for name, _ in _iter_files(pattern, root))
    except (ValueError, NotImplementedError, OSError) as exc:
        return ToolResult(ok=False, error=f"glob 模式无效：{pattern}（{exc}）")

    if not matches:
        return ToolResult(ok=True, output="（没有匹配的文件）")

    truncated = len(matches) > LIST_MAX_RESULTS
    output = "\n".join(matches[:LIST_MAX_RESULTS])
    if truncated:
        output += (
            f"\n[truncated {len(matches) - LIST_MAX_RESULTS} 个；"
            f"共 {len(matches)} 个匹配，只列前 {LIST_MAX_RESULTS}]"
        )
    return ToolResult(ok=True, output=output, truncated=truncated)


def search_text(
    query: str,
    *,
    root: Path,
    pattern: str = "**/*",
    case_sensitive: bool = True,
) -> ToolResult:
    """在工作区文件里找包含 query 的行，返回「路径:行号: 内容」。

    用字面匹配而不是正则：模型要的是「哪里出现了这个词」，正则只会带来
    「括号没配对」这类和任务无关的失败。需要正则时它可以用 run_shell 调 grep。
    """
    if not query:
        return ToolResult(ok=False, error="query 不能为空")

    needle = query if case_sensitive else query.lower()
    hits: list[str] = []
    skipped_large = 0
    truncated = False

    try:
        for name, path in _iter_files(pattern, root):
            try:
                if path.stat().st_size > SEARCH_FILE_CAP_BYTES:
                    skipped_large += 1
                    continue
                raw = path.read_bytes()
            except OSError:
                continue

            # 前 4KB 有 NUL 就当二进制：搜出来的命中对模型没有意义，
            # 还会因为 errors="replace" 变成一堆乱码行
            if b"\x00" in raw[:4096]:
                continue

            text = raw.decode("utf-8", errors="replace")
            for number, line in enumerate(text.splitlines(), start=1):
                haystack = line if case_sensitive else line.lower()
                if needle not in haystack:
                    continue
                hits.append(f"{name}:{number}: {line.strip()[:200]}")
                if len(hits) >= SEARCH_MAX_HITS:
                    truncated = True
                    break
            if truncated:
                break
    except (ValueError, NotImplementedError, OSError) as exc:
        return ToolResult(ok=False, error=f"搜索失败（pattern={pattern}）：{exc}")

    if not hits:
        return ToolResult(ok=True, output="（没有匹配的行）")

    output = "\n".join(hits)
    if truncated:
        output += f"\n[truncated；只返回前 {SEARCH_MAX_HITS} 条命中，请缩小 query 或 pattern]"
    if skipped_large:
        output += f"\n[有 {skipped_large} 个文件超过 {SEARCH_FILE_CAP_BYTES} 字节，未搜索]"
    return ToolResult(ok=True, output=output, truncated=truncated)


def _cap(text: str, limit: int = OUTPUT_CAP_BYTES) -> tuple[str, bool]:
    """把输出压到上限以内，返回（文本, 是否被截断）。

    按字节切而不是按字符切：中文一个字符 3 字节，按字符算上限会让实际
    体积变成三倍。切完用 errors="ignore" 解码，避免把一个多字节字符劈成乱码。
    """
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text, False
    head = raw[:limit].decode("utf-8", errors="ignore")
    return head + f"\n[truncated {len(raw) - limit} bytes; 只返回前 {limit}]", True


def split_command(command: str) -> list[str]:
    """把命令字符串切成 argv：尊重引号，其余一切都不解释。

    为什么不用 shlex.split：它的 posix 模式会把 Windows 路径里的反斜杠
    当转义符吃掉（`C:\\Users` 变成 `C:Users`）。这里只做最小的事——
    按空白切、成对引号内的空白不切。
    """
    argv: list[str] = []
    current: list[str] = []
    quote: str | None = None

    for char in command:
        if quote is not None:
            if char == quote:
                quote = None
            else:
                current.append(char)
        elif char in "\"'":
            quote = char
        elif char.isspace():
            if current:
                argv.append("".join(current))
                current = []
        else:
            current.append(char)

    if current:
        argv.append("".join(current))
    return argv


def kill_tree(process: subprocess.Popen) -> None:
    """连同子孙进程一起杀掉。

    只 kill 直接子进程是不够的：`npm run test` 会再起 node，
    `mvn` 会再起 java，父进程死了它们还在跑，端口和文件锁都被占着。
    POSIX 用进程组，Windows 用 taskkill /T。
    """
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
        return

    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # 进程已经自己退了，或者权限不够——退回杀单个进程
        process.kill()


def run_shell(command: str, *, root: Path, timeout: float = SHELL_TIMEOUT) -> ToolResult:
    """在工作区里执行一条命令，回传合并后的输出。

    三条安全约定：
    - shell=False，并且自己切 argv：`&&`、`|`、`>`、`` ` `` 全部失效。
      少一个 shell 就少一整类注入面，代价是模型不能写管道。
    - cwd 固定为工作区根：命令的「当前目录」不在模型手里。
    - 超时杀进程树：否则一条跑飞的命令会让整个 agent 挂在那里。
    """
    argv = split_command(command)
    if not argv:
        return ToolResult(ok=False, error="命令为空")

    if len(argv) > 128:
        return ToolResult(ok=False, error=f"命令参数过多（{len(argv)} 个），请拆成几条")

    extra: dict = {}
    if os.name == "nt":
        # 独立进程组，方便超时时整组杀掉
        extra["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        extra["start_new_session"] = True

    try:
        process = subprocess.Popen(
            argv,
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            **extra,
        )
    except FileNotFoundError:
        return ToolResult(ok=False, error=f"命令不存在：{argv[0]}")
    except OSError as exc:
        return ToolResult(ok=False, error=f"命令启动失败：{argv[0]}（{exc}）")

    timed_out = False
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(process)
        # 杀完再收一次，把已经产生的输出拿回来——那些输出往往正是卡住的线索
        output, _ = process.communicate()
        timed_out = True

    text, truncated = _cap(output or "")

    if timed_out:
        return ToolResult(
            ok=False,
            output=text,
            error=f"命令超时（超过 {timeout:g} 秒），已终止进程树",
            truncated=truncated,
        )

    if process.returncode != 0:
        return ToolResult(
            ok=False,
            output=text,
            error=f"命令退出码 {process.returncode}",
            truncated=truncated,
        )

    return ToolResult(ok=True, output=text or "（命令没有输出）", truncated=truncated)


# 工具名 → 实现。loop 只认这张表，加新工具就是往这里加一行。
TOOLS = {
    "read_file": read_file,
    "write_file": write_file,
    "edit_file": edit_file,
    "list_files": list_files,
    "search_text": search_text,
    "run_shell": run_shell,
}

# 必须串行执行的工具。只读工具可以并行；这几个并发会让结果取决于「谁先落盘」，
# 所以一个一个来。
#
# `task` 在列里的理由和写工具不同：它没有副作用，但它会**发起一整个子对话**
# （内部几十次模型调用），并发跑两个只会一起撞限流；而且它的执行过程要写事件，
# 而事件 seq 是在主线程分配的（见 loop._execute 的注释）。串行是唯一安全的位置。
SERIAL_TOOLS = {"write_file", "edit_file", "run_shell", "task"}


# 给模型看的工具声明（OpenAI / DeepSeek 的 function calling 格式）。
# 描述要写清「什么时候用」，模型选错工具大多是因为描述太含糊。
READ_FILE_SPEC = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": (
            "读取一个文本文件的内容。需要确认文件里到底写了什么时调用，不要凭猜测回答。"
            "结果被截断时会标注「第几行到第几行、后面还有内容」，此时用 offset 接着读下一页。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径，相对于当前工作目录",
                },
                "offset": {
                    "type": "integer",
                    "description": "从第几行开始读，1 起始，默认 1。用于接着上一次截断的位置往下读",
                },
                "limit": {
                    "type": "integer",
                    "description": "这次最多读多少行。大文件请配合 offset 分段读，不要一次要全文",
                },
            },
            "required": ["path"],
        },
    },
}

WRITE_FILE_SPEC = {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": "新建文件或整体覆盖已有文件。只用于创建新文件、或确定要替换全部内容；只改几行请用 edit_file。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径，相对于当前工作目录；父目录必须已存在",
                },
                "content": {
                    "type": "string",
                    "description": "要写入的完整文本内容",
                },
            },
            "required": ["path", "content"],
        },
    },
}

EDIT_FILE_SPEC = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": "对文件做精确替换。old_text 必须在文件里唯一出现，否则会失败并要求补充上下文。修改前应先用 read_file 确认原文。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "要修改的文件路径，相对于当前工作目录",
                },
                "old_text": {
                    "type": "string",
                    "description": "要被替换的原文，必须与文件内容完全一致（含缩进），且在文件中唯一",
                },
                "new_text": {
                    "type": "string",
                    "description": "替换后的新文本",
                },
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
}

LIST_FILES_SPEC = {
    "type": "function",
    "function": {
        "name": "list_files",
        "description": "按 glob 模式列出工作区内的文件路径（不含内容）。不知道文件叫什么、想先摸清结构时用它，比猜路径可靠。",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "glob 模式，例如 '*.py'、'src/**/*.md'、'**/*.json'",
                }
            },
            "required": ["pattern"],
        },
    },
}

SEARCH_TEXT_SPEC = {
    "type": "function",
    "function": {
        "name": "search_text",
        "description": "在文件内容里查找包含给定文本的行，返回「路径:行号: 内容」。找函数定义、配置项、报错信息时用它，不要一个个文件读。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要查找的字面文本，不是正则",
                },
                "pattern": {
                    "type": "string",
                    "description": "限定搜索哪些文件，glob 模式，默认 '**/*'",
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "是否区分大小写，默认 true",
                },
            },
            "required": ["query"],
        },
    },
}

RUN_SHELL_SPEC = {
    "type": "function",
    "function": {
        "name": "run_shell",
        "description": "在工作区根目录执行一条命令并返回输出。用于跑测试、构建、查看 git 状态。不支持管道和 &&，一次只能一条命令，需用户逐次批准。",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "完整命令，例如 'python -m unittest discover -s tests'；不经过 shell，管道和重定向不可用",
                }
            },
            "required": ["command"],
        },
    },
}

# 只读子代理（M4）。声明单独放着，因为它是**可选**工具：
# 只有构造 loop 时传了 subagent，它才会出现在请求的工具清单里。
# 默认不给，是因为它会让每次请求多一次完整的子对话——那是用户该知道的开销。
TASK_SPEC = {
    "type": "function",
    "function": {
        "name": "task",
        "description": (
            "把一次只读调研外包给子代理（它有自己的上下文，不占你的）。"
            "适合「在代码库里找某样东西」：定位定义、查引用、读几个文件后给结论。"
            "子代理不能改文件、不能跑命令，只返回一段结论。"
            "简单到一次 read_file 就能回答的问题不要用它——那只是多花一次调用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "要子代理查什么。写清楚要文件路径、行号还是原文片段，它会照这个口径回答",
                }
            },
            "required": ["prompt"],
        },
    },
}

# 每次请求都带上的工具清单。顺序固定，避免提示前缀变化导致缓存失效（FR-29）。
TOOL_SPECS = [
    READ_FILE_SPEC,
    WRITE_FILE_SPEC,
    EDIT_FILE_SPEC,
    LIST_FILES_SPEC,
    SEARCH_TEXT_SPEC,
    RUN_SHELL_SPEC,
]
