"""cnmeme.wiki 轻量在线查梗 + 句式模版预查临时注入插件。"""

from __future__ import annotations

import asyncio
import contextlib
import re
from pathlib import Path

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.agent.message import TextPart
from astrbot.core.star.filter.command import GreedyStr

from .meme_store import CNMEME_API_BASE, MemeStore

_CONTEXT_LINE_RE = re.compile(r"^\[[^\]]+/\d{2}:\d{2}:\d{2}\]:\s*(.+)$")


def _extract_recent_group_tail(req: ProviderRequest, limit: int = 2) -> str:
    """当用户仅发超短指代句（如 llr说说）时，补充提取最近 1～2 条群聊上下文行参与预查。"""
    chunks: list[str] = []
    for part in getattr(req, "extra_user_content_parts", None) or []:
        text = getattr(part, "text", "") if not isinstance(part, dict) else str(part.get("text", ""))
        if "--- BEGIN CONTEXT---" not in text:
            continue
        inner = text.split("--- BEGIN CONTEXT---", 1)[-1].split("--- END CONTEXT ---", 1)[0]
        lines = [line.strip() for line in inner.splitlines() if line.strip()]
        for line in lines[-limit:]:
            m = _CONTEXT_LINE_RE.match(line)
            chunks.append(m.group(1) if m else line)
    return "\n".join(chunks)


class CnMemePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        data_dir = self._resolve_data_dir()
        self.store = MemeStore(data_dir)
        self._http_session: aiohttp.ClientSession | None = None
        self._sync_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def _resolve_data_dir(self) -> Path:
        try:
            return StarTools.get_data_dir("astrbot_plugin_cnmeme")
        except Exception:
            fallback = Path(__file__).resolve().parent / "data"
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback

    def _wake_words(self) -> list[str]:
        raw = self.config.get("extra_wake_words")
        return [str(w) for w in raw] if isinstance(raw, list) else ["拉拉人", "llr", "喵喵"]

    def _ignored_terms(self) -> list[str]:
        raw = self.config.get("ignored_terms")
        return [str(w) for w in raw] if isinstance(raw, list) else []

    async def _ensure_http(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession(trust_env=True)
        return self._http_session

    async def initialize(self) -> None:
        stats = self.store.stats()
        logger.info(
            f"[cnmeme] 本地词库已加载: 共 {stats['total']} 条"
            f"（句式模版 {stats['templates']} 条，手动 {stats['manual']} 条）"
        )
        if bool(self.config.get("auto_sync", True)):
            self._sync_task = asyncio.create_task(self._background_sync_loop())

    async def _background_sync_loop(self) -> None:
        await asyncio.sleep(3)
        while not self._stop_event.is_set():
            hours = max(1, int(self.config.get("sync_interval_hours", 24) or 24))
            wait_sec = hours * 3600
            try:
                session = await self._ensure_http()
                timeout_sec = max(5.0, float(self.config.get("request_timeout_sec", 4)) * 2)
                summary = await self.store.sync_from_online(session, timeout_sec=timeout_sec)
                logger.info(
                    f"[cnmeme] 同步完成({summary['mode']}): 拉取 {summary['pages']} 页，"
                    f"更新 {summary['upserted']} 条，当前总计 {summary['total']} 条"
                )
                if not summary.get("completed"):
                    wait_sec = 120
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[cnmeme] 后台同步 cnmeme.wiki 受阻，10 分钟后从断点继续（不影响聊天）: {exc}")
                wait_sec = 600

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=wait_sec)
            except TimeoutError:
                continue

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        if not bool(self.config.get("preload_enabled", True)):
            return

        prompt = (getattr(req, "prompt", None) or "").strip()
        if not prompt or prompt.startswith("/"):
            return

        max_hits = max(1, min(4, int(self.config.get("max_preload_hits", 2) or 2)))
        max_chars = max(60, int(self.config.get("max_hint_chars", 160) or 160))
        wake_words = self._wake_words()
        ignored = self._ignored_terms()

        hits = self.store.match_for_preload(
            prompt,
            wake_words=wake_words,
            extra_ignored=ignored,
            max_hits=max_hits,
        )

        # 若主消息很短（如 "llr说说"）且未占满名额，补充扫描紧邻的 1~2 条群聊记录
        if len(hits) < max_hits and len(prompt) <= 18:
            tail_text = _extract_recent_group_tail(req, limit=2)
            if tail_text:
                seen = {entry.slug for _, entry in hits}
                extra_hits = self.store.match_for_preload(
                    tail_text,
                    wake_words=wake_words,
                    extra_ignored=ignored,
                    max_hits=max_hits,
                )
                for matched, entry in extra_hits:
                    if entry.slug not in seen:
                        hits.append((matched, entry))
                        seen.add(entry.slug)
                    if len(hits) >= max_hits:
                        break

        if not hits:
            return

        lines = [
            "[梗词参考·仅作本轮理解，绝不直接复述词条或自称查了词库；若群友是在聊正常日常词本义（如真喝啤酒）则忽略对应条目]"
        ]
        for matched, entry in hits[:max_hits]:
            hint = entry.best_hint(max_chars=max_chars)
            lines.append(f"- 命中「{matched}」（词条《{entry.title}》）：{hint}")

        req.extra_user_content_parts.append(
            TextPart(text="\n".join(lines)).mark_as_temp()
        )

    @filter.llm_tool(name="search_meme_wiki")
    async def search_meme_wiki(self, event: AstrMessageEvent, query: str) -> str:
        """查询中文网络热梗、谐音黑话、缩写或流行句式模版（数据源：本地词典与 cnmeme.wiki）。

        当群友把常见词用在奇怪的吐槽位置（如「这xxx扎啤吧」）、或遇到不明白的网络热梗、二创黑话、句式（如「帮帮我，xx先生」）时调用。
        请优先传入简短核心词或模板前半段（例如传「扎啤」「帮帮我」），不要把整段长句一起传入。

        Args:
            query(string): 要查询的网络热梗、黑话或模板关键词。
        """
        q = (query or "").strip()
        if not q:
            return "查询词为空，请传入具体的梗或黑话关键词。"

        wake_words = self._wake_words()
        local_hits = self.store.find_local(q, wake_words=wake_words)
        online_ok = bool(self.config.get("online_fallback", True))
        timeout_sec = max(1.0, float(self.config.get("request_timeout_sec", 4) or 4))

        if local_hits:
            top = local_hits[0]
            if online_ok and not top.content_text:
                session = await self._ensure_http()
                top = await self.store.enrich_detail(top, session=session, timeout_sec=timeout_sec)
            return top.format_detail()

        if online_ok:
            session = await self._ensure_http()
            online_hit = await self.store.lookup_online(
                q,
                session=session,
                timeout_sec=timeout_sec,
                wake_words=wake_words,
            )
            if online_hit:
                return online_hit.format_detail()

        return f"在本地与 cnmeme.wiki 均未检索到「{q}」的可靠释义，请勿臆测，可转用网页搜索或向群友确认。"

    @filter.command("查梗", alias={"梗", "meme"})
    async def cmd_lookup_meme(self, event: AstrMessageEvent, query: GreedyStr):
        """手动查询词条（优先本地，未命中可直连 cnmeme.wiki）。"""
        q = str(query).strip()
        if not q:
            yield event.plain_result("用法：/查梗 <词条>，例如：/查梗 扎啤")
            return
        res = await self.search_meme_wiki(event, q)
        yield event.plain_result(res)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("meme_add")
    async def cmd_meme_add(self, event: AstrMessageEvent, title: str, meaning: GreedyStr):
        """管理员手动录入或覆盖群黑话（格式：/meme_add 词条 含义）。"""
        entry = self.store.add_manual_entry(title, str(meaning))
        yield event.plain_result(f"已收录自定义词条《{entry.title}》：{entry.summary}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("meme_del")
    async def cmd_meme_del(self, event: AstrMessageEvent, title: GreedyStr):
        """管理员删除指定词条。"""
        count = self.store.delete_entry_by_title(str(title))
        yield event.plain_result(f"已删除 {count} 条匹配词条。" if count else "未找到该词条。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("meme_ignore")
    async def cmd_meme_ignore(self, event: AstrMessageEvent, term: GreedyStr):
        """将某个容易误触的词加入自动预查黑名单。"""
        ok = self.store.add_ignored_term(str(term))
        yield event.plain_result(
            f"已屏蔽「{str(term).strip()}」的自动预查注入。" if ok else "词条为空。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("meme_unignore")
    async def cmd_meme_unignore(self, event: AstrMessageEvent, term: GreedyStr):
        """从自动预查黑名单移除。"""
        ok = self.store.remove_ignored_term(str(term))
        yield event.plain_result(f"已取消屏蔽。" if ok else "该词不在黑名单中。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("meme_sync")
    async def cmd_meme_sync(self, event: AstrMessageEvent, mode: str = ""):
        """手动同步 cnmeme.wiki（可选参数 full 强制全量重拉）。"""
        full = mode.strip().lower() == "full"
        yield event.plain_result(
            f"开始{'全量' if full else '增量'}同步 {CNMEME_API_BASE}，完成后会回复结果…"
        )
        session = await self._ensure_http()
        summary = await self.store.sync_from_online(
            session,
            full=full,
            timeout_sec=max(6.0, float(self.config.get("request_timeout_sec", 4)) * 2),
        )
        yield event.plain_result(
            f"同步完成（{summary['mode']}）：拉取 {summary['pages']} 页，"
            f"写入/更新 {summary['upserted']} 条，本地现共 {summary['total']} 条。"
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("meme_status")
    async def cmd_meme_status(self, event: AstrMessageEvent):
        """查看本地词库统计。"""
        s = self.store.stats()
        init_state = (
            "已完成"
            if s["full_sync_done"]
            else f"同步中（断点 offset={s['resume_offset']}）"
        )
        yield event.plain_result(
            f"本地梗库：{s['total']} 条（模版 {s['templates']} 条，手动 {s['manual']} 条，屏蔽词 {s['ignored']} 个）\n"
            f"全量初始化：{init_state}\n"
            f"最近词条时间：{s['last_max_updated_at'] or '无'}\n"
            f"上次同步：{s['last_sync_at'] or '未同步'}"
        )

    async def terminate(self) -> None:
        self._stop_event.set()
        if self._sync_task and not self._sync_task.done():
            self._sync_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sync_task
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
