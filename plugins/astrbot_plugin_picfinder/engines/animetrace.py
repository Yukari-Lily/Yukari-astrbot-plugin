"""AnimeTrace 动漫/游戏角色识别引擎（接口与模型适配自 PicImageSearch，MIT）。

返回的是「角色名 + 作品名 + AI 绘图检测」，没有原帖 URL，
因此以 ``url=""`` 的 ``Candidate`` 携带结构化信息交给回复层展示，
不会参与 ``rank_candidates`` 的原图链接竞争。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

from .base import Candidate, EngineResult

try:
    from ..core.image import ImageInput  # type: ignore
except (ImportError, ValueError):  # pragma: no cover
    from core.image import ImageInput  # type: ignore

ANIMETRACE_URL = "https://api.animetrace.com/v1/search"


def parse_animetrace_json(payload: dict[str, Any], limit: int = 3) -> List[Candidate]:
    if not isinstance(payload, dict):
        return []
    if payload.get("code") not in (0, None):
        return []
    items = payload.get("data") or []
    if not isinstance(items, list) or not items:
        return []

    ai_flag = bool(payload.get("ai", False))
    trace_id = str(payload.get("trace_id") or "")
    characters: List[Dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        char_list = entry.get("character") or []
        if not isinstance(char_list, list):
            continue
        for char_info in char_list:
            if not isinstance(char_info, dict):
                continue
            name = str(char_info.get("character") or "").strip()
            work = str(char_info.get("work") or "").strip()
            if not name and not work:
                continue
            key = (name, work)
            if key in seen:
                continue
            seen.add(key)
            characters.append({"character": name, "work": work})
            if len(characters) >= max(1, limit * 2):
                break
        if len(characters) >= max(1, limit * 2):
            break

    if not characters:
        return []
    first = characters[0]
    summary = " / ".join(
        f"{c['character']}（{c['work']}）" if c["work"] else c["character"]
        for c in characters[:limit]
    )
    return [
        Candidate(
            url="",
            title=first["work"] or first["character"],
            platform="角色识别",
            author=first["character"],
            engine="AnimeTrace",
            exact=False,
            similarity=0.0,
            extra={
                "characters": characters[:limit],
                "summary": summary,
                "ai_detected": ai_flag,
                "trace_id": trace_id,
            },
        )
    ]


class AnimeTraceEngine:
    engine_name = "AnimeTrace"

    def __init__(
        self,
        client,
        *,
        is_multi: int = 1,
        ai_detect: int = 1,
        model: str = "",
        timeout: float = 25.0,
    ) -> None:
        self.client = client
        self.is_multi = is_multi
        self.ai_detect = ai_detect
        self.model = (model or "").strip()
        self.timeout = timeout

    async def search(self, img: ImageInput, limit: int = 3) -> EngineResult:
        started = time.monotonic()
        result = EngineResult(engine=self.engine_name)
        try:
            payload, mime, filename = img.upload_parts(max_bytes=4 * 1024 * 1024, max_side=2048)
            data: Dict[str, Any] = {}
            if self.is_multi:
                data["is_multi"] = str(self.is_multi)
            if self.ai_detect:
                data["ai_detect"] = str(self.ai_detect)
            if self.model:
                data["model"] = self.model
            resp = await self.client.post(
                ANIMETRACE_URL,
                data=data or None,
                files={"file": (filename, payload, mime or "image/jpeg")},
                timeout=self.timeout,
            )
            if resp.status != 200:
                result.error = f"HTTP {resp.status}"
            else:
                parsed = resp.json()
                code = parsed.get("code")
                if code not in (0, None):
                    msg = parsed.get("zh_message") or parsed.get("message") or f"code={code}"
                    result.error = str(msg)[:120]
                else:
                    result.candidates = parse_animetrace_json(parsed, limit=limit)
                    if not result.candidates:
                        result.error = "未识别出角色"
        except Exception as exc:
            result.error = str(exc)[:200]
        result.elapsed = time.monotonic() - started
        return result
