"""Tests for MIT-adapted PicImageSearch engines, Lens inline maps, Yandex OCR, and decoupled Pipeline."""

import asyncio
import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.legacy_format import group_candidates, info_text, result_text, similarity_value  # noqa: E402
from core.pipeline import Pipeline, PipelineConfig  # noqa: E402
from engines.animetrace import parse_animetrace_json  # noqa: E402
from engines.baidu import extract_baidu_card_data, parse_baidu_payload  # noqa: E402
from engines.bing import parse_bing_knowledge, parse_bing_signature  # noqa: E402
from engines.ehentai import parse_ehentai_html  # noqa: E402
from engines.iqdb import parse_iqdb_html  # noqa: E402
from engines.lens import _extract_image_maps, parse_lens_html  # noqa: E402
from engines.yandex import extract_cbir_ocr, parse_cbir_sites  # noqa: E402


class TestIqdbParse(unittest.TestCase):
    def test_parse_best_match_and_skip_no_relevant(self):
        html = """
        <div id="pages">
          <div><table><tr><th>Your image</th></tr><tr><td><img src="/thu/self.jpg"></td></tr></table></div>
          <div><table>
            <tr><th>Best match</th></tr>
            <tr><td><a href="//danbooru.donmai.us/posts/12345"><img src="/thu/thu_1.jpg"></a></td></tr>
            <tr><td><img src="/ico/dan.png"> Danbooru <a href="//gelbooru.com/index.php?page=post&s=view&id=99">Gelbooru</a></td></tr>
            <tr><td>1200x1600 [Safe]</td></tr>
            <tr><td>94% similarity</td></tr>
          </table></div>
          <div><table><tr><th>No relevant matches</th></tr></table></div>
        </div>
        """
        items = parse_iqdb_html(html, is_3d=False, limit=4)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].engine, "IQDB")
        self.assertEqual(items[0].url, "https://danbooru.donmai.us/posts/12345")
        self.assertEqual(items[0].thumb, "https://iqdb.org/thu/thu_1.jpg")
        self.assertEqual(items[0].similarity, 94.0)
        self.assertTrue(items[0].exact)
        self.assertTrue(items[0].trusted)

    def test_parse_3d_engine_name(self):
        html = """
        <div id="pages">
          <div><table>
            <tr><th>Additional match</th></tr>
            <tr><td><a href="https://example.com/photo/1"><img src="/thu/p1.jpg"></a></td></tr>
            <tr><td>Example</td></tr>
            <tr><td>800x600</td></tr>
            <tr><td>81% similarity</td></tr>
          </table></div>
        </div>
        """
        items = parse_iqdb_html(html, is_3d=True, limit=4)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].engine, "IQDB 3D")
        self.assertEqual(items[0].thumb, "https://3d.iqdb.org/thu/p1.jpg")
        self.assertFalse(items[0].exact)


class TestAnimeTraceParse(unittest.TestCase):
    def test_parse_characters_and_legacy_format(self):
        payload = {
            "code": 0,
            "ai": True,
            "trace_id": "abc",
            "data": [
                {
                    "box": [0, 0, 100, 100],
                    "box_id": "1",
                    "character": [
                        {"character": "博丽灵梦", "work": "东方Project"},
                        {"character": "雾雨魔理沙", "work": "东方Project"},
                    ],
                }
            ],
        }
        items = parse_animetrace_json(payload, limit=2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "")
        self.assertEqual(items[0].engine, "AnimeTrace")
        self.assertIsNone(similarity_value(items[0]))
        groups = group_candidates(items, per_engine=2)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0][0], "AnimeTrace")
        rendered = result_text(items[0])
        self.assertIn("博丽灵梦 / 《东方Project》", rendered)
        self.assertIn("AI 绘图检测", rendered)


class TestEHentaiParse(unittest.TestCase):
    def test_parse_table_layout_and_no_unfiltered(self):
        html = """
        <table class="itg">
          <tr>
            <td class="gl1c"><div class="cn">Doujinshi</div></td>
            <td class="gl2c"><div id="posted_1">2026-01-02 10:00</div></td>
            <td class="gl3c"><a href="https://e-hentai.org/g/123/abcdef/"><div class="glink">Sample Artbook</div></a>
              <div class="glthumb"><img data-src="https://ehgt.org/t/aa/bb.jpg"></div>
              <div class="gt" title="artist:foo">foo</div>
            </td>
          </tr>
        </table>
        """
        items = parse_ehentai_html(html, limit=4)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://e-hentai.org/g/123/abcdef/")
        self.assertEqual(items[0].thumb, "https://ehgt.org/t/aa/bb.jpg")
        self.assertEqual(items[0].date, "2026-01-02")
        self.assertIn("[Doujinshi] Sample Artbook", info_text(items[0]))
        self.assertIsNone(similarity_value(items[0]))
        self.assertEqual(parse_ehentai_html("No unfiltered results found."), [])


class TestBingParse(unittest.TestCase):
    def test_signature_decrypt_roundtrip_and_knowledge(self):
        key = "AAAAC3NzaC1lZDI1NTE5AAAAIGd3gMN2v1KRLBGmotz7jbQYF8PaB+Jpe6iVf2YIeN5b"
        plain = "sig-test"
        enc = base64.b64encode(bytes((ord(c) + 3) ^ ord(key[i % len(key)]) for i, c in enumerate(plain))).decode()
        self.assertEqual(parse_bing_signature(f"1|{enc}|999"), "1|sig-test|999")

        payload = {
            "tags": [
                {
                    "actions": [
                        {"actionType": "BestRepresentativeQuery", "displayName": "Touhou Reimu"},
                        {
                            "actionType": "PagesIncluding",
                            "data": {
                                "value": [
                                    {
                                        "name": "Pixiv Art",
                                        "hostPageUrl": "https://www.pixiv.net/artworks/42",
                                        "thumbnailUrl": "https://tse1.mm.bing.net/th?id=1",
                                        "contentUrl": "https://i.pximg.net/42.png",
                                    }
                                ]
                            },
                        },
                        {
                            "actionType": "VisualSearch",
                            "data": {
                                "value": [
                                    {
                                        "name": "Similar",
                                        "hostPageUrl": "https://example.org/sim",
                                        "thumbnailUrl": "https://tse1.mm.bing.net/th?id=2",
                                    }
                                ]
                            },
                        },
                    ]
                }
            ]
        }
        items = parse_bing_knowledge(payload, limit=4)
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0].exact)
        self.assertFalse(items[1].exact)
        self.assertEqual(items[0].extra.get("best_guess"), "Touhou Reimu")
        self.assertIsNone(similarity_value(items[0]))


class TestBaiduParse(unittest.TestCase):
    def test_extract_card_data_and_payload(self):
        cards = [{"cardName": "same", "tplData": {"list": [{"url": "https://example.com/a", "image_src": "https://img.example/a.jpg", "title": ["原图标题"]}]}}]
        html = f"<script>window.cardData = {json.dumps(cards, ensure_ascii=False)};</script>"
        extracted = extract_baidu_card_data(html)
        self.assertEqual(extracted[0]["cardName"], "same")

        items = parse_baidu_payload(
            {
                "same": extracted[0]["tplData"],
                "data": {"list": [{"fromUrl": "https://example.com/b", "thumbUrl": "https://img.example/b.jpg", "title": "相似图"}]},
            },
            limit=4,
        )
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0].exact)
        self.assertFalse(items[1].exact)
        self.assertIsNone(similarity_value(items[0]))


class TestLensAndYandexEnhancements(unittest.TestCase):
    def test_lens_inline_script_image_maps(self):
        html = (
            "<script nonce='x'>google.ldi={'dimg_1':'https://encrypted-tbn0.gstatic.com/images?q\\u003d1'};</script>"
            "<script nonce='y'>_setImagesSrc();var ii=['dimg_2'];var s='data:image/jpeg;base64,/9j/4AAQ';</script>"
            "<div class='YxbOwd'><a href='https://www.pixiv.net/artworks/777'><img id='dimg_1'>Title 1</a></div>"
            "<div class='YxbOwd'><a href='https://www.pixiv.net/artworks/888'><img data-iid='dimg_2'>Title 2</a></div>"
        )
        url_map, b64_map = _extract_image_maps(html)
        self.assertEqual(url_map["dimg_1"], "https://encrypted-tbn0.gstatic.com/images?q=1")
        self.assertTrue(b64_map["dimg_2"].startswith("data:image/jpeg;base64,"))
        items = parse_lens_html(html, limit=4, exact=True)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].thumb, "https://encrypted-tbn0.gstatic.com/images?q=1")
        self.assertTrue(items[1].thumb.startswith("data:image/jpeg;base64,"))

    def test_yandex_ocr_extraction(self):
        import html as html_lib

        state = {
            "initialState": {
                "cbirOcr": {"hasText": True, "plainText": "こんにちは\n世界"},
                "cbirSites": {"sites": [{"url": "https://example.com/1", "title": "Page"}]},
            }
        }
        page = f'<div data-state="{html_lib.escape(json.dumps(state, ensure_ascii=False), quote=True)}"></div>'
        ocr = extract_cbir_ocr(page)
        self.assertEqual(ocr, "こんにちは 世界")
        items = parse_cbir_sites(state["initialState"]["cbirSites"], ocr_text=ocr)
        self.assertIn("图内文字：こんにちは 世界", info_text(items[0]))


class TestDecoupledPipeline(unittest.TestCase):
    def test_pipeline_degrades_gracefully_without_browser_or_proxy(self):
        async def run():
            cfg = PipelineConfig(
                lens_backend="auto",
                enable_saucenao=False,
                enable_iqdb=False,
                enable_iqdb_3d=False,
                enable_animetrace=False,
                enable_ehentai=False,
                enable_bing=False,
                enable_baidu=False,
                enable_ascii2d=False,
                enable_tracemoe=False,
                enable_yandex=False,
            )
            pipe = Pipeline(
                cfg,
                browser_provider=lambda _p: _async_val(None),
                proxy_provider=lambda: _async_val(""),
            )
            try:
                await pipe._refresh_runtime()
                self.assertIsNone(pipe.lens.browser)
                self.assertIn("astrbot_plugin_browser", pipe.lens.browser_error)
            finally:
                await pipe.close()

        asyncio.run(run())


async def _async_val(v):
    return v


if __name__ == "__main__":
    unittest.main()
