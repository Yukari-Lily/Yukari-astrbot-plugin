"""Display mode, sandbox policy, executable discovery, and pre-document CDP sessions.

Aligned with Yukari-dsh-plugin ``host/browser/lib/desktop.js`` and the
runtime/sandbox helpers in ``host/browser/lib/browser.js``:
- Pipelined ``PageSessions`` pre-document setup avoids Chrome 159's 15s
  ``target="_blank"`` deadlock while applying UA/Client Hints/``languages``
  to both main documents and cross-origin OOPIF iframes (Turnstile/reCAPTCHA)
  before the first script executes.
- Native WebRTC JS APIs stay intact by default (UDP leak blocked via Chromium
  flags); ``block_webrtc_api=True`` opts into deleting peer globals pre-document.
- No ``Runtime.enable`` is ever sent.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from .cdp import CdpError

_HEADLESS_SHELL_RE = re.compile(r"(?:^|[\\/])(?:chrome-)?headless[-_]shell(?:\.exe)?$", re.I)
_HEADLESS_ARG_RE = re.compile(r"^--(?:headless(?:=|$)|ozone-platform=headless$)")

# Optional WebRTC API removal (only when block_webrtc_api=True).
BLOCK_RTC = """(() => {
  for (const key of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'mozRTCPeerConnection',
    'RTCIceGatherer', 'RTCIceTransport', 'RTCDtlsTransport', 'RTCSctpTransport',
    'RTCQuicTransport', 'RTCDataChannel']) Reflect.deleteProperty(globalThis, key)
})()"""

INIT_TIMEOUT_MS = 15000
STOP_TIMEOUT_MS = 3000


def _auto_attach(target_type: str, wait_for_debugger: bool = True) -> dict[str, Any]:
    return {
        "autoAttach": True,
        "waitForDebuggerOnStart": wait_for_debugger,
        "flatten": True,
        "filter": [{"type": target_type}],
    }


def display_mode(
    mode: str = "auto",
    executable: str = "",
    arguments: Sequence[str] = (),
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Choose ``headed``, ``virtual`` (Linux Xvfb), or ``headless``."""
    plat = sys.platform if platform is None else platform
    environ = os.environ if env is None else env
    if (executable and _HEADLESS_SHELL_RE.search(executable)) or any(
        _HEADLESS_ARG_RE.match(str(arg)) for arg in (arguments or ())
    ):
        return "headless"
    if mode == "headless":
        return "headless"
    if mode == "headed":
        return "headed"
    virtual_env = (
        environ.get("DSH_BROWSER_VIRTUAL_DISPLAY") == "1"
        or environ.get("PICFINDER_BROWSER_VIRTUAL_DISPLAY") == "1"
    )
    if plat == "linux" and (
        mode == "virtual"
        or (not environ.get("DISPLAY") and not environ.get("WAYLAND_DISPLAY") and virtual_env)
    ):
        return "virtual"
    if plat == "win32":
        return "headless"
    if plat == "darwin" and not environ.get("SSH_CONNECTION"):
        return "headed"
    return "headed" if (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")) else "headless"


def sandbox_decision(
    sandbox: Any = "auto",
    *,
    uid: Optional[int] = None,
    container: Optional[bool] = None,
    arguments: Sequence[str] = (),
) -> dict[str, Any]:
    """Keep Chromium sandbox enabled on normal hosts and non-root containers by default."""
    if uid is None:
        uid = os.getuid() if hasattr(os, "getuid") else None
    if container is None:
        container = os.path.exists("/.dockerenv")
    if sandbox is True:
        return {"enabled": True, "reason": "configured", "flag": ""}
    if sandbox is False or any(re.match(r"^--no-sandbox(?:=|$)", str(arg)) for arg in (arguments or ())):
        return {"enabled": False, "reason": "configured", "flag": "--no-sandbox"}
    if uid == 0:
        return {"enabled": False, "reason": "root", "flag": "--no-sandbox"}
    if container:
        return {"enabled": True, "reason": "container", "flag": ""}
    return {"enabled": True, "reason": "auto", "flag": ""}


async def launch_with_sandbox(launch_fn, launch_kwargs: Mapping[str, Any], policy: dict[str, Any]):
    """Try sandboxed launch first in non-root containers; fall back only on sandbox-unavailable."""

    async def _start(sandbox_policy: dict[str, Any]):
        args = list(launch_kwargs.get("args") or ())
        if not sandbox_policy.get("enabled") and sandbox_policy.get("flag"):
            args = [str(sandbox_policy["flag"]), *args]
        return await launch_fn(**{**launch_kwargs, "args": args})

    try:
        return await _start(policy), policy
    except CdpError as exc:
        if policy.get("reason") != "container" or getattr(exc, "reason", None) != "sandbox-unavailable":
            raise
        fallback = {"enabled": False, "reason": "container", "flag": "--no-sandbox"}
        return await _start(fallback), fallback


def _playwright_full_chromium_candidates() -> list[str]:
    """Fallback candidates from an existing Playwright full Chromium install (never headless_shell)."""
    roots: list[Path] = []
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if env and env not in ("0", "1"):
        roots.append(Path(env))
    roots.append(Path.home() / ".cache" / "ms-playwright")
    roots.append(Path("/ms-playwright"))
    try:
        import playwright as _pw  # type: ignore

        roots.append(Path(_pw.__file__).parent / "driver" / "package" / ".local-browsers")
    except Exception:
        pass
    found: list[Path] = []
    for root in roots:
        try:
            found.extend(root.glob("chromium-*/chrome-linux*/chrome"))
            found.extend(root.glob("chromium-*/chrome-win*/chrome.exe"))
        except OSError:
            continue
    found.sort(key=lambda item: item.parent.parent.name, reverse=True)
    return [str(p) for p in found]


def system_chromium(*, include_playwright_cache: bool = False) -> str:
    """Discover a local Chrome/Edge/Chromium binary."""
    candidates: list[str] = [
        os.environ.get(key, "")
        for key in ("DSH_BROWSER_EXECUTABLE", "CHROME_PATH", "CHROMIUM_PATH")
    ]
    if sys.platform == "win32":
        bases = [os.environ.get(key, "") for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
        for rel in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
            candidates.extend(str(Path(base) / rel) for base in bases if base)
    candidates.extend(
        (
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/snap/bin/chromium",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        )
    )
    if include_playwright_cache:
        candidates.extend(_playwright_full_chromium_candidates())
    return next((p for p in candidates if p and os.path.isfile(p)), "")


def resolve_runtime(
    *,
    executable_path: str = "",
    library_path: Any = None,
    runtime_ready: bool = False,
) -> dict[str, Any]:
    """Resolve the browser executable and library env without silent fallback on bad config."""
    lib_paths: list[str] = []
    env: dict[str, str] = {}
    if isinstance(library_path, str) and library_path.strip():
        lib_paths.extend(part for part in library_path.split(os.pathsep) if part)
    elif isinstance(library_path, (list, tuple)):
        lib_paths.extend(str(part) for part in library_path if isinstance(part, str) and part)
    if lib_paths:
        prev = os.environ.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = ":".join([*lib_paths, *([prev] if prev else [])])

    configured = (executable_path or "").strip()
    if runtime_ready and configured:
        return {"executablePath": configured, "env": env}
    if configured and not os.path.isfile(configured):
        raise CdpError(f"配置的浏览器路径不存在：{configured}")
    if configured:
        return {"executablePath": configured, "env": env}

    found = system_chromium(include_playwright_cache=True)
    if not found:
        raise CdpError(
            "no Chromium executable found. Set executable_path, export DSH_BROWSER_EXECUTABLE, "
            "or install Chrome/Chromium at a standard path."
        )
    return {"executablePath": found, "env": env}


async def _ignore_errors(awaitable) -> None:
    try:
        await awaitable
    except Exception:
        pass


class PageSessions:
    """Reuse auto-attached CDP page sessions for pre-document overrides.

    Mirrors Yukari-dsh-plugin ``PageSessions``:
    - Pipelines ``Emulation.setUserAgentOverride``, ``Page.enable``, optional
      ``BLOCK_RTC``, ``Target.setAutoAttach(iframe)``, and
      ``Runtime.runIfWaitingForDebugger`` in the same event-loop turn so
      popups never deadlock on Chrome 159.
    - Skips ``Page.enable`` on cross-origin iframes unless ``block_webrtc_api``
      is enabled, avoiding OOPIF timeouts.
    - Deduplicates concurrent ``attach`` and event-driven prepare calls.
    - Never caches a rejected prepare task permanently.
    """

    def __init__(
        self,
        client: Any,
        *,
        user_agent_override: Optional[dict[str, Any]] = None,
        block_webrtc_api: bool = False,
    ) -> None:
        self._client = client
        self._pages: dict[str, tuple[str, asyncio.Task]] = {}
        self._preparing: dict[str, asyncio.Task] = {}
        self._sessions: set[str] = set()
        self._block_webrtc_api = bool(block_webrtc_api)
        self._user_agent_override = self._normalize_override(user_agent_override)

    @staticmethod
    def _normalize_override(value: Any) -> Optional[dict[str, Any]]:
        if not value:
            return None
        if isinstance(value, str):
            return {"userAgent": value} if value else None
        if isinstance(value, Mapping):
            ua = value.get("userAgent")
            if isinstance(ua, str) and len(ua) > 0:
                return dict(value)
        return None

    async def set_user_agent_override(self, override: Any) -> None:
        next_override = self._normalize_override(override)
        self._user_agent_override = next_override
        payload = next_override if next_override is not None else {"userAgent": ""}
        session_ids = list(self._sessions)

        async def _apply(sid: str) -> None:
            try:
                await self._client.send("Emulation.setUserAgentOverride", payload, sid, INIT_TIMEOUT_MS)
            except Exception:
                if sid in self._sessions:
                    raise

        if session_ids:
            await asyncio.gather(*(_apply(sid) for sid in session_ids))

    async def set_user_agent(self, user_agent: str) -> None:
        await self.set_user_agent_override({"userAgent": user_agent} if user_agent else None)

    def _needs_pre_document_hook(self) -> bool:
        return self._block_webrtc_api or self._user_agent_override is not None

    async def start(self) -> Any:
        return await self._client.send(
            "Target.setAutoAttach",
            _auto_attach("page", self._needs_pre_document_hook()),
            None,
            INIT_TIMEOUT_MS,
        )

    def event(self, method: str, params: Mapping[str, Any]) -> None:
        session_id = params.get("sessionId")
        target_info = params.get("targetInfo") or {}
        if method == "Target.attachedToTarget" and isinstance(session_id, str):
            target_id = target_info.get("targetId")
            target_type = target_info.get("type") or "page"
            is_page = target_type == "page"
            paused = bool(params.get("waitingForDebugger"))
            ready = self._prepare(session_id, paused, target_id if is_page else None, is_page)
            if is_page and isinstance(target_id, str):
                self._pages[target_id] = (session_id, ready)
            ready.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        elif method == "Target.detachedFromTarget" and isinstance(session_id, str):
            self._sessions.discard(session_id)
            self._preparing.pop(session_id, None)
            for tid in [key for key, value in self._pages.items() if value[0] == session_id]:
                self._pages.pop(tid, None)
        elif method == "Target.targetDestroyed":
            tid = params.get("targetId")
            if isinstance(tid, str):
                known = self._pages.pop(tid, None)
                if known is not None:
                    self._preparing.pop(known[0], None)

    def _prepare(
        self,
        session_id: str,
        paused: bool,
        target_id: Optional[str],
        is_page: bool = True,
    ) -> asyncio.Task:
        existing = self._preparing.get(session_id)
        if existing is not None:
            if paused:
                fut = self._client.send("Runtime.runIfWaitingForDebugger", {}, session_id, STOP_TIMEOUT_MS)
                asyncio.get_running_loop().create_task(_ignore_errors(fut))
            return existing

        task = asyncio.get_running_loop().create_task(
            self._run_prepare(session_id, paused, target_id, is_page)
        )
        self._preparing[session_id] = task

        def _cleanup(finished: asyncio.Task) -> None:
            if self._preparing.get(session_id) is finished:
                self._preparing.pop(session_id, None)

        task.add_done_callback(_cleanup)
        return task

    async def _run_prepare(
        self,
        session_id: str,
        paused: bool,
        target_id: Optional[str],
        is_page: bool = True,
    ) -> str:
        def send(method: str, params: Optional[dict[str, Any]] = None, timeout_ms: float = INIT_TIMEOUT_MS):
            return self._client.send(method, params or {}, session_id, timeout_ms)

        try:
            # Schedule every pre-document command synchronously before any await
            # so Chrome applies UA/Client Hints/iframe hooks before scripts run
            # without deadlocking target="_blank" popups.
            tasks: list[Any] = []
            if self._user_agent_override is not None:
                tasks.append(send("Emulation.setUserAgentOverride", self._user_agent_override))
            if is_page or self._block_webrtc_api:
                tasks.append(send("Page.enable"))
            if self._block_webrtc_api:
                tasks.append(
                    send(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {"source": BLOCK_RTC, "runImmediately": True},
                    )
                )
                tasks.append(send("Target.setAutoAttach", _auto_attach("iframe", True)))
            elif self._user_agent_override is not None:
                # Attach OOPIFs without Page.enable so Turnstile/reCAPTCHA
                # iframes receive matching UA & navigator.languages pre-script.
                tasks.append(send("Target.setAutoAttach", _auto_attach("iframe", True)))
            if paused:
                tasks.append(_ignore_errors(send("Runtime.runIfWaitingForDebugger", {}, STOP_TIMEOUT_MS)))
            if tasks:
                await asyncio.gather(*tasks)
            self._sessions.add(session_id)
            return session_id
        except Exception as exc:
            self._sessions.discard(session_id)
            if target_id and self._pages.get(target_id, (None, None))[0] == session_id:
                self._pages.pop(target_id, None)
            if self._block_webrtc_api:
                await _ignore_errors(send("Page.stopLoading", {}, STOP_TIMEOUT_MS))
                raise CdpError(f"无法初始化网页的 WebRTC 限制 · {exc}") from exc
            raise CdpError(f"无法初始化浏览器页面 · {exc}") from exc
        finally:
            if paused:
                await _ignore_errors(send("Runtime.runIfWaitingForDebugger", {}, STOP_TIMEOUT_MS))

    async def attach(self, target_id: str) -> str:
        known = self._pages.get(target_id)
        if known is not None:
            return await known[1]
        result = await self._client.send(
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
            None,
            INIT_TIMEOUT_MS,
        )
        session_id = result["sessionId"]
        page = self._pages.get(target_id)
        if page is not None and page[0] == session_id:
            return await page[1]
        ready = self._prepare(session_id, False, target_id, True)
        self._pages[target_id] = (session_id, ready)
        return await ready


__all__ = [
    "BLOCK_RTC",
    "PageSessions",
    "display_mode",
    "launch_with_sandbox",
    "resolve_runtime",
    "sandbox_decision",
    "system_chromium",
]
