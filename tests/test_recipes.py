# -*- coding: utf-8 -*-
"""B1 测试：菜谱 Schema 校验 + 菜谱库加载 + 荐菜匹配。

B1 门槛：全部用例通过。
夹具：data/recipes/_fixture.json（tested=false，仅单测用，不入演示库）。
"""
import copy
import json
from pathlib import Path

import pytest

from app.domain.models import (
    FailPoint,
    Ingredient,
    Recipe,
    RecipeStep,
    RecipeValidationError,
    recipe_from_dict,
    recipe_to_dict,
)
from app.domain.recipes import RecipeLibrary, load_library, load_recipe

RECIPE_DIR = Path(__file__).resolve().parent.parent / "data" / "recipes"
FIXTURE_PATH = RECIPE_DIR / "_fixture.json"


@pytest.fixture()
def fixture_dict():
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _with(base: dict, **changes) -> dict:
    d = copy.deepcopy(base)
    d.update(changes)
    return d


# ==========================================================================
# 一、Schema 合法加载
# ==========================================================================
class TestValidSchema:
    def test_fixture_loads(self, fixture_dict):
        r = recipe_from_dict(fixture_dict)
        assert r.recipe_id == "r000"
        assert r.name == "测试夹具番茄炒蛋"
        assert r.source == "local"
        assert len(r.steps) == 2
        assert r.steps[0].duration_sec is None
        assert r.steps[1].duration_sec == 60
        assert r.tested is False  # 照实保留，不修饰

    def test_optional_fields_missing_ok(self, fixture_dict):
        d = _with(fixture_dict,
                  fire_hint=None, done_cue=None, common_fail=None, rescue=None)
        del d["prep_steps"], d["fail_points"], d["servings"], d["difficulty"], d["time_min"]
        d["steps"] = [{"idx": 1, "instruction": "煮水"}]  # 其余字段全缺
        r = recipe_from_dict(d)
        assert r.steps[0].fire_hint is None
        assert r.steps[0].duration_sec is None
        assert r.prep_steps == []
        assert r.fail_points == []
        assert r.servings == ""
        assert r.difficulty is None
        assert r.time_min is None

    def test_unknown_fields_ignored(self, fixture_dict):
        d = _with(fixture_dict, future_field="x", another={"a": 1})
        assert recipe_from_dict(d).name == fixture_dict["name"]

    def test_ingredient_names_cleaned_and_deduped(self, fixture_dict):
        d = _with(fixture_dict, ingredients=[
            {"name": " 鸡蛋 ", "amount": "3个"},
            {"name": "鸡蛋", "amount": "5个"},       # 同名去重，保留首条
            {"name": "番茄", "amount": "2个"},
        ])
        r = recipe_from_dict(d)
        assert [i.name for i in r.ingredients] == ["鸡蛋", "番茄"]
        assert r.ingredients[0].amount == "3个"

    def test_web_source_with_url_ok(self, fixture_dict):
        d = _with(fixture_dict, source="web", source_url="https://example.com/a")
        assert recipe_from_dict(d).source == "web"

    def test_idx_auto_numbered_when_missing(self, fixture_dict):
        d = _with(fixture_dict, steps=[{"instruction": "a"}, {"instruction": "b"}])
        r = recipe_from_dict(d)
        assert [s.idx for s in r.steps] == [1, 2]


# ==========================================================================
# 二、Schema 非法拒绝（架构 §5.3 规则表逐条）
# ==========================================================================
class TestInvalidSchema:
    def test_steps_empty_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="steps"):
            recipe_from_dict(_with(fixture_dict, steps=[]))

    def test_steps_missing_rejected(self, fixture_dict):
        d = copy.deepcopy(fixture_dict)
        del d["steps"]
        with pytest.raises(RecipeValidationError, match="steps"):
            recipe_from_dict(d)

    def test_idx_not_consecutive_rejected(self, fixture_dict):
        d = _with(fixture_dict, steps=[
            {"idx": 1, "instruction": "a"}, {"idx": 3, "instruction": "b"}])
        with pytest.raises(RecipeValidationError, match="idx"):
            recipe_from_dict(d)

    def test_idx_not_starting_at_one_rejected(self, fixture_dict):
        d = _with(fixture_dict, steps=[
            {"idx": 2, "instruction": "a"}, {"idx": 3, "instruction": "b"}])
        with pytest.raises(RecipeValidationError, match="idx"):
            recipe_from_dict(d)

    @pytest.mark.parametrize("bad", [-1, 0, "60", 1.5, True])
    def test_duration_sec_rejected(self, fixture_dict, bad):
        d = _with(fixture_dict, steps=[{"idx": 1, "instruction": "a", "duration_sec": bad}])
        with pytest.raises(RecipeValidationError, match="duration_sec"):
            recipe_from_dict(d)

    def test_web_without_source_url_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="source_url"):
            recipe_from_dict(_with(fixture_dict, source="web", source_url=""))

    def test_unknown_source_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="source"):
            recipe_from_dict(_with(fixture_dict, source="book"))

    def test_ingredients_empty_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="ingredients"):
            recipe_from_dict(_with(fixture_dict, ingredients=[]))

    def test_ingredient_name_blank_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="name"):
            recipe_from_dict(_with(fixture_dict, ingredients=[{"name": "  "}]))

    def test_fail_point_blank_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="fail_points"):
            recipe_from_dict(_with(fixture_dict,
                                   fail_points=[{"symptom": "糊了", "advice": " "}]))
        with pytest.raises(RecipeValidationError, match="fail_points"):
            recipe_from_dict(_with(fixture_dict,
                                   fail_points=[{"symptom": "", "advice": "x"}]))

    def test_instruction_blank_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="instruction"):
            recipe_from_dict(_with(fixture_dict, steps=[{"idx": 1, "instruction": ""}]))

    @pytest.mark.parametrize("bad", [0, 6, "3", 2.5, True])
    def test_difficulty_rejected_when_present_and_invalid(self, fixture_dict, bad):
        with pytest.raises(RecipeValidationError, match="difficulty"):
            recipe_from_dict(_with(fixture_dict, difficulty=bad))

    @pytest.mark.parametrize("bad", [0, -3, "10"])
    def test_time_min_rejected(self, fixture_dict, bad):
        with pytest.raises(RecipeValidationError, match="time_min"):
            recipe_from_dict(_with(fixture_dict, time_min=bad))

    def test_recipe_id_blank_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="recipe_id"):
            recipe_from_dict(_with(fixture_dict, recipe_id="  "))

    def test_tested_not_bool_rejected(self, fixture_dict):
        with pytest.raises(RecipeValidationError, match="tested"):
            recipe_from_dict(_with(fixture_dict, tested="yes"))

    def test_top_level_not_object_rejected(self):
        with pytest.raises(RecipeValidationError):
            recipe_from_dict(["not", "a", "dict"])


# ==========================================================================
# 三、序列化往返（F7 草稿持久化依赖）
# ==========================================================================
def test_roundtrip_identity(fixture_dict):
    r = recipe_from_dict(fixture_dict)
    assert recipe_from_dict(recipe_to_dict(r)) == r


# ==========================================================================
# 四、菜谱库加载
# ==========================================================================
class TestLibrary:
    def test_load_library_skips_fixture_files(self):
        lib = load_library(RECIPE_DIR)
        # 目录内 50 道真实菜谱（飞书结构化表导入）+ _fixture.json 夹具；
        # 夹具必须被跳过，绝不混入可荐菜列表。
        assert len(lib) == 50
        names = {r.name for r in lib.all()}
        assert "测试夹具番茄炒蛋" not in names
        assert "番茄炒蛋" in names
        # 全部为本地来源、未实测（照实标注，不修饰）
        assert all(r.source == "local" for r in lib.all())
        assert all(r.tested is False for r in lib.all())
        # 每道菜都必须有食材与步骤（B1 入库硬条件）
        assert all(r.ingredients and r.steps for r in lib.all())

    def test_load_library_aggregates_errors(self, tmp_path):
        good = tmp_path / "a.json"
        good.write_text(json.dumps(json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))),
                        encoding="utf-8")
        bad = tmp_path / "b.json"
        bad.write_text(json.dumps({"recipe_id": "x", "name": "无步骤菜"}), encoding="utf-8")
        with pytest.raises(RecipeValidationError) as ei:
            load_library(tmp_path)
        assert "b.json" in str(ei.value)  # 明细列出，整体拒绝

    def test_find_by_name_exact_and_strip(self, fixture_dict):
        lib = RecipeLibrary([recipe_from_dict(fixture_dict)])
        assert lib.find_by_name("测试夹具番茄炒蛋") is not None
        assert lib.find_by_name(" 测试夹具番茄炒蛋 ") is not None
        assert lib.find_by_name("青椒肉丝") is None

    def test_load_recipe_file_not_found(self, tmp_path):
        with pytest.raises(RecipeValidationError, match="无法读取"):
            load_recipe(tmp_path / "gone.json")


# ==========================================================================
# 五、荐菜匹配（PRD §4.3）
# ==========================================================================
class TestRecommend:
    def test_full_match_with_substitute_ingredient_present(self, fixture_dict):
        lib = RecipeLibrary([recipe_from_dict(fixture_dict)])
        recs = lib.recommend(["鸡蛋", "番茄", "小葱"])
        assert len(recs) == 1
        rec = recs[0]
        assert rec.kind == "full"
        assert rec.matched == ("鸡蛋", "番茄", "小葱")
        assert rec.missing == ()
        # 验收 §8.2 F1：理由必须含真实识别到的食材
        assert "鸡蛋" in rec.reason and "番茄" in rec.reason
        assert "10分钟" in rec.reason  # time_min=10 → 承诺时长

    def test_partial_match_when_substitutable_missing(self, fixture_dict):
        lib = RecipeLibrary([recipe_from_dict(fixture_dict)])
        recs = lib.recommend(["鸡蛋", "番茄"])
        assert len(recs) == 1
        rec = recs[0]
        assert rec.kind == "partial"
        assert rec.missing == ("小葱",)
        assert "洋葱" in rec.reason  # substitute 字段进入理由
        assert "鸡蛋" in rec.reason

    def test_missing_main_ingredient_excluded(self, fixture_dict):
        lib = RecipeLibrary([recipe_from_dict(fixture_dict)])
        assert lib.recommend(["小葱"]) == []          # 缺主料：不硬凑
        assert lib.recommend(["青椒"]) == []          # 零匹配：空列表走兜底话术

    def test_ranking_full_before_partial(self, fixture_dict):
        full = _with(fixture_dict, recipe_id="r001", name="完全匹配菜",
                     ingredients=[{"name": "鸡蛋", "substitutable": False}], time_min=30)
        partial = _with(fixture_dict, recipe_id="r002", name="可替代匹配菜",
                        ingredients=[{"name": "鸡蛋", "substitutable": False},
                                     {"name": "小葱", "substitutable": True, "substitute": "洋葱"}],
                        time_min=5)  # time_min 更小，但 partial 仍排后
        lib = RecipeLibrary([recipe_from_dict(partial), recipe_from_dict(full)])
        recs = lib.recommend(["鸡蛋"])
        assert [r.recipe.recipe_id for r in recs] == ["r001", "r002"]
        assert recs[0].kind == "full" and recs[1].kind == "partial"

    def test_same_kind_sorted_by_difficulty_then_time(self, fixture_dict):
        a = _with(fixture_dict, recipe_id="r001", name="A",
                  ingredients=[{"name": "鸡蛋"}], difficulty=3, time_min=5)
        b = _with(fixture_dict, recipe_id="r002", name="B",
                  ingredients=[{"name": "鸡蛋"}], difficulty=1, time_min=30)
        c = _with(fixture_dict, recipe_id="r003", name="C",
                  ingredients=[{"name": "鸡蛋"}], difficulty=1, time_min=10)
        lib = RecipeLibrary([recipe_from_dict(x) for x in (a, b, c)])
        recs = lib.recommend(["鸡蛋"])
        # 同级按 difficulty 升序，再按 time_min 升序：r003(难1/10分) < r002(难1/30分) < r001(难3)
        assert [r.recipe.recipe_id for r in recs] == ["r003", "r002", "r001"]

    def test_limit_caps_output(self, fixture_dict):
        recipes = [recipe_from_dict(_with(fixture_dict, recipe_id="r%03d" % i,
                                          name="菜%d" % i,
                                          ingredients=[{"name": "鸡蛋"}]))
                   for i in range(1, 6)]
        lib = RecipeLibrary(recipes)
        assert len(lib.recommend(["鸡蛋"], limit=3)) == 3

    def test_no_time_min_no_duration_promise(self, fixture_dict):
        d = _with(fixture_dict, time_min=None,
                  ingredients=[{"name": "鸡蛋", "substitutable": False}])
        lib = RecipeLibrary([recipe_from_dict(d)])
        rec = lib.recommend(["鸡蛋"])[0]
        assert "分钟" not in rec.reason  # PRD A3：无时长不承诺

    def test_empty_input_returns_empty(self, fixture_dict):
        lib = RecipeLibrary([recipe_from_dict(fixture_dict)])
        assert lib.recommend([]) == []
        assert lib.recommend(["", "  "]) == []

    def test_pantry_seasoning_does_not_block_match(self, fixture_dict):
        """B7 修正：油盐酱醋标成不可替代也不该判成「做不了」。"""
        d = _with(fixture_dict, ingredients=[
            {"name": "鸡蛋", "substitutable": False},
            {"name": "盐", "substitutable": False},
            {"name": "食用油", "substitutable": False},
            {"name": "蒜末", "substitutable": False},
        ])
        lib = RecipeLibrary([recipe_from_dict(d)])
        recs = lib.recommend(["鸡蛋"])
        assert len(recs) == 1
        assert recs[0].kind == "full"
        assert recs[0].matched == ("鸡蛋",)

    def test_partial_with_zero_real_match_excluded(self, fixture_dict):
        """只有配料能替代、一个真食材都没命中 → 不推荐（否则每道菜都能凑）。"""
        d = _with(fixture_dict, ingredients=[
            {"name": "包菜", "substitutable": True, "substitute": "圆白菜"},
            {"name": "生抽", "substitutable": False},
        ])
        lib = RecipeLibrary([recipe_from_dict(d)])
        assert lib.recommend(["鸡蛋"]) == []
        assert lib.recommend(["包菜"])[0].kind == "full"

    def test_signature_fallback_is_labelled_and_claims_nothing(self, fixture_dict):
        """B7：看不清食材时的兜底清单，必须标 kind=signature 且不声称命中任何食材。"""
        a = _with(fixture_dict, recipe_id="r901", name="甲菜")
        b = _with(fixture_dict, recipe_id="r902", name="乙菜", tested=True)
        lib = RecipeLibrary([recipe_from_dict(a), recipe_from_dict(b)])
        recs = lib.signature(2)
        assert [r.kind for r in recs] == ["signature", "signature"]
        assert recs[0].recipe.name == "乙菜"      # 已验证过的菜优先
        assert all(r.matched == () for r in recs)
        assert lib.signature(0) == []
