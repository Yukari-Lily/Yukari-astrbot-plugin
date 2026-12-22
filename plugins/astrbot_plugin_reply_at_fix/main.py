"""aiocqhttp 回复消息自动 @ 修复 + 关键词任意位置唤醒（不剥离原文）插件"""

import re
from sys import maxsize

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Plain, Reply
from astrbot.api.star import Context, Star
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)

# 独立唤醒词（不依赖主配置 wake_prefix，避免主程序把句首 llr / 拉拉人 切掉）
EXTRA_WAKE_WORDS = ("拉拉人", "llr")

# 唤醒词黑名单：先屏蔽黑名单词再检测唤醒词（若屏蔽后仍含 llr/拉拉人，或被 @/回复，仍会触发）
IGNORE_WAKE_WORDS = ("zllr",)

# 若主配置 wake_prefix 里还保留了除 "/" 以外的其他非命令唤醒词，也会兼容合并；排除 "/" 防网址/路径误触
EXCLUDE_WAKE_PREFIXES = {"/"}


def _get_active_keywords(cfg: AstrBotConfig | dict | None) -> list[str]:
    keywords: list[str] = []
    seen: set[str] = set()
    raw: list[object] = list(EXTRA_WAKE_WORDS)
    if cfg:
        raw.extend(cfg.get("wake_prefix") or [])
    for kw in raw:
        s = str(kw).strip()
        if not s or s in EXCLUDE_WAKE_PREFIXES:
            continue
        key = s.lower() if s.isascii() else s
        if key not in seen:
            seen.add(key)
            keywords.append(s)
    return keywords


def _compile_kw_pattern(keywords: list[str]) -> re.Pattern[str] | None:
    ordered = sorted({kw.strip() for kw in keywords if kw and kw.strip()}, key=len, reverse=True)
    if not ordered:
        return None
    parts = [f"(?i:{re.escape(kw)})" if kw.isascii() else re.escape(kw) for kw in ordered]
    return re.compile("|".join(parts))


def _restore_core_wake_prefix(
    message_str: str, messages: list, consumed: str | None, active_keywords: list[str]
) -> tuple[str, str | None]:
    """若主配置 wake_prefix 仍残留 llr/拉拉人 被核心切掉，按原消息空白分隔还原并清除标记。"""
    if not consumed or consumed in EXCLUDE_WAKE_PREFIXES:
        return message_str, consumed
    target = consumed.lower() if consumed.isascii() else consumed
    active_norm = {kw.lower() if kw.isascii() else kw for kw in active_keywords}
    if target not in active_norm:
        return message_str, consumed

    first_plain = ""
    for seg in messages or []:
        if isinstance(seg, Plain) and getattr(seg, "text", None):
            stripped = seg.text.lstrip()
            if stripped:
                first_plain = stripped
                break

    sep = ""
    if first_plain.lower().startswith(consumed.lower()):
        after = first_plain[len(consumed) :]
        sep = after[: len(after) - len(after.lstrip(" \t"))]

    cur = message_str or ""
    if cur:
        if cur.lower().startswith(consumed.lower()):
            return cur, None
        return f"{consumed}{sep}{cur}", None
    return consumed, None


def fix_reply_at(abm):
    """就地修正 abm.message_str，返回 abm。"""
    if not abm or not getattr(abm, "message", None) or len(abm.message) < 2:
        return abm

    first, second = abm.message[0], abm.message[1]
    if not (isinstance(first, Reply) and isinstance(second, At)):
        return abm

    at_qq = str(second.qq)
    # @机器人 / @全体 由适配器和唤醒逻辑自己处理，这里不碰
    if at_qq in (str(abm.self_id), "all"):
        return abm
    # 只处理"回复自动带上的 @"：@ 的对象必须是被回复者
    if at_qq != str(getattr(first, "sender_id", "")):
        return abm

    token = f"@{second.name}({second.qq})"
    if token in abm.message_str:
        abm.message_str = abm.message_str.replace(token, "", 1).strip()
    return abm


class KeywordWakeFilter(filter.CustomFilter):
    """使用独立唤醒词列表在消息任意位置命中即唤醒（仅屏蔽黑名单词，不剥离原文）。"""

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        if event.is_at_or_wake_command:
            return False

        text = (event.get_message_str() or "").strip()
        if not text:
            return False

        # 先用空字符屏蔽黑名单词，避免替换成空串后前后字符拼出假唤醒词（如 llzllrr -> llr）
        blacklist_pattern = _compile_kw_pattern(list(IGNORE_WAKE_WORDS))
        if blacklist_pattern is not None:
            text = blacklist_pattern.sub("\x00", text)

        pattern = _compile_kw_pattern(_get_active_keywords(cfg))
        if pattern is None or not pattern.search(text):
            return False

        event.is_at_or_wake_command = True
        return True


class ReplyAtFix(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        self._orig = AiocqhttpAdapter.convert_message
        orig = self._orig

        async def patched(adapter_self, event):
            abm = await orig(adapter_self, event)
            try:
                return fix_reply_at(abm)
            except Exception:
                logger.exception("[reply_at_fix] 处理失败，保持原样")
                return abm

        AiocqhttpAdapter.convert_message = patched
        logger.info("[reply_at_fix] 已补丁 AiocqhttpAdapter.convert_message")

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=maxsize - 1)
    async def on_restore_core_prefix(self, event: AstrMessageEvent):
        """兜底：若主配置 wake_prefix 仍未移除 llr/拉拉人 而被核心切掉，原地还原且绝不剥词。"""
        consumed = event.get_extra("_consumed_wake_prefix")
        if not consumed:
            return
        cfg = self.context.get_config(umo=event.unified_msg_origin)
        restored, new_consumed = _restore_core_wake_prefix(
            event.get_message_str() or "",
            event.get_messages(),
            consumed,
            _get_active_keywords(cfg),
        )
        if new_consumed is None:
            event.message_str = restored
            event.set_extra("_consumed_wake_prefix", None)

    @filter.custom_filter(KeywordWakeFilter)
    async def on_keyword_wake(self, event: AstrMessageEvent):
        """命中关键词后不拦截流程，交由后续阶段触发默认对话。"""
        return

    async def terminate(self):
        AiocqhttpAdapter.convert_message = self._orig
        logger.info("[reply_at_fix] 已还原 AiocqhttpAdapter.convert_message")