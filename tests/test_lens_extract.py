"""Lens 精确标签判定测试。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from engines.lens import _is_google_goto, _is_google_host, _on_exact_tab  # noqa: E402


class TestExactTab(unittest.TestCase):
    def test_udm48_is_exact(self):
        self.assertTrue(_on_exact_tab("https://www.google.com/search?vsrid=abc&udm=48", True))

    def test_lens_default_tab_is_not_exact(self):
        self.assertFalse(_on_exact_tab("https://www.google.com/search?vsrid=abc&udm=26", True))

    def test_visual_request_never_exact(self):
        self.assertFalse(_on_exact_tab("https://www.google.com/search?vsrid=abc&udm=48", False))

    def test_google_goto_detection(self):
        self.assertTrue(_is_google_goto("https://www.google.com/goto?url=CAESabc"))
        self.assertTrue(_is_google_goto("https://www.google.co.jp/goto?url=CAESabc"))
        self.assertFalse(_is_google_goto("https://www.google.com/search?q=abc"))
        self.assertFalse(_is_google_goto("https://example.com/goto?url=abc"))

    def test_google_host_filters_dot_google_and_subdomains(self):
        for host in ("about.google", "policies.google", "www.google.com", "www.google.co.jp", "www.gstatic.com"):
            self.assertTrue(_is_google_host(host), host)
        for host in ("www.youtube.com", "www.pixiv.net", "example.com"):
            self.assertFalse(_is_google_host(host), host)


if __name__ == "__main__":
    unittest.main()
