"""Native CDP browser core aligned with Yukari-dsh-plugin for AstrBot."""

from .cdp import BrowserProcess, CdpClient, CdpError, launch_chromium
from .desktop import PageSessions, display_mode, resolve_runtime, sandbox_decision, system_chromium
from .manager import (
    BrowserConfig,
    BrowserError,
    BrowserManager,
    BrowserPage,
    BrowserResponse,
    Snapshot,
    evaluate_to_text,
    format_action,
    format_snapshot,
    is_blank_page,
    set_logger,
)
from .runtime import BrowserRuntime
from .stealth import (
    build_user_agent_override,
    desktop_user_agent,
    normalize_accept_language,
)
from .urls import UrlRejected, blocked_navigation_reason, normalize_url, private_host_reason

__all__ = [
    "BrowserConfig",
    "BrowserError",
    "BrowserManager",
    "BrowserPage",
    "BrowserProcess",
    "BrowserResponse",
    "BrowserRuntime",
    "CdpClient",
    "CdpError",
    "PageSessions",
    "Snapshot",
    "UrlRejected",
    "blocked_navigation_reason",
    "build_user_agent_override",
    "desktop_user_agent",
    "display_mode",
    "evaluate_to_text",
    "format_action",
    "format_snapshot",
    "is_blank_page",
    "launch_chromium",
    "normalize_accept_language",
    "normalize_url",
    "private_host_reason",
    "resolve_runtime",
    "sandbox_decision",
    "set_logger",
    "system_chromium",
]
