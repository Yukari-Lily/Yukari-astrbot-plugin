"""Rootless runtime libraries for downloaded Chromium on Linux.

Aligned with Yukari-dsh-plugin ``host/browser/lib/libraries.js``: resolves
missing Debian shared libraries and fonts from the distribution index,
downloads the closure, and unpacks them via ``dpkg-deb -x`` into the plugin's
own ``browser-runtime/sysroot`` directory without requiring root.
"""

from __future__ import annotations

import asyncio
import gzip
import os
import platform as os_platform
import re
import shutil
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Optional

SONAME_PACKAGES: dict[str, str] = {
    "libglib-2.0.so.0": "libglib2.0-0",
    "libgobject-2.0.so.0": "libglib2.0-0",
    "libgio-2.0.so.0": "libglib2.0-0",
    "libnspr4.so": "libnspr4",
    "libnss3.so": "libnss3",
    "libnssutil3.so": "libnss3",
    "libsmime3.so": "libnss3",
    "libatk-1.0.so.0": "libatk1.0-0",
    "libatk-bridge-2.0.so.0": "libatk-bridge2.0-0",
    "libatspi.so.0": "libatspi2.0-0",
    "libdbus-1.so.3": "libdbus-1-3",
    "libcups.so.2": "libcups2",
    "libxcb.so.1": "libxcb1",
    "libxkbcommon.so.0": "libxkbcommon0",
    "libasound.so.2": "libasound2",
    "libgbm.so.1": "libgbm1",
    "libdrm.so.2": "libdrm2",
    "libxshmfence.so.1": "libxshmfence1",
    "libexpat.so.1": "libexpat1",
    "libfreetype.so.6": "libfreetype6",
    "libfontconfig.so.1": "libfontconfig1",
    "libharfbuzz.so.0": "libharfbuzz0b",
    "libpng16.so.16": "libpng16-16",
    "libEGL.so.1": "libegl1",
    "libGL.so.1": "libgl1",
    "libX11.so.6": "libx11-6",
    "libXext.so.6": "libxext6",
    "libXcomposite.so.1": "libxcomposite1",
    "libXdamage.so.1": "libxdamage1",
    "libXfixes.so.3": "libxfixes3",
    "libXrandr.so.2": "libxrandr2",
    "libcairo.so.2": "libcairo2",
    "libpango-1.0.so.0": "libpango-1.0-0",
}

FONT_PACKAGES = ("fonts-liberation",)
CJK_FONT_PACKAGES = ("fonts-noto-cjk",)
HOST_PROVIDED = frozenset({"libc6", "libgcc-s1", "libstdc++6", "zlib1g", "libtinfo6"})

_NOT_FOUND_RE = re.compile(r"^\s*(\S+)\s*=>\s*not found", re.MULTILINE)
_LOADER_RE = re.compile(r"error while loading shared libraries:\s*([^:\s]+)")


def _normalize_arch(arch: Optional[str] = None) -> str:
    raw = (arch or os_platform.machine() or "").lower()
    if raw in ("arm64", "aarch64"):
        return "arm64"
    if raw in ("x64", "x86_64", "amd64"):
        return "x64"
    return raw


def missing_libraries(text: str) -> list[str]:
    """Collect unique missing shared-library sonames from loader or ldd output."""
    found: list[str] = []
    for line in str(text or "").splitlines():
        match = _NOT_FOUND_RE.search(line) or _LOADER_RE.search(line)
        if match:
            name = match.group(1)
            if name not in found:
                found.append(name)
    return found


def packages_for(sonames: Iterable[str], extras: Iterable[str] = ()) -> list[str]:
    packages = set(FONT_PACKAGES)
    packages.update(extras)
    for soname in sonames:
        known = SONAME_PACKAGES.get(soname)
        if known:
            packages.add(known)
    return sorted(packages)


def install_command(packages: Iterable[str]) -> str:
    items = list(packages)
    if not items:
        return ""
    return f"apt-get update && apt-get install -y --no-install-recommends {' '.join(items)}"


def deb_architecture(arch: Optional[str] = None) -> str:
    norm = _normalize_arch(arch)
    if norm == "arm64":
        return "arm64"
    if norm == "x64":
        return "amd64"
    raise RuntimeError(f"no Debian packages are available for {norm or arch}")


def deb_triplet(arch: Optional[str] = None) -> str:
    norm = _normalize_arch(arch)
    if norm == "arm64":
        return "aarch64-linux-gnu"
    if norm == "x64":
        return "x86_64-linux-gnu"
    raise RuntimeError(f"no multiarch triplet for {norm or arch}")


def parse_packages_index(text: str) -> dict[str, dict[str, Optional[str]]]:
    packages: dict[str, dict[str, Optional[str]]] = {}
    for stanza in str(text or "").split("\n\n"):
        if not stanza.strip():
            continue
        fields: dict[str, str] = {}
        key: Optional[str] = None
        for line in stanza.splitlines():
            if line.startswith(" ") and key is not None:
                continue
            sep = line.find(":")
            if sep <= 0:
                continue
            key = line[:sep]
            fields[key] = line[sep + 1 :].strip()
        name = fields.get("Package")
        if not name:
            continue
        depends = f"{fields.get('Pre-Depends', '')},{fields.get('Depends', '')}"
        packages[name] = {"filename": fields.get("Filename"), "depends": depends}
    return packages


def resolve_closure(index: Mapping[str, Mapping[str, Optional[str]]], roots: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    queue = list(roots)
    while queue:
        name = queue.pop()
        if name in seen or name in HOST_PROVIDED:
            continue
        entry = index.get(name)
        if not entry or not isinstance(entry.get("filename"), str):
            continue
        seen.add(name)
        depends = str(entry.get("depends") or "")
        for alternative in depends.split(","):
            first = alternative.split("|", 1)[0].strip().split(" ", 1)[0].strip()
            if first and first not in seen:
                queue.append(first)
    return sorted(seen)


async def debian_suite(suite: Optional[str] = None, os_release: str = "/etc/os-release") -> str:
    if suite:
        return suite
    try:
        text = Path(os_release).read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^VERSION_CODENAME=(.+)$", text, re.MULTILINE)
        if match:
            codename = match.group(1).replace('"', "").strip()
            if codename:
                return codename
    except OSError:
        pass
    return "bookworm"


def library_root(home: str) -> str:
    return os.path.join(home, "browser-runtime", "sysroot")


def library_environment(home: str, arch: Optional[str] = None) -> dict[str, str]:
    root = library_root(home)
    try:
        triplet = deb_triplet(arch)
    except RuntimeError:
        return {}
    dirs = [
        candidate
        for candidate in (os.path.join(root, "usr", "lib", triplet), os.path.join(root, "lib", triplet))
        if os.path.isdir(candidate)
    ]
    if not dirs:
        return {}
    env = {"LD_LIBRARY_PATH": ":".join(dirs)}
    fonts_conf = os.path.join(root, "etc", "fonts", "yukari-fonts.conf")
    if os.path.isfile(fonts_conf):
        env["FONTCONFIG_FILE"] = fonts_conf
    return env


async def _default_download(url: str, destination: str, timeout_s: float = 120.0, proxy: str = "") -> None:
    import httpx

    Path(destination).parent.mkdir(parents=True, exist_ok=True)
    tmp = f"{destination}.part"
    mounts = (
        {
            "http://": httpx.AsyncHTTPTransport(proxy=proxy),
            "https://": httpx.AsyncHTTPTransport(proxy=proxy),
        }
        if proxy
        else None
    )
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout_s, mounts=mounts) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    raise RuntimeError(f"download failed with HTTP {resp.status_code}: {url}")
                with open(tmp, "wb") as handle:
                    async for chunk in resp.aiter_bytes():
                        if chunk:
                            handle.write(chunk)
        os.replace(tmp, destination)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


async def _default_unpack(deb_file: str, root: str, timeout_s: float = 120.0) -> None:
    proc = await asyncio.create_subprocess_exec(
        "dpkg-deb",
        "-x",
        deb_file,
        root,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"dpkg-deb timed out unpacking {deb_file}") from exc
    if proc.returncode != 0:
        detail = (err or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"cannot unpack {os.path.basename(deb_file)}: {detail} (dpkg-deb is required)")


async def install_runtime_libraries(
    *,
    home: str,
    missing: Iterable[str] = (),
    arch: Optional[str] = None,
    cjk_fonts: bool = True,
    suite: Optional[str] = None,
    mirror: str = "https://deb.debian.org/debian",
    proxy: str = "",
    download_fn: Optional[Callable[[str, str, float], Any]] = None,
    unpack_fn: Optional[Callable[[str, str, float], Any]] = None,
    log: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """Download and unpack missing Chromium runtime libraries into ``home``."""
    emit = log or (lambda _msg: None)
    triplet = deb_triplet(arch)
    debian_arch = deb_architecture(arch)
    codename = await debian_suite(suite)
    root = library_root(home)
    index_dir = os.path.join(root, ".index")
    index_file = os.path.join(index_dir, f"Packages-{codename}-{debian_arch}.gz")
    deb_dir = os.path.join(root, ".debs")
    os.makedirs(index_dir, exist_ok=True)
    os.makedirs(deb_dir, exist_ok=True)

    async def dl(url: str, dest: str, timeout_s: float) -> None:
        if download_fn is not None:
            result = download_fn(url, dest, timeout_s)
            if asyncio.iscoroutine(result):
                await result
        else:
            await _default_download(url, dest, timeout_s=timeout_s, proxy=proxy)

    async def unpack(deb_path: str, target_root: str) -> None:
        if unpack_fn is not None:
            result = unpack_fn(deb_path, target_root, 120.0)
            if asyncio.iscoroutine(result):
                await result
        else:
            await _default_unpack(deb_path, target_root, timeout_s=120.0)

    fresh = False
    try:
        fresh = (time.time() - os.path.getmtime(index_file)) < 7 * 86400
    except OSError:
        fresh = False

    base = mirror.rstrip("/")
    if not fresh:
        emit(f"fetching the {codename}/{debian_arch} package index")
        await dl(f"{base}/dists/{codename}/main/binary-{debian_arch}/Packages.gz", index_file, 120.0)

    raw_index = gzip.decompress(Path(index_file).read_bytes()).decode("utf-8", errors="replace")
    index = parse_packages_index(raw_index)

    extras = CJK_FONT_PACKAGES if cjk_fonts else ()
    roots = packages_for(missing, extras)
    wanted = resolve_closure(index, roots)
    if not wanted:
        raise RuntimeError("the Debian index resolved no packages for the missing libraries")

    for name in wanted:
        entry = index[name]
        filename = str(entry["filename"])
        deb_file = os.path.join(deb_dir, os.path.basename(filename))
        if not os.path.isfile(deb_file):
            emit(f"fetching {name}")
            await dl(f"{base}/{filename.lstrip('/')}", deb_file, 180.0)
        await unpack(deb_file, root)

    fonts_dir = os.path.join(root, "usr", "share", "fonts")
    if os.path.isdir(fonts_dir) and os.listdir(fonts_dir):
        fonts_conf = os.path.join(root, "etc", "fonts", "yukari-fonts.conf")
        cache_dir = os.path.join(root, "fontcache")
        os.makedirs(os.path.dirname(fonts_conf), exist_ok=True)
        os.makedirs(cache_dir, exist_ok=True)
        body = "\n".join(
            [
                '<?xml version="1.0"?>',
                '<!DOCTYPE fontconfig SYSTEM "fonts.dtd">',
                "<fontconfig>",
                f"  <dir>{fonts_dir}</dir>",
                f"  <cachedir>{cache_dir}</cachedir>",
                "</fontconfig>",
                "",
            ]
        )
        Path(fonts_conf).write_text(body, encoding="utf-8")

    env = library_environment(home, arch)
    if "LD_LIBRARY_PATH" not in env:
        raise RuntimeError(f"libraries were unpacked but {triplet} is not present under {root}")
    return {"packages": len(wanted), "environment": env, "root": root}


def clear_runtime_libraries(home: str) -> None:
    shutil.rmtree(library_root(home), ignore_errors=True)


__all__ = [
    "CJK_FONT_PACKAGES",
    "FONT_PACKAGES",
    "HOST_PROVIDED",
    "SONAME_PACKAGES",
    "clear_runtime_libraries",
    "deb_architecture",
    "deb_triplet",
    "debian_suite",
    "install_command",
    "install_runtime_libraries",
    "library_environment",
    "library_root",
    "missing_libraries",
    "packages_for",
    "parse_packages_index",
    "resolve_closure",
]
