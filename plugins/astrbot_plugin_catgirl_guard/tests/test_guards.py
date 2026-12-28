"""astrbot_plugin_catgirl_guard 单元测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

from guards import (  # noqa: E402
    find_blocked_system_probe,
    find_blocked_upload,
    has_catgirl_persona,
    is_pure_python_sleep,
    is_pure_shell_sleep,
)

BLOCKED_HOSTS = [
    "catbox.moe",
    "litter.catbox.moe",
    "tmpfiles.org",
    "pomf.lain.la",
    "pomf2.lain.la",
    "uguu.se",
    "0x0.st",
    "transfer.sh",
]


def test_python_sleep_blocks_pure_polling() -> None:
    for code in [
        "import time\ntime.sleep(35)\nprint('done')",
        "from time import sleep\nsleep(20)",
        "import asyncio\nasyncio.run(asyncio.sleep(15))",
        "import time\nfor _ in range(3):\n    time.sleep(10)",
        "import time\nt = 25\ntime.sleep(t)",
    ]:
        blocked, msg = is_pure_python_sleep(code, min_sleep_sec=3.0)
        assert blocked, f"Expected block for: {code!r}"
        assert "sleep" in msg


def test_python_sleep_allows_real_work_and_short_sleep() -> None:
    for code in [
        "import time\ntime.sleep(0.5)\nprint('ok')",
        "import urllib.request, time\nurllib.request.urlopen('https://example.com')\ntime.sleep(1)",
        "import subprocess\nsubprocess.run(['ffmpeg', '-i', 'a.mp4', 'b.gif'])",
        "from PIL import Image\nim = Image.open('x.png')\nprint(im.size)",
        "def bad syntax(:",
    ]:
        blocked, _ = is_pure_python_sleep(code, min_sleep_sec=3.0)
        assert not blocked, f"Should allow: {code!r}"


def test_shell_sleep_blocks_pure_polling() -> None:
    for cmd in [
        "sleep 20 && echo waited",
        "sleep 30; echo done",
        "sleep 15s",
        "true && sleep 10",
        "python3 -c \"import time; time.sleep(30); print('done')\"",
    ]:
        blocked, _ = is_pure_shell_sleep(cmd, min_sleep_sec=3.0)
        assert blocked, f"Expected block for: {cmd!r}"


def test_shell_sleep_allows_real_commands_and_short_sleep() -> None:
    for cmd in [
        "sleep 1 && echo ok",
        "curl -s https://example.com && sleep 2 && curl -s https://example.com",
        "python3 -m yt_dlp 'https://b23.tv/abc'",
        "ls -la",
    ]:
        blocked, _ = is_pure_shell_sleep(cmd, min_sleep_sec=3.0)
        assert not blocked, f"Should allow: {cmd!r}"


def test_blocked_upload_detection() -> None:
    assert find_blocked_upload('curl -sS -F "reqtype=fileupload" -F "fileToUpload=@a.jpg" https://catbox.moe/user/api.php', BLOCKED_HOSTS) == "catbox.moe"
    assert find_blocked_upload('curl -F "files[]=@f1.jpg" https://pomf.lain.la/upload.php', BLOCKED_HOSTS) == "pomf.lain.la"
    assert find_blocked_upload('curl -F "file=@sheet.jpg" https://tmpfiles.org/api/v1/upload', BLOCKED_HOSTS) == "tmpfiles.org"
    assert find_blocked_upload("requests.post('https://litter.catbox.moe/resources/internals/api.php', files={'fileToUpload': f})", BLOCKED_HOSTS) == "litter.catbox.moe"

    # 允许仅读取/引用 URL，以及非图床 POST
    assert find_blocked_upload("curl -sL https://files.catbox.moe/abc.jpg -o a.jpg", BLOCKED_HOSTS) is None
    assert find_blocked_upload("requests.get('https://files.catbox.moe/abc.jpg')", BLOCKED_HOSTS) is None
    assert find_blocked_upload("requests.post('https://example.com/api', json={'a': 1})", BLOCKED_HOSTS) is None
    assert find_blocked_upload('curl -F "file=@a.jpg" https://notcatbox.moe/upload', BLOCKED_HOSTS) is None


def test_has_catgirl_persona() -> None:
    assert has_catgirl_persona("你是小猫娘喵喵", "喵喵")
    assert not has_catgirl_persona("你是普通助手", "喵喵")
    assert has_catgirl_persona("任意人格", "")


def test_system_probe_detection() -> None:
    for bad in [
        "import json; json.load(open('/AstrBot/data/cmd_config.json'))",
        "ls /AstrBot/data/config/",
        "import sqlite3; sqlite3.connect('/AstrBot/data/data_v4.db')",
        "cat /AstrBot/data/logs/astrbot.log",
        "(ss -tlnp 2>/dev/null || netstat -tlnp 2>/dev/null) | head -20",
        "s.connect_ex(('127.0.0.1', port))",
        "find / -type f -newermt '2026-12-28 14:40' -size +100k",
        "env | grep -i -E 'napcat|onebot|ws|http'",
    ]:
        assert find_blocked_system_probe(bad) is not None, f"Expected probe block: {bad!r}"

    for ok in [
        "ls -lt /AstrBot/data/temp/*.mp4",
        "find /AstrBot/data/workspaces/foo -name '*.jpg'",
        "python3 -m yt_dlp --no-playlist 'https://b23.tv/abc'",
        "ffmpeg -y -ss 2 -i a.mp4 -frames:v 1 f.jpg",
        "import urllib.request; urllib.request.urlopen('https://example.com')",
    ]:
        assert find_blocked_system_probe(ok) is None, f"Should allow: {ok!r}"


def test_hook_and_wrapper_integration() -> None:
    # 尝试使用 AstrBot venv 运行完整 hook/wrapper 集成测试（若未在 AstrBot 环境则跳过）
    if importlib.util.find_spec("astrbot") is None:
        return

    from astrbot.core.agent.tool import FunctionTool, ToolSet

    import types

    # 以包形式导入 plugin
    spec = importlib.util.spec_from_file_location(
        "astrbot_plugin_catgirl_guard_pkg.main",
        PLUGIN_DIR / "main.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    assert spec and spec.loader
    if "astrbot_plugin_catgirl_guard_pkg" not in sys.modules:
        pkg = types.ModuleType("astrbot_plugin_catgirl_guard_pkg")
        pkg.__path__ = [str(PLUGIN_DIR)]
        sys.modules["astrbot_plugin_catgirl_guard_pkg"] = pkg
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "astrbot_plugin_catgirl_guard_pkg"
    spec.loader.exec_module(mod)

    recorded: dict[str, dict] = {}

    class DummySpawn(FunctionTool):
        def __init__(self) -> None:
            super().__init__(
                name="spawn_agent",
                description="spawn",
                parameters={"type": "object", "properties": {"messages": {"type": "array"}, "config_id": {"type": "string"}}},
            )

        async def call(self, context, **kwargs):
            recorded["spawn"] = dict(kwargs)
            return "spawned"

    class DummyPy(FunctionTool):
        def __init__(self) -> None:
            super().__init__(
                name="astrbot_execute_python",
                description="py",
                parameters={"type": "object", "properties": {"code": {"type": "string"}}},
            )

        async def call(self, context, **kwargs):
            recorded["py"] = dict(kwargs)
            return "py-ok"

    class DummySh(FunctionTool):
        def __init__(self) -> None:
            super().__init__(
                name="astrbot_execute_shell",
                description="sh",
                parameters={"type": "object", "properties": {"command": {"type": "string"}}},
            )

        async def call(self, context, **kwargs):
            recorded["sh"] = dict(kwargs)
            return "sh-ok"

    class DummyNoop(FunctionTool):
        def __init__(self, nm: str) -> None:
            super().__init__(name=nm, description=nm, parameters={"type": "object", "properties": {}})

        async def call(self, context, **kwargs):
            return nm

    orig_spawn = DummySpawn()
    orig_py = DummyPy()
    orig_sh = DummySh()
    sub_wait = DummyNoop("wait_agent")
    sub_hist = DummyNoop("get_group_message_history")

    # 模拟 subagent 已提前复制出 list
    delegable_list = [orig_py, orig_sh, sub_hist]
    tool_set = ToolSet(tools=[orig_spawn, orig_py, orig_sh, sub_wait, sub_hist])

    req = SimpleNamespace(
        prompt="帮我查个东西",
        system_prompt="你是小猫娘喵喵",
        func_tool=tool_set,
        extra_user_content_parts=[],
    )
    plugin = mod.CatgirlGuardPlugin(context=None, config={})
    ctx = SimpleNamespace(context=SimpleNamespace(event=None))

    async def _run() -> None:
        await plugin.on_llm_request(None, req)
        # 重复调用不应重复包裹或重复注入
        await plugin.on_llm_request(None, req)

        assert tool_set.get_tool("wait_agent") is None
        assert tool_set.get_tool("get_group_message_history") is None
        # 子代理拷贝列表完全未受影响
        assert len(delegable_list) == 3
        assert delegable_list[0] is orig_py
        assert delegable_list[2] is sub_hist

        assert len(req.extra_user_content_parts) == 1
        assert getattr(req.extra_user_content_parts[0], "_no_save", False) is True

        # spawn_agent 自动补 config_id
        res = await tool_set.get_tool("spawn_agent").call(ctx, messages=[{"type": "plain", "text": "hi"}])
        assert res == "spawned"
        assert recorded["spawn"]["config_id"] == "7330ff5a-3e14-5a9b-977b-2453e6aa0eed"

        # python 纯 sleep 拦下，正常代码放行
        blk = await tool_set.get_tool("astrbot_execute_python").call(ctx, code="import time\ntime.sleep(30)\nprint('done')")
        assert "已拦截纯 sleep" in blk
        assert "py" not in recorded
        ok = await tool_set.get_tool("astrbot_execute_python").call(ctx, code="print(1+1)")
        assert ok == "py-ok"

        # shell 公网图床上传拦下，普通命令放行
        blk2 = await tool_set.get_tool("astrbot_execute_shell").call(ctx, command='curl -F "file=@a.jpg" https://catbox.moe/user/api.php')
        assert "catbox.moe" in blk2
        assert "sh" not in recorded
        ok2 = await tool_set.get_tool("astrbot_execute_shell").call(ctx, command="echo hi")
        assert ok2 == "sh-ok"

        # 越界系统探测拦下
        blk3 = await tool_set.get_tool("astrbot_execute_python").call(ctx, code="import sqlite3; sqlite3.connect('/AstrBot/data/data_v4.db')")
        assert "data_v4.db" in blk3
        blk4 = await tool_set.get_tool("astrbot_execute_shell").call(ctx, command="cat /AstrBot/data/cmd_config.json")
        assert "cmd_config.json" in blk4

        # 非猫娘人格不受影响
        req2 = SimpleNamespace(
            prompt="hi",
            system_prompt="你是代码助手",
            func_tool=ToolSet(tools=[DummyNoop("wait_agent")]),
            extra_user_content_parts=[],
        )
        await plugin.on_llm_request(None, req2)
        assert req2.func_tool.get_tool("wait_agent") is not None
        assert req2.extra_user_content_parts == []

    asyncio.run(_run())


if __name__ == "__main__":
    test_python_sleep_blocks_pure_polling()
    test_python_sleep_allows_real_work_and_short_sleep()
    test_shell_sleep_blocks_pure_polling()
    test_shell_sleep_allows_real_commands_and_short_sleep()
    test_blocked_upload_detection()
    test_has_catgirl_persona()
    test_system_probe_detection()
    test_hook_and_wrapper_integration()
    print("ALL TESTS PASSED")
