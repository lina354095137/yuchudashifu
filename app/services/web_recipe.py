#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · F7 联网找做法：检索 → 抽取 → Schema 校验 → CONFIRM 草稿（B3）。

流程（PRD F7 / 架构 §5.4）：
1. 组查询词 → SearchProvider 检索；无结果即失败，不回退到「凭记忆说」；
2. 把网页文本交给 TextLLM 抽取成 dict；**steps 为空一律判抽取失败**；
3. 用与本地菜谱同一套 Schema（domain.models）校验；不过就失败，绝不修补凑数；
4. 产出 RecipeDraft → 上层转成 WebDraftReady 进 CONFIRM；用户说「可以」才进 PREP。

铁律：
- 未确认不得进入 PREP / COOKING（FSM 已封死，本层也不提供跳过入口）；
- 任何失败 → WebRecipeError，携带原因码，由上层回本地菜保底并如实告知；
- source_url 取**真实检索结果的 URL**，不采信模型自报的来源；
- 草稿一律 tested=False、source=web，话术里如实说明「没亲手做过」。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Optional

from ..domain.models import RecipeValidationError, recipe_from_dict
from ..domain.recipes import Recommendation, canonical_dish_name, clean_dish_name
from ..events import WebDraftFailed, WebDraftReady
from .search_providers import SearchError, SearchProvider
from .text_llm import TextLLM, TextLLMError

DEFAULT_SAFETY_NOTE = "网上摘的做法，我没实测过；明火、油温和生熟分开自己把关。"
MOCK_SOURCE_NOTE = "（演示模式：本地模拟资料，未联网）"
_QUERY_SUFFIX = "做法 步骤"
_MAX_SOURCES_FED = 3     # 喂给模型的网页条数上限（控制上下文与耗时）
_KEY_POINT_LEN = 18      # 确认页每句最多几个字


class WebRecipeError(RuntimeError):
    """F7 失败。code ∈ offline / invalid_query / no_result / search_failed / extraction_failed。"""

    def __init__(self, message: str, code: str = "extraction_failed") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RecipeDraft:
    """待确认的联网菜谱草稿（含来源与摘要，供 CONFIRM 页展示）。"""
    recipe: object                 # domain.models.Recipe
    key_points: tuple              # 前几步的短句，供播报
    source_note: str
    sources: tuple                 # 来源 URL
    query: str = ""
    provider: str = ""
    llm: str = ""
    is_mock: bool = False


def _short(text: str, limit: int = _KEY_POINT_LEN) -> str:
    t = re.sub(r"\s+", "", (text or "").strip())
    return t if len(t) <= limit else t[:limit] + "…"


def relevant_results(results, dish: str) -> list:
    """只留标题或摘要里带着菜名的网页（按同义叫法归一后比对）。"""
    key = canonical_dish_name(clean_dish_name(dish))
    if len(key) < 2:
        return []
    kept = []
    for r in results or ():
        text = canonical_dish_name("%s %s" % (getattr(r, "title", ""), getattr(r, "snippet", "")))
        if key in text:
            kept.append(r)
    return kept


def _recipe_id(name: str, source_url: str) -> str:
    digest = hashlib.sha1(("%s|%s" % (name, source_url)).encode("utf-8")).hexdigest()[:8]
    return "web-%s" % digest


class WebRecipeService:
    """F7 服务。构造时注入 provider 与 llm，业务代码对 mock/真实无感知。"""

    def __init__(self, provider: SearchProvider, llm: TextLLM,
                 max_results: int = 5) -> None:
        self._provider = provider
        self._llm = llm
        self._max_results = max(1, int(max_results))

    @property
    def is_mock(self) -> bool:
        return bool(self._provider.is_mock or self._llm.is_mock)

    def draft(self, dish: str) -> RecipeDraft:
        """检索并生成草稿；失败抛 WebRecipeError（不返回半成品）。"""
        name = clean_dish_name(dish)
        if not name:
            raise WebRecipeError("没说要找哪道菜", code="invalid_query")
        query = "%s %s" % (name, _QUERY_SUFFIX)

        try:
            results = self._provider.search(query, count=self._max_results)
        except SearchError as e:
            raise WebRecipeError("检索失败：%s" % e, code="search_failed")
        except Exception as e:   # 外部边界：provider 不该崩上层
            raise WebRecipeError("检索异常：%s" % e, code="search_failed")
        results = relevant_results(results, name)
        if not results:
            # 真机踩过：搜「哪个」也「成功」，确认页上的菜名是一个字「脚」——
            # 拿到什么网页都当找到，就是误报。网页标题和菜名对不上就不算找到。
            raise WebRecipeError("没搜到「%s」的可用做法" % name, code="no_result")

        sources = [r for r in results
                   if ((getattr(r, "content", "") or "").strip()
                       or (getattr(r, "snippet", "") or "").strip())][:_MAX_SOURCES_FED]
        if not sources:
            raise WebRecipeError("搜到的网页没有正文可抽取", code="no_result")

        try:
            data = self._llm.extract_recipe(name, sources)
        except TextLLMError as e:
            raise WebRecipeError("抽取失败：%s" % e, code="extraction_failed")
        except Exception as e:   # 外部边界
            raise WebRecipeError("抽取异常：%s" % e, code="extraction_failed")
        if not isinstance(data, dict):
            raise WebRecipeError("抽取结果不是对象", code="extraction_failed")
        if not data.get("steps"):
            # 铁律：抽不到步骤就是抽不到，绝不补全
            raise WebRecipeError("网页里抽不到完整步骤，我不编", code="extraction_failed")

        recipe = self._build_recipe(name, data, sources[0].url)
        key_points = tuple(_short(s.instruction) for s in recipe.steps[:3])
        note = "这是网上找的做法，我没亲手做过。"
        if self.is_mock:
            note += MOCK_SOURCE_NOTE
        return RecipeDraft(
            recipe=recipe,
            key_points=key_points,
            source_note=note,
            sources=tuple(r.url for r in sources),
            query=query,
            provider=self._provider.name,
            llm=self._llm.name,
            is_mock=self.is_mock,
        )

    @staticmethod
    def _build_recipe(name: str, data: dict, source_url: str):
        """归一化 + Schema 校验。字段缺失只做「如实填空」，不猜内容。"""
        payload = dict(data)
        payload["name"] = str(payload.get("name") or name).strip() or name
        payload["recipe_id"] = _recipe_id(payload["name"], source_url)
        payload["source"] = "web"
        payload["source_url"] = source_url       # 真实检索来源，不采信模型自报
        payload["tested"] = False
        payload["tester"] = ""
        payload["test_date"] = ""
        payload.setdefault("servings", "")
        payload.setdefault("safety_note", DEFAULT_SAFETY_NOTE)
        try:
            return recipe_from_dict(payload, where="web:%s" % name)
        except RecipeValidationError as e:
            raise WebRecipeError("抽取结果不合规：%s" % e, code="extraction_failed")


# --------------------------------------------------------------------------
# 本地保底：F7 失败后推荐几道我会的菜
# --------------------------------------------------------------------------
_FALLBACK_KIND = "fallback"


def _fallback(recipe, reason: str) -> Recommendation:
    return Recommendation(recipe=recipe, matched=(), missing=(),
                          kind=_FALLBACK_KIND, reason=reason)


def local_fallbacks(library, name: str, limit: int = 3) -> list:
    """F7 失败时给 3 道本地菜保底。顺序确定：同名优先 → 字面重合度 → recipe_id。"""
    if library is None or limit <= 0:
        return []
    target = (name or "").strip()
    if target:
        exact = library.find_by_name(target)
        if exact is not None:
            return [_fallback(exact, "我会做%s" % exact.name)]
    recipes = library.all()
    if not recipes:
        return []
    if target:
        chars = {c for c in target}
        scored = sorted(
            recipes,
            key=lambda r: (-len(chars & set(r.name)), r.recipe_id),
        )
        recipes = [r for r in scored if (chars & set(r.name))] or scored
    return [_fallback(r, "我会做%s，要不先做这个" % r.name) for r in recipes[:limit]]


def fetch_draft_event(service: WebRecipeService, dish: str, library=None):
    """执行一次 F7 并转成 FSM 事件：成功 WebDraftReady，失败 WebDraftFailed（带保底）。"""
    try:
        draft = service.draft(dish)
        return WebDraftReady(draft=draft, key_points=draft.key_points,
                             source_note=draft.source_note)
    except WebRecipeError as e:
        return WebDraftFailed(reason=str(e), fallbacks=tuple(local_fallbacks(library, dish)))
