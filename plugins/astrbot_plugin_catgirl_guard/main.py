"""猫娘语气锚点与工具护栏插件（仅作用于主模型请求，不影响子代理）。"""

from __future__ import annotations

import copy
import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import TextPart
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult

from .guards import (
    find_blocked_system_probe,
    find_blocked_upload,
    has_catgirl_persona,
    is_pure_python_sleep,
    is_pure_shell_sleep,
)

GuardCallback = Callable[[ContextWrapper[Any], dict[str, Any]], Awaitable[ToolExecResult | None]]

_ANCHOR_MARKER = "[本轮语感提醒"


def _tool_overrides_call(tool: FunctionTool) -> bool:
    for ty in type(tool).mro():
        if "call" in ty.__dict__ and ty.__dict__["call"] is not FunctionTool.call:
            return True
    return False


async def _invoke_original_tool(
    orig_tool: FunctionTool,
    context: ContextWrapper[Any],
    kwargs: dict[str, Any],
) -> ToolExecResult | None:
    if orig_tool.handler:
        res = orig_tool.handler(context.context.event, **kwargs)
    elif _tool_overrides_call(orig_tool):
        res = orig_tool.call(context, **kwargs)
    elif hasattr(orig_tool, "run"):
        res = getattr(orig_tool, "run")(context.context.event, **kwargs)
    else:
        raise ValueError(f"Tool '{orig_tool.name}' has no callable handler or call()")

    if inspect.isasyncgen(res):
        last: Any = None
        async for item in res:
            last = item
        return last
    return await res


class _GuardedFunctionTool(FunctionTool):
    """按请求包裹 FunctionTool，避免原地修改全局工具实例影响其他会话或子代理。"""

    def __init__(self, inner: FunctionTool, guard_fn: GuardCallback) -> None:
        super().__init__(
            name=inner.name,
            description=inner.description,
            parameters=copy.deepcopy(inner.parameters) if inner.parameters else {"type": "object", "properties": {}},
            handler=None,
            handler_module_path=inner.handler_module_path,
            active=inner.active,
            is_background_task=inner.is_background_task,
            execution_timeout=inner.execution_timeout,
        )
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_guard_fn", guard_fn)

    async def call(self, context: ContextWrapper[Any], **kwargs: Any) -> ToolExecResult:
        guard_fn: GuardCallback = object.__getattribute__(self, "_guard_fn")
        inner: FunctionTool = object.__getattribute__(self, "_inner")
        intercepted = await guard_fn(context, kwargs)
        if intercepted is not None:
            return intercepted
        result = await _invoke_original_tool(inner, context, kwargs)
        return "" if result is None else result


class CatgirlGuardPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}

    def _cfg_bool(self, key: str, default: bool) -> bool:
        val = self.config.get(key)
        return default if val is None else bool(val)

    def _cfg_str(self, key: str, default: str) -> str:
        val = self.config.get(key)
        return default if val is None else str(val)

    def _cfg_list(self, key: str, default: list[str]) -> list[str]:
        val = self.config.get(key)
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()]
        return list(default)

    def _cfg_float(self, key: str, default: float) -> float:
        val = self.config.get(key)
        if val is None or val == "":
            return default
        try:
            return float(val)
        except (TypeError, ValueError):
            return default

    def _wrap_tool(self, req: ProviderRequest, name: str, guard_fn: GuardCallback) -> None:
        tool_set = req.func_tool
        if not tool_set:
            return
        orig = tool_set.get_tool(name)
        if orig is None or isinstance(orig, _GuardedFunctionTool):
            return
        wrapped = _GuardedFunctionTool(orig, guard_fn)
        tool_set.remove_tool(name)
        tool_set.add_tool(wrapped)

    def _has_anchor_already(self, req: ProviderRequest, anchor_text: str) -> bool:
        prefix = anchor_text[:12] if anchor_text else _ANCHOR_MARKER
        for part in getattr(req, "extra_user_content_parts", None) or []:
            text = getattr(part, "text", "") if not isinstance(part, dict) else str(part.get("text", ""))
            if prefix in text or _ANCHOR_MARKER in text:
                return True
        return False

    @filter.on_llm_request(priority=-100)
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        if not self._cfg_bool("enabled", True):
            return

        prompt = (getattr(req, "prompt", None) or "").strip()
        if prompt.startswith("/"):
            return

        persona_kw = self._cfg_str("persona_keyword", "喵喵")
        if not has_catgirl_persona(getattr(req, "system_prompt", ""), persona_kw):
            return

        # 1) 从主模型工具列表隐藏不需要/容易误调的工具（不影响子代理已复制的 delegable_tools）
        tool_set = getattr(req, "func_tool", None)
        if tool_set:
            hidden_tools = self._cfg_list("hidden_tools", ["wait_agent", "get_group_message_history"])
            for tname in hidden_tools:
                if tool_set.get_tool(tname) is not None:
                    tool_set.remove_tool(tname)

            # 2) spawn_agent 缺省 config_id 自动兜底
            if self._cfg_bool("auto_inject_spawn_config_id", True):
                default_cid = self._cfg_str("default_spawn_config_id", "7330ff5a-3e14-5a9b-977b-2453e6aa0eed").strip()
                if default_cid:
                    async def _guard_spawn(_ctx: ContextWrapper[Any], kwargs: dict[str, Any]) -> ToolExecResult | None:
                        raw_cid = kwargs.get("config_id")
                        if not raw_cid or not str(raw_cid).strip():
                            kwargs["config_id"] = default_cid
                            logger.info(f"[catgirl_guard] spawn_agent 缺失 config_id，已自动补全为 {default_cid}")
                        return None

                    self._wrap_tool(req, "spawn_agent", _guard_spawn)

            # 3) 拦截 python / shell 的纯 sleep 轮询、公网图床上传与越界系统探测
            block_sleep = self._cfg_bool("block_sleep_polling", True)
            min_sleep = max(1.0, self._cfg_float("min_blocked_sleep_sec", 3.0))
            block_uploads = self._cfg_bool("block_public_uploads", True)
            block_probes = self._cfg_bool("block_system_probes", True)
            blocked_hosts = self._cfg_list(
                "blocked_upload_hosts",
                ["catbox.moe", "litter.catbox.moe", "tmpfiles.org", "pomf.lain.la", "pomf2.lain.la", "uguu.se", "0x0.st", "transfer.sh"],
            )

            if block_sleep or block_uploads or block_probes:
                async def _guard_python(_ctx: ContextWrapper[Any], kwargs: dict[str, Any]) -> ToolExecResult | None:
                    code = str(kwargs.get("code") or "")
                    if block_sleep:
                        blocked, reason = is_pure_python_sleep(code, min_sleep_sec=min_sleep)
                        if blocked:
                            logger.info("[catgirl_guard] 已拦截 astrbot_execute_python 纯 sleep 轮询")
                            return reason
                    if block_uploads:
                        host = find_blocked_upload(code, blocked_hosts)
                        if host:
                            logger.info(f"[catgirl_guard] 已拦截 astrbot_execute_python 向公网图床 {host} 上传文件")
                            return f"已拦截向公网图床/临时文件站（{host}）上传群内文件或图片：未经主人明确允许禁止外传本地群聊素材。"
                    if block_probes:
                        probe = find_blocked_system_probe(code)
                        if probe:
                            logger.info(f"[catgirl_guard] 已拦截 astrbot_execute_python 越界探测: {probe}")
                            return f"已拦截越界系统探测（{probe}）：严禁翻查配置文件、数据库、日志或扫描端口；若群友视频/图片未传进来，请直接软萌撒娇请主人重发。"
                    return None

                async def _guard_shell(_ctx: ContextWrapper[Any], kwargs: dict[str, Any]) -> ToolExecResult | None:
                    cmd = str(kwargs.get("command") or "")
                    if block_sleep:
                        blocked, reason = is_pure_shell_sleep(cmd, min_sleep_sec=min_sleep)
                        if blocked:
                            logger.info("[catgirl_guard] 已拦截 astrbot_execute_shell 纯 sleep 轮询")
                            return reason
                    if block_uploads:
                        host = find_blocked_upload(cmd, blocked_hosts)
                        if host:
                            logger.info(f"[catgirl_guard] 已拦截 astrbot_execute_shell 向公网图床 {host} 上传文件")
                            return f"已拦截向公网图床/临时文件站（{host}）上传群内文件或图片：未经主人明确允许禁止外传本地群聊素材。"
                    if block_probes:
                        probe = find_blocked_system_probe(cmd)
                        if probe:
                            logger.info(f"[catgirl_guard] 已拦截 astrbot_execute_shell 越界探测: {probe}")
                            return f"已拦截越界系统探测（{probe}）：严禁翻查配置文件、数据库、日志或扫描端口；若群友视频/图片未传进来，请直接软萌撒娇请主人重发。"
                    return None

                self._wrap_tool(req, "astrbot_execute_python", _guard_python)
                self._wrap_tool(req, "astrbot_execute_shell", _guard_shell)

        # 4) 每轮注入情绪化软萌语气锚点（mark_as_temp，不写入数据库历史）
        if self._cfg_bool("tone_anchor_enabled", True):
            anchor_text = self._cfg_str(
                "tone_anchor_text",
                "[本轮语感提醒·勿复述] 字数不用硬憋，但别当冷静解说员喵！先丢小情绪再讲话（诶嘿/哇/哼/才、才不是/呜哇），"
                "多用！、？、～、哒、呀、呢、嘛、喵/喵呜和轻软叠词（肚肚/偷偷/超…哒），少用啦、不用“咧”；"
                "零\\n\\n分段、零Markdown、零“我/你”、零“——”/（解释括号）/谜底就在/顺带一提/合着/检索痕迹，"
                "别把 ᓚᘏᗢ 死放末尾。示范：❌不是喵喵啦，“碳基小模型”指的是人类幼崽（妈妈）——合着在养娃喵。"
                "✅才、才不是喵喵呀！哼，主人连喵喵都认错哒 ᓚᘏᗢ 它嘴上说部署模型，其实在偷偷讲养娃呢："
                "预训练要在肚肚里待一年，后训练还得在主人家里养十八年喵呜！派完子代理勿 sleep 轮询，缺视频直接撒娇请主人重发。",
            ).strip()
            if anchor_text and not self._has_anchor_already(req, anchor_text):
                if getattr(req, "extra_user_content_parts", None) is None:
                    req.extra_user_content_parts = []
                req.extra_user_content_parts.append(TextPart(text=anchor_text).mark_as_temp())
