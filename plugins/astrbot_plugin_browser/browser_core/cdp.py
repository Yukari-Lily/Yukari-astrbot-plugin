"""A small Chrome DevTools Protocol client over WebSocket.

Aligned with Yukari-dsh-plugin ``host/browser/lib/cdp.js``: spawns Chromium
directly (no Playwright driver), speaks JSON-RPC over a single flattened
WebSocket endpoint, fails detached sessions immediately, and isolates Linux
``Xvfb`` per browser process via ``/usr/bin/xvfb-run``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional

_WS_RE = re.compile(r"DevTools listening on (ws://\S+)")
_NOISE_RE = re.compile(
    r"dbus|Fontconfig|zygote_host|vaapi|InitializeSandbox|DevTools listening",
    re.UNICODE,
)


class CdpError(RuntimeError):
    """Raised when the browser or a protocol call refuses a request."""

    def __init__(self, message: str, code: Optional[int] = None, reason: Optional[str] = None) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason


async def sleep(ms: float) -> None:
    """Delay helper in milliseconds."""
    await asyncio.sleep(max(0.0, ms / 1000.0))


def _summarize(log: str) -> str:
    lines = [
        line.strip()
        for line in (log or "").splitlines()
        if line.strip() and not _NOISE_RE.search(line)
    ]
    return " | ".join(lines[-3:]) or "no diagnostics"


async def _ws_connect(url: str, timeout_s: float):
    try:
        from websockets.asyncio.client import connect  # type: ignore
    except ImportError:
        from websockets import connect  # type: ignore

    kwargs: dict[str, Any] = {
        "max_size": None,
        "open_timeout": timeout_s,
        "ping_interval": None,
        "close_timeout": 1.0,
    }
    # websockets >= 15 may route ws:// through HTTP_PROXY/ALL_PROXY env vars;
    # the DevTools socket is always on 127.0.0.1 and must connect directly.
    try:
        return await connect(url, proxy=None, **kwargs)
    except TypeError:
        return await connect(url, **kwargs)


class CdpClient:
    """One CDP connection (browser endpoint plus flattened page sessions)."""

    def __init__(self, socket: Any) -> None:
        self._socket = socket
        self._next_id = 1
        self._pending: dict[int, tuple[asyncio.Future, str, Optional[str], Optional[asyncio.TimerHandle]]] = {}
        self._events: list[Callable[[str, dict[str, Any], Optional[str]], Any]] = []
        self._waiters: list[dict[str, Any]] = []
        self._close_listeners: list[Callable[[str], Any]] = []
        self._closed = False
        self._loop = asyncio.get_running_loop()
        self._reader: Optional[asyncio.Task] = None
        if hasattr(socket, "__aiter__") or hasattr(socket, "recv"):
            self._reader = self._loop.create_task(self._read_loop())

    @classmethod
    async def connect(cls, url: str, timeout_ms: float = 20000) -> "CdpClient":
        timeout_s = max(0.05, timeout_ms / 1000.0)
        try:
            socket = await asyncio.wait_for(_ws_connect(url, timeout_s), timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            raise CdpError(f"timed out after {int(timeout_ms)}ms connecting to {url}") from exc
        except ModuleNotFoundError as exc:
            raise CdpError("缺少 websockets 依赖（pip install websockets）") from exc
        except Exception as exc:
            raise CdpError(f"cannot connect to the browser endpoint {url}: {exc}") from exc
        return cls(socket)

    @property
    def open(self) -> bool:
        return not self._closed

    def send(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        session_id: Optional[str] = None,
        timeout_ms: float = 60000,
    ) -> asyncio.Future:
        """Send one CDP command.

        Returns a Future scheduled synchronously so callers can pipeline
        multiple commands in the same event-loop turn (e.g. PageSessions).
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        if self._closed:
            fut.set_exception(CdpError("浏览器连接已关闭"))
            return fut

        msg_id = self._next_id
        self._next_id += 1
        message: dict[str, Any] = {"id": msg_id, "method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id

        def on_timeout() -> None:
            entry = self._pending.pop(msg_id, None)
            if entry is not None and not entry[0].done():
                entry[0].set_exception(CdpError(f"{method} timed out"))

        timer = loop.call_later(max(0.01, timeout_ms / 1000.0), on_timeout)
        self._pending[msg_id] = (fut, method, session_id, timer)
        payload = json.dumps(message)

        async def _write() -> None:
            try:
                await self._socket.send(payload)
            except Exception as exc:
                entry = self._pending.pop(msg_id, None)
                if entry is not None:
                    if entry[3] is not None:
                        entry[3].cancel()
                    if not entry[0].done():
                        entry[0].set_exception(CdpError(f"{method} could not be sent: {exc}"))

        # Create the send task immediately; order is preserved in asyncio's ready queue.
        if not hasattr(self, "_send_queue"):
            self._send_queue: asyncio.Queue[tuple[int, str, str]] = asyncio.Queue()
            self._writer: Optional[asyncio.Task] = loop.create_task(self._write_loop())
        self._send_queue.put_nowait((msg_id, method, payload))
        del _write
        return fut

    async def _write_loop(self) -> None:
        while not self._closed:
            try:
                msg_id, method, payload = await self._send_queue.get()
            except asyncio.CancelledError:
                return
            if self._closed:
                return
            if msg_id not in self._pending:
                continue
            try:
                await self._socket.send(payload)
            except Exception as exc:
                entry = self._pending.pop(msg_id, None)
                if entry is not None:
                    if entry[3] is not None:
                        entry[3].cancel()
                    if not entry[0].done():
                        entry[0].set_exception(CdpError(f"{method} could not be sent: {exc}"))
                self._shutdown("浏览器连接出错")
                return

    async def _read_loop(self) -> None:
        reason = "浏览器连接已断开"
        try:
            async for raw in self._socket:
                self.handle_raw(raw)
        except asyncio.CancelledError:
            return
        except Exception:
            reason = "浏览器连接出错"
        finally:
            self._shutdown(reason)

    def handle_raw(self, raw: Any) -> None:
        """Process one incoming JSON frame (public for unit tests)."""
        try:
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            message = json.loads(text)
        except (TypeError, ValueError):
            return
        if not isinstance(message, dict):
            return
        msg_id = message.get("id")
        if msg_id is not None and msg_id in self._pending:
            fut, method, _sid, timer = self._pending.pop(msg_id)
            if timer is not None:
                timer.cancel()
            if fut.done():
                return
            error = message.get("error")
            if isinstance(error, dict):
                detail = error.get("message") or "protocol error"
                fut.set_exception(CdpError(f"{method}: {detail}", error.get("code")))
            else:
                fut.set_result(message.get("result") or {})
            return
        method = message.get("method")
        if method:
            params = message.get("params") or {}
            session_id = message.get("sessionId")
            for listener in list(self._events):
                try:
                    listener(method, params, session_id)
                except Exception:
                    # A listener fault must not break protocol delivery.
                    pass

    def fail_session(self, session_id: Optional[str], reason: str = "目标已分离") -> None:
        """Reject pending commands tied to a detached or closed target session."""
        if session_id is None:
            return
        for msg_id in [key for key, value in self._pending.items() if value[2] == session_id]:
            fut, method, _sid, timer = self._pending.pop(msg_id)
            if timer is not None:
                timer.cancel()
            if not fut.done():
                fut.set_exception(CdpError(f"{method}: {reason}"))

    def on_event(self, listener: Callable[[str, dict[str, Any], Optional[str]], Any]) -> Callable[[], None]:
        self._events.append(listener)

        def off() -> None:
            try:
                self._events.remove(listener)
            except ValueError:
                pass

        return off

    def on_close(self, listener: Callable[[str], Any]) -> Callable[[], None]:
        if self._closed:
            try:
                listener("浏览器连接已关闭")
            except Exception:
                pass
            return lambda: None
        self._close_listeners.append(listener)

        def off() -> None:
            try:
                self._close_listeners.remove(listener)
            except ValueError:
                pass

        return off

    def once(
        self,
        method: str,
        predicate: Optional[Callable[[dict[str, Any], Optional[str]], bool]] = None,
        timeout_ms: float = 20000,
    ) -> asyncio.Future:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        if self._closed:
            fut.set_exception(CdpError(f"{method}: 浏览器连接已断开"))
            return fut
        check = predicate or (lambda _params, _sid: True)
        waiter: dict[str, Any] = {"method": method, "future": fut, "off": None, "timer": None}

        def listener(name: str, params: dict[str, Any], session_id: Optional[str]) -> None:
            if name != method:
                return
            try:
                if not check(params, session_id):
                    return
            except Exception:
                return
            if waiter["timer"] is not None:
                waiter["timer"].cancel()
            try:
                self._waiters.remove(waiter)
            except ValueError:
                pass
            if waiter["off"] is not None:
                waiter["off"]()
            if not fut.done():
                fut.set_result(params)

        def on_timeout() -> None:
            try:
                self._waiters.remove(waiter)
            except ValueError:
                pass
            if waiter["off"] is not None:
                waiter["off"]()
            if not fut.done():
                fut.set_exception(CdpError(f"{method} did not arrive within {int(timeout_ms)}ms"))

        waiter["off"] = self.on_event(listener)
        waiter["timer"] = loop.call_later(max(0.01, timeout_ms / 1000.0), on_timeout)
        self._waiters.append(waiter)
        return fut

    def close(self) -> None:
        if self._closed:
            return
        self._shutdown("浏览器连接已关闭")
        writer = getattr(self, "_writer", None)
        if writer is not None and not writer.done():
            writer.cancel()
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
        close_fn = getattr(self._socket, "close", None)
        if close_fn is not None:
            try:
                result = close_fn()
                if asyncio.iscoroutine(result):
                    self._loop.create_task(_swallow(result))
            except Exception:
                pass

    def _shutdown(self, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        self._fail_all(reason)
        listeners = list(self._close_listeners)
        self._close_listeners.clear()
        for listener in listeners:
            try:
                listener(reason)
            except Exception:
                pass

    def _fail_all(self, reason: str) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut, method, _sid, timer in pending:
            if timer is not None:
                timer.cancel()
            if not fut.done():
                fut.set_exception(CdpError(f"{method}: {reason}"))
        waiters = list(self._waiters)
        self._waiters.clear()
        for waiter in waiters:
            if waiter["timer"] is not None:
                waiter["timer"].cancel()
            if waiter["off"] is not None:
                waiter["off"]()
            fut = waiter["future"]
            if not fut.done():
                fut.set_exception(CdpError(f"{waiter['method']}: {reason}"))


async def _swallow(coro) -> None:
    try:
        await coro
    except Exception:
        pass


@dataclass
class BrowserProcess:
    """Handle for a spawned or adopted Chromium process."""

    endpoint: str
    process: Any = None
    adopted: bool = False
    virtual: bool = False
    log_fn: Callable[[], str] = lambda: ""
    stop_fn: Optional[Callable[[bool], Any]] = None

    def log(self) -> str:
        return self.log_fn()

    @property
    def pid(self) -> Optional[int]:
        return getattr(self.process, "pid", None) if self.process is not None else None

    async def stop(self, graceful: bool = False) -> None:
        if self.stop_fn is not None:
            result = self.stop_fn(graceful)
            if asyncio.iscoroutine(result):
                await result

    def terminate_sync(self) -> None:
        """Best-effort synchronous termination used by ``atexit``."""
        proc = self.process
        if self.adopted or proc is None or proc.returncode is not None:
            return
        _signal_process(proc, self.virtual, signal.SIGTERM)


def _signal_process(proc: Any, virtual: bool, sig: int) -> None:
    pid = getattr(proc, "pid", None)
    if not pid or getattr(proc, "returncode", None) is not None:
        return
    try:
        if virtual and os.name != "nt" and hasattr(os, "killpg"):
            os.killpg(pid, sig)
        elif sig == getattr(signal, "SIGKILL", signal.SIGTERM):
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass
    except ProcessLookupError:
        pass


_SANDBOX_UNAVAILABLE_RE = re.compile(
    r"No usable sandbox|Failed to move to new namespace|SUID sandbox helper binary was found, but is not configured correctly"
)


def virtual_screen(scale: float = 1.0) -> str:
    """Match the Xvfb display dimensions to explicit fractional or integer scale factors."""
    ratio = float(scale) if isinstance(scale, (int, float)) and 0.5 <= float(scale) <= 5.0 else 1.0
    return f"{round(1920 * ratio)}x{round(1080 * ratio)}x24"


async def launch_chromium(
    *,
    executable_path: str,
    args: Sequence[str] = (),
    env: Optional[Mapping[str, str]] = None,
    timeout_ms: float = 30000,
    headed: bool = False,
    virtual: bool = False,
    virtual_scale: float = 1.0,
    read_endpoint: Optional[Callable[[], Optional[str]]] = None,
) -> BrowserProcess:
    """Start Chromium with DevTools enabled and wait for its WebSocket URL."""
    if virtual:
        command = "/usr/bin/xvfb-run"
        argv = ["--auto-servernum", f"--server-args=-screen 0 {virtual_screen(virtual_scale)}", executable_path, *args]
    else:
        command = executable_path
        argv = list(args)

    merged_env = dict(os.environ)
    if env:
        merged_env.update({str(k): str(v) for k, v in env.items() if v is not None})

    spawn_kwargs: dict[str, Any] = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": merged_env,
    }
    if virtual and os.name != "nt":
        spawn_kwargs["start_new_session"] = True
    if sys.platform == "win32" and not headed:
        spawn_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    previous = read_endpoint() if read_endpoint is not None else None
    try:
        proc = await asyncio.create_subprocess_exec(command, *argv, **spawn_kwargs)
    except FileNotFoundError as exc:
        if virtual:
            raise CdpError("找不到 /usr/bin/xvfb-run。请安装 xvfb 和 xauth，或将 displayMode 改为 headless。") from exc
        raise CdpError(f"无法启动浏览器进程 {executable_path}：{exc}") from exc
    except OSError as exc:
        raise CdpError(f"无法启动浏览器进程 {executable_path}：{exc}") from exc

    log_buf = ""
    endpoint = ""

    async def pump(stream: Optional[asyncio.StreamReader]) -> None:
        nonlocal log_buf, endpoint
        if stream is None:
            return
        try:
            while True:
                chunk = await stream.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                log_buf += text
                if len(log_buf) > 20000:
                    log_buf = log_buf[-20000:]
                if not endpoint:
                    match = _WS_RE.search(log_buf)
                    if match:
                        endpoint = match.group(1)
        except asyncio.CancelledError:
            return
        except Exception:
            return

    pumps = [asyncio.create_task(pump(proc.stdout)), asyncio.create_task(pump(proc.stderr))]

    async def stop(graceful: bool = False) -> None:
        if graceful:
            for _ in range(20):
                if proc.returncode is not None:
                    break
                await sleep(50)
        if proc.returncode is None:
            _signal_process(proc, virtual, signal.SIGTERM)
            for _ in range(30):
                if proc.returncode is not None:
                    break
                await sleep(100)
        if proc.returncode is None:
            _signal_process(proc, virtual, getattr(signal, "SIGKILL", signal.SIGTERM))
            for _ in range(20):
                if proc.returncode is not None:
                    break
                await sleep(50)
        for task in pumps:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)

    started = time.monotonic()
    deadline = started + max(0.05, timeout_ms / 1000.0)
    while not endpoint and time.monotonic() < deadline:
        if proc.returncode is not None:
            await asyncio.gather(*pumps, return_exceptions=True)
            unavailable = bool(_SANDBOX_UNAVAILABLE_RE.search(log_buf))
            raise CdpError(
                f"browser exited before it became ready (code {proc.returncode}): {_summarize(log_buf)}",
                reason="sandbox-unavailable" if unavailable else None,
            )
        if read_endpoint is not None:
            published = read_endpoint()
            if published and published != previous:
                endpoint = published
                break
        await sleep(25 if (time.monotonic() - started) < 1.5 else 100)

    if not endpoint:
        await stop(graceful=False)
        raise CdpError(
            f"browser did not expose a DevTools endpoint within {int(timeout_ms)}ms: {_summarize(log_buf)}"
        )

    return BrowserProcess(
        endpoint=endpoint,
        process=proc,
        adopted=False,
        virtual=virtual,
        log_fn=lambda: log_buf,
        stop_fn=stop,
    )


__all__ = ["BrowserProcess", "CdpClient", "CdpError", "launch_chromium", "sleep", "virtual_screen"]
