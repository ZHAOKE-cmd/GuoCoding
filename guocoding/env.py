"""读取 .env 里的配置。

为什么自己写而不装 python-dotenv：只需要「KEY=VALUE + # 注释」这一条语法，
标准库几行就够，没必要为它引一个依赖。
"""

from __future__ import annotations

import os
from pathlib import Path

# .env 固定放在项目根目录（本文件的上一级目录），这样无论从哪个 cwd 启动都能找到
_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def load_dotenv(path: Path = _ENV_PATH) -> None:
    """把 .env 的键值写进 os.environ。

    已存在的环境变量不覆盖：命令行里临时 export 的值优先级更高，这样调试时
    不必改文件。文件不存在就静默跳过，配置缺失留给调用方给出明确报错。
    """
    if not path.is_file():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        # 空行和注释行直接跳过
        if not line or line.startswith("#"):
            continue
        # 只处理 KEY=VALUE，没有等号的行说明写错了，跳过而不是崩掉
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def get(name: str, default: str | None = None) -> str | None:
    """读一个配置项；空字符串也当作「没配」，避免 .env 里留空键被当成有效值。"""
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value
