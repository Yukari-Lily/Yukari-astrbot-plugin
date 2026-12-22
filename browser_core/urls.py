"""Navigation address policy aligned with Yukari-dsh-plugin.

Combines ``host/shared/net.js`` and ``host/browser/lib/url-guard.js`` so
loopback, private networks, link-local addresses, IPv4-mapped IPv6 literals,
and ``file:`` / ``data:`` URLs are refused unless ``allow_local`` is enabled.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit, urlunsplit

_IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")
_ALLOWED_SCHEMES = frozenset({"http", "https", "file", "data", "about"})


class UrlRejected(ValueError):
    """Raised when a navigation URL violates the address policy."""


def private_ipv4_reason(address: str) -> str | None:
    """Return a Chinese refusal reason if a literal IPv4 is not public."""
    match = _IPV4_RE.match(address)
    if not match:
        return None
    octets = [int(part) for part in match.groups()]
    if any(octet > 255 for octet in octets):
        return None
    first, second = octets[0], octets[1]
    if first == 0:
        return "未指定地址"
    if first == 127:
        return "本机回环地址"
    if first == 10:
        return "私有网段地址"
    if first == 172 and 16 <= second <= 31:
        return "私有网段地址"
    if first == 192 and second == 168:
        return "私有网段地址"
    if first == 169 and second == 254:
        return "链路本地地址"
    return None


def private_ipv6_reason(address: str) -> str | None:
    """Return a Chinese refusal reason if a literal IPv6 is not public."""
    try:
        ip = ipaddress.IPv6Address(address)
    except ValueError:
        return None
    if ip.is_unspecified:
        return "未指定地址"
    if ip.is_loopback:
        return "本机回环地址"
    mapped = ip.ipv4_mapped
    if mapped is not None:
        return private_ipv4_reason(str(mapped))
    first_group = int(ip.packed[0]) << 8 | int(ip.packed[1])
    if (first_group & 0xFE00) == 0xFC00:
        return "私有网段地址"
    if (first_group & 0xFFC0) == 0xFE80:
        return "链路本地地址"
    return None


def private_host_reason(hostname: str) -> str | None:
    """Why a hostname points inside the machine or local network, or None."""
    host = str(hostname or "").strip().lstrip("[").rstrip("]").rstrip(".").lower()
    if not host:
        return None
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        return "本机回环地址"
    if host.endswith(".local") or host.endswith(".internal"):
        return "私有网段地址"
    if ":" in host:
        return private_ipv6_reason(host)
    return private_ipv4_reason(host)


def is_local_network(hostname: str) -> bool:
    return private_host_reason(hostname) is not None


def blocked_navigation_reason(url: str, *, allow_local_urls: bool = False) -> str | None:
    """Return a refusal reason for ``url``, or ``None`` when allowed."""
    raw = str(url or "").strip()
    if not raw:
        return "无法解析导航地址 "
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return f"无法解析导航地址 {raw}"
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        return f"不支持的 URL 协议 {scheme}:"
    if scheme == "about":
        return None
    if allow_local_urls:
        return None
    if scheme in ("file", "data"):
        return f"{scheme}: URL 默认被禁用；确需本地内容时将 allow_local_urls 设为 true"
    reason = private_host_reason(parsed.hostname or "")
    if reason is None:
        return None
    host = parsed.netloc or parsed.hostname or ""
    return f"默认禁止访问{reason}（{host}）；确需访问时将 allow_local_urls 设为 true"


def normalize_url(raw: str, *, allow_local: bool = False) -> str:
    """Normalize a user/tool URL and enforce the navigation policy."""
    url = (raw or "").strip()
    if not url:
        raise UrlRejected("url is empty")
    if url.startswith("//"):
        url = "https:" + url
    if "://" not in url and not url.lower().startswith(("about:", "file:", "data:", "javascript:")):
        if re.match(r"^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:[/?#]|$)", url, re.I):
            url = "http://" + url
        else:
            url = "https://" + url
    reason = blocked_navigation_reason(url, allow_local_urls=allow_local)
    if reason is not None:
        raise UrlRejected(reason)
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme in ("about", "data"):
        return url
    if scheme in ("http", "https"):
        host = (parts.hostname or "").lower()
        if not host:
            raise UrlRejected("url has no host")
    return urlunsplit((scheme, parts.netloc, parts.path or "/", parts.query, ""))


__all__ = [
    "UrlRejected",
    "blocked_navigation_reason",
    "is_local_network",
    "normalize_url",
    "private_host_reason",
    "private_ipv4_reason",
    "private_ipv6_reason",
]
