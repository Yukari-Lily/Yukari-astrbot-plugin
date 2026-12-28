"""Tests for v0.9.6/v0.9.7 browser improvements: human.py, virtual_screen, sandbox fallback, cookies, click/scroll."""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from browser_core.cdp import BrowserProcess, CdpError, virtual_screen  # noqa: E402
from browser_core.desktop import launch_with_sandbox  # noqa: E402
from browser_core.human import click_dwell, pointer_path, wheel_steps  # noqa: E402
from browser_core.manager import BrowserConfig, BrowserManager, SESSION_COOKIES_FILE, SESSION_COOKIES_MAX_AGE_MS  # noqa: E402
from browser_core.page_scripts import resolve_expression  # noqa: E402


def _seq_rng(values):
    it = iter(values)

    def rng():
        return next(it, 0.5)

    return rng


class TestHumanInput(unittest.TestCase):
    def test_pointer_path_ends_on_target_and_stays_in_bounds(self):
        pts = pointer_path({"x": 10, "y": 20}, {"x": 600, "y": 400}, {"width": 1280, "height": 900}, _seq_rng([0.3] * 100))
        self.assertGreaterEqual(len(pts), 14)
        self.assertEqual(pts[-1]["x"], 600.0)
        self.assertEqual(pts[-1]["y"], 400.0)
        for pt in pts:
            self.assertGreaterEqual(pt["x"], 0.0)
            self.assertLessEqual(pt["x"], 1279.0)
            self.assertGreaterEqual(pt["y"], 0.0)
            self.assertLessEqual(pt["y"], 899.0)
            self.assertGreaterEqual(pt["delay"], 0)

    def test_pointer_path_micro_moves_for_tiny_distance(self):
        pts = pointer_path({"x": 50, "y": 50}, {"x": 50.5, "y": 50.5}, {"width": 800, "height": 600}, _seq_rng([0.4] * 20))
        self.assertGreaterEqual(len(pts), 2)
        self.assertLessEqual(len(pts), 6)
        self.assertEqual((pts[-1]["x"], pts[-1]["y"]), (50.5, 50.5))

    def test_click_dwell_ranges(self):
        low = click_dwell(lambda: 0.0)
        high = click_dwell(lambda: 1.0)
        self.assertEqual(low, {"beforePress": 60, "hold": 55})
        self.assertEqual(high, {"beforePress": 140, "hold": 120})

    def test_wheel_steps_preserve_exact_total(self):
        steps = wheel_steps(0, 720, _seq_rng([0.2, 0.8, 0.5, 0.1, 0.9, 0.4] * 4))
        self.assertGreaterEqual(len(steps), 3)
        self.assertLessEqual(len(steps), 6)
        self.assertEqual(sum(s["deltaY"] for s in steps), 720)
        self.assertEqual(sum(s["deltaX"] for s in steps), 0)
        self.assertEqual(wheel_steps(0, 0), [])


class TestSandboxAndDisplay(unittest.TestCase):
    def test_virtual_screen_scales(self):
        self.assertEqual(virtual_screen(1), "1920x1080x24")
        self.assertEqual(virtual_screen(1.5), "2880x1620x24")
        self.assertEqual(virtual_screen(2), "3840x2160x24")
        self.assertEqual(virtual_screen(99), "1920x1080x24")

    def test_resolve_expression_returns_handle_check(self):
        expr = resolve_expression({"selector": "#submit"})
        self.assertIn("elementFromPoint", expr)
        self.assertIn("isConnected", expr)
        self.assertIn("check()", expr)


class TestAsyncV097(unittest.IsolatedAsyncioTestCase):
    async def test_launch_with_sandbox_retries_only_on_sandbox_unavailable(self):
        calls: list[list[str]] = []

        async def fake_launch(**kwargs):
            calls.append(list(kwargs["args"]))
            if len(calls) == 1:
                raise CdpError("No usable sandbox", reason="sandbox-unavailable")
            return BrowserProcess(endpoint="ws://127.0.0.1:9999/b")

        policy = {"enabled": True, "reason": "container", "flag": ""}
        proc, used = await launch_with_sandbox(fake_launch, {"args": ["--headless=new"]}, policy)
        self.assertEqual(proc.endpoint, "ws://127.0.0.1:9999/b")
        self.assertEqual(used["enabled"], False)
        self.assertNotIn("--no-sandbox", calls[0])
        self.assertIn("--no-sandbox", calls[1])

    async def test_session_cookie_snapshot_single_use_and_bisection(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "chrome")
            Path(exe).write_text("x", encoding="utf-8")
            profile = os.path.join(tmp, "profile")
            os.makedirs(profile, exist_ok=True)
            cookie_file = os.path.join(profile, SESSION_COOKIES_FILE)

            # 1) Wrong version -> discarded without replay.
            Path(cookie_file).write_text(
                json.dumps({"version": 2, "savedAt": int(time.time() * 1000), "cookies": [{"name": "a", "value": "1", "domain": ".example.com"}]}),
                encoding="utf-8",
            )
            sent: list[list[str]] = []

            class _FakeClient:
                open = True

                def on_event(self, _fn):
                    return lambda: None

                def on_close(self, _fn):
                    return lambda: None

                async def send(self, method, params=None, _sid=None, _timeout=60000):
                    if method == "Storage.setCookies":
                        batch = (params or {}).get("cookies") or []
                        names = [c["name"] for c in batch]
                        if "bad" in names:
                            raise CdpError("rejected cookie")
                        sent.append(names)
                    return {}

                def close(self):
                    self.open = False

            mgr = BrowserManager(BrowserConfig(executable_path=exe, user_data_dir=profile))
            await mgr._restore_session_cookies(_FakeClient(), profile)
            self.assertFalse(os.path.exists(cookie_file))
            self.assertEqual(sent, [])

            # 2) Expired snapshot (>14 days) -> discarded without replay.
            stale_ms = int(time.time() * 1000) - SESSION_COOKIES_MAX_AGE_MS - 60_000
            Path(cookie_file).write_text(
                json.dumps({"version": 1, "savedAt": stale_ms, "cookies": [{"name": "a", "value": "1", "domain": ".example.com"}]}),
                encoding="utf-8",
            )
            await mgr._restore_session_cookies(_FakeClient(), profile)
            self.assertFalse(os.path.exists(cookie_file))
            self.assertEqual(sent, [])

            # 3) Valid snapshot with one rejected cookie -> bisects and restores the rest, consuming file.
            Path(cookie_file).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "savedAt": int(time.time() * 1000),
                        "cookies": [
                            {"name": "ok1", "value": "1", "domain": ".example.com"},
                            {"name": "bad", "value": "x", "domain": ".example.com"},
                            {"name": "ok2", "value": "2", "domain": ".example.com"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            await mgr._restore_session_cookies(_FakeClient(), profile)
            self.assertFalse(os.path.exists(cookie_file))
            restored = {name for batch in sent for name in batch}
            self.assertEqual(restored, {"ok1", "ok2"})

    async def test_launch_args_include_swiftshader_accept_lang_and_virtual_compositing(self):
        captured: dict = {}

        class _MinimalClient:
            open = True

            def on_event(self, _fn):
                return lambda: None

            def on_close(self, _fn):
                return lambda: None

            async def send(self, method, params=None, _sid=None, _timeout=60000):
                if method == "Target.getTargets":
                    return {"targetInfos": []}
                if method == "Browser.getVersion":
                    return {"product": "Chrome/145.0.0.0"}
                return {}

            def close(self):
                self.open = False

        async def fake_launch(**kwargs):
            captured.update(kwargs)
            return BrowserProcess(endpoint="ws://127.0.0.1:9199/b")

        async def fake_connect(_url, _timeout):
            return _MinimalClient()

        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sys, "platform", "linux"):
            exe = os.path.join(tmp, "chrome")
            Path(exe).write_text("x", encoding="utf-8")
            mgr = BrowserManager(
                BrowserConfig(
                    executable_path=exe,
                    user_data_dir=os.path.join(tmp, "profile"),
                    display_mode="virtual",
                    accept_language="zh-CN,zh;q=0.9,en;q=0.8",
                    sandbox=False,
                ),
                launch_fn=fake_launch,
                connect_fn=fake_connect,
            )
            await mgr._start()
            args = captured["args"]
            self.assertIn("--enable-unsafe-swiftshader", args)
            self.assertIn("--ignore-gpu-blocklist", args)
            self.assertIn("--disable-gpu-compositing", args)
            self.assertIn("--accept-lang=zh-CN,zh,en", args)
            self.assertIn("--lang=zh-CN", args)
            self.assertEqual(captured["virtual"], True)
            self.assertEqual(captured["virtual_scale"], 1.0)
            await mgr.dispose()


if __name__ == "__main__":
    unittest.main()
