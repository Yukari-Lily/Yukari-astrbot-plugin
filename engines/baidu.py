"""百度识图引擎（协议与解析逻辑适配自 PicImageSearch，MIT）。"""

from __future__ import annotations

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

BAIDU_UPLOAD_URL = "https://graph.baidu.com/upload"
_CARD_DATA_RE = re.compile(r"window\.cardData\s*=\s*(\[[\s\S]*?\])\s*;")


def extract_baidu_card_data(page_html: str) -> List[Dict[str, Any]]:
    if not page_html or "window.cardData" not in page_html:
        return []
    match = _CARD_DATA_RE.search(page_html)
    if match:
        try:
            data = json.loads(match.group(1))
            if isinstance(data, list):
                return data
        except json.JSONDecodeError:
            pass
    idx = page_html.find("window.cardData")
    start = page_html.find("[", idx)
    if start < 0:
        return []
    try:
        data, _ = json.JSONDecoder().raw_decode(page_html[start:])
        return data if isinstance(data, list) else []
    except Exception:
        return []


def parse_baidu_payload(resp_data: Dict[str, Any], limit: int = 8) -> List[Candidate]:
    if not isinstance(resp_data, dict):
        return []
    candidates: List[Candidate] = []
    seen: set[str] = set()

    def _add_list(items: Any, *, exact: bool) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if len(candidates) >= limit:
                return
            if not isinstance(item, dict):
                continue
            url = clean_url(str(item.get("url") or item.get("fromUrl") or ""))
            if not url.startswith(("http://", "https://")) or is_blocked_url(url) or url in seen:
                continue
            seen.add(url)
            title_val = item.get("title")
            if isinstance(title_val, list):
                title_raw = str(title_val[0] or "") if title_val else ""
            else:
                title_raw = str(title_val or "")
            thumb = str(item.get("image_src") or item.get("thumbUrl") or "")
            info = classify(url)
            candidates.append(
                Candidate(
                    url=info.canonical or url,
                    title=first_line(title_raw, 120),
                    platform=info.name,
                    author=info.author_hint,
                    thumb=thumb,
                    engine="BaiDu",
                    exact=exact,
                )
            )

    same_list = ((resp_data.get("same") or {}).get("list")) if isinstance(resp_data.get("same"), dict) else None
    _add_list(same_list, exact=True)
    data_list = ((resp_data.get("data") or {}).get("list")) if isinstance(resp_data.get("data"), dict) else None
    _add_list(data_list, exact=False)
    return candidates


class BaiDuEngine:
    engine_name = "BaiDu"

    def __init__(self, client, *, timeout: float = 30.0) -> None:
        self.client = client
        self.timeout = timeout

    async def search(self, img: ImageInput, limit: int = 8) -> EngineResult:
        started = time.monotonic()
        result = EngineResult(engine=self.engine_name)
        try:
            payload, mime, filename = img.upload_parts(max_bytes=3 * 1024 * 1024, max_side=2048)
            resp = await self.client.post(
                BAIDU_UPLOAD_URL,
                headers={"Acs-Token": ""},
                data={"from": "pc"},
                files={"image": (filename, payload, mime or "image/jpeg")},
                timeout=self.timeout,
            )
            if resp.status != 200:
                result.error = f"上传 HTTP {resp.status}"
                result.elapsed = time.monotonic() - started
                return result
            upload_json = resp.json()
            data_url = ((upload_json.get("data") or {}).get("url")) if isinstance(upload_json, dict) else ""
            if not data_url:
                result.error = "未返回结果地址"
                result.elapsed = time.monotonic() - started
                return result

            page_resp = await self.client.get(data_url, timeout=self.timeout, browser_headers=True)
            if page_resp.status != 200:
                result.error = f"结果页 HTTP {page_resp.status}"
                result.elapsed = time.monotonic() - started
                return result

            cards = extract_baidu_card_data(page_resp.text)
            same_data = None
            simi_url = ""
            for card in cards:
                if not isinstance(card, dict):
                    continue
                card_name = card.get("cardName")
                if card_name == "noresult":
                    result.error = "无匹配结果"
                    result.elapsed = time.monotonic() - started
                    return result
                if card_name == "same":
                    same_data = card.get("tplData")
                elif card_name == "simipic":
                    tpl = card.get("tplData") or {}
                    simi_url = str(tpl.get("firstUrl") or "")

            merged: Dict[str, Any] = {}
            if same_data:
                merged["same"] = same_data
            if simi_url:
                simi_resp = await self.client.get(simi_url, timeout=self.timeout)
                if simi_resp.status == 200:
                    simi_json = simi_resp.json()
                    if isinstance(simi_json, dict):
                        merged.update(simi_json)
                        if same_data:
                            merged["same"] = same_data

            result.candidates = parse_baidu_payload(merged, limit=limit)
            if not result.candidates:
                result.error = "无匹配结果"
        except Exception as exc:
            result.error = str(exc)[:200]
        result.elapsed = time.monotonic() - started
        return result
