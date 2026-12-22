"""HTTP/2 failure detection tests."""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.net import _looks_like_http2_failure, _normalize_file_spec  # noqa: E402


class TestHttp2Detection(unittest.TestCase):
    def test_yandex_reset_matches(self):
        exc = Exception(
            "Failed to perform, curl: (92) HTTP/2 stream 1 reset by server "
            "(error 0x2 INTERNAL_ERROR). See https://curl.se/libcurl/c/libcurl-errors.html"
        )
        self.assertTrue(_looks_like_http2_failure(exc))

    def test_other_errors_do_not_match(self):
        self.assertFalse(_looks_like_http2_failure(Exception("Connection refused")))
        self.assertFalse(_looks_like_http2_failure(TimeoutError("timed out")))
        self.assertFalse(_looks_like_http2_failure(Exception("Name or service not known")))


class TestNormalizeFileSpec(unittest.TestCase):
    def test_two_tuple_and_none_filename(self):
        self.assertEqual(_normalize_file_spec((None, "sbi")), (None, b"sbi", None))
        self.assertEqual(
            _normalize_file_spec((None, '{"a":1}', "application/json")),
            (None, b'{"a":1}', "application/json"),
        )
        self.assertEqual(
            _normalize_file_spec(("img.jpg", b"\xff\xd8", "image/jpeg")),
            ("img.jpg", b"\xff\xd8", "image/jpeg"),
        )


if __name__ == "__main__":
    unittest.main()
