"""Automatic Chrome for Testing (Stable) provisioning and launch probe.

Aligned with Yukari-dsh-plugin ``host/browser/lib/runtime.js``: downloads only
from the official Chrome for Testing metadata and storage hosts, verifies
executables and runtime libraries (auto-fetching rootless Debian libraries on
Linux when needed), and avoids touching the user's personal profile on Windows.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform as os_platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Optional

from .libraries import (
    install_command,
    install_runtime_libraries,
    library_environment,
    missing_libraries,
    packages_for,
)

METADATA_URL = (
    "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"
)
_STORAGE_PREFIX = "https://storage.googleapis.com/chrome-for-testing-public/"
_MAX_METADATA_BYTES = 8 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
_CHROME_VERSION_RE = re.compile(r"^\d{1,8}(?:\.\d{1,8}){3}$")


def _norm_arch(arch: Optional[str] = None) -> str:
    raw = (arch or os_platform.machine() or "").lower()
    if raw in ("arm64", "aarch64"):
        return "arm64"
    if raw in ("x64", "x86_64", "amd64"):
        return "x64"
    return raw


def chrome_platform(platform: Optional[str] = None, architecture: Optional[str] = None) -> str:
    plat = platform or sys.platform
    arch = _norm_arch(architecture)
    supported = {
        ("linux", "x64"): "linux64",
        ("linux", "arm64"): "linux-arm64",
        ("darwin", "x64"): "mac-x64",
        ("darwin", "arm64"): "mac-arm64",
        ("win32", "x64"): "win64",
    }
    if (plat, arch) not in supported:
        raise RuntimeError(
            f"Chrome for Testing has no supported {plat}/{arch} archive; "
            "install Chromium and set executable_path"
        )
    return supported[(plat, arch)]


def compare_versions(left: str, right: str) -> int:
    a = [int(part) for part in str(left).split(".")]
    b = [int(part) for part in str(right).split(".")]
    for idx in range(max(len(a), len(b))):
        va = a[idx] if idx < len(a) else 0
        vb = b[idx] if idx < len(b) else 0
        if va != vb:
            return va - vb
    return 0


def select_chrome_build(metadata: Mapping[str, Any], target_platform: str) -> dict[str, Any]:
    channels = metadata.get("channels") if isinstance(metadata, Mapping) else None
    stable = channels.get("Stable") if isinstance(channels, Mapping) else None
    version = stable.get("version") if isinstance(stable, Mapping) else None
    downloads = stable.get("downloads") if isinstance(stable, Mapping) else None
    chrome_list = downloads.get("chrome") if isinstance(downloads, Mapping) else None
    if not isinstance(version, str) or not _CHROME_VERSION_RE.match(version) or not isinstance(chrome_list, list):
        raise RuntimeError("Chrome for Testing Stable metadata is malformed")
    for entry in chrome_list:
        if (
            isinstance(entry, Mapping)
            and entry.get("platform") == target_platform
            and isinstance(entry.get("url"), str)
            and entry["url"].startswith(_STORAGE_PREFIX)
        ):
            return {"version": version, "url": entry["url"], "revision": stable.get("revision")}
    raise RuntimeError(f"Chrome for Testing Stable has no {target_platform} download")


def executable_in(directory: str, platform: Optional[str] = None, architecture: Optional[str] = None) -> str:
    plat = platform or sys.platform
    arch = _norm_arch(architecture)
    if plat == "darwin":
        folder = "chrome-mac-arm64" if arch == "arm64" else "chrome-mac-x64"
        return os.path.join(
            directory,
            folder,
            "Google Chrome for Testing.app",
            "Contents",
            "MacOS",
            "Google Chrome for Testing",
        )
    if plat == "win32":
        return os.path.join(directory, "chrome-win64", "chrome.exe")
    folder = "chrome-linux-arm64" if arch == "arm64" else "chrome-linux64"
    return os.path.join(directory, folder, "chrome")


def verify_executable(executable_path: str, *, platform: Optional[str] = None) -> bool:
    plat = platform or sys.platform
    try:
        info = os.stat(executable_path)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("not a regular file")
        mode = os.F_OK if plat == "win32" else os.X_OK
        if not os.access(executable_path, mode):
            raise RuntimeError("file is not executable")
        return True
    except OSError as exc:
        raise RuntimeError(f"Chromium executable is unusable at {executable_path}: {exc}") from exc


async def _run_exec(command: str, args: list[str], *, env: Mapping[str, str], timeout_s: float) -> tuple[int, str, str]:
    kwargs: dict[str, Any] = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "env": dict(env),
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = await asyncio.create_subprocess_exec(command, *args, **kwargs)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return (
        int(proc.returncode or 0),
        (stdout or b"").decode("utf-8", errors="replace"),
        (stderr or b"").decode("utf-8", errors="replace"),
    )


async def probe_launch(
    executable_path: str,
    *,
    platform: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    timeout_ms: float = 15000,
    exec_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Verify the browser binary can start and identify any missing Linux libs."""
    plat = platform or sys.platform
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    timeout_s = max(1.0, timeout_ms / 1000.0)
    profile = ""
    try:
        if plat == "win32":
            # On Windows chrome.exe may treat --version as opening the default
            # profile. Probe a disposable blank page in an isolated profile.
            profile = tempfile.mkdtemp(prefix="dsh-browser-check-")
            args = [
                "--headless=new",
                "--no-first-run",
                "--no-default-browser-check",
                f"--user-data-dir={profile}",
                "--dump-dom",
                "about:blank",
            ]
        else:
            args = ["--version"]
        if exec_fn is not None:
            rc, stdout, stderr = await exec_fn(executable_path, args, env=merged_env, timeout_s=timeout_s)
        else:
            rc, stdout, stderr = await _run_exec(executable_path, args, env=merged_env, timeout_s=timeout_s)
        if rc != 0:
            raise RuntimeError((stderr or stdout or f"exit code {rc}").strip())
        line = ((stdout or stderr).strip().splitlines() or [""])[-1]
        return {"ok": True, "detail": line}
    except Exception as exc:
        detail = str(exc).strip()
        missing = missing_libraries(detail)
        if plat == "linux":
            try:
                if exec_fn is not None:
                    _rc, ldd_out, _ldd_err = await exec_fn("ldd", [executable_path], env=merged_env, timeout_s=timeout_s)
                else:
                    _rc, ldd_out, _ldd_err = await _run_exec("ldd", [executable_path], env=merged_env, timeout_s=timeout_s)
                listed = missing_libraries(ldd_out)
                if listed:
                    missing = listed
            except Exception:
                pass
        packages = packages_for(missing) if missing else []
        return {
            "ok": False,
            "detail": detail,
            "missing": missing,
            "packages": packages,
            "command": install_command(packages),
            "hint": (
                ""
                if not missing
                else f"missing {len(missing)} runtime libraries; install them (or point library_path at them)"
            ),
        }
    finally:
        if profile:
            shutil.rmtree(profile, ignore_errors=True)


async def download_file(
    url: str,
    destination: str,
    *,
    timeout_ms: float = 120000,
    max_bytes: int = _MAX_ARCHIVE_BYTES,
    proxy: str = "",
    on_progress: Optional[Callable[[dict[str, Any]], Any]] = None,
) -> None:
    """Stream a URL to disk with byte and time limits, removing partials on error."""
    import httpx

    os.makedirs(os.path.dirname(os.path.abspath(destination)), exist_ok=True)
    mounts = (
        {
            "http://": httpx.AsyncHTTPTransport(proxy=proxy),
            "https://": httpx.AsyncHTTPTransport(proxy=proxy),
        }
        if proxy
        else None
    )
    timeout_s = max(0.05, timeout_ms / 1000.0)
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout_s, mounts=mounts) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    raise RuntimeError(f"download failed with HTTP {resp.status_code}")
                raw_len = resp.headers.get("content-length")
                total = int(raw_len) if raw_len and raw_len.isdigit() else None
                if total is not None and total > max_bytes:
                    raise RuntimeError(f"download exceeds the {max_bytes}-byte limit")
                received = 0
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                fd = os.open(destination, flags, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        received += len(chunk)
                        if received > max_bytes:
                            raise RuntimeError(f"download exceeded the {max_bytes}-byte limit")
                        handle.write(chunk)
                        if on_progress is not None:
                            on_progress({"received": received, "total": total})
    except BaseException:
        try:
            os.unlink(destination)
        except OSError:
            pass
        raise


def extract_zip(archive: str, destination: str) -> None:
    """Extract a ZIP archive safely in-process, rejecting traversal and preserving exec bits."""
    base = os.path.realpath(destination)
    os.makedirs(base, exist_ok=True)
    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith(("/", "\\")) or re.match(r"^[a-zA-Z]:", name):
                raise RuntimeError(f"archive entry uses an absolute path: {name}")
            target = os.path.realpath(os.path.join(base, name))
            if target != base and not target.startswith(base + os.sep):
                raise RuntimeError(f"archive entry escapes the destination: {name}")
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            unix_mode = (info.external_attr >> 16) & 0o777
            if unix_mode and os.name != "nt":
                try:
                    os.chmod(target, unix_mode)
                except OSError:
                    pass


class BrowserRuntime:
    """Shared, observable Chrome for Testing installer."""

    def __init__(
        self,
        *,
        home: str,
        executable_path: str = "",
        auto_libraries: bool = True,
        cjk_fonts: bool = True,
        debian_suite: Optional[str] = None,
        download_timeout_ms: float = 300000,
        proxy: str = "",
        platform: Optional[str] = None,
        arch: Optional[str] = None,
        download_fn: Optional[Callable[..., Any]] = None,
        probe_fn: Optional[Callable[..., Any]] = None,
        log_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._home = home
        self._auto_libraries = auto_libraries
        self._cjk_fonts = cjk_fonts
        self._debian_suite = debian_suite
        self._download_timeout_ms = download_timeout_ms
        self._proxy = proxy
        self._platform = platform or sys.platform
        self._arch = arch
        self._download_fn = download_fn
        self._probe_fn = probe_fn
        self._log_fn = log_fn or (lambda _msg: None)
        self._task: Optional[asyncio.Task] = None
        self._state: dict[str, Any] = (
            {"status": "ready", "executablePath": executable_path, "source": "configured"}
            if executable_path
            else {"status": "idle"}
        )

    def state(self) -> dict[str, Any]:
        result = dict(self._state)
        if "progress" in result and isinstance(result["progress"], dict):
            result["progress"] = dict(result["progress"])
        return result

    def environment(self) -> dict[str, str]:
        env = self._state.get("environment")
        if env is not None:
            return dict(env)
        computed = library_environment(self._home, self._arch)
        self._state["environment"] = computed
        return dict(computed)

    async def _probe(self, executable: str) -> dict[str, Any]:
        fn = self._probe_fn or probe_launch
        return await fn(executable, platform=self._platform, env=self.environment())

    async def _ensure_libraries(self, executable: str, probe: dict[str, Any]) -> dict[str, Any]:
        if probe.get("ok") is not False or not self._auto_libraries:
            return probe
        missing = probe.get("missing") or []
        if not missing:
            return probe
        if _norm_arch(self._arch) not in ("arm64", "x64"):
            return probe
        if self._platform != "linux":
            return probe
        try:
            result = await install_runtime_libraries(
                home=self._home,
                missing=missing,
                arch=self._arch,
                cjk_fonts=self._cjk_fonts,
                suite=self._debian_suite,
                proxy=self._proxy,
                log=self._log_fn,
            )
            self._state["environment"] = result["environment"]
            self._state["libraries"] = {"packages": result["packages"]}
            return await self._probe(executable)
        except Exception as exc:
            message = str(exc)
            self._log_fn(f"runtime libraries could not be installed: {message}")
            return {**probe, "librariesError": message}

    def ensure_ready(self) -> asyncio.Future:
        if self._state.get("status") == "ready" and self._state.get("executablePath"):
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(self._state["executablePath"])
            return fut
        if self._task is not None:
            return self._task
        self._task = asyncio.get_running_loop().create_task(self._install())
        return self._task

    async def recheck(self) -> str:
        if self._state.get("status") != "ready" or not self._state.get("executablePath"):
            return await self.retry()
        self._state.pop("environment", None)
        executable = self._state["executablePath"]
        probe = await self._probe(executable)
        checked = await self._ensure_libraries(executable, probe)
        self._state["launch"] = checked
        return executable

    async def retry(self) -> str:
        if self._state.get("status") == "ready":
            return await self.recheck()
        if self._state.get("status") != "installing":
            self._task = None
        return await self.ensure_ready()

    def _ready(
        self,
        executable: str,
        version: str,
        source: str,
        launch: dict[str, Any],
        marker: str,
    ) -> str:
        if launch.get("ok"):
            try:
                Path(marker).write_text(version, encoding="utf-8")
                if os.name != "nt":
                    os.chmod(marker, 0o600)
            except OSError:
                pass
        env = self._state.get("environment")
        libs = self._state.get("libraries")
        self._state = {
            "status": "ready",
            "executablePath": executable,
            "version": version,
            "source": source,
            "launch": launch,
            "environment": env,
            "libraries": libs,
        }
        return executable

    async def _cached(self, root: str, target_platform: str, marker: str) -> Optional[str]:
        directory = os.path.join(root, "chrome")
        if not os.path.isdir(directory):
            return None
        versions = [
            name
            for name in os.listdir(directory)
            if _CHROME_VERSION_RE.match(name) and os.path.isdir(os.path.join(directory, name))
        ]
        versions.sort(key=lambda v: tuple(int(p) for p in v.split(".")), reverse=True)
        if not versions:
            return None
        try:
            preferred = Path(marker).read_text(encoding="utf-8").strip()
        except OSError:
            preferred = ""
        if preferred in versions:
            versions.remove(preferred)
            versions.insert(0, preferred)

        base = os.path.realpath(directory)
        repair: Optional[tuple[str, str, dict[str, Any]]] = None
        for version in versions:
            folder = os.path.join(directory, version, target_platform)
            exe = executable_in(folder, self._platform, self._arch)
            try:
                rel = os.path.relpath(exe, directory)
                if os.path.realpath(exe) != os.path.join(base, rel):
                    continue
                verify_executable(exe, platform=self._platform)
                launch = await self._probe(exe)
                if launch.get("ok"):
                    return self._ready(exe, version, "cache", launch, marker)
                if launch.get("missing") and repair is None:
                    repair = (exe, version, launch)
            except Exception:
                continue
        if repair is not None:
            exe, version, launch = repair
            fixed = await self._ensure_libraries(exe, launch)
            return self._ready(exe, version, "cache", fixed, marker)
        return None

    async def _download(self, url: str, dest: str, **kwargs: Any) -> None:
        if self._download_fn is not None:
            result = self._download_fn(url, dest, **kwargs)
            if asyncio.iscoroutine(result):
                await result
        else:
            await download_file(url, dest, proxy=self._proxy, **kwargs)

    async def _install(self) -> str:
        self._state = {"status": "installing", "progress": {"stage": "cache"}}
        try:
            target_platform = chrome_platform(self._platform, self._arch)
            root = os.path.join(self._home, "browser-runtime")
            marker = os.path.join(root, f"last-good-{target_platform}")
            cached = await self._cached(root, target_platform, marker)
            if cached:
                return cached

            self._state["progress"] = {"stage": "metadata"}
            os.makedirs(root, exist_ok=True)
            metadata_file = os.path.join(root, f"metadata-{os.getpid()}-{int(time.time() * 1000)}.json")
            try:
                await self._download(
                    METADATA_URL,
                    metadata_file,
                    timeout_ms=min(self._download_timeout_ms, 120000),
                    max_bytes=_MAX_METADATA_BYTES,
                )
                build = select_chrome_build(
                    json.loads(Path(metadata_file).read_text(encoding="utf-8")),
                    target_platform,
                )
                version = build["version"]
                self._state["progress"] = {"stage": "download", "version": version}
                destination = os.path.join(root, "chrome", version, target_platform)
                executable = executable_in(destination, self._platform, self._arch)
                try:
                    verify_executable(executable, platform=self._platform)
                    launch = await self._ensure_libraries(executable, await self._probe(executable))
                    return self._ready(executable, version, "cache", launch, marker)
                except Exception:
                    pass

                staging = tempfile.mkdtemp(prefix=".staging-", dir=root)
                try:
                    archive = os.path.join(staging, "chrome.zip")
                    unpacked = os.path.join(staging, "unpacked")
                    os.makedirs(unpacked, exist_ok=True)

                    last_emit = 0.0

                    def on_progress(info: dict[str, Any]) -> None:
                        nonlocal last_emit
                        received = info["received"]
                        total = info.get("total")
                        percent = round(received / total * 100) if total else None
                        self._state["progress"] = {
                            "stage": "download",
                            "version": version,
                            "downloadedBytes": received,
                            "totalBytes": total,
                            "percent": percent,
                        }
                        now = time.monotonic()
                        if now - last_emit >= 10.0:
                            last_emit = now
                            label = f"{percent}%" if percent is not None else f"{received // (1024 * 1024)}MB"
                            self._log_fn(f"browser: 下载 Chrome for Testing {version} ({label})")

                    await self._download(
                        build["url"],
                        archive,
                        timeout_ms=self._download_timeout_ms,
                        on_progress=on_progress,
                    )
                    self._state["progress"] = {"stage": "extract", "version": version}
                    await asyncio.to_thread(extract_zip, archive, unpacked)
                    staged_exe = executable_in(unpacked, self._platform, self._arch)
                    verify_executable(staged_exe, platform=self._platform)
                    os.makedirs(os.path.dirname(destination), exist_ok=True)
                    try:
                        os.rename(unpacked, destination)
                    except OSError:
                        if not os.path.exists(executable):
                            raise
                    if self._platform != "win32":
                        try:
                            os.chmod(executable, 0o755)
                        except OSError:
                            pass
                    verify_executable(executable, platform=self._platform)
                    fresh_launch = await self._ensure_libraries(executable, await self._probe(executable))
                    self._log_fn(f"browser: Chrome for Testing {version} 已就绪: {executable}")
                    return self._ready(executable, version, "download", fresh_launch, marker)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
            finally:
                try:
                    os.unlink(metadata_file)
                except OSError:
                    pass
        except Exception as exc:
            message = str(exc)
            self._state = {"status": "error", "error": f"Automatic Chromium installation failed: {message}"}
            raise RuntimeError(self._state["error"]) from exc


__all__ = [
    "BrowserRuntime",
    "METADATA_URL",
    "chrome_platform",
    "compare_versions",
    "download_file",
    "executable_in",
    "extract_zip",
    "probe_launch",
    "select_chrome_build",
    "verify_executable",
]
