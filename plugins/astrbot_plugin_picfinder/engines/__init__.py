"""搜图引擎集合。"""

from .animetrace import AnimeTraceEngine, parse_animetrace_json
from .ascii2d import Ascii2DEngine, parse_ascii_html
from .baidu import BaiDuEngine, extract_baidu_card_data, parse_baidu_payload
from .base import Candidate, EngineResult
from .bing import BingEngine, parse_bing_knowledge, parse_bing_signature
from .ehentai import EHentaiEngine, parse_ehentai_html
from .iqdb import IqdbEngine, parse_iqdb_html
from .lens import LensEngine, parse_lens_dom, parse_lens_html
from .saucenao import SauceNAOEngine, parse_saucenao_html, parse_saucenao_json
from .tracemoe import TraceMoeEngine
from .yandex import YandexEngine, extract_cbir_ocr, extract_cbir_state, parse_cbir_sites

__all__ = [
    "Candidate",
    "EngineResult",
    "AnimeTraceEngine",
    "parse_animetrace_json",
    "Ascii2DEngine",
    "parse_ascii_html",
    "BaiDuEngine",
    "extract_baidu_card_data",
    "parse_baidu_payload",
    "BingEngine",
    "parse_bing_knowledge",
    "parse_bing_signature",
    "EHentaiEngine",
    "parse_ehentai_html",
    "IqdbEngine",
    "parse_iqdb_html",
    "LensEngine",
    "parse_lens_html",
    "parse_lens_dom",
    "YandexEngine",
    "extract_cbir_ocr",
    "extract_cbir_state",
    "parse_cbir_sites",
    "SauceNAOEngine",
    "parse_saucenao_json",
    "parse_saucenao_html",
    "TraceMoeEngine",
]
