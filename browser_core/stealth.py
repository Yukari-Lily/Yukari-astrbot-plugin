"""Identity (UA, Client Hints, Accept-Language) and cookie helpers.

Aligned with Yukari-dsh-plugin ``host/browser/lib/browser.js``:
- Leaves headed/virtual Chrome completely native when no custom UA is set.
- In headless mode (or when Chrome reports ``HeadlessChrome`` / ``HeadlessEdg``),
  strips the ``Headless`` token while keeping the real running browser version,
  deterministic Chromium GREASE brands, matching ``platform`` /
  ``userAgentMetadata`` (Client Hints), and ``;q=``-free ``acceptLanguage``.
- Performs NO JS prototype monkey-patching (no fake ``window.chrome``, WebGL,
  or ``navigator.webdriver`` overrides — real Chrome flags keep those native).
"""

from __future__ import annotations

import json
import os
import platform as os_platform
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_ACCEPT_LANGUAGE = "ja-JP,ja,en"
DEFAULT_LANG = "ja-JP"

_UA_PLATFORM = {
    "win32": "Windows NT 10.0; Win64; x64",
    "darwin": "Macintosh; Intel Mac OS X 10_15_7",
}
_ACCEPT_LANG_CHARS_RE = re.compile(r"^[a-zA-Z0-9,;=._\- *]+$")
_LANG_TAG_RE = re.compile(r"^[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})*$")
_CHROME_OR_EDG_RE = re.compile(r"(?:Chrome|Edg)/(\d+(?:\.\d+){0,3})")
_EDG_RE = re.compile(r"Edg/(\d+(?:\.\d+){0,3})")
_HEADLESS_TOKEN_RE = re.compile(r"\bHeadless(Chrome|Edg)/", re.I)

# Google consent cookies used by picfinder's search browser to skip consent walls.
GOOGLE_CONSENT_COOKIES: List[Dict[str, Any]] = [
    {
        "name": "SOCS",
        "value": "CAI",
        "domain": ".google.com",
        "path": "/",
        "secure": True,
        "sameSite": "None",
    },
    {
        "name": "CONSENT",
        "value": "YES+",
        "domain": ".google.com",
        "path": "/",
        "secure": True,
        "sameSite": "None",
    },
]


def _host_arch() -> str:
    raw = (os_platform.machine() or "").lower()
    if raw in ("arm64", "aarch64"):
        return "arm64"
    if raw in ("x64", "x86_64", "amd64"):
        return "x64"
    return raw


def desktop_user_agent(product: str = "", platform: Optional[str] = None) -> str:
    plat = platform or sys.platform
    match = re.search(r"Chrome/(\d+)[.\d]*", str(product or ""))
    major = match.group(1) if match else "120"
    if plat in _UA_PLATFORM:
        token = _UA_PLATFORM[plat]
    else:
        token = f"X11; Linux {'aarch64' if _host_arch() == 'arm64' else 'x86_64'}"
    return (
        f"Mozilla/5.0 ({token}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


def chrome_brands(
    major: str,
    full_version: str,
    primary_brand: str = "Google Chrome",
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Deterministic Chromium GREASE brand list matching the running major/full version."""
    try:
        seed = int(major)
    except (TypeError, ValueError):
        seed = 120
    chars = (" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_")
    grease_versions = ("8", "99", "24")
    orders = ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0))
    grease_brand = f"Not{chars[seed % len(chars)]}A{chars[(seed + 1) % len(chars)]}Brand"
    grease_version = grease_versions[seed % len(grease_versions)]
    order = orders[seed % len(orders)]
    short: list[Optional[dict[str, str]]] = [None, None, None]
    full: list[Optional[dict[str, str]]] = [None, None, None]
    short[order[0]] = {"brand": grease_brand, "version": grease_version}
    short[order[1]] = {"brand": "Chromium", "version": major}
    short[order[2]] = {"brand": primary_brand, "version": major}
    full[order[0]] = {"brand": grease_brand, "version": f"{grease_version}.0.0.0"}
    full[order[1]] = {"brand": "Chromium", "version": full_version}
    full[order[2]] = {"brand": primary_brand, "version": full_version}
    return [entry for entry in short if entry is not None], [entry for entry in full if entry is not None]


def ua_platform_info(
    ua: str,
    host_platform: Optional[str] = None,
    host_arch: Optional[str] = None,
) -> dict[str, str]:
    """Platform fields consistent between ``navigator.platform`` and Client Hints."""
    plat = host_platform or sys.platform
    arch = host_arch or _host_arch()
    if re.search(r"Windows NT", ua, re.I):
        build = sys.getwindowsversion().build if (plat == "win32" and hasattr(sys, "getwindowsversion")) else 0
        return {
            "navigatorPlatform": "Win32",
            "platform": "Windows",
            "platformVersion": "19.0.0" if build >= 26100 else "15.0.0",
            "architecture": "x86",
            "bitness": "64",
        }
    if re.search(r"Macintosh|Mac OS X", ua, re.I):
        return {
            "navigatorPlatform": "MacIntel",
            "platform": "macOS",
            "platformVersion": "14.5.0",
            "architecture": "x86" if plat == "darwin" and arch == "x64" else "arm",
            "bitness": "64",
        }
    # Linux UA strings explicitly report x86_64/aarch64; trust UA over host arch.
    # Real Chrome on Linux intentionally leaves platformVersion empty in UA-CH.
    arm = bool(re.search(r"aarch64|arm64", ua, re.I))
    return {
        "navigatorPlatform": "Linux aarch64" if arm else "Linux x86_64",
        "platform": "Linux",
        "platformVersion": "",
        "architecture": "arm" if arm else "x86",
        "bitness": "64",
    }


def normalize_accept_language(value: Any) -> Optional[str]:
    """Strip ``;q=`` weights so Chromium never leaks ``;q=0.9`` into ``navigator.languages``."""
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed or len(trimmed) > 256:
        return None
    if not _ACCEPT_LANG_CHARS_RE.match(trimmed):
        return None
    tags: list[str] = []
    for part in trimmed.split(","):
        tag = part.split(";", 1)[0].strip().replace("_", "-")
        if not tag or tag == "*" or not _LANG_TAG_RE.match(tag):
            continue
        if not any(existing.lower() == tag.lower() for existing in tags):
            tags.append(tag)
    return ",".join(tags) if tags else None


def primary_language_tag(value: Any) -> Optional[str]:
    """Extract the primary BCP-47 tag from an Accept-Language header or POSIX locale."""
    first = str(value or "").split(",", 1)[0].split(";", 1)[0].strip()
    if not first or first == "*":
        return None
    normalized = re.sub(r"\..*$", "", first).replace("_", "-")
    return normalized if _LANG_TAG_RE.match(normalized) else None


def browser_language(locale: str = "") -> str:
    """Resolve effective Accept-Language (explicit locale -> LANG -> ja-JP,ja,en)."""
    normalized = normalize_accept_language(locale)
    if normalized:
        return normalized
    for candidate in (locale, os.environ.get("LANG", "")):
        tag = primary_language_tag(candidate)
        if tag:
            return tag
    return DEFAULT_ACCEPT_LANGUAGE


def build_user_agent_override(
    version_info: Optional[Mapping[str, Any]] = None,
    configured_ua: str = "",
    *,
    accept_language: str = "",
    platform: Optional[str] = None,
    headless: bool = False,
    force_accept_language: bool = False,
) -> Optional[Dict[str, Any]]:
    """Build a coherent ``Emulation.setUserAgentOverride`` payload, or ``None`` to stay native."""
    info = version_info or {}
    custom = str(configured_ua or "").strip()
    resolved_lang = normalize_accept_language(accept_language) or DEFAULT_ACCEPT_LANGUAGE
    host_platform = platform or sys.platform
    product_match = _CHROME_OR_EDG_RE.search(str(info.get("product") or ""))
    native_ua = str(info.get("userAgent") or "")
    is_headless = bool(headless) or bool(re.search(r"Headless(?:Chrome|Edg)/", native_ua, re.I))

    def compose(ua: str) -> Dict[str, Any]:
        ua_match = _CHROME_OR_EDG_RE.search(ua)
        if not ua_match:
            return {"userAgent": ua}
        major = ua_match.group(1).split(".", 1)[0]
        edge_match = _EDG_RE.search(ua)
        primary_brand = "Microsoft Edge" if edge_match else "Google Chrome"
        if product_match and product_match.group(1).split(".", 1)[0] == major:
            full_version = product_match.group(1)
        elif edge_match and not edge_match.group(1).endswith(".0.0.0"):
            full_version = edge_match.group(1)
        elif "." in ua_match.group(1) and not ua_match.group(1).endswith(".0.0.0"):
            full_version = ua_match.group(1)
        else:
            full_version = f"{major}.0.0.0"
        brands, full_version_list = chrome_brands(major, full_version, primary_brand)
        os_info = ua_platform_info(ua, host_platform)
        return {
            "userAgent": ua,
            "acceptLanguage": resolved_lang,
            "platform": os_info["navigatorPlatform"],
            "userAgentMetadata": {
                "brands": brands,
                "fullVersionList": full_version_list,
                "fullVersion": full_version,
                "platform": os_info["platform"],
                "platformVersion": os_info["platformVersion"],
                "architecture": os_info["architecture"],
                "bitness": os_info["bitness"],
                "model": "",
                "mobile": False,
                "wow64": False,
            },
        }

    if custom:
        return compose(custom)
    if not is_headless and not force_accept_language:
        return None
    ua = (
        _HEADLESS_TOKEN_RE.sub(r"\1/", native_ua)
        if native_ua
        else desktop_user_agent(str(info.get("product") or ""), host_platform)
    )
    return compose(ua)


def user_agent_override(
    version: Mapping[str, Any],
    *,
    headless: bool,
    language: str,
    custom: str = "",
) -> Optional[Dict[str, Any]]:
    """Backward-compatible wrapper around ``build_user_agent_override``."""
    return build_user_agent_override(
        version,
        custom,
        accept_language=language,
        headless=headless,
    )


def _norm_same_site(value: Any) -> Optional[str]:
    text = str(value or "").strip().lower()
    return {"strict": "Strict", "lax": "Lax", "none": "None", "no_restriction": "None"}.get(text) or None


def _cookie_record(raw: Dict[str, Any], default_domain: str = "") -> Optional[Dict[str, Any]]:
    name = str(raw.get("name") or raw.get("Name") or "").strip()
    value = raw.get("value", raw.get("Value", ""))
    if not name:
        return None
    domain = str(raw.get("domain") or raw.get("Domain") or raw.get("host") or default_domain or "").strip()
    if not domain:
        return None
    record: Dict[str, Any] = {
        "name": name,
        "value": str(value if value is not None else ""),
        "domain": domain,
        "path": str(raw.get("path") or raw.get("Path") or "/") or "/",
    }
    expires = raw.get("expires", raw.get("Expires", raw.get("expirationDate")))
    try:
        if expires is not None and float(expires) > 0:
            record["expires"] = int(float(expires))
    except (TypeError, ValueError):
        pass
    if raw.get("secure") is not None or raw.get("Secure") is not None:
        record["secure"] = bool(raw.get("secure", raw.get("Secure")))
    if raw.get("httpOnly") is not None or raw.get("HttpOnly") is not None:
        record["httpOnly"] = bool(raw.get("httpOnly", raw.get("HttpOnly")))
    same_site = _norm_same_site(raw.get("sameSite") or raw.get("SameSite"))
    if same_site:
        record["sameSite"] = same_site
    return record


def parse_netscape_cookies(text: str) -> List[Dict[str, Any]]:
    """Parse Netscape ``cookies.txt`` format (including ``#HttpOnly_`` entries)."""
    records: List[Dict[str, Any]] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            if line.lower().startswith("#httponly_"):
                line = line[len("#HttpOnly_") :].lstrip()
            else:
                continue
        fields = line.split("\t")
        if len(fields) < 7:
            fields = re.split(r"\s+", line, maxsplit=6)
        if len(fields) < 7:
            continue
        domain, _include, path, secure, expires, name, value = fields[:7]
        record = _cookie_record(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path or "/",
                "secure": str(secure).upper() == "TRUE",
                "expires": expires,
            }
        )
        if record:
            records.append(record)
    return records


def parse_cookie_json(text: str) -> List[Dict[str, Any]]:
    """Parse JSON cookies: array, ``{"cookies": [...]}``, or ``{name: value}``."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return []
    if isinstance(data, dict):
        if isinstance(data.get("cookies"), list):
            data = data["cookies"]
        else:
            return [
                record
                for key, value in data.items()
                if (record := _cookie_record({"name": key, "value": value}, ".google.com"))
            ]
    if not isinstance(data, list):
        return []
    records: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        record = _cookie_record(item)
        if record:
            records.append(record)
    return records


def load_cookie_file(path: str) -> List[Dict[str, Any]]:
    """Read a local cookie file (.json or Netscape .txt); return [] on failure."""
    if not path:
        return []
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return parse_cookie_json(text) if text.lstrip().startswith(("{", "[")) else parse_netscape_cookies(text)


__all__ = [
    "DEFAULT_ACCEPT_LANGUAGE",
    "DEFAULT_LANG",
    "GOOGLE_CONSENT_COOKIES",
    "browser_language",
    "build_user_agent_override",
    "chrome_brands",
    "desktop_user_agent",
    "load_cookie_file",
    "normalize_accept_language",
    "parse_cookie_json",
    "parse_netscape_cookies",
    "primary_language_tag",
    "ua_platform_info",
    "user_agent_override",
]
