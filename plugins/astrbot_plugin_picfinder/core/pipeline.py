"""检索流水线：并发跑引擎 → 补全出处 → 指纹核对 → 排序。

已与 `browser_core` / `proxy` 物理分离：
* 浏览器通过可选的 `browser_provider` 回调按需向 `astrbot_plugin_browser` 获取；
* 代理通过可选的 `proxy_provider` 回调按需向 `astrbot_plugin_proxy` 获取；
未安装任一插件时均自动降级，纯 HTTP 引擎照常运行。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, List, Optional

try:
    from astrbot.api import logger  # type: ignore
except Exception:  # pragma: no cover
    logger = logging.getLogger("astrbot_plugin_picfinder.pipeline")

try:
    from ..engines.animetrace import AnimeTraceEngine  # type: ignore
    from ..engines.ascii2d import Ascii2DEngine  # type: ignore
    from ..engines.baidu import BaiDuEngine  # type: ignore
    from ..engines.base import Candidate, EngineResult  # type: ignore
    from ..engines.bing import BingEngine  # type: ignore
    from ..engines.ehentai import EHentaiEngine  # type: ignore
    from ..engines.iqdb import IqdbEngine  # type: ignore
    from ..engines.lens import LensEngine  # type: ignore
    from ..engines.saucenao import SauceNAOEngine  # type: ignore
    from ..engines.tracemoe import TraceMoeEngine  # type: ignore
    from ..engines.yandex import YandexEngine  # type: ignore
except (ImportError, ValueError):  # pragma: no cover
    from engines.animetrace import AnimeTraceEngine  # type: ignore
    from engines.ascii2d import Ascii2DEngine  # type: ignore
    from engines.baidu import BaiDuEngine  # type: ignore
    from engines.base import Candidate, EngineResult  # type: ignore
    from engines.bing import BingEngine  # type: ignore
    from engines.ehentai import EHentaiEngine  # type: ignore
    from engines.iqdb import IqdbEngine  # type: ignore
    from engines.lens import LensEngine  # type: ignore
    from engines.saucenao import SauceNAOEngine  # type: ignore
    from engines.tracemoe import TraceMoeEngine  # type: ignore
    from engines.yandex import YandexEngine  # type: ignore

from .image import ImageInput
from .net import HttpClient
from .rank import Ranked, rank_candidates
from .resolve import SourceResolver

BrowserProvider = Callable[[str], Awaitable[Optional[object]]]
ProxyProvider = Callable[[], Awaitable[str]]


@dataclass
class PipelineConfig:
    lens_backend: str = "auto"
    lens_safe_search: bool = False
    lens_include_visual: bool = True
    enable_yandex: bool = True
    yandex_family_filter: bool = False
    enable_saucenao: bool = True
    enable_iqdb: bool = True
    enable_iqdb_3d: bool = False
    enable_animetrace: bool = True
    enable_ehentai: bool = False
    enable_bing: bool = True
    enable_baidu: bool = True
    enable_ascii2d: bool = True
    ascii2d_bovw: bool = True
    saucenao_api_key: str = ""
    saucenao_threshold: float = 65.0
    enable_tracemoe: bool = True
    verify_sources: bool = True
    max_results: int = 3
    engine_timeout: float = 45.0
    proxy: str = ""


@dataclass
class Report:
    ranked: Ranked
    candidates: List[Candidate] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    stats: Dict[str, str] = field(default_factory=dict)
    elapsed: float = 0.0


class Pipeline:
    def __init__(
        self,
        config: PipelineConfig,
        browser: Optional[object] = None,
        *,
        browser_provider: Optional[BrowserProvider] = None,
        proxy_provider: Optional[ProxyProvider] = None,
    ):
        self.config = config
        self._explicit_browser = browser
        self._browser_provider = browser_provider
        self._proxy_provider = proxy_provider
        self._current_proxy = (config.proxy or "").strip()
        self.client = HttpClient(proxy=self._current_proxy, timeout=20.0)
        self._build_engines(browser=self._explicit_browser, browser_error="")

    def _build_engines(self, *, browser: Optional[object], browser_error: str) -> None:
        config = self.config
        self.lens = LensEngine(
            self.client,
            backend=config.lens_backend,
            safe_search=config.lens_safe_search,
            include_visual=config.lens_include_visual,
            timeout=config.engine_timeout,
            browser=browser,
            browser_error=browser_error,
        )
        self.yandex = YandexEngine(self.client, family_filter=config.yandex_family_filter)
        self.ascii2d = Ascii2DEngine(
            self.client,
            bovw=config.ascii2d_bovw,
            timeout=20.0,
            browser=browser,
            browser_error=browser_error,
        )
        self.saucenao = SauceNAOEngine(
            self.client,
            api_key=config.saucenao_api_key,
            threshold=config.saucenao_threshold,
        )
        self.iqdb = IqdbEngine(self.client, is_3d=False)
        self.iqdb_3d = IqdbEngine(self.client, is_3d=True)
        self.animetrace = AnimeTraceEngine(self.client)
        self.ehentai = EHentaiEngine(self.client)
        self.bing = BingEngine(self.client)
        self.baidu = BaiDuEngine(self.client)
        self.tracemoe = TraceMoeEngine(self.client)
        self.resolver = SourceResolver(self.client, verify=config.verify_sources)

    async def resolve_proxy(self) -> str:
        if self._proxy_provider is not None:
            return (await self._proxy_provider() or "").strip()
        return (self.config.proxy or "").strip()

    async def _refresh_runtime(self) -> None:
        proxy_url = await self.resolve_proxy()
        client_changed = False
        if proxy_url != self._current_proxy:
            old_client = self.client
            self._current_proxy = proxy_url
            self.client = HttpClient(proxy=self._current_proxy, timeout=20.0)
            client_changed = True
            try:
                await old_client.close()
            except Exception:
                pass

        browser = self._explicit_browser
        browser_error = ""
        if browser is None and self._browser_provider is not None:
            try:
                browser = await self._browser_provider(proxy_url)
            except Exception as exc:
                browser_error = str(exc)[:160]
        if browser is None and not browser_error:
            browser_error = "未安装 astrbot_plugin_browser 插件"

        if client_changed or self._browser_provider is not None:
            self._build_engines(browser=browser, browser_error=browser_error)

    async def search(self, img: ImageInput) -> Report:
        started = time.monotonic()
        await self._refresh_runtime()
        jobs = []

        if self.config.lens_backend != "off":
            jobs.append(("Google Lens", self.lens.search(img, 8), self.config.engine_timeout + 5))
        if self.config.enable_saucenao:
            jobs.append(("SauceNAO", self.saucenao.search(img, 8), 25.0))
        if self.config.enable_iqdb:
            jobs.append(("IQDB", self.iqdb.search(img, 6), 25.0))
        if self.config.enable_iqdb_3d:
            jobs.append(("IQDB 3D", self.iqdb_3d.search(img, 6), 25.0))
        if self.config.enable_ehentai:
            jobs.append(("EHentai", self.ehentai.search(img, 4), 30.0))
        if self.config.enable_tracemoe:
            jobs.append(("TraceMoe", self.tracemoe.search(img, 3), 20.0))
        if self.config.enable_animetrace:
            jobs.append(("AnimeTrace", self.animetrace.search(img, 3), 25.0))
        if self.config.enable_ascii2d:
            jobs.append(("Ascii2D", self.ascii2d.search(img, 2), 25.0))
        if self.config.enable_bing:
            jobs.append(("Bing", self.bing.search(img, 8), 30.0))
        if self.config.enable_baidu:
            jobs.append(("BaiDu", self.baidu.search(img, 8), 25.0))
        if self.config.enable_yandex:
            jobs.append(("Yandex", self.yandex.search(img, 12), 30.0))

        async def run(name: str, coro, timeout: float):
            try:
                return await asyncio.wait_for(coro, timeout=timeout)
            except asyncio.TimeoutError:
                return _failed(name, "超时")
            except Exception as exc:  # pragma: no cover - 防御
                return _failed(name, str(exc)[:120])

        results = await asyncio.gather(*(run(*job) for job in jobs))
        candidates: List[Candidate] = []
        errors: List[str] = []
        stats: Dict[str, str] = {}
        for result in results:
            candidates.extend(result.candidates)
            if result.error:
                errors.append(f"{result.engine}: {result.error}")
                logger.warning(f"picfinder: {result.engine} 失败: {result.error}")
            stats[result.engine] = f"{len(result.candidates)} 条 / {result.elapsed:.1f}s"

        url_candidates = [c for c in candidates if c.url]
        info_candidates = [c for c in candidates if not c.url]
        if url_candidates:
            url_candidates = await self.resolver.enrich(url_candidates, img)
        ranked = rank_candidates(url_candidates, limit=self.config.max_results)
        all_candidates = url_candidates + info_candidates
        report = Report(
            ranked=ranked,
            candidates=all_candidates,
            errors=errors,
            stats=stats,
            elapsed=time.monotonic() - started,
        )
        logger.info(
            f"picfinder: {len(all_candidates)} 条候选，"
            f"主来源={ranked.primary.url if ranked.primary else '无'}，"
            f"用时 {report.elapsed:.1f}s"
        )
        return report

    async def close(self) -> None:
        # 共享浏览器实例由 astrbot_plugin_browser 托管，仅在直传自有实例时由调用方决定是否关闭
        await self.client.close()


def _failed(name: str, reason: str) -> EngineResult:
    return EngineResult(engine=name, error=reason)
