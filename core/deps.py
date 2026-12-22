"""依赖自检：把「插件声明了依赖但没人装」交给 AstrBot 自己的安装器。

AstrBot 只在 **import 插件时抛 ModuleNotFoundError** 的情况下才会去装
`requirements.txt` 里的东西（见 `star_manager._import_plugin_with_dependency_recovery`）。
本插件的第三方包都是按需 import（缺一个包也不该让整个插件起不来），于是它永远等不到
那个异常，只会在启动日志里留一行：

    Plugin ... loaded, but some dependencies declared in ... are missing or mismatched
    ... not automatically installed because importing did not raise ModuleNotFoundError

然后在群里每次都回一句「没装浏览器」。

所以这里在插件模块导入时主动检查一遍：缺什么就抛 ModuleNotFoundError，
AstrBot 捕获后按 requirements.txt 装好再重新导入，一次解决。
"""

from __future__ import annotations

import importlib.util
import os
import sys
from typing import List, Tuple

# requirement 名 -> (import 名, 手动安装提示)
REQUIRED: Tuple[Tuple[str, str, str], ...] = (
    ("curl-cffi", "curl_cffi", "pip install curl-cffi"),
    ("httpx", "httpx", "pip install httpx"),
    ("pillow", "PIL", "pip install pillow"),
)

# 单测 / 源码调试时可以跳过（生产环境不要设）
SKIP_ENV = "PICFINDER_SKIP_DEP_CHECK"


def _skip() -> bool:
    return os.environ.get(SKIP_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _importable(module: str) -> bool:
    if module in sys.modules:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def missing() -> List[str]:
    """返回导入不到的依赖名（用 requirement 名，方便对照 requirements.txt）。"""
    return [dist for dist, module, _hint in REQUIRED if not _importable(module)]


def require() -> None:
    """缺依赖时抛 ModuleNotFoundError，剩下的交给 AstrBot 的自动安装。"""
    if _skip():
        return
    absent = missing()
    if not absent:
        return
    hints = "；".join(f"{dist}（{hint}）" for dist, _module, hint in REQUIRED if dist in absent)
    raise ModuleNotFoundError(
        f"picfinder 缺少依赖 {', '.join(absent)}：{hints}。"
        "requirements.txt 里已经声明，AstrBot 会自动安装后重新加载插件。",
        name=absent[0],
    )
