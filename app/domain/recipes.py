#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 菜谱库加载与荐菜匹配（B1）。

荐菜匹配规则（PRD §4.3）：
1. 用户食材集合与库内 ingredients 求匹配——主料（substitutable=false）必须齐；
   配料（substitutable=true）缺失降级为「可替代匹配」，不硬凑主料；
2. 排序：完全匹配 > 可替代匹配；同级按 difficulty 升序、time_min 升序；
3. 输出前 limit 道 + 一句话理由（理由必须含真实识别到的食材名，PRD §8.2 F1）；
4. 零匹配返回空列表，由上层走 F1 兜底话术，绝不硬凑。

文件规则（架构 §5.3）：`_` 开头的 JSON（如 _fixture.json）只用于单测，
load_library 默认跳过，绝不冒充演示菜。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from .models import Recipe, RecipeValidationError, recipe_from_dict

# 常备调料/香辛料：几乎每个家庭厨房都有，缺了不该把整道菜判成「做不了」。
# 只用于荐菜匹配（不算命中、也不算缺失），不影响做菜步骤与用量。
PANTRY = frozenset({
    "盐", "白糖", "红糖", "冰糖", "糖", "食用油", "油", "生抽", "老抽",
    "醋", "香醋", "料酒", "淀粉", "生粉", "蚝油", "香油", "胡椒粉", "白胡椒",
    "黑胡椒", "花椒", "花椒粉", "干辣椒", "辣椒油", "豆瓣酱", "葱", "葱花",
    "姜", "姜片", "姜末", "蒜", "蒜末", "蒜片", "水",
})


# 同义叫法：归一时后者一律写成前者，「西红柿炒蛋」才能对上库里的「番茄炒蛋」
DISH_SYNONYMS = (
    ("番茄", "西红柿"), ("土豆", "马铃薯"), ("香菜", "芫荽"),
    ("馄饨", "云吞"), ("豆腐", "豆付"), ("鸡蛋", "蛋"),
)
_DISH_PREFIX = re.compile(r"^(?:我们|我|家里)?(?:想|要|打算|准备|能)?(?:跟|和)?(?:你|您)?"
                          r"(?:学|教)?(?:做|来|吃|整|尝)(?:一个|一道|一份|个|道)?")
_DISH_SUFFIX = re.compile(r"(?:的家常做法|怎么做|如何做|的做法|做法|还是|或者|吧|呢|啊|呀|喽)+$")
_PUNCT = re.compile(r"[\s，。！？,.!?、；;：:“”\"'‘’()（）\[\]【】<>《》]+")


def clean_dish_name(name: str) -> str:
    """去掉口语外壳：「我想做佛跳墙的做法」→「佛跳墙」。"""
    s = _PUNCT.sub("", name or "")
    while True:
        t = _DISH_SUFFIX.sub("", _DISH_PREFIX.sub("", s))
        if t == s:
            return s
        s = t


def canonical_dish_name(name: str) -> str:
    s = _PUNCT.sub("", name or "")
    for canon, alias in DISH_SYNONYMS:
        s = s.replace(alias, canon)
    return s


@dataclass(frozen=True)
class Recommendation:
    recipe: Recipe
    matched: tuple  # 命中的食材名（真实识别结果）
    missing: tuple  # 缺失的可替代配料名
    kind: str  # "full" | "partial"
    reason: str  # 一句话匹配理由（含真实食材名，不承诺缺失的时长）


class RecipeLibrary:
    """不可变菜谱库：加载后只读。"""

    def __init__(self, recipes: Iterable[Recipe]):
        self._recipes: list = sorted(recipes, key=lambda r: r.recipe_id)
        self._by_name: dict = {r.name: r for r in self._recipes}

    def all(self) -> list:
        return list(self._recipes)

    def __len__(self) -> int:
        return len(self._recipes)

    def find_by_name(self, name: str) -> Optional[Recipe]:
        """按菜名精确命中（路由规则：本地命中直接载入，不走联网）。"""
        return self._by_name.get((name or "").strip())

    def resolve(self, name: str) -> Optional[Recipe]:
        """报菜名 → 本地菜谱（先于联网）。

        顺序：清洗后精确同名 → 同义叫法归一后同名 → 一方是另一方的一部分
        （「蛋炒饭」能命中「黄金蛋炒饭」）。拿不准就返回 None，交给联网，不硬凑。
        """
        key = canonical_dish_name(clean_dish_name(name))
        if not key:
            return None
        candidates = [r for r in self._recipes if canonical_dish_name(r.name) == key]
        if not candidates:
            loose = []
            for r in self._recipes:
                rk = canonical_dish_name(r.name)
                if min(len(key), len(rk)) >= 2 and (key in rk or rk in key):
                    loose.append(r)
            candidates = sorted(loose, key=lambda r: (len(r.name), r.recipe_id))
        return candidates[0] if candidates else None

    def recommend(self, ingredients: Iterable[str], limit: int = 3) -> list:
        """按用户食材集合荐菜，最多 limit 道（PRD §4.3）。"""
        user_set = {str(x).strip() for x in ingredients if str(x).strip()}
        if not user_set or limit <= 0:
            return []
        out: list = []
        for r in self._recipes:
            rec = self._match_one(user_set, r)
            if rec is not None:
                out.append(rec)
        out.sort(key=lambda x: (
            0 if x.kind == "full" else 1,
            x.recipe.difficulty if x.recipe.difficulty is not None else 99,
            x.recipe.time_min if x.recipe.time_min is not None else 9999,
            x.recipe.recipe_id,
        ))
        return out[:limit]

    def signature(self, limit: int = 3) -> list:
        """招牌菜兜底：看不清食材（无摄像头/识别失败）时给出的可做清单。

        明确标记 `kind="signature"`，理由里不含任何"你有…"的断言——
        没看见就不装作看见了（PRD F1 铁律），用户选完照样进入正常做菜流程。
        """
        if limit <= 0:
            return []
        picked = sorted(
            self._recipes,
            key=lambda r: (0 if r.tested else 1,
                           r.difficulty if r.difficulty is not None else 99,
                           r.time_min if r.time_min is not None else 9999,
                           r.recipe_id),
        )[:limit]
        return [Recommendation(recipe=r, matched=(), missing=(),
                               kind="signature", reason="我的招牌菜") for r in picked]

    @staticmethod
    def _match_one(user_set: set, r: Recipe) -> Optional[Recommendation]:
        matched: list = []
        missing_main: list = []
        missing_sub: list = []
        for ing in r.ingredients:
            if ing.name in user_set:
                matched.append(ing.name)
            elif ing.name in PANTRY:
                continue          # 油盐酱醋这类常备调料：不算缺，也不冒充满足
            elif ing.substitutable:
                missing_sub.append(ing)
            else:
                missing_main.append(ing.name)
        if missing_main or not matched:
            # 主料不齐、或一个真食材都没命中：不硬凑（PRD F1）
            return None
        kind = "full" if not missing_sub else "partial"
        reason = _build_reason(r, matched, missing_sub)
        return Recommendation(
            recipe=r,
            matched=tuple(matched),
            missing=tuple(i.name for i in missing_sub),
            kind=kind,
            reason=reason,
        )


def _join_names(names: Iterable[str]) -> str:
    return "、".join(names)


def _build_reason(r: Recipe, matched: list, missing_sub: list) -> str:
    """匹配理由。无 time_min 时不承诺时长（PRD A3）。"""
    parts: list = []
    if matched:
        parts.append("你有%s" % _join_names(matched))
    if missing_sub:
        first = missing_sub[0]
        alt = first.substitute.strip() if first.substitute else "家里有的类似配料"
        parts.append("缺%s，用%s也行" % (first.name, alt))
    line = "%s，可以做%s" % (parts[0] if parts else "按现有食材", r.name)
    if len(parts) > 1:
        line = "%s，%s，可以做%s" % (parts[0], parts[1], r.name)
    if r.time_min:
        line += "，大概%d分钟" % r.time_min
    return line


# --------------------------------------------------------------------------
# 文件加载
# --------------------------------------------------------------------------
def load_recipe(path) -> Recipe:
    """从 JSON 文件加载并校验一道菜；任何问题抛 RecipeValidationError。"""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as e:
        raise RecipeValidationError("%s: 无法读取（%s）" % (p, e))
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise RecipeValidationError("%s: 不是合法 JSON（%s）" % (p, e))
    return recipe_from_dict(data, where=str(p.name))


def load_library(recipe_dir, include_fixtures: bool = False) -> RecipeLibrary:
    """加载目录下全部 *.json。

    - `_` 开头的文件（_fixture.json 等）默认跳过：仅单测用，绝不入库；
    - 任一文件校验失败即整体报错列出明细——拒绝带病菜谱库。
    """
    d = Path(recipe_dir)
    if not d.is_dir():
        raise RecipeValidationError("%s: 菜谱目录不存在" % d)
    recipes: list = []
    errors: list = []
    for p in sorted(d.glob("*.json")):
        if not include_fixtures and p.name.startswith("_"):
            continue
        try:
            recipes.append(load_recipe(p))
        except RecipeValidationError as e:
            errors.append(str(e))
    if errors:
        raise RecipeValidationError(
            "菜谱库存在校验失败条目（%d 个）：\n%s" % (len(errors), "\n".join(errors)))
    return RecipeLibrary(recipes)
