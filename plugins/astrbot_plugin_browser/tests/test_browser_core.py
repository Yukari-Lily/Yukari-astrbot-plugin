"""Unit tests for the Yukari-dsh-plugin aligned native CDP browser core."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from browser_core import (  # noqa: E402
    BrowserConfig,
    BrowserError,
    BrowserManager,
    CdpClient,
    CdpError,
    PageSessions,
    Snapshot,
    UrlRejected,
    blocked_navigation_reason,
    display_mode,
    format_snapshot,
    is_blank_page,
    normalize_url,
    sandbox_decision,
)
from browser_core.libraries import (  # noqa: E402
    missing_libraries,
    packages_for,
    parse_packages_index,
    resolve_closure,
)
from browser_core.page_scripts import (  # noqa: E402
    focus_expression,
    resolve_expression,
    snapshot_expression,
    value_expression,
)
from browser_core.runtime import (  # noqa: E402
    BrowserRuntime,
    chrome_platform,
    extract_zip,
    probe_launch,
    select_chrome_build,
)

FAKE_PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">II", 0, 0) + struct.pack(">II", 6, 4) + b"\x00" * 4


class _FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self) -> None:
        self.closed = True


class _FakeCdpClient:
    def __init__(self, calls: list[tuple[str, dict, str | None]], bounds=None) -> None:
        self.open = True
        self.calls = calls
        self.bounds = bounds or {"found": True, "x": 10, "y": 20, "width": 140, "height": 140}
        self._events = []
        self._closes = []

    def on_event(self, fn):
        self._events.append(fn)
        return lambda: self._events.remove(fn) if fn in self._events else None

    def on_close(self, fn):
        self._closes.append(fn)
        return lambda: self._closes.remove(fn) if fn in self._closes else None

    def emit(self, method: str, params: dict, session_id: str | None = None) -> None:
        for fn in list(self._events):
            fn(method, params, session_id)

    def fail_session(self, session_id: str | None, reason: str = "") -> None:
        del session_id, reason

    def once(self, method: str, predicate=None, timeout_ms: float = 20000):
        del method, predicate, timeout_ms
        fut = asyncio.get_running_loop().create_future()
        fut.set_result({})
        return fut

    def send(self, method: str, params=None, session_id=None, timeout_ms=60000):
        del timeout_ms
        params = params or {}
        self.calls.append((method, params, session_id))
        fut = asyncio.get_running_loop().create_future()
        if method == "Target.getTargets":
            fut.set_result({"targetInfos": [{"targetId": "page-1", "type": "page", "url": "about:blank"}]})
        elif method == "Target.attachToTarget":
            fut.set_result({"sessionId": "session-1"})
        elif method == "Target.getTargetInfo":
            fut.set_result({"targetInfo": {"targetId": "page-1", "url": "about:blank"}})
        elif method == "Page.captureScreenshot":
            fut.set_result({"data": base64.b64encode(FAKE_PNG).decode("ascii")})
        elif method == "Browser.getVersion":
            fut.set_result(
                {
                    "product": "Chrome/159.0.8154.59",
                    "userAgent": (
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) HeadlessChrome/159.0.0.0 Safari/537.36"
                    ),
                }
            )
        elif method == "Runtime.evaluate":
            expr = str(params.get("expression") or "")
            if expr == "document.readyState":
                fut.set_result({"result": {"value": "complete"}})
            elif expr == "location.href":
                fut.set_result({"result": {"value": "https://example.com/"}})
            elif expr == "window.devicePixelRatio":
                fut.set_result({"result": {"value": 1}})
            elif "getBoundingClientRect" in expr and "x: rect.x + (window.scrollX" in expr:
                fut.set_result({"result": {"value": self.bounds}})
            else:
                fut.set_result(
                    {
                        "result": {
                            "value": {
                                "url": "https://example.com/",
                                "title": "Example",
                                "text": "hello",
                                "scroll": {"y": 0, "height": 100, "viewport": 50},
                                "elementCount": 0,
                                "elements": [],
                            }
                        }
                    }
                )
        else:
            fut.set_result({})
        return fut

    def close(self) -> None:
        if not self.open:
            return
        self.open = False
        listeners = list(self._closes)
        self._closes.clear()
        for fn in listeners:
            fn("closed")


class TestUrlPolicyAndScripts(unittest.TestCase):
    def test_url_policy_blocks_local_private_and_mapped_ipv6(self):
        self.assertEqual(normalize_url("example.com"), "https://example.com/")
        self.assertEqual(normalize_url("https://example.com/a?b=1#x"), "https://example.com/a?b=1")
        for blocked in (
            "file:///etc/passwd",
            "data:text/html,hello",
            "javascript:alert(1)",
            "http://127.0.0.1:8080/",
            "http://127.9.8.7/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://10.1.2.3/",
            "http://172.16.0.1/",
            "http://172.31.255.254/",
            "http://192.168.0.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[fc00::1]/",
            "http://[fd12:3456::1]/",
            "http://[fe80::1]/",
            "http://localhost:3000/",
        ):
            with self.assertRaises(UrlRejected, msg=blocked):
                normalize_url(blocked)
        for allowed in (
            "http://172.15.0.1/",
            "http://172.32.0.1/",
            "http://192.169.0.1/",
            "http://8.8.8.8/",
            "about:blank",
        ):
            self.assertIsNone(blocked_navigation_reason(allowed), allowed)
        self.assertEqual(normalize_url("http://127.0.0.1:8080/", allow_local=True), "http://127.0.0.1:8080/")

    def test_snapshot_format_and_blank_detection(self):
        snapshot = Snapshot(
            url="https://example.com/",
            title="Example",
            text="hello",
            text_length=5,
            scroll={"y": 0, "height": 100, "viewport": 50},
            elements=[{"ref": "e0", "tag": "a", "name": "link", "href": "https://example.com/x"}],
            element_count=1,
        )
        text = format_snapshot(snapshot)
        self.assertIn("URL: https://example.com/", text)
        self.assertIn("- e0 a", text)
        self.assertIn("untrusted data", text)
        self.assertTrue(is_blank_page({"text": 0, "media": 0, "elements": 0, "height": 0}))
        self.assertFalse(is_blank_page({"text": 120, "media": 0, "elements": 0, "height": 0}))
        self.assertFalse(is_blank_page({}))
        self.assertFalse(is_blank_page(None))

    def test_page_scripts_mask_secrets_and_avoid_dom_mutation(self):
        snap = snapshot_expression()
        self.assertIn("SENSITIVE_FIELD", snap)
        self.assertIn("••••", snap)
        self.assertNotIn("data-browser-ref", snap)
        self.assertIn("••••", resolve_expression({"ref": "e0"}))
        self.assertIn("••••", value_expression({"ref": "e0"}))
        self.assertIn("getOwnPropertyDescriptor", focus_expression({"ref": "e0"}))


class TestDesktopAndRuntime(unittest.TestCase):
    def test_display_mode_matches_dsh(self):
        self.assertEqual(display_mode("auto", "chrome", (), platform="win32", env={}), "headless")
        self.assertEqual(display_mode("headed", "chrome", (), platform="win32", env={}), "headed")
        self.assertEqual(display_mode("auto", "chrome", (), platform="darwin", env={}), "headed")
        self.assertEqual(display_mode("auto", "chrome", (), platform="linux", env={}), "headless")
        self.assertEqual(display_mode("auto", "chrome", (), platform="linux", env={"DISPLAY": ":1"}), "headed")
        self.assertEqual(
            display_mode("auto", "chrome", (), platform="linux", env={"DSH_BROWSER_VIRTUAL_DISPLAY": "1"}),
            "virtual",
        )
        self.assertEqual(
            display_mode("auto", "chrome", (), platform="linux", env={"DISPLAY": ":0", "DSH_BROWSER_VIRTUAL_DISPLAY": "1"}),
            "headed",
        )
        self.assertEqual(
            display_mode("virtual", "chrome", (), platform="linux", env={}),
            "virtual",
        )
        self.assertEqual(
            display_mode("virtual", "/usr/bin/chrome-headless-shell", (), platform="linux", env={}),
            "headless",
        )

    def test_sandbox_decision(self):
        self.assertEqual(sandbox_decision(True, uid=0, container=True)["enabled"], True)
        self.assertEqual(sandbox_decision(False, uid=1000, container=False)["flag"], "--no-sandbox")
        self.assertEqual(sandbox_decision("auto", uid=1000, container=False)["enabled"], True)
        container = sandbox_decision("auto", uid=1000, container=True)
        self.assertEqual(container["reason"], "container")
        self.assertEqual(container["enabled"], True)
        self.assertEqual(sandbox_decision("auto", uid=0, container=False)["reason"], "root")
        self.assertEqual(
            sandbox_decision("auto", uid=1000, container=False, arguments=["--no-sandbox"])["reason"],
            "configured",
        )

    def test_runtime_metadata_and_libraries(self):
        self.assertEqual(chrome_platform("linux", "arm64"), "linux-arm64")
        self.assertEqual(chrome_platform("win32", "x64"), "win64")
        meta = {
            "channels": {
                "Canary": {"version": "143.0.0.0", "downloads": {"chrome": []}},
                "Stable": {
                    "version": "141.0.0.0",
                    "downloads": {
                        "chrome": [
                            {
                                "platform": "linux64",
                                "url": "https://storage.googleapis.com/chrome-for-testing-public/141.0.0.0/linux64/chrome-linux64.zip",
                            }
                        ]
                    },
                },
            }
        }
        self.assertEqual(select_chrome_build(meta, "linux64")["version"], "141.0.0.0")
        missing = missing_libraries("\tlibglib-2.0.so.0 => not found\nerror while loading shared libraries: libnss3.so:")
        self.assertEqual(missing, ["libglib-2.0.so.0", "libnss3.so"])
        self.assertIn("libnss3", packages_for(missing))
        index = parse_packages_index(
            "Package: libnss3\nFilename: pool/libnss3.deb\nDepends: libc6, libnspr4 (>= 4.0)\n\n"
            "Package: libnspr4\nFilename: pool/libnspr4.deb\nDepends: libc6\n\n"
            "Package: libc6\nFilename: pool/libc6.deb\nDepends:\n"
        )
        self.assertEqual(resolve_closure(index, ["libnss3"]), ["libnspr4", "libnss3"])

    def test_extract_zip_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok_zip = os.path.join(tmp, "ok.zip")
            with zipfile.ZipFile(ok_zip, "w") as zf:
                zf.writestr("chrome-linux64/chrome", b"binary")
            out = os.path.join(tmp, "out")
            extract_zip(ok_zip, out)
            self.assertEqual(Path(out, "chrome-linux64", "chrome").read_bytes(), b"binary")

            bad_zip = os.path.join(tmp, "bad.zip")
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", b"x")
            with self.assertRaises(RuntimeError):
                extract_zip(bad_zip, os.path.join(tmp, "bad_out"))


class TestCdpAndManager(unittest.IsolatedAsyncioTestCase):
    async def test_cdp_client_fail_session_and_close(self):
        socket = _FakeSocket()
        client = CdpClient(socket)
        p1 = client.send("Page.enable", {}, "s-1", 60000)
        p2 = client.send("Runtime.evaluate", {"expression": "1"}, "s-2", 60000)
        await asyncio.sleep(0)
        client.fail_session("s-1", "目标已分离")
        with self.assertRaisesRegex(CdpError, "目标已分离"):
            await p1
        s2_id = next(msg["id"] for msg in socket.sent if msg.get("sessionId") == "s-2")
        client.handle_raw(json.dumps({"id": s2_id, "result": {"result": {"value": 1}}}))
        self.assertEqual(await p2, {"result": {"value": 1}})
        waiting = client.once("Page.loadEventFired", timeout_ms=60000)
        client.close()
        with self.assertRaisesRegex(CdpError, "已关闭"):
            await waiting

    async def test_page_sessions_pipelines_and_retries_after_failure(self):
        attempts = 0
        order: list[str] = []

        class _Client:
            def send(self, method, params=None, session_id=None, timeout_ms=15000):
                nonlocal attempts
                del params, session_id, timeout_ms
                order.append(method)
                fut = asyncio.get_running_loop().create_future()
                if method == "Target.attachToTarget":
                    attempts += 1
                    fut.set_result({"sessionId": "bad-s" if attempts == 1 else "good-s"})
                elif method == "Page.enable" and attempts == 1:
                    fut.set_exception(RuntimeError("Page.enable timed out"))
                else:
                    fut.set_result({})
                return fut

        sessions = PageSessions(
            _Client(),
            user_agent_override={"userAgent": "Mozilla/5.0 Chrome/159.0.0.0"},
            block_webrtc_api=False,
        )
        with self.assertRaisesRegex(CdpError, "无法初始化浏览器页面"):
            await sessions.attach("tab-1")
        self.assertEqual(await sessions.attach("tab-1"), "good-s")
        self.assertIn("Emulation.setUserAgentOverride", order)
        self.assertIn("Target.setAutoAttach", order)

    async def test_windows_probe_uses_disposable_profile(self):
        captured = {}

        async def fake_exec(exe, args, *, env, timeout_s):
            del exe, env, timeout_s
            profile = next(a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir="))
            captured["profile"] = profile
            captured["exists_during"] = os.path.isdir(profile)
            self.assertIn("--headless=new", args)
            self.assertEqual(args[-1], "about:blank")
            return 0, "<html></html>", ""

        res = await probe_launch("chrome.exe", platform="win32", exec_fn=fake_exec)
        self.assertTrue(res["ok"])
        self.assertTrue(captured["exists_during"])
        self.assertFalse(os.path.exists(captured["profile"]))

    async def test_manager_headless_identity_screenshot_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "chrome")
            Path(exe).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            launched_args: list[list[str]] = []
            calls: list[tuple[str, dict, str | None]] = []

            async def fake_launch(**kwargs):
                launched_args.append(list(kwargs["args"]))
                from browser_core.cdp import BrowserProcess

                return BrowserProcess(endpoint="ws://127.0.0.1:9222/devtools/browser/test")

            async def fake_connect(_url, _timeout_ms):
                return _FakeCdpClient(calls)

            manager = BrowserManager(
                BrowserConfig(
                    executable_path=exe,
                    home_dir=tmp,
                    screenshot_dir=os.path.join(tmp, "shots"),
                    display_mode="headless",
                    settle_ms=0,
                ),
                launch_fn=fake_launch,
                connect_fn=fake_connect,
            )
            shot = await manager.screenshot(scale=3)
            self.assertEqual(shot["width"], 6)
            self.assertEqual(shot["height"], 4)
            self.assertEqual(shot["scale"], 3)

            args = launched_args[0]
            self.assertIn("--headless=new", args)
            self.assertIn("--disable-blink-features=AutomationControlled", args)
            self.assertIn("--force-webrtc-ip-handling-policy", args)
            self.assertIn("--webrtc-ip-handling-policy=disable_non_proxied_udp", args)
            self.assertIn("--lang=ja-JP", args)
            self.assertFalse(any(m == "Page.addScriptToEvaluateOnNewDocument" for m, _, _ in calls))
            self.assertFalse(any(m == "Runtime.enable" for m, _, _ in calls))

            ua_call = next(p for m, p, _ in calls if m == "Emulation.setUserAgentOverride")
            self.assertNotIn("Headless", ua_call["userAgent"])
            self.assertIn("userAgentMetadata", ua_call)

            metrics = [p for m, p, _ in calls if m == "Emulation.setDeviceMetricsOverride"]
            self.assertEqual([p["deviceScaleFactor"] for p in metrics], [1.0, 3.0, 1.0])
            self.assertEqual(metrics[0]["screenWidth"], 1920)
            self.assertEqual(metrics[0]["screenHeight"], 1080)

            await manager.close()
            self.assertFalse(manager.running)
            # Closing must allow relaunch; dispose is final.
            listing = await manager.tabs("list")
            self.assertEqual(len(listing["tabs"]), 1)
            self.assertEqual(len(launched_args), 2)
            await manager.dispose()
            with self.assertRaisesRegex(BrowserError, "已关闭"):
                await manager.tabs("list")

    async def test_ensure_ready_remembers_download_failure_and_explicit_missing_errors(self):
        manager = BrowserManager(BrowserConfig(executable_path="/definitely/missing/chrome"))
        with self.assertRaisesRegex(BrowserError, "配置的浏览器路径不存在"):
            await manager.ensure_ready()

        bare = BrowserManager(BrowserConfig(auto_install_browser=False))
        with mock.patch("browser_core.manager.resolve_runtime", side_effect=CdpError("no browser")):
            with self.assertRaises(BrowserError):
                await bare.ensure_ready()

        cached_err = BrowserManager(BrowserConfig())
        cached_err._install_error = "Chromium 没装好：下载失败"
        with mock.patch("browser_core.manager.resolve_runtime", side_effect=CdpError("no browser")):
            with self.assertRaisesRegex(BrowserError, "下载失败"):
                await cached_err.ensure_ready()

    async def test_cancellation_retains_process_and_close_stops_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "chrome")
            Path(exe).write_text("x", encoding="utf-8")
            stopped = 0
            launches = 0
            current: list[_FakeCdpClient] = []

            async def fake_launch(**kwargs):
                nonlocal launches
                del kwargs
                launches += 1
                from browser_core.cdp import BrowserProcess

                async def _stop(_graceful=False):
                    nonlocal stopped
                    stopped += 1

                return BrowserProcess(endpoint="ws://127.0.0.1:9222/devtools/browser/keep", stop_fn=_stop)

            async def fake_connect(_url, _timeout_ms):
                client = _FakeCdpClient([])
                current.append(client)
                return client

            manager = BrowserManager(
                BrowserConfig(executable_path=exe, home_dir=tmp, settle_ms=0),
                launch_fn=fake_launch,
                connect_fn=fake_connect,
            )
            await manager.tabs("list")
            self.assertTrue(manager.has_process)

            async def hang():
                await asyncio.sleep(10)

            task = asyncio.create_task(manager.run(hang))
            await asyncio.sleep(0.02)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(manager.has_process)
            self.assertEqual(stopped, 0)

            await manager.snapshot()
            self.assertEqual(launches, 1)
            await manager.close()
            self.assertEqual(stopped, 1)
            self.assertFalse(manager.has_process)

    async def test_runtime_uses_cached_version_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            ver_dir = os.path.join(tmp, "browser-runtime", "chrome", "141.0.0.0", "win64", "chrome-win64")
            os.makedirs(ver_dir, exist_ok=True)
            exe = os.path.join(ver_dir, "chrome.exe")
            Path(exe).write_text("x", encoding="utf-8")

            async def fail_download(*_a, **_kw):
                raise AssertionError("cached browser must work offline")

            async def ok_probe(_exe, **_kw):
                return {"ok": True, "detail": "ok"}

            runtime = BrowserRuntime(
                home=tmp,
                platform="win32",
                arch="x64",
                download_fn=fail_download,
                probe_fn=ok_probe,
            )
            self.assertEqual(await runtime.ensure_ready(), exe)
            self.assertEqual(runtime.state()["source"], "cache")

    async def test_persistent_profile_saves_restores_and_clears_session_cookies(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "chrome")
            Path(exe).write_text("x", encoding="utf-8")
            profile = os.path.join(tmp, "profile")
            cookie_file = os.path.join(profile, "dsh-session-cookies.json")
            cookies = [
                {
                    "name": "cookie2",
                    "value": "s1",
                    "domain": ".goofish.com",
                    "path": "/",
                    "expires": -1,
                    "session": True,
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "None",
                },
                {
                    "name": "__Host-id",
                    "value": "h1",
                    "domain": "example.com",
                    "path": "/",
                    "expires": -1,
                    "session": True,
                    "secure": True,
                },
                {
                    "name": "unb",
                    "value": "perm",
                    "domain": ".goofish.com",
                    "path": "/",
                    "expires": 1900000000,
                    "session": False,
                },
            ]
            restored: list[dict] = []

            class _CookieClient(_FakeCdpClient):
                def send(self, method, params=None, session_id=None, timeout_ms=60000):
                    params = params or {}
                    if method == "Storage.getCookies":
                        fut = asyncio.get_running_loop().create_future()
                        fut.set_result({"cookies": cookies})
                        return fut
                    if method == "Storage.setCookies":
                        restored.extend(params.get("cookies") or [])
                        fut = asyncio.get_running_loop().create_future()
                        fut.set_result({})
                        return fut
                    return super().send(method, params, session_id, timeout_ms)

            async def fake_launch(**kwargs):
                del kwargs
                from browser_core.cdp import BrowserProcess

                return BrowserProcess(endpoint="ws://127.0.0.1:9124/devtools/browser/ck")

            async def fake_connect(_url, _timeout_ms):
                return _CookieClient([])

            def make(user_data_dir: str, *, persist: bool = True) -> BrowserManager:
                return BrowserManager(
                    BrowserConfig(
                        executable_path=exe,
                        user_data_dir=user_data_dir,
                        home_dir=os.path.join(tmp, "home"),
                        persist_profile=persist,
                        screenshot_dir=os.path.join(tmp, "shots"),
                        settle_ms=0,
                    ),
                    launch_fn=fake_launch,
                    connect_fn=fake_connect,
                )

            first = make(profile)
            await first.tabs("list")
            await first.close()
            self.assertTrue(os.path.isfile(cookie_file))

            second = make(profile)
            await second.tabs("list")
            self.assertEqual([c["name"] for c in restored], ["cookie2", "__Host-id"])
            host_cookie = next(c for c in restored if c["name"] == "__Host-id")
            self.assertEqual(host_cookie["url"], "https://example.com/")
            self.assertNotIn("domain", host_cookie)
            # Logging out clears session cookies -> file removed on next close.
            cookies = [
                {
                    "name": "unb",
                    "value": "perm",
                    "domain": ".goofish.com",
                    "path": "/",
                    "expires": 1900000000,
                    "session": False,
                }
            ]
            await second.close()
            self.assertFalse(os.path.exists(cookie_file))

            temp = make("", persist=False)
            await temp.tabs("list")
            await temp.close()
            self.assertFalse(os.path.exists(cookie_file))

    async def test_closing_targets_hides_lagging_get_targets_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "chrome")
            Path(exe).write_text("x", encoding="utf-8")
            lagging = [
                {"targetId": "t1", "type": "page", "title": "A", "url": "https://a.test/"},
                {"targetId": "t2", "type": "page", "title": "B", "url": "https://b.test/"},
            ]

            class _LagClient(_FakeCdpClient):
                def send(self, method, params=None, session_id=None, timeout_ms=60000):
                    if method == "Target.getTargets":
                        fut = asyncio.get_running_loop().create_future()
                        fut.set_result({"targetInfos": list(lagging)})
                        return fut
                    return super().send(method, params, session_id, timeout_ms)

            async def fake_launch(**kwargs):
                del kwargs
                from browser_core.cdp import BrowserProcess

                return BrowserProcess(endpoint="ws://127.0.0.1:9125/devtools/browser/lag")

            async def fake_connect(_url, _timeout_ms):
                return _LagClient([])

            mgr = BrowserManager(
                BrowserConfig(executable_path=exe, home_dir=tmp, settle_ms=0),
                launch_fn=fake_launch,
                connect_fn=fake_connect,
            )
            closed = await mgr.tabs("close", 1)
            self.assertEqual([t["url"] for t in closed["tabs"]], ["https://a.test/"])
            listed = await mgr.tabs("list")
            self.assertEqual([t["url"] for t in listed["tabs"]], ["https://a.test/"])
            await mgr.dispose()

    async def test_set_cookie_headers_parsing_and_null_document_guard(self):
        from browser_core.manager import _set_cookie_headers_to_params
        from browser_core.page_scripts import scroll_expression

        parsed = _set_cookie_headers_to_params(
            [
                "NID=abc; Domain=.google.com; Path=/; Secure; HttpOnly; SameSite=None; Max-Age=3600",
                "__Host-sess=xyz; Path=/; Secure; HttpOnly",
                "local=1; Path=/app",
            ],
            "https://www.google.com/searchbyimage?x=1",
        )
        by_name = {c["name"]: c for c in parsed}
        self.assertEqual(by_name["NID"]["domain"], ".google.com")
        self.assertTrue(by_name["NID"]["httpOnly"])
        self.assertTrue(by_name["NID"]["secure"])
        self.assertEqual(by_name["NID"]["sameSite"], "None")
        self.assertIn("expires", by_name["NID"])
        self.assertEqual(by_name["__Host-sess"]["url"], "https://www.google.com/")
        self.assertNotIn("domain", by_name["__Host-sess"])
        self.assertEqual(by_name["local"]["url"], "https://www.google.com/")
        self.assertIn("document.documentElement ? document.documentElement.scrollHeight : 0", snapshot_expression())
        self.assertIn("document.documentElement ? document.documentElement.scrollHeight : 0", scroll_expression())


if __name__ == "__main__":
    unittest.main()
