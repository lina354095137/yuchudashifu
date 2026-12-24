#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 食材识别（B6 / F1 第一段：单帧 → 食材列表）。

规则（PRD F1 / §3.11.2）：
- 只报**看得见**的食材；识别不了就说看不清，绝不按菜名反推配料；
- 低置信度的条目照实标低，播报时带不确定性措辞，不假装确定；
- 识别失败返回空列表（让上层走「换个菜名 / 上网找」），不抛 UI 异常。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .vlm import VLM, VLMError, parse_json_object

CONFIDENCE_LEVELS = ("high", "medium", "low")

PROMPT = """看图里有哪些食材，只列你确实看到的。
只输出 JSON：{"items":[{"name":"食材名","confidence":"high|medium|low"}]}
看不清就少列几条，不要猜、不要补充菜名里的其它配料。"""

UNCERTAIN_PREFIX = "有几个我拿不准："


@dataclass(frozen=True)
class IngredientGuess:
    name: str
    confidence: str = "low"

    @property
    def sure(self) -> bool:
        return self.confidence == "high"


@dataclass(frozen=True)
class IngredientsResult:
    items: tuple = ()
    spoken: str = ""
    note: str = ""
    is_mock: bool = False

    @property
    def names(self) -> tuple:
        return tuple(x.name for x in self.items)

    @property
    def confident_names(self) -> tuple:
        return tuple(x.name for x in self.items if x.sure)

    @property
    def has_uncertain(self) -> bool:
        return any(not x.sure for x in self.items)


def _normalize_confidence(raw) -> str:
    v = str(raw or "").strip().lower()
    return v if v in CONFIDENCE_LEVELS else "low"


def recognize(vlm: VLM, jpeg: bytes, *, max_items: int = 6) -> IngredientsResult:
    """单帧识别。任何失败都返回空结果（不抛给屏幕/语音）。"""
    try:
        text = vlm.ask(jpeg, PROMPT)
        data = parse_json_object(text)
    except VLMError as e:
        return IngredientsResult(note="识别失败：%s" % e, is_mock=getattr(vlm, "is_mock", False))
    except Exception as e:   # 外部边界
        return IngredientsResult(note="识别异常：%s" % e, is_mock=getattr(vlm, "is_mock", False))

    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return IngredientsResult(note="模型没有给出食材列表", is_mock=getattr(vlm, "is_mock", False))

    items: list = []
    seen: set = set()
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        items.append(IngredientGuess(name=name,
                                     confidence=_normalize_confidence(entry.get("confidence"))))
        if len(items) >= max_items:
            break

    if not items:
        return IngredientsResult(note="一种食材也没认出来",
                                 is_mock=getattr(vlm, "is_mock", False))
    return IngredientsResult(items=tuple(items), spoken=phrase(items),
                             is_mock=getattr(vlm, "is_mock", False))


def phrase(items) -> str:
    """把识别结果说成人话：确定的直接报，不确定的单独加一句。"""
    sure = [x.name for x in items if x.sure]
    unsure = [x.name for x in items if not x.sure]
    parts: list = []
    if sure:
        parts.append("我看到%s。" % "、".join(sure))
    if unsure:
        parts.append(UNCERTAIN_PREFIX + "、".join(unsure) + "，你自己确认下。")
    if not parts:
        parts.append("我没看清，把菜往镜头前放一点。")
    return "".join(parts)
