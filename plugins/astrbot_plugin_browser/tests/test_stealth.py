"""Identity (UA, Client Hints, Accept-Language) and cookie helper tests."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from browser_core.stealth import (  # noqa: E402
    DEFAULT_ACCEPT_LANGUAGE,
    GOOGLE_CONSENT_COOKIES,
    browser_language,
    build_user_agent_override,
    desktop_user_agent,
    load_cookie_file,
    normalize_accept_language,
    parse_cookie_json,
    parse_netscape_cookies,
    primary_language_tag,
)


class TestIdentityAndClientHints(unittest.TestCase):
    def test_headless_strips_token_and_builds_matching_client_hints(self):
        override = build_user_agent_override(
            {
                "product": "Chrome/159.0.8154.59",
                "userAgent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) HeadlessChrome/159.0.0.0 Safari/537.36"
                ),
            },
            "",
            headless=True,
            platform="linux",
            accept_language="zh-CN,zh;q=0.9,en;q=0.8",
        )
        self.assertIsNotNone(override)
        assert override is not None
        self.assertNotIn("Headless", override["userAgent"])
        self.assertEqual(override["acceptLanguage"], "zh-CN,zh,en")
        self.assertEqual(override["platform"], "Linux x86_64")
        meta = override["userAgentMetadata"]
        self.assertEqual(meta["platform"], "Linux")
        self.assertEqual(meta["platformVersion"], "")
        self.assertEqual(meta["architecture"], "x86")
        self.assertEqual(meta["fullVersion"], "159.0.8154.59")
        self.assertTrue(any(b["brand"] == "Google Chrome" and b["version"] == "159" for b in meta["brands"]))
        self.assertTrue(
            any(b["brand"] == "Google Chrome" and b["version"] == "159.0.8154.59" for b in meta["fullVersionList"])
        )

    def test_edge_headless_preserves_edge_brand(self):
        override = build_user_agent_override(
            {
                "product": "Edg/132.0.2957.115",
                "userAgent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) HeadlessChrome/132.0.0.0 Safari/537.36 Edg/132.0.0.0"
                ),
            },
            "",
            headless=True,
            platform="win32",
            accept_language="ja-JP,ja;q=0.9,en;q=0.8",
        )
        assert override is not None
        self.assertNotIn("Headless", override["userAgent"])
        self.assertEqual(override["acceptLanguage"], "ja-JP,ja,en")
        self.assertTrue(
            any(b["brand"] == "Microsoft Edge" and b["version"] == "132" for b in override["userAgentMetadata"]["brands"])
        )

    def test_linux_arch_follows_ua_not_host(self):
        from browser_core.stealth import ua_platform_info

        x86 = ua_platform_info("Mozilla/5.0 (X11; Linux x86_64) Chrome/140.0.0.0", "linux", "arm64")
        self.assertEqual(x86["navigatorPlatform"], "Linux x86_64")
        self.assertEqual(x86["architecture"], "x86")
        self.assertEqual(x86["platformVersion"], "")
        arm = ua_platform_info("Mozilla/5.0 (X11; Linux aarch64) Chrome/140.0.0.0", "linux", "x64")
        self.assertEqual(arm["navigatorPlatform"], "Linux aarch64")
        self.assertEqual(arm["architecture"], "arm")

    def test_headed_native_chrome_returns_none(self):
        override = build_user_agent_override(
            {
                "product": "Chrome/141.0.7390.37",
                "userAgent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"
                ),
            },
            "",
            headless=False,
            platform="linux",
        )
        self.assertIsNone(override)

    def test_non_chrome_custom_ua_minimal(self):
        self.assertEqual(
            build_user_agent_override({}, "Example/1", headless=True),
            {"userAgent": "Example/1"},
        )

    def test_accept_language_strips_q_weights_and_rejects_bad_headers(self):
        self.assertEqual(normalize_accept_language("ja-JP,ja;q=0.9,en;q=0.8"), "ja-JP,ja,en")
        self.assertEqual(normalize_accept_language("zh_CN,zh;q=0.9,en-US;q=0.8,zh-cn"), "zh-CN,zh,en-US")
        self.assertIsNone(normalize_accept_language("bad\r\nheader"))
        self.assertEqual(primary_language_tag("zh_CN.UTF-8"), "zh-CN")
        self.assertEqual(browser_language(""), browser_language(os.environ.get("LANG", "")) or DEFAULT_ACCEPT_LANGUAGE)

    def test_desktop_user_agent_linux_and_windows(self):
        win = desktop_user_agent("Chrome/140.0.1.2", "win32")
        self.assertIn("Windows NT 10.0", win)
        self.assertIn("Chrome/140.0.0.0", win)
        self.assertNotIn("Headless", win)

    def test_consent_cookies(self):
        names = {cookie["name"] for cookie in GOOGLE_CONSENT_COOKIES}
        self.assertIn("SOCS", names)
        for cookie in GOOGLE_CONSENT_COOKIES:
            self.assertEqual(cookie["domain"], ".google.com")
            self.assertTrue(cookie["secure"])


class TestCookieFiles(unittest.TestCase):
    NETSCAPE = (
        "# Netscape HTTP Cookie File\n"
        ".google.com\tTRUE\t/\tTRUE\t1893456000\tSID\tabc123\n"
        "#HttpOnly_.google.com\tTRUE\t/\tFALSE\t0\tHSID\tdef456\n"
        "bad line without tabs\n"
    )

    def test_netscape(self):
        records = parse_netscape_cookies(self.NETSCAPE)
        self.assertEqual(len(records), 2)
        by_name = {record["name"]: record for record in records}
        self.assertEqual(by_name["SID"]["value"], "abc123")
        self.assertEqual(by_name["SID"]["expires"], 1893456000)
        self.assertTrue(by_name["SID"]["secure"])
        self.assertEqual(by_name["HSID"]["value"], "def456")

    def test_json_playwright_list(self):
        payload = json.dumps(
            [
                {
                    "name": "SID",
                    "value": "abc",
                    "domain": ".google.com",
                    "path": "/",
                    "secure": True,
                    "sameSite": "no_restriction",
                }
            ]
        )
        records = parse_cookie_json(payload)
        self.assertEqual(records[0]["sameSite"], "None")

    def test_json_simple_map(self):
        records = parse_cookie_json(json.dumps({"SID": "abc"}))
        self.assertEqual(records[0]["domain"], ".google.com")

    def test_json_chrome_export(self):
        records = parse_cookie_json(json.dumps({"cookies": [{"name": "NID", "value": "1", "domain": ".google.com"}]}))
        self.assertEqual(records[0]["name"], "NID")

    def test_load_missing_return_empty(self):
        self.assertEqual(load_cookie_file(""), [])
        self.assertEqual(load_cookie_file("/nonexistent/cookies.txt"), [])

    def test_load_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as handle:
            handle.write(self.NETSCAPE)
            path = handle.name
        try:
            self.assertEqual(len(load_cookie_file(path)), 2)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
