"""内置混合代理插件（astrbot_plugin_proxy）。

解析 ss://、trojan:// 或 Clash YAML 节点，并在 127.0.0.1 监听 SOCKS5 / HTTP CONNECT
混合代理端口；其他插件既可以直接填写代理 URL，也可以通过 AstrBot 的
`context.get_registered_star("astrbot_plugin_proxy")` 零耦合获取运行中的出口地址。
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from typing import Any, Dict, Optional

from astrbot.api import AstrBotConfig, logger
from astrbot.api.star import Context, Star, register

try:
    from .proxy import ProxyService, set_logger as _set_proxy_logger
except ImportError:  # 源码/单测环境
    from proxy import ProxyService  # type: ignore
    from proxy import set_logger as _set_proxy_logger  # type: ignore


def _require_deps() -> None:
    if os.environ.get("PROXY_SKIP_DEP_CHECK", "").strip().lower() in {"1", "true", "yes", "on"}:
        return
    required = (("cryptography", "cryptography"), ("pyyaml", "yaml"))
    absent = [
        dist
        for dist, mod in required
        if mod not in sys.modules and importlib.util.find_spec(mod) is None
    ]
    if absent:
        raise ModuleNotFoundError(
            f"astrbot_plugin_proxy 缺少依赖 {', '.join(absent)}，AstrBot 将自动按 requirements.txt 安装。",
            name=absent[0],
        )


_require_deps()
_set_proxy_logger(logger)

_REGISTER_VERSION = "1.0.0"
_REPO = "https://github.com/Yukari-Lily/Yukari-astrbot-plugin/tree/plugin-proxy"


def _is_proxy_url(raw: str) -> bool:
    lowered = (raw or "").strip().lower()
    if not lowered or "\n" in lowered or "type:" in lowered or lowered.startswith(("- ", "-{")):
        return False
    return lowered.startswith(("http://", "https://", "socks4://", "socks5://", "socks5h://"))


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@register("astrbot_plugin_proxy", "Yukari Lily", "内置混合代理服务 (SS / Trojan)", _REGISTER_VERSION, _REPO)
class ProxyPlugin(Star):
    """共享代理服务插件：向其他插件暴露统一的本机出口地址。"""

    api_version = 1

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.proxy_service: Optional[ProxyService] = None
        self.proxy_error = ""
        self.proxy_http_url = ""
        self.proxy_browser_url = ""
        self._proxy_task: Optional[asyncio.Task] = None
        self._setup_proxy()

    def _setup_proxy(self) -> None:
        raw = str(self.config.get("proxy", "") or "").strip()
        port = max(0, min(65535, _as_int(self.config.get("local_port", 0), 0)))
        self.proxy_http_url = raw
        self.proxy_browser_url = raw.replace("socks5h://", "socks5://") if raw else ""
        if not raw:
            logger.info(f"proxy v{_REGISTER_VERSION} 已加载：未配置节点（直连模式）")
            return
        if _is_proxy_url(raw):
            logger.info(f"proxy v{_REGISTER_VERSION} 已加载：透传外部代理 {raw}")
            return
        try:
            self.proxy_service = ProxyService(raw, port=port)
            self.proxy_http_url = self.proxy_service.socks_url
            self.proxy_browser_url = self.proxy_service.browser_url
            logger.info(
                f"proxy v{_REGISTER_VERSION} 已配置：{self.proxy_service.socks_url}，"
                f"节点数={len(self.proxy_service.ss_uri.splitlines())}"
            )
        except Exception as exc:
            self.proxy_error = f"代理节点解析失败: {exc}"
            self.proxy_http_url = ""
            self.proxy_browser_url = ""
            logger.error(f"proxy: {self.proxy_error}")
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            self._proxy_task = loop.create_task(self.proxy_service.ensure_started())

    # ------------------------------------------------------------------
    # 跨插件服务接口
    # ------------------------------------------------------------------
    def get_proxy_url(self) -> str:
        """返回供 HTTP 客户端使用的代理地址（含 socks5h://）。"""
        return self.proxy_http_url

    def get_browser_proxy_url(self) -> str:
        """返回供 Chromium 使用的代理地址（不含 socks5h 的 h）。"""
        return self.proxy_browser_url

    async def ensure_started(self) -> str:
        """确保内置代理已监听并返回 HTTP 客户端可用的代理 URL。"""
        if self.proxy_error:
            raise RuntimeError(self.proxy_error)
        if self.proxy_service is not None:
            if not await self.proxy_service.ensure_started():
                raise RuntimeError("内置代理启动失败，请检查节点/密码/加密方式")
            self.proxy_http_url = self.proxy_service.socks_url
            self.proxy_browser_url = self.proxy_service.browser_url
        return self.proxy_http_url

    def get_status(self) -> Dict[str, Any]:
        return {
            "api_version": self.api_version,
            "proxy_url": self.proxy_http_url,
            "browser_proxy_url": self.proxy_browser_url,
            "running": bool(self.proxy_service.running) if self.proxy_service else bool(self.proxy_http_url),
            "error": self.proxy_error,
        }

    async def terminate(self) -> None:
        if self._proxy_task and not self._proxy_task.done():
            self._proxy_task.cancel()
            try:
                await self._proxy_task
            except (asyncio.CancelledError, Exception):
                pass
        if self.proxy_service is not None:
            try:
                await self.proxy_service.stop()
            except Exception:
                pass
