"""E-Hentai 以图搜图引擎（解析逻辑适配自 PicImageSearch，MIT）。

默认仅走公开 ``upld.e-hentai.org``，不含 ExHentai Cookie。
"""

from __future__ import annotations

import time
from html.parser import HTMLParser
from typing import Dict, List

from .base import Candidate, EngineResult

try:
    from ..core.image import ImageInput  # type: ignore
    from ..core.platform import clean_url, first_line  # type: ignore
except (ImportError, ValueError):  # pragma: no cover
    from core.image import ImageInput  # type: ignore
    from core.platform import clean_url, first_line  # type: ignore

EHENTAI_LOOKUP_URL = "https://upld.e-hentai.org/image_lookup.php"


class _EHentaiParser(HTMLParser):
    """兼容 E-Hentai 表格布局（`.itg > tr`）与网格布局（`.itg > .gl1t`）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: List[Dict] = []
        self._in_itg = False
        self._itg_depth = 0
        self._cur: Dict | None = None
        self._cur_depth = 0
        self._in_glink = False
        self._in_cat = False
        self._in_date = False

    def handle_starttag(self, tag: str, attrs) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        el_id = attr_map.get("id", "")

        if "itg" in classes and not self._in_itg:
            self._in_itg = True
            self._itg_depth = 1
            return

        if not self._in_itg:
            return

        if tag in ("table", "div", "tbody"):
            self._itg_depth += 1

        if self._cur is None:
            if tag == "tr" or (tag == "div" and "gl1t" in classes):
                self._cur = {
                    "url": "",
                    "title": [],
                    "thumb": "",
                    "category": [],
                    "date": [],
                    "tags": [],
                    "tag_name": tag,
                }
                self._cur_depth = 1
                return
            return

        if tag == self._cur["tag_name"]:
            self._cur_depth += 1

        if tag == "a":
            href = attr_map.get("href", "")
            if "/g/" in href and not self._cur["url"]:
                self._cur["url"] = href
        elif tag == "img":
            src = attr_map.get("data-src") or attr_map.get("src") or ""
            if src.startswith("http") and not self._cur["thumb"]:
                self._cur["thumb"] = src
        elif "glink" in classes:
            self._in_glink = True
        elif "cs" in classes or "cn" in classes:
            self._in_cat = True
        elif el_id.startswith("posted"):
            self._in_date = True
        elif tag == "div" and ("gt" in classes or "gtl" in classes):
            title = attr_map.get("title", "").strip()
            if title:
                self._cur["tags"].append(title)

    def handle_data(self, data: str) -> None:
        if self._cur is None:
            return
        if self._in_glink:
            self._cur["title"].append(data)
        elif self._in_cat:
            self._cur["category"].append(data)
        elif self._in_date:
            self._cur["date"].append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._in_glink and tag in ("div", "span", "a"):
            self._in_glink = False
        if self._in_cat and tag in ("div", "span"):
            self._in_cat = False
        if self._in_date and tag in ("div", "span"):
            self._in_date = False

        if self._cur is not None and tag == self._cur["tag_name"]:
            self._cur_depth -= 1
            if self._cur_depth <= 0:
                if self._cur["url"] and self._cur["title"]:
                    self.items.append(self._cur)
                self._cur = None

        if self._in_itg and tag in ("table", "div", "tbody"):
            self._itg_depth -= 1
            if self._itg_depth <= 0:
                self._in_itg = False


def parse_ehentai_html(page: str, limit: int = 4) -> List[Candidate]:
    if not page or "No unfiltered results" in page:
        return []
    parser = _EHentaiParser()
    try:
        parser.feed(page)
    except Exception:
        return []

    candidates: List[Candidate] = []
    seen: set[str] = set()
    for item in parser.items:
        url = clean_url(item["url"])
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        title = first_line("".join(item["title"]), 140)
        category = first_line("".join(item["category"]), 40)
        date = first_line("".join(item["date"]), 32)
        tags = list(dict.fromkeys(item["tags"]))[:8]
        candidates.append(
            Candidate(
                url=url,
                title=title,
                platform="E-Hentai",
                date=date[:10] if date else "",
                thumb=item["thumb"],
                engine="EHentai",
                exact=False,
                similarity=0.0,
                extra={
                    "category": category,
                    "tags": tags,
                },
            )
        )
        if len(candidates) >= limit:
            break
    return candidates


class EHentaiEngine:
    engine_name = "EHentai"

    def __init__(
        self,
        client,
        *,
        covers: bool = False,
        similar: bool = True,
        exp: bool = False,
        timeout: float = 35.0,
    ) -> None:
        self.client = client
        self.covers = covers
        self.similar = similar
        self.exp = exp
        self.timeout = timeout

    async def search(self, img: ImageInput, limit: int = 4) -> EngineResult:
        started = time.monotonic()
        result = EngineResult(engine=self.engine_name)
        try:
            payload, mime, filename = img.upload_parts(max_bytes=4 * 1024 * 1024, max_side=2048)
            data = {"f_sfile": "File Search"}
            if self.covers:
                data["fs_covers"] = "on"
            if self.similar:
                data["fs_similar"] = "on"
            if self.exp:
                data["fs_exp"] = "on"
            resp = await self.client.post(
                EHENTAI_LOOKUP_URL,
                data=data,
                files={"sfile": (filename, payload, mime or "image/jpeg")},
                timeout=self.timeout,
                browser_headers=True,
            )
            if resp.status != 200:
                result.error = f"HTTP {resp.status}"
            else:
                text = resp.text
                if "ip address has been temporarily banned" in text.lower():
                    result.error = "E-Hentai 临时限流"
                else:
                    result.candidates = parse_ehentai_html(text, limit=limit)
                    if not result.candidates:
                        result.error = "无匹配结果"
        except Exception as exc:
            result.error = str(exc)[:200]
        result.elapsed = time.monotonic() - started
        return result
