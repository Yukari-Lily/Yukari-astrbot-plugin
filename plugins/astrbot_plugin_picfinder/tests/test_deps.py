"""依赖自检：缺包时要抛 ModuleNotFoundError，AstrBot 才会自动装。"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core import deps  # noqa: E402

REQUIREMENTS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "requirements.txt"
)


def _requirement_names() -> set:
    names = set()
    with open(REQUIREMENTS, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            name = line.split("[", 1)[0]
            for sep in ("==", ">=", "<=", "!=", "~=", ">", "<", ";", " "):
                name = name.split(sep, 1)[0]
            names.add(name.strip().lower().replace("_", "-"))
    return names


class TestDeps(unittest.TestCase):
    def test_require_raises_with_names(self):
        with mock.patch.object(deps, "_skip", return_value=False), mock.patch.object(
            deps, "_importable", side_effect=lambda module: module != "curl_cffi"
        ):
            self.assertEqual(deps.missing(), ["curl-cffi"])
            with self.assertRaises(ModuleNotFoundError) as ctx:
                deps.require()
        self.assertEqual(ctx.exception.name, "curl-cffi")
        self.assertIn("curl-cffi", str(ctx.exception))

    def test_require_silent_when_present(self):
        with mock.patch.object(deps, "_skip", return_value=False), mock.patch.object(
            deps, "_importable", return_value=True
        ):
            self.assertEqual(deps.missing(), [])
            deps.require()

    def test_skip_env_bypasses(self):
        # 源码/单测环境没装 playwright 也不该被拦住
        with mock.patch.dict(os.environ, {deps.SKIP_ENV: "1"}):
            deps.require()

    def test_requirements_cover_declared_modules(self):
        # requirements.txt 与 REQUIRED 必须对上：漏一个 AstrBot 就不会替我们装
        declared = {dist for dist, _module, _hint in deps.REQUIRED}
        self.assertEqual(declared, _requirement_names())

    def test_importable_handles_missing(self):
        self.assertFalse(deps._importable("definitely_not_a_real_module_xyz"))
        self.assertTrue(deps._importable("os"))


if __name__ == "__main__":
    unittest.main()
