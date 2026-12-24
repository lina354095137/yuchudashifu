#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 菜谱数据模型与 Schema 校验（B1）。

字段依据 PRD §4.2（v0.2 扩展：source/source_url/servings/tester/test_date），
校验规则依据架构 §5.3 规则表。tools/validate_recipes.py 与运行时共用本文件，
防止「测试一套、代码一套」。

铁律：
- 校验失败抛 RecipeValidationError，拒绝加载，绝不带病入库；
- steps 为空、idx 不从 1 连续一律拒绝——F7 抽取层依赖同一规则，绝不编造补全；
- duration_sec 只接受 null 或正整数（PRD A3：无时长不承诺时长）；
- source=web 必须带 source_url；tested=false 照实保留，不做任何修饰。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

SOURCES = ("local", "web")


class RecipeValidationError(ValueError):
    """菜谱 Schema 校验失败，message 直接面向开发者，含字段名与原因。"""


@dataclass(frozen=True)
class Ingredient:
    name: str
    amount: str = ""
    substitutable: bool = False
    substitute: str = ""


@dataclass(frozen=True)
class RecipeStep:
    idx: int
    instruction: str
    fire_hint: Optional[str] = None
    duration_sec: Optional[int] = None
    done_cue: Optional[str] = None
    common_fail: Optional[str] = None
    rescue: Optional[str] = None


@dataclass(frozen=True)
class FailPoint:
    symptom: str
    advice: str


@dataclass(frozen=True)
class Recipe:
    recipe_id: str
    name: str
    source: str  # "local" | "web"
    source_url: str
    servings: str
    difficulty: Optional[int]  # 1..5 或 None
    time_min: Optional[int]  # 正整数分钟或 None
    ingredients: list  # list[Ingredient]
    prep_steps: list  # list[str]
    steps: list  # list[RecipeStep]
    fail_points: list  # list[FailPoint]
    tested: bool
    tester: str
    test_date: str
    safety_note: str


# --------------------------------------------------------------------------
# 内部清洗与校验工具
# --------------------------------------------------------------------------
def _str_field(d: dict, key: str, where: str, default: str = "") -> str:
    v = d.get(key, default)
    if v is None:
        return ""
    if not isinstance(v, str):
        raise RecipeValidationError("%s: %s 必须为字符串，实际为 %r" % (where, key, v))
    return v.strip()


def _opt_int_field(d: dict, key: str, where: str,
                   minimum: Optional[int] = None) -> Optional[int]:
    v = d.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise RecipeValidationError("%s: %s 必须为整数或 null，实际为 %r" % (where, key, v))
    if minimum is not None and v < minimum:
        raise RecipeValidationError("%s: %s 必须 ≥ %d，实际为 %d" % (where, key, minimum, v))
    return v


def _opt_str_field(d: dict, key: str, where: str) -> Optional[str]:
    v = d.get(key)
    if v is None:
        return None
    if not isinstance(v, str):
        raise RecipeValidationError("%s: %s 必须为字符串或 null，实际为 %r" % (where, key, v))
    v = v.strip()
    return v or None


def _parse_ingredients(raw: Any, where: str) -> list:
    if not isinstance(raw, list) or not raw:
        raise RecipeValidationError("%s: ingredients 必须为非空数组" % where)
    ingredients: list = []
    seen: set = set()
    for i, item in enumerate(raw):
        tag = "%s.ingredients[%d]" % (where, i)
        if not isinstance(item, dict):
            raise RecipeValidationError("%s: 必须为对象" % tag)
        name = _str_field(item, "name", tag)
        if not name:
            raise RecipeValidationError("%s: name 不能为空" % tag)
        # 自动清洗（架构 §5.3）：去空格、同名去重（保留首条）
        if name in seen:
            continue
        seen.add(name)
        substitutable = item.get("substitutable", False)
        if not isinstance(substitutable, bool):
            raise RecipeValidationError("%s: substitutable 必须为布尔值" % tag)
        ingredients.append(Ingredient(
            name=name,
            amount=_str_field(item, "amount", tag),
            substitutable=substitutable,
            substitute=_str_field(item, "substitute", tag),
        ))
    return ingredients


def _parse_steps(raw: Any, where: str) -> list:
    if not isinstance(raw, list) or not raw:
        raise RecipeValidationError("%s: steps 必须为非空数组（缺步骤一律拒绝，不补全）" % where)
    steps: list = []
    for i, item in enumerate(raw):
        tag = "%s.steps[%d]" % (where, i)
        if not isinstance(item, dict):
            raise RecipeValidationError("%s: 必须为对象" % tag)
        idx = item.get("idx", i + 1)
        if isinstance(idx, bool) or not isinstance(idx, int):
            raise RecipeValidationError("%s: idx 必须为整数，实际为 %r" % (tag, idx))
        instruction = _str_field(item, "instruction", tag)
        if not instruction:
            raise RecipeValidationError("%s: instruction 不能为空" % tag)
        duration = _opt_int_field(item, "duration_sec", tag, minimum=1)
        steps.append(RecipeStep(
            idx=idx,
            instruction=instruction,
            fire_hint=_opt_str_field(item, "fire_hint", tag),
            duration_sec=duration,
            done_cue=_opt_str_field(item, "done_cue", tag),
            common_fail=_opt_str_field(item, "common_fail", tag),
            rescue=_opt_str_field(item, "rescue", tag),
        ))
    # idx 必须从 1 连续（架构 §5.3）
    for i, s in enumerate(steps):
        if s.idx != i + 1:
            raise RecipeValidationError(
                "%s: steps idx 必须从 1 连续，第 %d 个步骤 idx=%d" % (where, i + 1, s.idx))
    return steps


def _parse_fail_points(raw: Any, where: str) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RecipeValidationError("%s: fail_points 必须为数组" % where)
    points: list = []
    for i, item in enumerate(raw):
        tag = "%s.fail_points[%d]" % (where, i)
        if not isinstance(item, dict):
            raise RecipeValidationError("%s: 必须为对象" % tag)
        symptom = _str_field(item, "symptom", tag)
        advice = _str_field(item, "advice", tag)
        if not symptom or not advice:
            raise RecipeValidationError("%s: symptom 与 advice 均不能为空" % tag)
        points.append(FailPoint(symptom=symptom, advice=advice))
    return points


def _parse_prep_steps(raw: Any, where: str) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RecipeValidationError("%s: prep_steps 必须为数组" % where)
    steps: list = []
    for i, v in enumerate(raw):
        if not isinstance(v, str):
            raise RecipeValidationError("%s: prep_steps[%d] 必须为字符串" % (where, i))
        v = v.strip()
        if v:
            steps.append(v)
    return steps


# --------------------------------------------------------------------------
# 对外接口：dict ↔ Recipe
# --------------------------------------------------------------------------
def recipe_from_dict(d: Any, where: str = "recipe") -> Recipe:
    if not isinstance(d, dict):
        raise RecipeValidationError("%s: 顶层必须为 JSON 对象" % where)
    recipe_id = _str_field(d, "recipe_id", where)
    if not recipe_id:
        raise RecipeValidationError("%s: recipe_id 不能为空" % where)
    name = _str_field(d, "name", where)
    if not name:
        raise RecipeValidationError("%s: name 不能为空" % where)
    source = _str_field(d, "source", where, default="local")
    if source not in SOURCES:
        raise RecipeValidationError("%s: source 必须为 %s，实际为 %r" % (where, "/".join(SOURCES), source))
    source_url = _str_field(d, "source_url", where)
    if source == "web" and not source_url:
        raise RecipeValidationError("%s: source=web 时 source_url 必填（架构 §5.3）" % where)
    difficulty = d.get("difficulty")
    if difficulty is not None:
        difficulty = _opt_int_field(d, "difficulty", where)
        if difficulty is not None and not 1 <= difficulty <= 5:
            raise RecipeValidationError("%s: difficulty 应在 1..5，实际为 %d" % (where, difficulty))
    tested = d.get("tested", False)
    if not isinstance(tested, bool):
        raise RecipeValidationError("%s: tested 必须为布尔值，实际为 %r" % (where, tested))

    return Recipe(
        recipe_id=recipe_id,
        name=name,
        source=source,
        source_url=source_url,
        servings=_str_field(d, "servings", where),
        difficulty=difficulty,
        time_min=_opt_int_field(d, "time_min", where, minimum=1),
        ingredients=_parse_ingredients(d.get("ingredients"), where),
        prep_steps=_parse_prep_steps(d.get("prep_steps"), where),
        steps=_parse_steps(d.get("steps"), where),
        fail_points=_parse_fail_points(d.get("fail_points"), where),
        tested=tested,
        tester=_str_field(d, "tester", where),
        test_date=_str_field(d, "test_date", where),
        safety_note=_str_field(d, "safety_note", where),
    )


def recipe_to_dict(r: Recipe) -> dict:
    """对称序列化：to_dict → from_dict 恒等（F7 草稿持久化依赖）。"""
    return {
        "recipe_id": r.recipe_id,
        "name": r.name,
        "source": r.source,
        "source_url": r.source_url,
        "servings": r.servings,
        "difficulty": r.difficulty,
        "time_min": r.time_min,
        "ingredients": [
            {"name": i.name, "amount": i.amount,
             "substitutable": i.substitutable, "substitute": i.substitute}
            for i in r.ingredients
        ],
        "prep_steps": list(r.prep_steps),
        "steps": [
            {
                "idx": s.idx,
                "instruction": s.instruction,
                "fire_hint": s.fire_hint,
                "duration_sec": s.duration_sec,
                "done_cue": s.done_cue,
                "common_fail": s.common_fail,
                "rescue": s.rescue,
            }
            for s in r.steps
        ],
        "fail_points": [
            {"symptom": f.symptom, "advice": f.advice} for f in r.fail_points
        ],
        "tested": r.tested,
        "tester": r.tester,
        "test_date": r.test_date,
        "safety_note": r.safety_note,
    }
