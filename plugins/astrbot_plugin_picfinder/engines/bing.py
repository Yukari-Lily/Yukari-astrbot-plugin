"""Bing Visual Search 以图搜图引擎（协议与签名解密适配自 PicImageSearch，MIT）。"""

from __future__ import annotations

import base64
import json
import re
import time
from typing import Any, Dict, List

from .base import Candidate, EngineResult

try:
    from ..core.image import ImageInput  # type: ignore
    from ..core.platform import classify, clean_url, first_line, is_blocked_url  # type: ignore
except (ImportError, ValueError):  # pragma: no cover
    from core.image import ImageInput  # type: ignore
    from core.platform import classify, clean_url, first_line, is_blocked_url  # type: ignore

BING_BASE = "https://www.bing.com"
_BING_SIGN_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAIGd3gMN2v1KRLBGmotz7jbQYF8PaB+Jpe6iVf2YIeN5b"
_BING_CHAR_OFFSET = 3
_SKEY_RE = re.compile(r"skey=([^&\"'\s]+)")
_SIG_RE = re.compile(r"imageSignature&quot;:&quot;(.+?)&quot;")
_BCID_RE = re.compile(r"(bcid_[A-Za-z0-9-.]+)")


def _decrypt_signature_segment(segment: str) -> str:
    try:
        raw = base64.b64decode(segment)
    except Exception:
        return segment
    out = []
    key_len = len(_BING_SIGN_KEY)
    for idx, b in enumerate(raw):
        code = (b ^ ord(_BING_SIGN_KEY[idx % key_len])) - _BING_CHAR_OFFSET
        if code < 0 or code > 0x10FFFF:
            return segment
        out.append(chr(code))
    return "".join(out)


def parse_bing_signature(raw_signature: str) -> str:
    parts = (raw_signature or "").split("|")
    if len(parts) == 3:
        version, encrypted, timestamp = parts
        return f"{version}|{_decrypt_signature_segment(encrypted)}|{timestamp}"
    return raw_signature or ""


def parse_bing_knowledge(payload: Dict[str, Any], limit: int = 8) -> List[Candidate]:
    if not isinstance(payload, dict):
        return []
    pages_including: List[Dict[str, Any]] = []
    visual_search: List[Dict[str, Any]] = []
    best_guess = ""
    for tag in payload.get("tags") or []:
        if not isinstance(tag, dict):
            continue
        for action in tag.get("actions") or []:
            if not isinstance(action, dict):
                continue
            atype = action.get("actionType")
            if atype == "PagesIncluding":
                pages_including.extend((action.get("data") or {}).get("value") or [])
            elif atype == "VisualSearch":
                visual_search.extend((action.get("data") or {}).get("value") or [])
            elif atype == "BestRepresentativeQuery" and not best_guess:
                best_guess = str(action.get("displayName") or "").strip()

    candidates: List[Candidate] = []
    seen: set[str] = set()

    def _push(items: List[Dict[str, Any]], *, exact: bool) -> None:
        for item in items:
            if len(candidates) >= limit:
                return
            if not isinstance(item, dict):
                continue
            url = clean_url(str(item.get("hostPageUrl") or ""))
            if not url.startswith(("http://", "https://")) or is_blocked_url(url) or url in seen:
                continue
            seen.add(url)
            info = classify(url)
            candidates.append(
                Candidate(
                    url=info.canonical or url,
                    title=first_line(str(item.get("name") or ""), 120),
                    platform=info.name,
                    author=info.author_hint,
                    image=str(item.get("contentUrl") or ""),
                    thumb=str(item.get("thumbnailUrl") or ""),
                    engine="Bing",
                    exact=exact,
                    extra={"best_guess": best_guess} if best_guess else {},
                )
            )

    _push(pages_including, exact=True)
    _push(visual_search, exact=False)
    return candidates


class BingEngine:
    engine_name = "Bing"

    def __init__(self, client, *, timeout: float = 35.0) -> None:
        self.client = client
        self.timeout = timeout

    async def search(self, img: ImageInput, limit: int = 8) -> EngineResult:
        started = time.monotonic()
        result = EngineResult(engine=self.engine_name)
        try:
            payload, _mime, _filename = img.upload_parts(max_bytes=2 * 1024 * 1024, max_side=1600)
            image_b64 = base64.b64encode(payload).decode("utf-8")
            upload_url = f"{BING_BASE}/images/search?view=detailv2&iss=sbiupload"
            resp = await self.client.post(
                upload_url,
                files={
                    "cbir": (None, "sbi"),
                    "imageBin": (None, image_b64),
                },
                timeout=self.timeout,
                browser_headers=True,
            )
            if resp.status != 200:
                result.error = f"上传 HTTP {resp.status}"
                result.elapsed = time.monotonic() - started
                return result
            text = resp.text
            bcid_m = _BCID_RE.search(text)
            if not bcid_m:
                result.error = "响应里未找到 BCID"
                result.elapsed = time.monotonic() - started
                return result
            bcid = bcid_m.group(1)
            skey_m = _SKEY_RE.search(text)
            sig_m = _SIG_RE.search(text)
            params: Dict[str, Any] = {
                "rshighlight": "true",
                "textDecorations": "true",
                "internalFeatures": "similarproducts,share",
                "nbl": "1",
                "safeSearch": "off",
                "mkt": "en-us",
                "setLang": "en-us",
                "iss": "SBIUPLOADGET",
                "IID": "idpins",
                "SFX": "1",
                "insightsToken": bcid,
            }
            if skey_m:
                params["skey"] = skey_m.group(1)
            headers = {"Referer": f"{BING_BASE}/images/search?insightsToken={bcid}"}
            if sig_m:
                headers["X-Image-Knowledge-Signature"] = parse_bing_signature(sig_m.group(1))
            image_info = {"imageInfo": {"imageInsightsToken": bcid, "source": "Gallery"}}
            kresp = await self.client.post(
                f"{BING_BASE}/images/api/custom/knowledge",
                params=params,
                headers=headers,
                files={
                    "knowledgeRequest": (
                        None,
                        json.dumps(image_info),
                        "application/json",
                    )
                },
                timeout=self.timeout,
            )
            if kresp.status != 200:
                result.error = f"knowledge HTTP {kresp.status}"
            else:
                result.candidates = parse_bing_knowledge(kresp.json(), limit=limit)
                if not result.candidates:
                    result.error = "无匹配结果"
        except Exception as exc:
            result.error = str(exc)[:200]
        result.elapsed = time.monotonic() - started
        return result
