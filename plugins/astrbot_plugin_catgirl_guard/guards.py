"""纯函数护栏逻辑（无 AstrBot 依赖，便于单测）。"""

from __future__ import annotations

import ast
import re
import shlex
from urllib.parse import urlparse

_SLEEP_CALL_NAMES = frozenset({"sleep"})
_ALLOWED_SLEEP_BASES = frozenset({"time", "asyncio"})
_NOOP_CALL_NAMES = frozenset({"print"})

_SHELL_SPLIT_RE = re.compile(r"(?:\r?\n|&&|\|\||;)")
_SHELL_SLEEP_ARG_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$", re.IGNORECASE)
_SHELL_UNIT_MULT = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_SHELL_NOOP_CMDS = frozenset({"echo", "printf", "true", ":"})
_PY_INLINE_RE = re.compile(
    r"""(?:^|\s)python3?\s+-c\s+(?P<q>["'])(?P<code>.*?)(?P=q)""",
    re.DOTALL,
)

_UPLOAD_INTENT_RE = re.compile(
    r"(?:(?:^|\s)(?:-F|--form|-T|--upload-file)(?:\s|=|$)|"
    r"fileupload|"
    r"files\s*=|"
    r"files\[\s*\]|"
    r"multipart|"
    r"\.post\s*\(|"
    r"method\s*=\s*['\"]POST['\"]|"
    r"upload\.php|"
    r"/api\.php|"
    r"urllib\.request\.Request\([^)]*data\s*=)",
    re.IGNORECASE,
)
_URL_HOST_RE = re.compile(r"https?://([^\s/'\"<>\\)]+)", re.IGNORECASE)
_BARE_HOST_RE = re.compile(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)+)\b", re.IGNORECASE)

SLEEP_BLOCK_MESSAGE = (
    "已拦截纯 sleep 轮询等待：派完 spawn_agent 后严禁调用 sleep 或 get_agent_result 死等，"
    "请直接用 1 句超短软萌反应结束本轮，后台完成后系统会自动唤醒喵喵。"
)


def has_catgirl_persona(system_prompt: str | None, keyword: str | None) -> bool:
    """判断当前请求是否命中目标人格关键词（关键词为空时始终返回 True）。"""
    kw = (keyword or "").strip()
    if not kw:
        return True
    return kw in (system_prompt or "")


def _is_sleep_call(node: ast.AST, imported_sleep: set[str], imported_modules: set[str]) -> tuple[bool, float | None]:
    """判断节点是否是 sleep 调用，返回 (是否sleep, 常量秒数或None)。"""
    if isinstance(node, ast.Await):
        return _is_sleep_call(node.value, imported_sleep, imported_modules)
    if not isinstance(node, ast.Call):
        return False, None

    func = node.func
    is_sleep = False
    if isinstance(func, ast.Name) and func.id in imported_sleep:
        is_sleep = True
    elif (
        isinstance(func, ast.Attribute)
        and func.attr in _SLEEP_CALL_NAMES
        and isinstance(func.value, ast.Name)
        and func.value.id in imported_modules
    ):
        is_sleep = True
    elif (
        isinstance(func, ast.Attribute)
        and func.attr == "run"
        and isinstance(func.value, ast.Name)
        and func.value.id == "asyncio"
        and node.args
    ):
        return _is_sleep_call(node.args[0], imported_sleep, imported_modules)

    if not is_sleep:
        return False, None

    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, int | float):
        return True, float(node.args[0].value)
    return True, None


def _is_trivial_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant | ast.Name):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd | ast.USub):
        return _is_trivial_expr(node.operand)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Sub | ast.Mult | ast.Div):
        return _is_trivial_expr(node.left) and _is_trivial_expr(node.right)
    if isinstance(node, ast.Tuple | ast.List):
        return all(_is_trivial_expr(elt) for elt in node.elts)
    return False


def _is_range_call(node: ast.AST) -> int | None:
    if not isinstance(node, ast.Call):
        return None
    if not isinstance(node.func, ast.Name) or node.func.id != "range":
        return None
    if len(node.args) == 1 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, int):
        return max(0, int(node.args[0].value))
    return None


def _inspect_py_body(
    stmts: list[ast.stmt],
    imported_sleep: set[str],
    imported_modules: set[str],
    const_nums: dict[str, float],
) -> tuple[bool, int, float, bool]:
    """返回 (是否全为等待/空操作, sleep次数, 已知总秒数, 是否含非常量sleep)。"""
    sleep_count = 0
    total_sec = 0.0
    has_dynamic_sleep = False

    for stmt in stmts:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                root = alias.name.split(".")[0]
                if root not in _ALLOWED_SLEEP_BASES:
                    return False, 0, 0.0, False
                imported_modules.add(alias.asname or root)
        elif isinstance(stmt, ast.ImportFrom):
            mod = (stmt.module or "").split(".")[0]
            if mod not in _ALLOWED_SLEEP_BASES:
                return False, 0, 0.0, False
            for alias in stmt.names:
                if alias.name == "sleep":
                    imported_sleep.add(alias.asname or alias.name)
                elif alias.name == "*":
                    imported_sleep.add("sleep")
                else:
                    return False, 0, 0.0, False
        elif isinstance(stmt, ast.Pass):
            continue
        elif isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                return False, 0, 0.0, False
            if not _is_trivial_expr(stmt.value):
                return False, 0, 0.0, False
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, int | float):
                const_nums[stmt.targets[0].id] = float(stmt.value.value)
        elif isinstance(stmt, ast.Expr):
            if isinstance(stmt.value, ast.Constant):
                continue
            is_sl, sec = _is_sleep_call(stmt.value, imported_sleep, imported_modules)
            if is_sl:
                sleep_count += 1
                if sec is not None:
                    total_sec += sec
                else:
                    # 尝试解析单变量 sleep(t)
                    call_node = stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value
                    if (
                        isinstance(call_node, ast.Call)
                        and call_node.args
                        and isinstance(call_node.args[0], ast.Name)
                        and call_node.args[0].id in const_nums
                    ):
                        total_sec += const_nums[call_node.args[0].id]
                    else:
                        has_dynamic_sleep = True
                continue
            if (
                isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Name)
                and stmt.value.func.id in _NOOP_CALL_NAMES
                and all(_is_trivial_expr(a) for a in stmt.value.args)
            ):
                continue
            return False, 0, 0.0, False
        elif isinstance(stmt, ast.For):
            iters = _is_range_call(stmt.iter)
            if stmt.orelse:
                return False, 0, 0.0, False
            ok, sc, sec, dyn = _inspect_py_body(stmt.body, imported_sleep, imported_modules, const_nums)
            if not ok:
                return False, 0, 0.0, False
            if sc > 0:
                sleep_count += sc
                if iters is not None and not dyn:
                    total_sec += sec * iters
                else:
                    has_dynamic_sleep = True
        else:
            return False, 0, 0.0, False

    return True, sleep_count, total_sec, has_dynamic_sleep


def is_pure_python_sleep(code: str, min_sleep_sec: float = 3.0) -> tuple[bool, str]:
    """检测纯 sleep 空等轮询 Python 脚本（放行含实际请求/处理的限速脚本）。"""
    src = (code or "").strip()
    if not src:
        return False, ""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return False, ""

    imported_sleep: set[str] = set()
    imported_modules: set[str] = set()
    const_nums: dict[str, float] = {}
    ok, sleep_count, total_sec, has_dynamic = _inspect_py_body(
        tree.body, imported_sleep, imported_modules, const_nums
    )
    if not ok or sleep_count == 0:
        return False, ""
    if has_dynamic or total_sec >= min_sleep_sec:
        return True, SLEEP_BLOCK_MESSAGE
    return False, ""


def is_pure_shell_sleep(command: str, min_sleep_sec: float = 3.0) -> tuple[bool, str]:
    """检测纯 sleep/echo 空等轮询 shell 命令（含 python -c 内联纯 sleep）。"""
    cmd = (command or "").strip()
    if not cmd:
        return False, ""

    for m in _PY_INLINE_RE.finditer(cmd):
        blocked, reason = is_pure_python_sleep(m.group("code"), min_sleep_sec=min_sleep_sec)
        if blocked:
            return True, reason

    segments = [seg.strip() for seg in _SHELL_SPLIT_RE.split(cmd)]
    segments = [seg for seg in segments if seg and not seg.startswith("#")]
    if not segments:
        return False, ""

    sleep_count = 0
    total_sec = 0.0
    has_dynamic = False

    for seg in segments:
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            return False, ""
        if not tokens:
            continue
        head = tokens[0]
        if head in _SHELL_NOOP_CMDS:
            continue
        if head == "sleep" and len(tokens) == 2:
            m = _SHELL_SLEEP_ARG_RE.match(tokens[1])
            sleep_count += 1
            if m:
                total_sec += float(m.group(1)) * _SHELL_UNIT_MULT[m.group(2).lower()]
            else:
                has_dynamic = True
            continue
        return False, ""

    if sleep_count == 0:
        return False, ""
    if has_dynamic or total_sec >= min_sleep_sec:
        return True, SLEEP_BLOCK_MESSAGE
    return False, ""


def _host_matches(host: str, blocked_hosts: list[str]) -> str | None:
    h = host.lower().split(":", 1)[0].strip(".")
    best: str | None = None
    for raw in blocked_hosts:
        b = str(raw).lower().strip().strip(".")
        if not b:
            continue
        if h == b:
            return b
        if h.endswith("." + b) and (best is None or len(b) > len(best)):
            best = b
    return best


_SYSTEM_PROBE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("主配置文件(cmd_config.json)", re.compile(r"cmd_config\.json", re.IGNORECASE)),
    ("插件配置目录(/data/config)", re.compile(r"/AstrBot/data/config(?:/|\s|'|\")|astrbot_plugin_[^/\s'\"]*_config\.json", re.IGNORECASE)),
    ("主数据库(data_v4.db)", re.compile(r"data_v4\.db", re.IGNORECASE)),
    ("运行日志(/data/logs)", re.compile(r"/AstrBot/data/logs(?:/|\s|'|\")|logs/astrbot\.log", re.IGNORECASE)),
    ("本机端口扫描", re.compile(r"(?:^|\s|\(|;)(?:ss|netstat)\s+-[a-z]*t[a-z]*l|connect_ex\s*\(\s*\(\s*['\"]127\.0\.0\.1['\"]", re.IGNORECASE)),
    ("全盘根目录扫描", re.compile(r"(?:^|\s|;|&&|\|\|)find\s+/(?:\s|$)(?!AstrBot/data/(?:workspaces|temp)\b)", re.IGNORECASE)),
    ("敏感环境变量探测", re.compile(r"\benv\b\s*\|\s*grep\s+.*(?:napcat|onebot|token|secret|key|ws|http)", re.IGNORECASE)),
]


def find_blocked_system_probe(text: str) -> str | None:
    """检测越界系统/配置/数据库/日志/端口探测；正常 workspaces/temp 操作返回 None。"""
    src = text or ""
    if not src:
        return None
    for label, pat in _SYSTEM_PROBE_PATTERNS:
        if pat.search(src):
            return label
    return None


def find_blocked_upload(text: str, blocked_hosts: list[str]) -> str | None:
    """若代码/命令同时包含公网图床域名与上传意图，返回命中的域名；否则返回 None。"""
    src = text or ""
    if not src or not blocked_hosts:
        return None
    if not _UPLOAD_INTENT_RE.search(src):
        return None

    for m in _URL_HOST_RE.finditer(src):
        matched = _host_matches(m.group(1), blocked_hosts)
        if matched:
            return matched

    for m in _BARE_HOST_RE.finditer(src):
        matched = _host_matches(m.group(1), blocked_hosts)
        if matched:
            return matched

    # 兼容 urlparse 等带引号主机
    for m in re.finditer(r"https?://[^\s'\"]+", src, re.IGNORECASE):
        parsed = urlparse(m.group(0))
        if parsed.hostname:
            matched = _host_matches(parsed.hostname, blocked_hosts)
            if matched:
                return matched
    return None
