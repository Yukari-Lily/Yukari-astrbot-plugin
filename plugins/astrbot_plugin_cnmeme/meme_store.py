"""cnmeme.wiki 本地缓存、模板正则匹配与在线增量同步核心模块。"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

CNMEME_API_BASE = "https://cnmeme.wiki/api/v1/public/memes"
CNMEME_USER_AGENT = "astrbot-plugin-cnmeme/0.1.0"
PAGE_LIMIT = 30  # cnmeme.wiki 接口上限：40 及以上会返回 422

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_AT_PREFIX_RE = re.compile(r"^(?:@\S+\s*)+")
_PUNCT_WS_RE = re.compile(
    r"[\s\u3000,，.。!！?？;；:：'\"“”‘’()（）\[\]【】<>《》~～`@#$%^&*+=|/\\\-·、]+"
)
_SPLIT_CLAUSE_RE = re.compile(r"[\s,，.。!！?？;；:：\n/]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_BLOCK_END_RE = re.compile(r"(?:</(?:p|div|li|h[1-6]|tr)>|<br\s*/?>)", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(
    r"(?<![A-Za-z])(?i:x{2,4})(?![A-Za-z])|…{1,2}|\.{3,}|\[[^\]\n]{1,8}\]|某某"
)

# 避免高频日常双字词在预查阶段误触
DEFAULT_STOP_TERMS = frozenset(
    {
        "这个",
        "那个",
        "什么",
        "怎么",
        "为什么",
        "怎么样",
        "在吗",
        "好的",
        "好吧",
        "晚安",
        "早安",
        "谢谢",
        "没有",
        "不是",
        "就是",
        "还是",
        "因为",
        "所以",
        "但是",
        "然后",
        "现在",
        "今天",
        "明天",
        "昨天",
        "我们",
        "你们",
        "他们",
        "自己",
        "大家",
        "知道",
        "觉得",
        "喜欢",
        "讨厌",
        "开心",
        "难过",
        "真的",
        "假的",
        "可以",
        "应该",
        "哈哈",
        "哈哈哈",
    }
)


def strip_punct_ws(text: str) -> str:
    """移除标点与空白，用于字面归一化比对。"""
    return _PUNCT_WS_RE.sub("", text or "").lower()


def normalize_iso_utc(raw: str) -> str:
    """将带 Z 或 +00:00 的 ISO 时间统一成标准 UTC ISO 字符串，便于字符串安全比较。"""
    s = (raw or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return s


def clean_html_text(raw_html: str) -> str:
    """将 cnmeme.wiki 的 HTML 正文整理为易读纯文本。"""
    if not raw_html:
        return ""
    text = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", raw_html, flags=re.IGNORECASE)
    text = _HTML_BLOCK_END_RE.sub("\n", text)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def clip_text(text: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if limit <= 0 or len(s) <= limit:
        return s
    return s[:limit].rstrip() + "…"


def build_scan_copies(raw_text: str, wake_words: list[str] | tuple[str, ...]) -> list[str]:
    """构造用于预查匹配的文本副本（先去 URL 与句首 @/唤醒词，绝不改原文）。"""
    cleaned = _URL_RE.sub(" ", raw_text or "").strip()
    cleaned = _AT_PREFIX_RE.sub("", cleaned).strip()
    if not cleaned:
        return []

    copies = [cleaned]
    stripped = cleaned
    changed = True
    sorted_words = sorted({str(w).strip() for w in wake_words if str(w).strip()}, key=len, reverse=True)
    while changed and sorted_words:
        changed = False
        lowered = stripped.lower()
        for kw in sorted_words:
            target = kw.lower()
            if lowered.startswith(target):
                tail = stripped[len(kw) :].lstrip(" \t,，.。!！:：~～")
                if tail and tail != stripped:
                    stripped = tail
                    changed = True
                    break
    if stripped and stripped != cleaned:
        copies.append(stripped)
    return copies


def split_query_candidates(raw_query: str, wake_words: list[str] | tuple[str, ...] = ()) -> list[str]:
    """将整句或带占位词的查询拆出最可能命中的短候选词（如「帮帮我，肯德基爷爷」->「帮帮我」）。"""
    copies = build_scan_copies(raw_query, wake_words)
    if not copies:
        return []
    primary = copies[-1]
    candidates: list[str] = []
    seen: set[str] = set()

    def add(cand: str) -> None:
        c = cand.strip(" \t,，.。!！?？:：;；~～")
        if len(c) >= 2 and c.lower() not in seen:
            seen.add(c.lower())
            candidates.append(c)

    add(primary)
    for part in _SPLIT_CLAUSE_RE.split(primary):
        add(part)
    if len(primary) >= 6:
        # 去掉末尾常见语气助词再试一次
        trimmed = re.sub(r"[呀啊呢吧啦嘛哦~～]+$", "", primary).strip()
        add(trimmed)
    return candidates


def compile_template_regex(raw_title: str) -> tuple[re.Pattern[str], int] | None:
    """将含 XX/XXX/…… 等占位符的句式标题编译为严格受限的匹配正则。

    返回 (compiled_pattern, anchor_char_count)；若固定骨架过短则跳过避免误爆。
    """
    text = (raw_title or "").strip()
    if not text or not _PLACEHOLDER_RE.search(text):
        return None

    raw_parts = _PLACEHOLDER_RE.split(text)
    subpart_lists: list[list[str]] = []
    anchor_len = 0
    max_seg_len = 0
    for part in raw_parts:
        subs = [sub for sub in _PUNCT_WS_RE.split(part) if sub]
        subpart_lists.append(subs)
        joined_len = sum(len(sub) for sub in subs)
        anchor_len += joined_len
        if joined_len > max_seg_len:
            max_seg_len = joined_len

    # 至少保留 4 个固定字符且最长段 >= 2，防止 "xx是xx" 类短模式匹配泛滥
    if anchor_len < 4 or max_seg_len < 2:
        return None

    slot = r"[^\s,，.。!！?？;；:：\n]{1,8}"
    sep = r"[，,!！?？:：\s]{0,2}"
    pieces: list[str] = []
    for idx, subs in enumerate(subpart_lists):
        if subs:
            seg_expr = sep.join(re.escape(sub) for sub in subs)
            if idx == 0 and subs[0][0].isascii() and subs[0][0].isalnum():
                seg_expr = r"(?<![A-Za-z0-9])" + seg_expr
            if idx == len(subpart_lists) - 1 and subs[-1][-1].isascii() and subs[-1][-1].isalnum():
                seg_expr = seg_expr + r"(?![A-Za-z0-9])"
            pieces.append(seg_expr)
        if idx < len(subpart_lists) - 1:
            if idx == 0 and not subs:
                pieces.append(f"{slot}{sep}")
            elif idx + 1 == len(subpart_lists) - 1 and not subpart_lists[idx + 1]:
                pieces.append(f"{sep}{slot}")
            else:
                pieces.append(f"{sep}{slot}{sep}")

    pattern_str = "".join(pieces)
    try:
        return re.compile(pattern_str, re.IGNORECASE), anchor_len
    except re.error:
        return None


@dataclass(slots=True)
class MemeEntry:
    slug: str
    title: str
    summary: str
    content_text: str
    tags: list[str]
    aliases: list[str]
    keywords: list[str]
    updated_at: str
    source: str

    def best_hint(self, max_chars: int = 160) -> str:
        text = self.content_text or self.summary
        if self.content_text:
            # 优先提取「用法」段，其次「来源」段
            sections = _extract_sections(self.content_text)
            preferred = sections.get("usage") or sections.get("origin") or self.content_text
            text = preferred
        return clip_text(text, max_chars)

    def format_detail(self, max_chars: int = 420) -> str:
        sections = _extract_sections(self.content_text) if self.content_text else {}
        parts = [f"词条：{self.title}"]
        if self.aliases:
            parts.append(f"别名：{'、'.join(self.aliases[:5])}")
        if self.tags:
            parts.append(f"标签：{'、'.join(self.tags[:6])}")
        if sections.get("usage"):
            parts.append(f"用法：{clip_text(sections['usage'], max_chars)}")
        if sections.get("origin"):
            parts.append(f"来源：{clip_text(sections['origin'], max_chars)}")
        if not sections.get("usage") and not sections.get("origin"):
            body = self.content_text or self.summary
            if body:
                parts.append(f"释义：{clip_text(body, max_chars)}")
        parts.append(f"来源库：{self.source}")
        return "\n".join(parts)


def _extract_sections(text: str) -> dict[str, str]:
    if not text:
        return {}
    lines = text.splitlines()
    current = "other"
    buckets: dict[str, list[str]] = defaultdict(list)
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if s in {"来源", "出处", "背景", "起源", "简介"}:
            current = "origin"
            continue
        if s in {"用法", "怎么用", "怎么接", "例句"}:
            current = "usage"
            continue
        buckets[current].append(s)
    return {k: " ".join(v) for k, v in buckets.items() if v}


def _row_to_entry(row: sqlite3.Row) -> MemeEntry:
    return MemeEntry(
        slug=row["slug"],
        title=row["title"],
        summary=row["summary"] or "",
        content_text=row["content_text"] or "",
        tags=json.loads(row["tags_json"] or "[]"),
        aliases=json.loads(row["aliases_json"] or "[]"),
        keywords=json.loads(row["keywords_json"] or "[]"),
        updated_at=row["updated_at"] or "",
        source=row["source"] or "cnmeme",
    )


def _item_from_api(item: dict[str, Any], *, content_text: str = "") -> MemeEntry:
    raw_html = str(item.get("content_html") or "")
    cleaned_body = content_text or clean_html_text(raw_html)
    return MemeEntry(
        slug=str(item.get("slug") or item.get("title") or "").strip(),
        title=str(item.get("title") or item.get("slug") or "").strip(),
        summary=str(item.get("summary") or "").strip(),
        content_text=cleaned_body,
        tags=[str(x).strip() for x in (item.get("tags") or []) if str(x).strip()],
        aliases=[str(x).strip() for x in (item.get("aliases") or []) if str(x).strip()],
        keywords=[str(x).strip() for x in (item.get("keywords") or []) if str(x).strip()],
        updated_at=normalize_iso_utc(str(item.get("updated_at") or "")),
        source="cnmeme",
    )


def is_relevant_api_item(candidates: list[str], entry: MemeEntry) -> bool:
    """过滤模糊检索附带出的不相关词条（如搜「扎啤」时排除「灭建国」）。"""
    cand_norms = [strip_punct_ws(c) for c in candidates if strip_punct_ws(c)]
    if not cand_norms:
        return False

    term_pool = [entry.title, entry.slug, *entry.aliases]
    for term in term_pool:
        tn = strip_punct_ws(term)
        if not tn:
            continue
        if any(c == tn or tn in c or (len(c) >= 2 and c in tn) for c in cand_norms):
            return True
        compiled = compile_template_regex(term)
        if compiled is not None:
            pat, _ = compiled
            if any(pat.search(c) for c in candidates):
                return True

    # 次级命中：keywords 里必须精确命中任意候选词
    kw_norms = {strip_punct_ws(k) for k in entry.keywords if strip_punct_ws(k)}
    return any(c in kw_norms for c in cand_norms)


class _RetryableHttpError(RuntimeError):
    """临时可重试的远端 HTTP 异常（429 / 5xx）。"""

    def __init__(self, status: int, retry_after: float = 0.0) -> None:
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"cnmeme.wiki HTTP {status}")


def _parse_retry_after(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        return 0.0


class MemeStore:
    """管理本地 SQLite 词库、内存索引及 cnmeme.wiki 异步同步与在线兜底。"""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "memes.db"

        self._entries: dict[str, MemeEntry] = {}
        self._literal_index: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        self._templates: list[tuple[re.Pattern[str], int, str]] = []
        self._ignored_db: set[str] = set()
        self._index_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()

        self._init_db()
        self.reload_index()

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memes (
                    slug TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    content_text TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    keywords_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'cnmeme'
                );
                CREATE INDEX IF NOT EXISTS idx_memes_title ON memes(title);
                CREATE INDEX IF NOT EXISTS idx_memes_updated ON memes(updated_at);
                CREATE TABLE IF NOT EXISTS ignored_terms (
                    term TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def reload_index(self) -> None:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM memes").fetchall()
            ignored_rows = conn.execute("SELECT term FROM ignored_terms").fetchall()

        entries: dict[str, MemeEntry] = {}
        literal_index: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        templates: list[tuple[re.Pattern[str], int, str]] = []
        ignored_db = {strip_punct_ws(r["term"]) for r in ignored_rows if strip_punct_ws(r["term"])}

        for row in rows:
            entry = _row_to_entry(row)
            entries[entry.slug] = entry

            terms = [entry.title, *entry.aliases]
            for raw_term in terms:
                compiled = compile_template_regex(raw_term)
                if compiled is not None:
                    pat, anchor_len = compiled
                    templates.append((pat, anchor_len, entry.slug))
                    continue

                norm = strip_punct_ws(raw_term)
                if len(norm) < 2 or norm in DEFAULT_STOP_TERMS:
                    continue
                if _PLACEHOLDER_RE.search(raw_term):
                    # 未通过严格门槛的短占位符模板不进自动预查
                    continue
                literal_index[norm[0]].append((norm, raw_term.strip(), entry.slug))

        # 长词优先、manual 优先于 cnmeme
        for first_char, bucket in literal_index.items():
            bucket.sort(
                key=lambda item: (
                    1 if entries[item[2]].source == "manual" else 0,
                    len(item[0]),
                ),
                reverse=True,
            )
        templates.sort(
            key=lambda item: (
                1 if entries[item[2]].source == "manual" else 0,
                item[1],
            ),
            reverse=True,
        )

        self._entries = entries
        self._literal_index = literal_index
        self._templates = templates
        self._ignored_db = ignored_db

    def upsert_entries(self, items: list[MemeEntry], *, overwrite_manual: bool = False) -> int:
        if not items:
            return 0
        written = 0
        with self._connect() as conn:
            for item in items:
                if not item.slug or not item.title:
                    continue
                existing = conn.execute(
                    "SELECT source, content_text FROM memes WHERE slug = ?",
                    (item.slug,),
                ).fetchone()
                if existing and existing["source"] == "manual" and not overwrite_manual:
                    continue
                content_text = item.content_text or (existing["content_text"] if existing else "")
                conn.execute(
                    """
                    INSERT INTO memes(
                        slug, title, summary, content_text,
                        tags_json, aliases_json, keywords_json, updated_at, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slug) DO UPDATE SET
                        title = excluded.title,
                        summary = excluded.summary,
                        content_text = CASE
                            WHEN excluded.content_text != '' THEN excluded.content_text
                            ELSE memes.content_text
                        END,
                        tags_json = excluded.tags_json,
                        aliases_json = excluded.aliases_json,
                        keywords_json = excluded.keywords_json,
                        updated_at = excluded.updated_at,
                        source = excluded.source
                    """,
                    (
                        item.slug,
                        item.title,
                        item.summary,
                        content_text,
                        json.dumps(item.tags, ensure_ascii=False),
                        json.dumps(item.aliases, ensure_ascii=False),
                        json.dumps(item.keywords, ensure_ascii=False),
                        item.updated_at,
                        item.source,
                    ),
                )
                written += 1
        return written

    def add_manual_entry(self, title: str, meaning: str) -> MemeEntry:
        clean_title = title.strip()
        slug = f"manual:{clean_title}"
        entry = MemeEntry(
            slug=slug,
            title=clean_title,
            summary=meaning.strip(),
            content_text=meaning.strip(),
            tags=["群自定义"],
            aliases=[],
            keywords=[],
            updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            source="manual",
        )
        self.upsert_entries([entry], overwrite_manual=True)
        self.reload_index()
        return entry

    def delete_entry_by_title(self, title: str) -> int:
        target = title.strip()
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM memes WHERE title = ? OR slug = ? OR slug = ?",
                (target, target, f"manual:{target}"),
            )
            deleted = cur.rowcount
        if deleted:
            self.reload_index()
        return deleted

    def add_ignored_term(self, term: str) -> bool:
        norm = strip_punct_ws(term)
        if not norm:
            return False
        with self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO ignored_terms(term) VALUES (?)", (norm,))
        self.reload_index()
        return True

    def remove_ignored_term(self, term: str) -> bool:
        norm = strip_punct_ws(term)
        if not norm:
            return False
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM ignored_terms WHERE term = ?", (norm,))
            changed = cur.rowcount > 0
        if changed:
            self.reload_index()
        return changed

    def stats(self) -> dict[str, Any]:
        total = len(self._entries)
        manual_count = sum(1 for e in self._entries.values() if e.source == "manual")
        return {
            "total": total,
            "manual": manual_count,
            "templates": len(self._templates),
            "ignored": len(self._ignored_db),
            "full_sync_done": self.get_meta("full_sync_done", "0") == "1",
            "resume_offset": int(self.get_meta("sync_resume_offset", "0") or 0),
            "last_max_updated_at": self.get_meta("last_max_updated_at", ""),
            "last_sync_at": self.get_meta("last_sync_at", ""),
        }

    def match_for_preload(
        self,
        raw_text: str,
        *,
        wake_words: list[str] | tuple[str, ...] = (),
        extra_ignored: list[str] | tuple[str, ...] = (),
        max_hits: int = 2,
    ) -> list[tuple[str, MemeEntry]]:
        """在扫描副本中匹配本地词条与句式模版，返回 [(命中文本, MemeEntry), ...]。"""
        copies = build_scan_copies(raw_text, wake_words)
        if not copies or max_hits <= 0:
            return []

        ignored = set(self._ignored_db)
        ignored.update(strip_punct_ws(t) for t in extra_ignored if strip_punct_ws(t))
        ignored.update(DEFAULT_STOP_TERMS)

        hits: list[tuple[int, int, str, MemeEntry]] = []
        seen_slugs: set[str] = set()

        # 1. 占位符句式模版优先（如「帮帮我！XX先生」）
        for copy_text in copies:
            for pat, anchor_len, slug in self._templates:
                entry = self._entries.get(slug)
                if not entry or slug in seen_slugs:
                    continue
                if strip_punct_ws(entry.title) in ignored:
                    continue
                m = pat.search(copy_text)
                if m:
                    matched_text = m.group(0).strip()
                    seen_slugs.add(slug)
                    hits.append((1 if entry.source == "manual" else 0, anchor_len + 10, matched_text, entry))
                    if len(hits) >= max_hits * 2:
                        break

        # 2. 字面词典索引匹配
        for copy_text in copies:
            norm_text = strip_punct_ws(copy_text)
            n = len(norm_text)
            for idx, ch in enumerate(norm_text):
                bucket = self._literal_index.get(ch)
                if not bucket:
                    continue
                for norm_term, orig_term, slug in bucket:
                    if slug in seen_slugs or norm_term in ignored:
                        continue
                    tlen = len(norm_term)
                    if idx + tlen > n or norm_text[idx : idx + tlen] != norm_term:
                        continue
                    if norm_term.isascii():
                        prev_ok = idx == 0 or not norm_text[idx - 1].isalnum()
                        next_ok = idx + tlen == n or not norm_text[idx + tlen].isalnum()
                        if not (prev_ok and next_ok):
                            continue
                    entry = self._entries.get(slug)
                    if entry:
                        seen_slugs.add(slug)
                        hits.append((1 if entry.source == "manual" else 0, tlen, orig_term, entry))
                        break

        hits.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [(matched, entry) for _, _, matched, entry in hits[:max_hits]]

    def find_local(self, query: str, *, wake_words: list[str] | tuple[str, ...] = ()) -> list[MemeEntry]:
        """按候选词检索本地 SQLite 与模版索引。"""
        candidates = split_query_candidates(query, wake_words)
        if not candidates:
            return []

        results: list[MemeEntry] = []
        seen: set[str] = set()

        def add_entry(e: MemeEntry) -> None:
            if e.slug not in seen:
                seen.add(e.slug)
                results.append(e)

        # 1. 精确标题/别名命中（优先 manual）
        cand_norms = [strip_punct_ws(c) for c in candidates if strip_punct_ws(c)]
        ordered_entries = sorted(
            self._entries.values(),
            key=lambda e: 1 if e.source == "manual" else 0,
            reverse=True,
        )
        for cand_norm in cand_norms:
            for e in ordered_entries:
                titles = [strip_punct_ws(e.title), *(strip_punct_ws(a) for a in e.aliases)]
                if cand_norm in titles:
                    add_entry(e)

        # 2. 模板匹配与字面预查命中
        for _, entry in self.match_for_preload(query, wake_words=wake_words, extra_ignored=(), max_hits=5):
            add_entry(entry)

        # 3. 模糊包含匹配（兜底短词如「帮帮我」匹配「帮帮我！XX先生」）
        if not results:
            for cand_norm in cand_norms:
                if len(cand_norm) < 2:
                    continue
                for e in ordered_entries:
                    tn = strip_punct_ws(e.title)
                    if cand_norm in tn or tn in cand_norm:
                        add_entry(e)
                        if len(results) >= 5:
                            break
        return results[:5]

    async def fetch_api_json(
        self,
        session: aiohttp.ClientSession,
        path_or_params: str | dict[str, Any],
        timeout_sec: float = 4.0,
    ) -> dict[str, Any]:
        if isinstance(path_or_params, str):
            url = path_or_params
            params = None
        else:
            url = CNMEME_API_BASE
            params = {k: str(v) for k, v in path_or_params.items() if v is not None and v != ""}
        async with session.get(
            url,
            params=params,
            headers={"User-Agent": CNMEME_USER_AGENT, "Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=timeout_sec),
        ) as resp:
            if resp.status in (429, 502, 503, 504):
                raise _RetryableHttpError(
                    resp.status,
                    _parse_retry_after(resp.headers.get("Retry-After")),
                )
            if resp.status != 200:
                raise RuntimeError(f"cnmeme.wiki HTTP {resp.status}")
            return await resp.json()

    async def _fetch_sync_page_with_retry(
        self,
        session: aiohttp.ClientSession,
        offset: int,
        timeout_sec: float,
        retry_delays: tuple[float, ...] = (5.0, 15.0, 30.0),
    ) -> dict[str, Any]:
        attempt = 0
        while True:
            try:
                return await self.fetch_api_json(
                    session,
                    {"limit": PAGE_LIMIT, "offset": offset},
                    timeout_sec=timeout_sec,
                )
            except (_RetryableHttpError, aiohttp.ClientError, TimeoutError) as exc:
                if attempt >= len(retry_delays):
                    raise
                retry_after = getattr(exc, "retry_after", 0.0)
                wait_sec = max(retry_delays[attempt], min(retry_after, 60.0))
                attempt += 1
                await asyncio.sleep(wait_sec)

    async def lookup_online(
        self,
        query: str,
        *,
        session: aiohttp.ClientSession,
        timeout_sec: float = 4.0,
        wake_words: list[str] | tuple[str, ...] = (),
    ) -> MemeEntry | None:
        """拆词直查 cnmeme.wiki 公开接口，拉取详情并写入本地缓存。"""
        candidates = split_query_candidates(query, wake_words)
        if not candidates:
            return None

        best_entry: MemeEntry | None = None
        for cand in candidates[:3]:
            if len(cand) > 16:
                continue
            try:
                data = await self.fetch_api_json(
                    session,
                    {"q": cand, "limit": 8},
                    timeout_sec=timeout_sec,
                )
            except Exception:
                continue
            items = data.get("items") or []
            parsed = [_item_from_api(it) for it in items if isinstance(it, dict)]
            relevant = [e for e in parsed if is_relevant_api_item(candidates, e)]
            if not relevant:
                continue
            # 优先精确同名，否则取最先命中相关项
            cand_norm = strip_punct_ws(cand)
            best_entry = next(
                (e for e in relevant if strip_punct_ws(e.title) == cand_norm),
                relevant[0],
            )
            break

        if best_entry is None:
            return None

        # 补拉详情正文并落盘缓存
        if not best_entry.content_text and best_entry.slug:
            best_entry = await self.enrich_detail(best_entry, session=session, timeout_sec=timeout_sec)

        await asyncio.to_thread(self.upsert_entries, [best_entry])
        async with self._index_lock:
            self.reload_index()
        return self._entries.get(best_entry.slug, best_entry)

    async def enrich_detail(
        self,
        entry: MemeEntry,
        *,
        session: aiohttp.ClientSession,
        timeout_sec: float = 4.0,
    ) -> MemeEntry:
        if entry.source == "manual" or entry.content_text or not entry.slug:
            return entry
        try:
            url = f"{CNMEME_API_BASE}/{quote(entry.slug, safe='')}"
            detail_data = await self.fetch_api_json(session, url, timeout_sec=timeout_sec)
            item = detail_data.get("item") if isinstance(detail_data, dict) else None
            if isinstance(item, dict):
                enriched = _item_from_api(item)
                await asyncio.to_thread(self.upsert_entries, [enriched])
                async with self._index_lock:
                    self.reload_index()
                return self._entries.get(enriched.slug, enriched)
        except Exception:
            pass
        return entry

    async def sync_from_online(
        self,
        session: aiohttp.ClientSession,
        *,
        full: bool = False,
        timeout_sec: float = 8.0,
        max_pages: int = 350,
        page_delay_sec: float = 0.8,
        retry_delays: tuple[float, ...] = (5.0, 15.0, 30.0),
    ) -> dict[str, Any]:
        """按 updated_at 倒序分页拉取 cnmeme.wiki，支持 503 退避与断点续传。"""
        async with self._sync_lock:
            full_done = self.get_meta("full_sync_done", "0") == "1"
            is_incremental = (not full) and full_done
            watermark = normalize_iso_utc(self.get_meta("last_max_updated_at", "")) if is_incremental else ""
            newest_seen = normalize_iso_utc(self.get_meta("last_max_updated_at", ""))

            if full:
                self.set_meta("sync_resume_offset", "0")
                self.set_meta("sync_pending_watermark", "")
                offset = 0
                pending_watermark = ""
            elif is_incremental:
                offset = 0
                pending_watermark = ""
            else:
                offset = max(0, int(self.get_meta("sync_resume_offset", "0") or 0))
                pending_watermark = normalize_iso_utc(self.get_meta("sync_pending_watermark", ""))

            fetched_pages = 0
            upserted = 0
            reached_end = False

            try:
                while fetched_pages < max_pages:
                    data = await self._fetch_sync_page_with_retry(
                        session,
                        offset=offset,
                        timeout_sec=timeout_sec,
                        retry_delays=retry_delays,
                    )
                    raw_items = data.get("items") or []
                    if not raw_items:
                        reached_end = True
                        break

                    entries = [_item_from_api(it) for it in raw_items if isinstance(it, dict)]
                    for e in entries:
                        if e.updated_at and e.updated_at > newest_seen:
                            newest_seen = e.updated_at
                        if (not is_incremental) and offset == 0 and e.updated_at and e.updated_at > pending_watermark:
                            pending_watermark = e.updated_at

                    if watermark:
                        fresh = [e for e in entries if not e.updated_at or e.updated_at >= watermark]
                        if fresh:
                            upserted += await asyncio.to_thread(self.upsert_entries, fresh)
                        if any(e.updated_at and e.updated_at < watermark for e in entries):
                            reached_end = True
                            break
                    else:
                        upserted += await asyncio.to_thread(self.upsert_entries, entries)

                    fetched_pages += 1
                    has_more = bool(data.get("has_more"))
                    if not has_more:
                        reached_end = True
                        break

                    offset += PAGE_LIMIT
                    if not is_incremental and fetched_pages % 5 == 0:
                        self.set_meta("sync_resume_offset", str(offset))
                        if pending_watermark:
                            self.set_meta("sync_pending_watermark", pending_watermark)
                        async with self._index_lock:
                            self.reload_index()

                    if page_delay_sec > 0:
                        await asyncio.sleep(page_delay_sec)
            finally:
                if not is_incremental:
                    if reached_end:
                        final_wm = max(newest_seen, pending_watermark)
                        if final_wm:
                            self.set_meta("last_max_updated_at", final_wm)
                        self.set_meta("full_sync_done", "1")
                        self.set_meta("sync_resume_offset", "0")
                        self.set_meta("sync_pending_watermark", "")
                    else:
                        self.set_meta("sync_resume_offset", str(offset))
                        if pending_watermark:
                            self.set_meta("sync_pending_watermark", pending_watermark)
                elif newest_seen:
                    self.set_meta("last_max_updated_at", newest_seen)

                self.set_meta("last_sync_at", time.strftime("%Y-%m-%d %H:%M:%S"))
                async with self._index_lock:
                    self.reload_index()

            return {
                "mode": "incremental" if is_incremental else "full",
                "pages": fetched_pages,
                "upserted": upserted,
                "total": len(self._entries),
                "completed": reached_end,
            }
