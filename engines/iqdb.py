"""IQDB / IQDB 3D 以图搜图引擎（解析逻辑适配自 PicImageSearch，MIT）。

* ``is_3d=False`` -> ``https://iqdb.org``（二次元/插画/Danbooru/Gelbooru/Konachan 等）
* ``is_3d=True``  -> ``https://3d.iqdb.org``（写实/摄影/Cosplay）
"""

from __future__ import annotations

import re
import time
from html.parser import HTMLParser
from typing import List
from urllib.parse import urljoin

from .base import Candidate, EngineResult

try:
    from ..core.image import ImageInput  # type: ignore
    from ..core.platform import classify, clean_url, first_line, is_blocked_url  # type: ignore
except (ImportError, ValueError):  # pragma: no cover
    from core.image import ImageInput  # type: ignore
    from core.platform import classify, clean_url, first_line, is_blocked_url  # type: ignore

IQDB_URL = "https://iqdb.org/"
IQDB_3D_URL = "https://3d.iqdb.org/"
_SIM_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%\s*similarity", re.I)
_MAX_UPLOAD_BYTES = 8 * 1024 * 1024


def _abs_url(url: str, base: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith(("http://", "https://")):
        return url
    return urljoin(base, url)


class _IqdbParser(HTMLParser):
    """按 `#pages > div > table` 与 `#more1` 中的结果卡片提取条目。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: List[List[dict]] = []
        self._in_pages = False
        self._pages_depth = 0
        self._in_more = False
        self._more_depth = 0
        self._table_depth = 0
        self._cur_table: List[dict] | None = None
        self._cur_row: dict | None = None
        self._in_cell = False
        self._cell_tag = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        el_id = attr_map.get("id", "")
        classes = attr_map.get("class", "").split()

        if tag == "div":
            if self._in_pages:
                self._pages_depth += 1
            elif el_id == "pages" or "pages" in classes:
                self._in_pages = True
                self._pages_depth = 1
            if self._in_more:
                self._more_depth += 1
            elif el_id == "more1":
                self._in_more = True
                self._more_depth = 1

        if tag == "table" and (self._in_pages or self._in_more):
            self._table_depth += 1
            if self._table_depth == 1:
                self._cur_table = []
            return

        if self._cur_table is None:
            return

        if tag == "tr":
            self._cur_row = {"header": "", "text": [], "hrefs": [], "imgs": []}
        elif tag in ("th", "td") and self._cur_row is not None:
            self._in_cell = True
            self._cell_tag = tag
        elif tag == "a" and self._cur_row is not None:
            href = attr_map.get("href", "")
            if href and href != "#":
                self._cur_row["hrefs"].append(href)
        elif tag == "img" and self._cur_row is not None:
            src = attr_map.get("src", "")
            alt = attr_map.get("alt", "")
            if src:
                self._cur_row["imgs"].append((src, alt))

    def handle_data(self, data: str) -> None:
        if self._cur_row is None or not self._in_cell:
            return
        text = data.strip()
        if not text:
            return
        if self._cell_tag == "th":
            self._cur_row["header"] = (self._cur_row["header"] + " " + text).strip()
        else:
            self._cur_row["text"].append(text)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td"):
            self._in_cell = False
            self._cell_tag = ""
        elif tag == "tr" and self._cur_table is not None and self._cur_row is not None:
            self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif tag == "table" and self._cur_table is not None:
            self._table_depth -= 1
            if self._table_depth <= 0:
                if self._cur_table:
                    self.tables.append(self._cur_table)
                self._cur_table = None
        elif tag == "div":
            if self._in_pages:
                self._pages_depth -= 1
                if self._pages_depth <= 0:
                    self._in_pages = False
            if self._in_more:
                self._more_depth -= 1
                if self._more_depth <= 0:
                    self._in_more = False


def parse_iqdb_html(
    page: str,
    *,
    is_3d: bool = False,
    limit: int = 6,
    min_similarity: float = 55.0,
) -> List[Candidate]:
    """解析 IQDB / IQDB 3D 结果页 HTML。"""
    if not page:
        return []
    base = IQDB_3D_URL if is_3d else IQDB_URL
    engine_name = "IQDB 3D" if is_3d else "IQDB"
    parser = _IqdbParser()
    try:
        parser.feed(page)
    except Exception:
        return []

    candidates: List[Candidate] = []
    seen: set[str] = set()
    for table in parser.tables:
        if len(candidates) >= limit:
            break
        if not table:
            continue
        header = table[0].get("header", "").strip()
        low_header = header.lower()
        # 跳过上传图自身框与“No relevant matches”提示框
        if "your image" in low_header or "no relevant matches" in low_header:
            continue
        if header and len(table) >= 5:
            rows = table[1:]
        else:
            rows = table
        if len(rows) < 3:
            continue
        href = next((h for h in rows[0]["hrefs"] if h), "")
        if not href:
            continue
        url = clean_url(_abs_url(href, base))
        if not url.startswith(("http://", "https://")) or is_blocked_url(url) or url in seen:
            continue
        seen.add(url)

        thumb_src = rows[0]["imgs"][0][0] if rows[0]["imgs"] else ""
        thumb = _abs_url(thumb_src, base) if thumb_src else ""

        source_texts = rows[1]["text"] if len(rows) > 1 else []
        source_name = first_line(" ".join(source_texts), 60)
        other_sources = [
            _abs_url(h, base) for h in (rows[1]["hrefs"] if len(rows) > 1 else []) if h
        ]
        size = first_line(" ".join(rows[2]["text"]), 60) if len(rows) > 2 else ""

        similarity = 0.0
        for row in rows[2:]:
            joined = " ".join(row["text"])
            match = _SIM_RE.search(joined)
            if match:
                try:
                    similarity = float(match.group(1))
                except ValueError:
                    similarity = 0.0
                break
        if similarity and similarity < min_similarity:
            continue

        info = classify(url)
        canonical = info.canonical or url
        candidates.append(
            Candidate(
                url=canonical,
                title=first_line(f"{source_name} {size}".strip(), 120),
                platform=info.name or source_name,
                author=info.author_hint,
                thumb=thumb,
                engine=engine_name,
                exact=("best match" in low_header or similarity >= 85.0),
                similarity=similarity,
                extra={
                    "iqdb_content": header,
                    "iqdb_source": source_name,
                    "iqdb_size": size,
                    "other_sources": other_sources[:3],
                },
            )
        )
    return candidates


class IqdbEngine:
    def __init__(
        self,
        client,
        *,
        is_3d: bool = False,
        timeout: float = 35.0,
        min_similarity: float = 55.0,
    ) -> None:
        self.client = client
        self.is_3d = bool(is_3d)
        self.engine_name = "IQDB 3D" if self.is_3d else "IQDB"
        self.endpoint = IQDB_3D_URL if self.is_3d else IQDB_URL
        self.timeout = timeout
        self.min_similarity = min_similarity

    async def search(self, img: ImageInput, limit: int = 6) -> EngineResult:
        started = time.monotonic()
        result = EngineResult(engine=self.engine_name)
        try:
            # IQDB internally shrinks uploads to tiny thumbnails; keeping uploads small avoids timeouts.
            payload, mime, filename = img.upload_parts(max_bytes=1536 * 1024, max_side=1200)
            resp = await self.client.post(
                self.endpoint,
                data={"MAX_FILE_SIZE": str(_MAX_UPLOAD_BYTES)},
                files={"file": (filename, payload, mime or "image/jpeg")},
                timeout=self.timeout,
                browser_headers=True,
            )
            if resp.status != 200:
                result.error = f"HTTP {resp.status}"
            else:
                text = resp.text
                if "can't connect" in text.lower() or "service is temporarily" in text.lower():
                    result.error = "IQDB 服务暂不可用"
                else:
                    result.candidates = parse_iqdb_html(
                        text,
                        is_3d=self.is_3d,
                        limit=limit,
                        min_similarity=self.min_similarity,
                    )
                    if not result.candidates:
                        result.error = "无匹配结果"
        except Exception as exc:
            result.error = str(exc)[:200]
        result.elapsed = time.monotonic() - started
        return result
