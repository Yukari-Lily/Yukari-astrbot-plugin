"""精确识图插件（astrbot_plugin_picfinder v2.0）。

已与通用浏览器 (`astrbot_plugin_browser`) 和混合代理 (`astrbot_plugin_proxy`) 解耦：
* 通过 AstrBot 的 `context.get_registered_star()` 在运行时动态联动（支持任意加载顺序与优雅降级）；
* 整合并适配自 PicImageSearch (MIT) 的多图源引擎：
  Google Lens、SauceNAO、IQDB / IQDB 3D、E-Hentai、TraceMoe、AnimeTrace、Ascii2D、Bing、BaiDu、Yandex；
* 保留原版 HoshinoBot `picfinder_take` 触发规则与合并转发格式。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .core.deps import require as _require_deps
from .core.egress import probe
from .core.image import ImageInput
from .core.legacy_format import LegacyBlock, build_legacy_blocks
from .core.net import HttpClient
from .core.pipeline import Pipeline, PipelineConfig
from .core.trigger import is_bare_keyword, keyword_hit, should_search
from .message_utils import resolve_event_image

_require_deps()

_REGISTER_VERSION = "2.0.0"
_REPO = "https://github.com/Yukari-Lily/Yukari-astrbot-plugin/tree/plugin-picfinder"
_DEFAULT_TRIGGERS = ("识图", "搜图", "查图", "找图", "识图喵")
_LENS_SAFE_SEARCH = False
_LENS_INCLUDE_VISUAL = True
_ENGINE_TIMEOUT = 45.0
_SAUCENAO_THRESHOLD = 65.0
_MAX_RESULTS = 3
_BOT_NICKNAME = "picfinder"
_BROWSER_PLUGIN_NAME = "astrbot_plugin_browser"
_PROXY_PLUGIN_NAME = "astrbot_plugin_proxy"


@dataclass
class _BatchSession:
    user_id: str
    expires: float
    count: int
    task: Optional[asyncio.Task] = None


@register("astrbot_plugin_picfinder", "Yukari Lily", "多图源精确识图（含 PicImageSearch 引擎适配）", _REGISTER_VERSION, _REPO)
class PicFinderPlugin(Star):
    """以图搜图：先找精确出处，找不到就直说找不到。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.max_results = _MAX_RESULTS
        self.chain_reply = True
        self.thumb_on = True
        self.result_num = max(1, min(5, _as_int(config.get("per_engine_results", 2), 2)))
        self.batch_timeout = max(10, _as_int(config.get("batch_timeout", 60), 60))
        self.bot_nickname = _BOT_NICKNAME
        self.image_client = HttpClient(proxy="", timeout=8.0)
        self.pipeline = Pipeline(
            self._build_pipeline_config(),
            browser_provider=self._resolve_browser_manager,
            proxy_provider=self._resolve_proxy_url,
        )
        self.triggers = tuple(sorted(_DEFAULT_TRIGGERS, key=len, reverse=True))
        self._batches: Dict[str, _BatchSession] = {}
        self._egress_task: Optional[asyncio.Task] = None
        self._start_egress_log()
        cfg = self.pipeline.config
        logger.info(
            f"picfinder v{_REGISTER_VERSION} 已加载："
            f"Lens={cfg.lens_backend}, SauceNAO={cfg.enable_saucenao}, IQDB={cfg.enable_iqdb}, "
            f"IQDB3D={cfg.enable_iqdb_3d}, EHentai={cfg.enable_ehentai}, TraceMoe={cfg.enable_tracemoe}, "
            f"AnimeTrace={cfg.enable_animetrace}, Ascii2D={cfg.enable_ascii2d}, "
            f"Bing={cfg.enable_bing}, BaiDu={cfg.enable_baidu}, Yandex={cfg.enable_yandex}"
        )

    def _build_pipeline_config(self) -> PipelineConfig:
        cfg = self.config
        return PipelineConfig(
            lens_backend="auto" if bool(cfg.get("enable_lens", True)) else "off",
            lens_safe_search=_LENS_SAFE_SEARCH,
            lens_include_visual=_LENS_INCLUDE_VISUAL,
            enable_yandex=bool(cfg.get("enable_yandex", True)),
            yandex_family_filter=False,
            enable_saucenao=bool(cfg.get("enable_saucenao", True)),
            enable_iqdb=bool(cfg.get("enable_iqdb", True)),
            enable_iqdb_3d=bool(cfg.get("enable_iqdb_3d", False)),
            enable_animetrace=bool(cfg.get("enable_animetrace", True)),
            enable_ehentai=bool(cfg.get("enable_ehentai", False)),
            enable_bing=bool(cfg.get("enable_bing", True)),
            enable_baidu=bool(cfg.get("enable_baidu", True)),
            enable_ascii2d=bool(cfg.get("enable_ascii2d", True)),
            ascii2d_bovw=True,
            saucenao_api_key=str(cfg.get("saucenao_api_key", "") or "").strip(),
            saucenao_threshold=_SAUCENAO_THRESHOLD,
            enable_tracemoe=bool(cfg.get("enable_tracemoe", True)),
            verify_sources=True,
            max_results=_MAX_RESULTS,
            engine_timeout=_ENGINE_TIMEOUT,
            proxy="",
        )

    # ------------------------------------------------------------------
    # 跨插件动态联动（proxy / browser）
    # ------------------------------------------------------------------
    def _get_star_cls(self, name: str):
        try:
            star = self.context.get_registered_star(name)
        except Exception:
            return None
        if star is None or not getattr(star, "activated", False):
            return None
        return getattr(star, "star_cls", None)

    async def _resolve_proxy_url(self) -> str:
        raw = str(self.config.get("proxy", "inherit") or "inherit").strip()
        lowered = raw.lower()
        if lowered in ("", "direct", "none", "off"):
            return ""
        if lowered == "inherit":
            proxy_star = self._get_star_cls(_PROXY_PLUGIN_NAME)
            if proxy_star is None:
                return ""
            if hasattr(proxy_star, "ensure_started"):
                return str(await proxy_star.ensure_started() or "").strip()
            if hasattr(proxy_star, "get_proxy_url"):
                return str(proxy_star.get_proxy_url() or "").strip()
            return ""
        if _is_proxy_url(raw):
            return raw
        logger.warning(f"picfinder: proxy 不是 URL/inherit/direct（如需 SS/Trojan 请安装 astrbot_plugin_proxy）: {raw}")
        return ""

    async def _resolve_browser_manager(self, proxy_url: str) -> Optional[object]:
        browser_star = self._get_star_cls(_BROWSER_PLUGIN_NAME)
        if browser_star is None or not hasattr(browser_star, "get_browser_manager"):
            return None
        browser_proxy = (proxy_url or "").replace("socks5h://", "socks5://")
        return browser_star.get_browser_manager(browser_proxy, persist=True)

    # ------------------------------------------------------------------
    # 出口自检
    # ------------------------------------------------------------------
    def _start_egress_log(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._egress_task = loop.create_task(self._log_egress())

    async def _log_egress(self) -> None:
        try:
            proxy_url = await self._resolve_proxy_url()
            if not proxy_url:
                return
            client = HttpClient(proxy=proxy_url, timeout=8.0)
            try:
                via = await probe(client)
            finally:
                await client.close()
            direct = await probe(self.image_client)
        except Exception as exc:
            logger.debug(f"picfinder: 出口自检失败 {exc}")
            return
        if via.ok:
            extra = ""
            direct_text = "探测失败"
            if direct is not None and direct.ok:
                direct_text = direct.line()
                if direct.ip == via.ip:
                    extra = "（与直连同 IP，代理可能没生效）"
            logger.info(f"picfinder: 代理出口 {via.line()}｜直连 {direct_text}{extra}")
        else:
            logger.warning(f"picfinder: 代理出口探测失败: {via.error}")

    async def terminate(self) -> None:
        if self._egress_task and not self._egress_task.done():
            self._egress_task.cancel()
            try:
                await self._egress_task
            except (asyncio.CancelledError, Exception):
                pass
        for key in list(self._batches):
            self._finish_batch(key)
        try:
            await self.pipeline.close()
        except Exception as exc:  # pragma: no cover
            logger.debug(f"picfinder: 关闭失败 {exc}")
        try:
            await self.image_client.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 原版触发规则
    # ------------------------------------------------------------------
    def _clean_text(self, event: AstrMessageEvent) -> str:
        return (event.message_str or "").strip().lstrip("/").strip()

    def _plain_text(self, event: AstrMessageEvent) -> str:
        parts = []
        for segment in event.get_messages():
            if isinstance(segment, Comp.Plain):
                parts.append(str(getattr(segment, "text", "") or ""))
        return "".join(parts)

    def _thanks_hit(self, text: str) -> bool:
        return "我都不看这些的喵" in text

    def _has_reply(self, event: AstrMessageEvent) -> bool:
        return any(isinstance(segment, Comp.Reply) for segment in event.get_messages())

    def _chat_key(self, event: AstrMessageEvent) -> str:
        chat = str(event.get_group_id() or event.get_sender_id() or "")
        platform = ""
        try:
            platform = str(event.get_platform_id() or "")
        except Exception:
            platform = ""
        if platform and chat:
            return f"{platform}|{chat}"
        return chat or str(event.unified_msg_origin or event.get_session_id())

    def _sender(self, event: AstrMessageEvent) -> str:
        return str(event.get_sender_id() or "")

    # ------------------------------------------------------------------
    # 消息入口
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_message(self, event: AstrMessageEvent):
        text = self._clean_text(event)
        key = self._chat_key(event)
        uid = self._sender(event)
        session = self._batches.get(key)

        if self._thanks_hit(text):
            event.stop_event()
            async for result in self._handle_thanks(event, key, uid):
                yield result
            return

        keyword = keyword_hit(text, self.triggers)
        in_batch = bool(session and session.user_id == uid)
        if not keyword and not in_batch:
            return

        image_url, local_path = await resolve_event_image(self.context, event)
        has_image = bool(image_url or local_path)

        if has_image:
            if in_batch:
                async for result in self._handle_batch_image(event, key, session, image_url, local_path, uid):
                    yield result
                return
            if should_search(keyword=keyword, has_image=True):
                event.stop_event()
                async for result in self._search(event, image_url, local_path):
                    yield result
            return

        bare = is_bare_keyword(self._plain_text(event), self.triggers) or is_bare_keyword(text, self.triggers)
        if keyword and bare:
            event.stop_event()
            async for result in self._handle_no_image(event, key, uid, session):
                yield result

    # ------------------------------------------------------------------
    # 连续搜图模式
    # ------------------------------------------------------------------
    async def _handle_no_image(self, event, key: str, uid: str, session: Optional[_BatchSession]):
        if self._has_reply(event):
            yield event.plain_result("未找到图片喵")
            return
        if session is not None:
            if session.user_id == uid:
                session.expires = time.monotonic() + self.batch_timeout
                yield event.plain_result("发，快发喵")
            else:
                yield event.chain_result([Comp.At(qq=session.user_id), Comp.Plain("正在搜图，请耐心等待喵~")])
            return

        session = _BatchSession(
            user_id=uid,
            expires=time.monotonic() + self.batch_timeout,
            count=0,
        )
        self._batches[key] = session
        session.task = asyncio.create_task(self._batch_timeout(key, event))
        yield event.plain_result("发，快发喵")

    async def _batch_timeout(self, key: str, event: AstrMessageEvent):
        try:
            await asyncio.sleep(self.batch_timeout)
            while key in self._batches:
                session = self._batches[key]
                remaining = session.expires - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(min(remaining, 5))
                    continue
                self._batches.pop(key, None)
                if session.count == 0:
                    await self._send_at(event, session.user_id, "我的图图呢喵？")
                else:
                    await event.send(event.plain_result(f"怎么才{session.count}张喵～"))
                return
        except asyncio.CancelledError:
            return
        except Exception as exc:  # pragma: no cover
            logger.debug(f"picfinder: 连续搜图计时器退出 {exc}")

    async def _send_at(self, event: AstrMessageEvent, uid: str, text: str) -> None:
        await event.send(event.chain_result([Comp.At(qq=uid), Comp.Plain(text)]))

    async def _handle_batch_image(self, event, key: str, session: _BatchSession, image_url, local_path, uid: str):
        session.count += 1
        session.expires = time.monotonic() + self.batch_timeout
        event.stop_event()
        async for result in self._search(event, image_url, local_path):
            yield result

    async def _handle_thanks(self, event, key: str, uid: str):
        session = self._batches.get(key)
        if session is None:
            yield event.plain_result("にゃ～")
            return
        if session.user_id != uid:
            yield event.plain_result("不能替别人结束搜图喵～")
            return
        self._finish_batch(key)
        if session.count == 0:
            yield event.plain_result("超时了喵，图图是被夹了喵？")
        else:
            yield event.plain_result(f"好喵，一共发了{session.count}张喵～")

    def _finish_batch(self, key: str) -> None:
        session = self._batches.pop(key, None)
        if session and session.task and not session.task.done():
            session.task.cancel()

    # ------------------------------------------------------------------
    # 检索与回复
    # ------------------------------------------------------------------
    async def _search(self, event: AstrMessageEvent, image_url: Optional[str], local_path: Optional[str]):
        try:
            proxy_url = await self._resolve_proxy_url()
        except Exception as exc:
            yield event.plain_result(f"代理启动失败：{exc}")
            return
        try:
            img = await self._load_image(image_url, local_path, proxy_url=proxy_url)
        except Exception as exc:
            logger.info(f"picfinder: 图片读取失败 {image_url or local_path}: {exc}")
            yield event.plain_result("未找到图片喵")
            return

        logger.info(f"picfinder: 开始识图 {img.width}x{img.height} dhash={img.dhash:016x}")
        try:
            report = await self.pipeline.search(img)
        except Exception as exc:  # pragma: no cover
            logger.error(f"picfinder: 检索失败 {exc}", exc_info=True)
            yield event.plain_result("呜呜呜，都检索失败喵，牡蛎~")
            return

        blocks = await build_legacy_blocks(
            report.candidates,
            self.pipeline.client,
            thumb_on=self.thumb_on,
            per_engine=self.result_num,
            engine_errors=self._errors_by_engine(report),
        )
        async for result in self._send_blocks(event, blocks):
            yield result

    async def _load_image(
        self, image_url: Optional[str], local_path: Optional[str], *, proxy_url: str = ""
    ) -> ImageInput:
        if local_path:
            return await ImageInput.load(self.image_client, path=local_path)
        if not image_url:
            raise ValueError("缺少图片地址")

        started = time.monotonic()
        tasks = [asyncio.create_task(ImageInput.load(self.image_client, url=image_url))]
        if proxy_url:
            tasks.append(asyncio.create_task(ImageInput.load(self.pipeline.client, url=image_url)))
        pending = set(tasks)
        last_error: Optional[Exception] = None
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    try:
                        img = task.result()
                    except Exception as exc:
                        last_error = exc
                        continue
                    logger.info(
                        f"picfinder: 图片下载 {time.monotonic() - started:.1f}s "
                        f"{img.width}x{img.height}（{len(tasks)} 路并发取首个成功）"
                    )
                    return img
            raise last_error or ValueError("图片下载失败")
        finally:
            for task in pending:
                task.cancel()

    @staticmethod
    def _errors_by_engine(report) -> dict:
        errors: Dict[str, str] = {}
        for item in report.errors:
            name, _, message = item.partition(": ")
            if name:
                errors[name] = message
        return errors

    def _components(self, block: LegacyBlock) -> list[Any]:
        components: list[Any] = []
        if block.thumb:
            try:
                components.append(Comp.Image.fromBytes(block.thumb))
            except Exception:
                components.append(Comp.Plain("[预览图下载失败]"))
        components.append(Comp.Plain(block.text))
        return components

    async def _send_blocks(self, event: AstrMessageEvent, blocks: list[LegacyBlock]):
        if not blocks:
            return
        if self.chain_reply and event.get_platform_name() == "aiocqhttp" and hasattr(Comp, "Nodes"):
            uin = str(event.get_self_id() or "0")
            nodes = [Comp.Node(content=self._components(block), name=self.bot_nickname, uin=uin) for block in blocks]
            yield event.chain_result([Comp.Nodes(nodes=nodes)])
            return
        for block in blocks:
            yield event.chain_result(self._components(block))


def _is_proxy_url(raw: str) -> bool:
    lowered = (raw or "").strip().lower()
    if not lowered or "\n" in lowered or "type:" in lowered or lowered.startswith(("- ", "-{")):
        return False
    return lowered.startswith(("http://", "https://", "socks4://", "socks5://", "socks5h://"))


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
