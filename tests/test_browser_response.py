"""BrowserResponse unit test (split from picfinder test_net_fallback)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from browser_core.manager import BrowserResponse  # noqa: E402


class TestBrowserResponse(unittest.TestCase):
    def test_header_is_case_insensitive(self):
        response = BrowserResponse(status=303, headers={"location": "https://x/y"}, url="")
        self.assertEqual(response.header("Location"), "https://x/y")
        self.assertEqual(response.header("missing", "d"), "d")


if __name__ == "__main__":
    unittest.main()
