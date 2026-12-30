# -*- coding: utf-8 -*-
"""B2 测试：状态机转移表全覆盖 + 非法转移断言 + 「好了」歧义 + 快照恢复。

B2 门槛：全部用例通过。用例直接对应架构 §5.2 转移表与 PRD §3.10.2 歧义表，
每一行都必须有对应用例，避免「代码一套、文档一套」。
"""
import json
from pathlib import Path
import copy

import pytest

from app.domain.commands import is_ambiguous_yes, parse, parse_intent, resolve_yes
from app.domain.fsm import CookingFSM
from app.domain.models import recipe_from_dict
from app.domain.recipes import RecipeLibrary, load_library
from app.domain.scripts import fmt_duration
from app.events import (
    DishSelected, IdleTick, Intent, NetChanged, RecommendReady, State,
    TimerFired, UserIntent, VisionReady, WebDraftFailed, WebDraftReady,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "recipes"


@pytest.fixture(scope="module")
def library():
    return load_library(DATA_DIR)


@pytest.fixture(scope="module")
def fixture_recipe():
    d = json.loads((DATA_DIR / "_fixture.json").read_text(encoding="utf-8"))
    return recipe_from_dict(d)


def kinds(effs):
    return [e.kind for e in effs]


def texts(effs):
    return [e.text for e in effs if e.text]


def say(fsm, text, state=None):
    """用文本驱动状态机（走 commands.parse，模拟离线链路）。"""
    st = state or fsm.state
    intent, args = parse(text, st)
    if intent is None:
        return []
    return fsm.handle(UserIntent(intent=intent, args=args, origin="text"))


def to_cooking(fsm, recipe):
    """把状态机推到 COOKING 第 1 步。"""
    fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
    fsm.handle(RecommendReady(ingredients=(), recommendations=(_Rec(recipe),)))
    fsm.handle(UserIntent(intent=Intent.SELECT_DISH, args={"index": 1}))
    fsm.handle(UserIntent(intent=Intent.PREP_DONE))
    return fsm


class _Rec:
    """最小 Recommendation 替身（fsm 只用 recipe / reason / kind）。"""
    def __init__(self, recipe):
        self.recipe = recipe
        self.matched = ("鸡蛋", "番茄")
        self.missing = ()
        self.kind = "full"
        self.reason = "你有鸡蛋、番茄，可以做%s" % recipe.name


# ==========================================================================
# 一、IDLE
# ==========================================================================
class TestIdle:
    def test_initial_state(self):
        fsm = CookingFSM()
        assert fsm.state == State.IDLE
        assert fsm.step_index == 0
        assert fsm.total_steps() == 0

    def test_wake(self):
        fsm = CookingFSM()
        effs = fsm.handle(UserIntent(intent=Intent.WAKE))
        assert "在。" in texts(effs)
        assert fsm.state == State.IDLE

    def test_start_recommend_opens_camera(self):
        fsm = CookingFSM()
        effs = fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        assert fsm.state == State.RECOMMEND
        assert "open_camera" in kinds(effs)

    def test_idle_ambiguous_yes_does_not_respond(self):
        """PRD §3.10.2：IDLE 说「好了」不响应，改为重问。"""
        fsm = CookingFSM()
        effs = say(fsm, "好了")
        assert fsm.state == State.IDLE
        assert any("你是想开始做饭吗" in t for t in texts(effs))


# ==========================================================================
# 二、RECOMMEND 与荐菜
# ==========================================================================
class TestRecommend:
    def test_recommend_ready_shows_cards_and_closes_camera(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        effs = fsm.handle(RecommendReady(ingredients=("鸡蛋", "番茄"),
                                         recommendations=(_Rec(fixture_recipe),)))
        assert "close_camera" in kinds(effs)
        assert any(e.page == "recommend" for e in effs if e.kind == "show")
        assert any("鸡蛋" in t or "番茄" in t for t in texts(effs))

    def test_zero_match_says_no_dish(self):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        effs = fsm.handle(RecommendReady(ingredients=("榴莲",), recommendations=()))
        assert any("做不了" in t for t in texts(effs))
        show_eff = [e for e in effs if e.kind == "show"][-1]
        assert show_eff.page == "recommend_none"
        assert fsm.state == State.RECOMMEND
        # B4「再看看」：回到识别中页，重新请求镜头
        effs = fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        assert "open_camera" in kinds(effs)
        assert any(e.page == "recommend" for e in effs if e.kind == "show")

    def test_recognition_cancel_returns_to_idle(self):
        """B1：识别中说「取消」回待机。"""
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        effs = fsm.handle(UserIntent(intent=Intent.CANCEL))
        assert fsm.state == State.IDLE
        assert any(e.kind == "show" and e.page == "idle" for e in effs)

    def test_blurry_recognition_shows_actionable_page(self):
        """B5 看不清：给三步可执行调整，不猜测食材；再看一次重拍、不看了回待机。"""
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        effs = fsm.handle(RecommendReady(ingredients=(), recommendations=()))
        assert any("放一点" in t or "暗" in t for t in texts(effs))
        show_eff = [e for e in effs if e.kind == "show"][-1]
        assert show_eff.page == "recommend_blurry"
        assert fsm.state == State.RECOMMEND
        effs = fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        assert "open_camera" in kinds(effs)
        assert any(e.page == "recommend" for e in effs if e.kind == "show")
        effs = fsm.handle(UserIntent(intent=Intent.STOP_WATCH))
        assert fsm.state == State.IDLE
        assert any(e.page == "idle" for e in effs if e.kind == "show")

    def test_select_by_voice_loads_prep(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        fsm.handle(RecommendReady(ingredients=(), recommendations=(_Rec(fixture_recipe),)))
        effs = say(fsm, "第一个")
        assert fsm.state == State.PREP
        assert fsm.recipe is fixture_recipe
        assert any("先备料" in t for t in texts(effs))

    def test_select_out_of_range_rejected(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        fsm.handle(RecommendReady(ingredients=(), recommendations=(_Rec(fixture_recipe),)))
        effs = fsm.handle(UserIntent(intent=Intent.SELECT_DISH, args={"index": 5}))
        assert fsm.state == State.RECOMMEND
        assert any("没这个选项" in t for t in texts(effs))


# ==========================================================================
# 三、PREP → COOKING
# ==========================================================================
class TestPrep:
    def test_prep_done_enters_step_one(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        assert fsm.state == State.COOKING
        assert fsm.step_index == 0
        assert fsm.current_step().idx == 1

    def test_prep_ready_speaks_ingredients_and_amounts(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        fsm.handle(RecommendReady(ingredients=(), recommendations=(_Rec(fixture_recipe),)))
        effs = say(fsm, "第一个")
        joined = "".join(texts(effs))
        assert "鸡蛋" in joined and "3个" in joined


# ==========================================================================
# 四、COOKING 推进 / 回退 / 跳过（step_i 唯一合法改变路径）
# ==========================================================================
class TestCooking:
    def test_next_advances_one_step(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        assert fsm.step_index == 1
        assert fsm.current_step().idx == 2

    def test_last_next_finishes(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))   # 到第2步（最后一步）
        assert fsm.step_index == 1
        effs = fsm.handle(UserIntent(intent=Intent.NEXT))
        assert fsm.state == State.DONE
        assert any("关火" in t for t in texts(effs))

    def test_back_returns_previous_step(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        effs = fsm.handle(UserIntent(intent=Intent.BACK))
        assert fsm.step_index == 0
        assert any("回到第1步" in t for t in texts(effs))

    def test_back_at_first_step_stays(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        effs = fsm.handle(UserIntent(intent=Intent.BACK))
        assert fsm.step_index == 0
        assert any("已经是第一步" in t for t in texts(effs))

    def test_skip_needs_second_confirmation(self, fixture_recipe):
        """D6：跳过是破坏性操作，先停在确认页，再确认一次才真跳。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        effs = fsm.handle(UserIntent(intent=Intent.SKIP))
        assert fsm.step_index == 0                    # 未确认前绝不动
        assert any(e.kind == "show" and e.page == "skip_confirm" for e in effs)
        effs = fsm.handle(UserIntent(intent=Intent.SKIP))
        assert fsm.step_index == 1
        assert any(e.kind == "show" and e.page == "cooking" for e in effs)

    def test_skip_confirm_cancel_stays_on_step(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.SKIP))
        effs = fsm.handle(UserIntent(intent=Intent.CANCEL))
        assert fsm.step_index == 0 and fsm.state == State.COOKING
        assert any(e.kind == "show" and e.page == "cooking" for e in effs)

    def test_skip_on_last_step_finishes(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        fsm.handle(UserIntent(intent=Intent.SKIP))
        fsm.handle(UserIntent(intent=Intent.SKIP))
        assert fsm.state == State.DONE

    def test_repeat_replays_current_step(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        effs = fsm.handle(UserIntent(intent=Intent.REPEAT))
        assert any("再说一遍" in t for t in texts(effs))

    def test_ask_duration_with_duration(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))   # 第2步有 60s
        effs = fsm.handle(UserIntent(intent=Intent.ASK_DURATION))
        assert any("1分钟" in t for t in texts(effs))

    def test_ask_duration_without_duration_admits(self, fixture_recipe):
        """PRD A3：无时长不承诺，明确说「不瞎猜」。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        effs = fsm.handle(UserIntent(intent=Intent.ASK_DURATION))  # 第1步 duration=None
        assert any("没写时长" in t for t in texts(effs))

    def test_timer_started_only_when_duration_present(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        effs = fsm.handle(UserIntent(intent=Intent.NEXT))   # 第2步 60s
        assert "start_timer" in kinds(effs)
        timer = [e for e in effs if e.kind == "start_timer"][0]
        assert timer.seconds == 60


# ==========================================================================
# 五、非法转移（架构 §5.2 刚性规则）
# ==========================================================================
class TestIllegalTransitions:
    def test_next_in_prep_enters_cooking_not_skip_step(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        fsm.handle(RecommendReady(ingredients=(), recommendations=(_Rec(fixture_recipe),)))
        fsm.handle(UserIntent(intent=Intent.SELECT_DISH, args={"index": 1}))
        assert fsm.state == State.PREP
        fsm.handle(UserIntent(intent=Intent.NEXT))
        assert fsm.state == State.COOKING
        assert fsm.step_index == 0   # 进入第1步，不是第2步

    def test_next_in_recommend_does_nothing(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        assert fsm.handle(UserIntent(intent=Intent.NEXT)) == []
        assert fsm.state == State.RECOMMEND

    def test_next_in_idle_does_nothing(self):
        fsm = CookingFSM()
        effs = fsm.handle(UserIntent(intent=Intent.NEXT))
        assert fsm.state == State.IDLE
        assert any("你是想开始做饭吗" in t for t in texts(effs))

    def test_cooking_intents_ignored_in_idle(self):
        fsm = CookingFSM()
        for it in (Intent.BACK, Intent.SKIP, Intent.ASK_DURATION):
            before = fsm.state
            fsm.handle(UserIntent(intent=it))
            assert fsm.state == before

    def test_step_index_unchanged_by_non_step_intents(self, fixture_recipe):
        """刚性规则 1：只有 NEXT/BACK/SKIP 能改 step_i。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        for it in (Intent.REPEAT, Intent.PAUSE, Intent.ASK_DURATION,
                   Intent.CAMERA_OFF, Intent.CAMERA_ON, Intent.VOLUME_UP):
            i = fsm.step_index
            fsm.handle(UserIntent(intent=it))
            assert fsm.step_index == i, "%s 不应改变 step_i" % it


# ==========================================================================
# 六、暂停旁路：恢复不推进
# ==========================================================================
class TestPause:
    def test_pause_freezes_and_records_origin(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        fsm.handle(UserIntent(intent=Intent.PAUSE))
        assert fsm.state == State.PAUSED
        assert fsm.step_index == 1

    def test_resume_does_not_advance(self, fixture_recipe):
        """PRD §3.10.2：PAUSED 说「好了」= 继续，**不推进**。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        fsm.handle(UserIntent(intent=Intent.PAUSE))
        effs = say(fsm, "好了")
        assert fsm.state == State.COOKING
        assert fsm.step_index == 1     # 关键断言：没跳到第3步

    def test_resume_restarts_timer(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        fsm.handle(UserIntent(intent=Intent.PAUSE))
        effs = fsm.handle(UserIntent(intent=Intent.RESUME))
        assert "start_timer" in kinds(effs)

    def test_pause_from_prep_returns_to_prep(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        fsm.handle(RecommendReady(ingredients=(), recommendations=(_Rec(fixture_recipe),)))
        fsm.handle(UserIntent(intent=Intent.SELECT_DISH, args={"index": 1}))
        fsm.handle(UserIntent(intent=Intent.PAUSE))
        assert fsm.state == State.PAUSED
        fsm.handle(UserIntent(intent=Intent.RESUME))
        assert fsm.state == State.PREP


# ==========================================================================
# 七、看火旁路：开摄像头 → 意见 → 回原步
# ==========================================================================
class TestWatchFire:
    def test_enter_opens_camera_and_runs_vision(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        effs = fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        assert fsm.state == State.WATCH_FIRE
        assert "open_camera" in kinds(effs)
        assert "run_vision" in kinds(effs)

    def test_exit_returns_same_step_and_closes_camera(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        before = fsm.step_index
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        effs = say(fsm, "好了不用看了")
        assert fsm.state == State.COOKING
        assert fsm.step_index == before      # 回到原 step_i
        assert "close_camera" in kinds(effs)

    def test_vision_result_never_changes_step(self, fixture_recipe):
        """刚性规则 1：视觉结果只播报，不写 step_i。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        before = fsm.step_index
        effs = fsm.handle(VisionReady(kind="wok", visible=True,
                                      advice="火有点大，往小拧一点。", confidence="high"))
        assert fsm.step_index == before
        assert any("火" in t for t in texts(effs))

    def test_vision_invisible_asks_to_move(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        effs = fsm.handle(VisionReady(kind="wok", visible=False, advice="", confidence="low"))
        assert any("看不到" in t for t in texts(effs))

    def test_vision_low_confidence_never_asserts(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        effs = fsm.handle(VisionReady(kind="wok", visible=True,
                                      advice="火很大，立刻关火", confidence="low"))
        assert any("不太准" in t for t in texts(effs))
        assert not any("立刻关火" in t for t in texts(effs))  # 低置信不照搬断言

    def test_watch_fire_offline_is_refused(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(online=False), fixture_recipe)
        effs = fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        assert fsm.state == State.COOKING
        assert any("没网" in t for t in texts(effs))

    def test_watch_fire_respects_user_camera_off(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.CAMERA_OFF))
        effs = fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        assert fsm.state == State.COOKING
        assert any("摄像头关着" in t for t in texts(effs))

    def test_watch_fire_works_in_idle(self):
        """真机（12/29）：结束做菜回到 IDLE 后说「看看火」，原来静默丢弃，不开镜头也不看。"""
        fsm = CookingFSM()
        effs = fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        assert fsm.state == State.WATCH_FIRE
        assert "open_camera" in kinds(effs) and "run_vision" in kinds(effs)
        exit_effs = fsm.handle(UserIntent(intent=Intent.STOP_WATCH))
        assert fsm.state == State.IDLE
        assert "close_camera" in kinds(exit_effs)
        assert any(e.kind == "show" and e.page == "idle" for e in exit_effs)

    def test_watch_fire_in_idle_vision_result_is_spoken(self):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        effs = fsm.handle(VisionReady(kind="wok", visible=False, advice="", confidence="low"))
        assert any("看不到" in t for t in texts(effs))
        assert fsm.state == State.WATCH_FIRE

    def test_vision_result_switches_to_watch_result_page(self, fixture_recipe):
        """E1：看得到且置信够 → 切结果页，带 advice 与当前 step/total。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        step = fsm.current_step().idx
        effs = fsm.handle(VisionReady(kind="wok", visible=True,
                                      advice="看起来火有点大，先把火拧小一圈。",
                                      confidence="high"))
        shows = [e for e in effs if e.kind == "show"]
        assert shows and shows[-1].page == "watch_result"
        assert shows[-1].data["advice"].startswith("看起来火有点大")
        assert shows[-1].data["step"] == step
        assert shows[-1].data["total"] == fsm.total_steps()
        assert fsm.state == State.WATCH_FIRE

    def test_vision_invisible_switches_to_blind_page(self, fixture_recipe):
        """E2：看不到锅 → 切「我看不到锅」页，state 仍为 WATCH_FIRE。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        effs = fsm.handle(VisionReady(kind="wok", visible=False, advice="", confidence="low"))
        shows = [e for e in effs if e.kind == "show"]
        assert shows and shows[-1].page == "watch_blind"
        assert fsm.state == State.WATCH_FIRE

    def test_vision_low_confidence_switches_to_unclear_page(self, fixture_recipe):
        """E3：置信不足 → 切「我看不太准」页，advice 作为副标题来源。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        effs = fsm.handle(VisionReady(kind="wok", visible=True,
                                      advice="我看不太准，蒸汽挡住了锅面。",
                                      confidence="low"))
        shows = [e for e in effs if e.kind == "show"]
        assert shows and shows[-1].page == "watch_unclear"
        assert "蒸汽挡住" in shows[-1].data["subtitle"]
        assert fsm.state == State.WATCH_FIRE

    def test_watch_retry_voice_words_map_to_watch_fire(self):
        """E2/E3 的「再看一次」「再帮我看一眼」→ WATCH_FIRE（在 WATCH_FIRE 内重跑视觉）。"""
        assert parse_intent("再看一次", State.WATCH_FIRE) == Intent.WATCH_FIRE
        assert parse_intent("再帮我看一眼", State.WATCH_FIRE) == Intent.WATCH_FIRE

    def test_retry_word_in_recommend_still_means_recognize_again(self):
        """「再看一次」按状态消解：荐菜页仍是重新识别（B5 不回归）。"""
        assert parse_intent("再看一次", State.RECOMMEND) == Intent.START_RECOMMEND
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        effs = fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        assert any(e.kind == "open_camera" and e.text == "recommend" for e in effs)
        assert fsm.state == State.RECOMMEND


# ==========================================================================
# 八、救场旁路
# ==========================================================================
class TestRescue:
    def test_enter_rescue_from_cooking(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.RESCUE))
        assert fsm.state == State.RESCUE

    def test_rescue_exit_returns_same_step(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        before = fsm.step_index
        fsm.handle(UserIntent(intent=Intent.RESCUE))
        say(fsm, "好了")
        assert fsm.state == State.COOKING
        assert fsm.step_index == before

    def test_only_one_bypass_at_a_time(self, fixture_recipe):
        """刚性规则 3：同一时刻只有一个旁路态。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.PAUSE))
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        assert fsm.state == State.PAUSED   # 暂停中不进看火


# ==========================================================================
# 九、F7：SOURCING → CONFIRM → 用户确认
# ==========================================================================
class TestWebRecipe:
    def test_new_dish_enters_sourcing(self):
        fsm = CookingFSM()
        effs = fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        assert fsm.state == State.SOURCING
        assert "start_sourcing" in kinds(effs)

    @pytest.mark.parametrize("junk", [
        "从learner到builder到founder的能力",   # 真机原样日志
        "learner",
        "BBQ 2",
        "一二三四五六七八九十十一十二",         # 过长
    ])
    def test_new_dish_rejects_unheard_name(self, junk):
        """没听清的串（英文/超长）不得进 sourcing，也不得拿去找做法。"""
        fsm = CookingFSM()
        effs = fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": junk}))
        assert fsm.state == State.IDLE
        assert "start_sourcing" not in kinds(effs)
        assert any("没听清" in t for t in texts(effs))

    def test_new_dish_offline_refused(self):
        fsm = CookingFSM(online=False)
        effs = fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        assert fsm.state == State.IDLE
        assert any("没网" in t for t in texts(effs))

    def test_next_during_sourcing_is_ignored(self, fixture_recipe):
        """刚性规则 2：SOURCING/CONFIRM 期间 NEXT 无效。"""
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        assert fsm.handle(UserIntent(intent=Intent.NEXT)) == []
        assert fsm.state == State.SOURCING

    def test_draft_ready_enters_confirm_and_declares_source(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        effs = fsm.handle(WebDraftReady(
            draft=type("D", (), {"recipe": fixture_recipe})(),
            key_points=("肉丝先腌10分钟", "大火快炒"), source_note="下厨房"))
        assert fsm.state == State.CONFIRM
        joined = "".join(texts(effs))
        assert "网上找的" in joined      # PRD：首次播报必须声明来源
        assert "没亲手做过" in joined

    def test_next_during_confirm_is_ignored(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        fsm.handle(WebDraftReady(draft=type("D", (), {"recipe": fixture_recipe})(),
                                 key_points=(), source_note="x"))
        fsm.handle(UserIntent(intent=Intent.NEXT))
        assert fsm.state == State.CONFIRM      # 未确认不得开始指导

    def test_confirm_yes_enters_prep_with_web_note(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        fsm.handle(WebDraftReady(draft=type("D", (), {"recipe": fixture_recipe})(),
                                 key_points=(), source_note="x"))
        effs = say(fsm, "好了")
        assert fsm.state == State.PREP
        assert any("没亲手做过" in t for t in texts(effs))

    def test_confirm_no_backs_to_recommend(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        fsm.handle(WebDraftReady(draft=type("D", (), {"recipe": fixture_recipe})(),
                                 key_points=(), source_note="x"))
        fsm.handle(UserIntent(intent=Intent.CONFIRM_NO))
        assert fsm.state == State.RECOMMEND
        assert fsm.recipe is None

    def test_draft_failed_never_invents_steps(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "佛跳墙"}))
        effs = fsm.handle(WebDraftFailed(reason="无结果", fallbacks=(_Rec(fixture_recipe),)))
        assert fsm.state == State.RECOMMEND
        joined = "".join(texts(effs))
        assert "不编" in joined            # 明确不编造
        assert fsm.recipe is None          # 没有偷偷装载草稿

    def test_stale_draft_after_leaving_sourcing_dropped(self, fixture_recipe):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        fsm.handle(UserIntent(intent=Intent.END))
        assert fsm.handle(WebDraftReady(
            draft=type("D", (), {"recipe": fixture_recipe})(),
            key_points=(), source_note="x")) == []
        assert fsm.state == State.IDLE

    def test_stale_recommend_ready_does_not_pull_back_from_sourcing(self, fixture_recipe):
        """真机回归：看菜识别慢，用户先说「我想做佛跳墙」，荐菜结果晚到不得把页面拽回去。"""
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "佛跳墙"}))
        assert fsm.state == State.SOURCING
        effs = fsm.handle(RecommendReady(ingredients=("鸡蛋",),
                                         recommendations=(_Rec(fixture_recipe),)))
        assert effs == []
        assert fsm.state == State.SOURCING      # 仍停在 sourcing，草稿还能落进来

    def test_recommend_ready_only_renders_in_recommend(self, fixture_recipe):
        fsm = CookingFSM()
        to_cooking(fsm, fixture_recipe)
        assert fsm.handle(RecommendReady(ingredients=(), recommendations=())) == []
        assert fsm.state == State.COOKING
        assert fsm.step_index == 0


# ==========================================================================
# 九·补、本地优先 + 做菜中不换菜（真机：库里有的菜也被拿去联网；做菜途中被一句话换掉）
# ==========================================================================
class TestLocalFirst:
    @pytest.mark.parametrize("spoken", [
        "番茄炒蛋",                 # 同名
        "西红柿炒蛋",               # 同义叫法
        "我想做蛋炒饭",             # 带口语外壳
        "蛋炒饭的做法",
        "番茄炒蛋还是",
    ])
    def test_local_dish_loads_without_sourcing(self, spoken):
        lib = load_library(DATA_DIR)
        fsm = CookingFSM(online=True, library=lib)
        effs = fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": spoken}))
        assert "start_sourcing" not in kinds(effs)
        assert fsm.state == State.PREP
        assert any("这道我会" in t for t in texts(effs))

    def test_local_dish_loads_even_when_offline(self):
        fsm = CookingFSM(online=False, library=load_library(DATA_DIR))
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "蛋炒饭"}))
        assert fsm.state == State.PREP

    def test_unknown_dish_still_goes_online(self):
        fsm = CookingFSM(online=True, library=load_library(DATA_DIR))
        effs = fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "佛跳墙"}))
        assert fsm.state == State.SOURCING
        assert "start_sourcing" in kinds(effs)
        # 模型不再说这句了，所以「没做过、上网找」必须由机器自己播
        joined = "".join(texts(effs))
        assert "我没做过" in joined and "上网给你找做法" in joined

    @pytest.mark.parametrize("spoken", ["红烧鱼", "蒸真鲷"])
    def test_partial_overlap_is_not_treated_as_local(self, spoken):
        """「红烧鱼」不得命中「红烧肉」/「红烧排骨」：对不上就交给联网，不硬凑。"""
        lib = load_library(DATA_DIR)
        assert lib.resolve(spoken) is None

    def test_new_dish_during_cooking_keeps_current_pot(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(online=True, library=load_library(DATA_DIR)), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        effs = fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "蛋炒饭"}))
        assert fsm.state == State.COOKING
        assert fsm.step_index == 1
        assert fsm.recipe is fixture_recipe
        assert "start_sourcing" not in kinds(effs)
        assert any("先把手上这锅" in t for t in texts(effs))

    def test_new_dish_after_done_can_switch(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(library=load_library(DATA_DIR)), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.END))
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "蛋炒饭"}))
        assert fsm.state == State.PREP
        assert fsm.recipe.name == "蛋炒饭"


def test_clean_dish_name_strips_spoken_shell():
    from app.domain.recipes import clean_dish_name

    assert clean_dish_name("我想做佛跳墙的做法") == "佛跳墙"
    assert clean_dish_name("番茄炒蛋还是") == "番茄炒蛋"
    assert clean_dish_name("做个 蛋炒饭吧") == "蛋炒饭"
    assert clean_dish_name("醋溜白菜") == "醋溜白菜"       # 结尾是「菜」的菜名不能被削
    assert clean_dish_name("  ") == ""


# ==========================================================================
# 十、断网是能力开关（D5），不丢上下文
# ==========================================================================
class TestNetwork:
    def test_offline_keeps_step_and_state(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        before = (fsm.state, fsm.step_index)
        effs = fsm.handle(NetChanged(online=False))
        assert (fsm.state, fsm.step_index) == before
        assert any("没网" in t for t in texts(effs))
        assert any(e.page == "offline" for e in effs if e.kind == "show")

    def test_offline_then_online_notifies(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        fsm.handle(NetChanged(online=False))
        before = (fsm.state, fsm.step_index)
        effs = fsm.handle(NetChanged(online=True))
        assert fsm.online is True
        assert any("网好了" in t for t in texts(effs))
        show_eff = [e for e in effs if e.kind == "show"][0]
        assert show_eff.page == "online"
        assert show_eff.data.get("step") == fsm.current_step().idx
        assert (fsm.state, fsm.step_index) == before      # 不自动切回、不推进

        # 「继续」才回到做菜页，且不推进当前步
        effs = fsm.handle(UserIntent(intent=Intent.RESUME))
        assert (fsm.state, fsm.step_index) == before
        assert any(e.page == "cooking" for e in effs if e.kind == "show")

    def test_offline_exits_watch_fire_safely(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.WATCH_FIRE))
        effs = fsm.handle(NetChanged(online=False))
        assert fsm.state == State.COOKING      # 回到陪做，不卡在看火
        assert "close_camera" in kinds(effs)

    def test_offline_drops_sourcing(self):
        fsm = CookingFSM()
        fsm.handle(UserIntent(intent=Intent.NEW_DISH, args={"name": "青椒肉丝"}))
        fsm.handle(NetChanged(online=False))
        assert fsm.state == State.RECOMMEND

    def test_repeated_net_event_is_noop(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        assert fsm.handle(NetChanged(online=True)) == []


class TestError:
    def test_missing_step_data_shows_error_and_never_advances(self, fixture_recipe):
        """A8：步骤数据读取失败时必须停在原步骤，不得自动跳步/编造下一步。"""
        recipe = copy.deepcopy(fixture_recipe)
        fsm = to_cooking(CookingFSM(), recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))   # 先走到第 2 步
        saved = list(recipe.steps)
        recipe.steps[:] = saved[:1]                  # 第 2 步数据突然读不到
        effs = fsm.handle(UserIntent(intent=Intent.NEXT))
        assert fsm.state == State.COOKING            # 绝不误判成 DONE
        assert fsm.step_index == 1
        err = [e for e in effs if e.kind == "show"][-1]
        assert err.page == "error" and err.data.get("step") == 2
        assert any("读取失败" in t for t in texts(effs))

        # 重试：数据恢复后回到当前步，不推进
        recipe.steps[:] = saved
        effs = fsm.handle(UserIntent(intent=Intent.REPEAT))
        assert fsm.state == State.COOKING and fsm.step_index == 1
        assert any(e.page == "cooking" and e.data.get("step") == 2
                   for e in effs if e.kind == "show")

        # 上一步：回到第 1 步
        recipe.steps[:] = saved[:1]
        fsm.handle(UserIntent(intent=Intent.NEXT))
        effs = fsm.handle(UserIntent(intent=Intent.BACK))
        assert fsm.step_index == 0
        assert any(e.page == "cooking" and e.data.get("step") == 1
                   for e in effs if e.kind == "show")


# ==========================================================================
# 十一、计时到点只提醒不推进
# ==========================================================================
class TestTimer:
    def test_timer_fired_does_not_advance(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))   # 第2步 60s
        before = fsm.step_index
        effs = fsm.handle(TimerFired(step_idx=2))
        assert fsm.step_index == before
        assert fsm.state == State.COOKING
        assert any("到了" in t for t in texts(effs))
        show_eff = [e for e in effs if e.kind == "show"][-1]
        assert show_eff.page == "timer_alert"
        assert show_eff.data.get("step") == 2

    def test_timer_alert_wait_more_restarts_without_advancing(self, fixture_recipe):
        """D7「再等一会儿」：重新计时，不推进；「这步做好了」才推进。"""
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))   # 第2步 60s
        fsm.handle(TimerFired(step_idx=2))
        effs = fsm.handle(UserIntent(intent=Intent.RESUME))
        assert fsm.step_index == 1
        assert "start_timer" in kinds(effs)
        assert any(e.kind == "show" and e.page == "cooking" for e in effs)
        # 再次到点，用户点「这步做好了」才推进
        fsm.handle(TimerFired(step_idx=2))
        fsm.handle(UserIntent(intent=Intent.NEXT))
        assert fsm.state == State.DONE       # 夹具最后一步：用户确认后才完成

    def test_timer_fired_outside_cooking_ignored(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.PAUSE))
        assert fsm.handle(TimerFired(step_idx=1)) == []


# ==========================================================================
# 十二、摄像头 / 音量 / 结束
# ==========================================================================
class TestGlobal:
    def test_camera_off_and_on(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        effs = fsm.handle(UserIntent(intent=Intent.CAMERA_OFF))
        assert fsm.camera_on is False
        assert "close_camera" in kinds(effs)
        fsm.handle(UserIntent(intent=Intent.CAMERA_ON))
        assert fsm.camera_on is True

    def test_volume_three_levels_clamped(self):
        fsm = CookingFSM()
        assert fsm._volume == 1
        fsm.handle(UserIntent(intent=Intent.VOLUME_UP))
        assert fsm._volume == 2
        fsm.handle(UserIntent(intent=Intent.VOLUME_UP))
        assert fsm._volume == 2      # 上限钳制
        fsm.handle(UserIntent(intent=Intent.VOLUME_DOWN))
        fsm.handle(UserIntent(intent=Intent.VOLUME_DOWN))
        fsm.handle(UserIntent(intent=Intent.VOLUME_DOWN))
        assert fsm._volume == 0      # 下限钳制

    def test_end_resets_session(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        effs = fsm.handle(UserIntent(intent=Intent.END))
        assert fsm.state == State.IDLE
        assert fsm.recipe is None
        assert fsm.step_index == 0
        assert "stop_timer" in kinds(effs)

    def test_idle_tick_long_silence_ends_session(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        effs = fsm.handle(IdleTick(silent_sec=200))
        assert fsm.state == State.IDLE

    def test_idle_tick_short_silence_noop(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        assert fsm.handle(IdleTick(silent_sec=30)) == []

    def test_done_can_start_again(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        fsm.handle(UserIntent(intent=Intent.NEXT))    # DONE
        assert fsm.state == State.DONE
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        assert fsm.state == State.RECOMMEND


# ==========================================================================
# 十三、快照 / 恢复（断点续做）
# ==========================================================================
class TestSnapshot:
    def test_snapshot_roundtrip(self, library):
        """用真实菜谱做快照测试（library 只含 50 道正式菜，不含 _fixture）。"""
        recipe = library.find_by_name("番茄炒蛋")
        fsm = to_cooking(CookingFSM(), recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
        snap = fsm.snapshot()
        assert snap["state"] == "COOKING"
        assert snap["step_i"] == 1

        fsm2 = CookingFSM()
        assert fsm2.restore(snap, library) is True
        assert fsm2.state == State.COOKING
        assert fsm2.step_index == 1
        assert fsm2.recipe.recipe_id == recipe.recipe_id

    def test_restore_rejects_missing_recipe(self, fixture_recipe):
        """菜谱已不在库中 → 明确重来，不臆测。"""
        lib = RecipeLibrary([])
        fsm = CookingFSM()
        snap = {"state": "COOKING", "recipe_id": "r000", "step_i": 0}
        assert fsm.restore(snap, lib) is False
        assert fsm.state == State.IDLE

    def test_restore_rejects_bad_snapshot(self):
        fsm = CookingFSM()
        assert fsm.restore(None) is False
        assert fsm.restore({"state": "NOT_A_STATE"}) is False
        assert fsm.restore("garbage") is False

    def test_restore_step_out_of_range(self, fixture_recipe, library):
        fsm = CookingFSM()
        snap = {"state": "COOKING", "recipe_id": fixture_recipe.recipe_id, "step_i": 99}
        assert fsm.restore(snap, library) is False

    def test_disclaimer_gate_and_snapshot(self, fixture_recipe, library):
        """A2 首次开机免责：确认前只接受 ACK_DISCLAIMER，确认后随快照落盘。"""
        fsm = CookingFSM(disclaimer_acked=False)
        assert fsm.disclaimer_pending is True
        blocked = fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        assert fsm.state == State.IDLE
        assert any(e.kind == "speak" for e in blocked)
        effs = fsm.handle(UserIntent(intent=Intent.ACK_DISCLAIMER, origin="touch"))
        assert fsm.disclaimer_pending is False
        assert "persist" in kinds(effs)
        assert fsm.snapshot()["disclaimer_acked"] is True
        # 确认后正常进荐菜
        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        assert fsm.state == State.RECOMMEND
        # 旧快照没这个字段 → 保持构造时的未确认（设备升级后弹出一次）
        fresh = CookingFSM(disclaimer_acked=False)
        old_snap = {"state": "IDLE", "recipe_id": None, "step_i": 0}
        assert fresh.restore(old_snap, library) is True
        assert fresh.disclaimer_pending is True
        # 已确认的快照 → 恢复后不再弹
        reborn = CookingFSM(disclaimer_acked=False)
        assert reborn.restore(fsm.snapshot(), library) is True
        assert reborn.disclaimer_pending is False


# ==========================================================================
# 十四、指令解析与「好了」歧义表（PRD §3.10.2 七行全覆盖）
# ==========================================================================
class TestCommands:
    @pytest.mark.parametrize("text,expected", [
        ("好了", True), ("好", True), ("行", True), ("好了吧", False), ("可以", False),
    ])
    def test_ambiguous_detection(self, text, expected):
        assert is_ambiguous_yes(text) is expected

    @pytest.mark.parametrize("state,expected", [
        (State.PREP, Intent.PREP_DONE),
        (State.COOKING, Intent.NEXT),
        (State.PAUSED, Intent.RESUME),
        (State.WATCH_FIRE, Intent.STOP_WATCH),
        (State.RESCUE, Intent.NEXT),
        (State.SOURCING, Intent.CONFIRM_YES),
        (State.CONFIRM, Intent.CONFIRM_YES),
        (State.IDLE, None),
        (State.DONE, None),
    ])
    def test_resolve_yes_table(self, state, expected):
        """PRD §3.10.2 歧义表逐行。"""
        assert resolve_yes(state) is expected

    @pytest.mark.parametrize("text,intent", [
        ("帮我看下火", Intent.WATCH_FIRE),
        ("好了不用看了", Intent.STOP_WATCH),   # 长词优先，不能误判为「好了」
        ("再说一遍", Intent.REPEAT),
        ("上一步", Intent.BACK),
        ("跳过这步", Intent.SKIP),
        ("等下", Intent.PAUSE),
        ("继续", Intent.RESUME),
        ("这步要多久", Intent.ASK_DURATION),
        ("关摄像头", Intent.CAMERA_OFF),
        ("大声点", Intent.VOLUME_UP),
        ("结束", Intent.END),
        ("糊了", Intent.RESCUE),
        ("今天吃什么", Intent.START_RECOMMEND),
    ])
    def test_parse_clear_commands(self, text, intent):
        assert parse_intent(text, State.COOKING) is intent

    def test_parse_new_dish(self):
        it, args = parse("我想做青椒肉丝", State.IDLE)
        assert it == Intent.NEW_DISH
        assert args["name"] == "青椒肉丝"

    def test_parse_select_dish_index(self):
        it, args = parse("第二个", State.RECOMMEND)
        assert it == Intent.SELECT_DISH
        assert args["index"] == 2

    def test_parse_unknown_returns_none(self):
        """未识别不猜，返回 None，状态不变。"""
        assert parse_intent("今天天气不错", State.COOKING) is None
        it, args = parse("今天天气不错", State.COOKING)
        assert it is None and args == {}

    def test_parse_empty(self):
        assert parse_intent("", State.COOKING) is None
        assert parse_intent("   ", State.COOKING) is None


# ==========================================================================
# 十五、话术时长格式
# ==========================================================================
class TestScripts:
    @pytest.mark.parametrize("sec,expected", [
        (None, ""), (0, ""), (30, "30秒"), (60, "1分钟"), (90, "1分30秒"), (120, "2分钟"),
    ])
    def test_fmt_duration(self, sec, expected):
        assert fmt_duration(sec) == expected


# ==========================================================================
# 十六、全流程集成：50 道真实菜谱中的一道走完整闭环
# ==========================================================================
class TestEndToEnd:
    def test_full_flow_with_real_recipe(self, library):
        recipe = library.find_by_name("番茄炒蛋")
        assert recipe is not None
        fsm = CookingFSM()

        fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
        fsm.handle(RecommendReady(ingredients=("鸡蛋", "番茄"),
                                  recommendations=(_Rec(recipe),)))
        assert fsm.state == State.RECOMMEND

        fsm.handle(UserIntent(intent=Intent.SELECT_DISH, args={"index": 1}))
        assert fsm.state == State.PREP

        say(fsm, "好了")
        assert fsm.state == State.COOKING
        assert fsm.step_index == 0

        # 逐步推进到最后
        guard = 0
        while fsm.state == State.COOKING and guard < 20:
            say(fsm, "好了")
            guard += 1
        assert fsm.state == State.DONE
        assert guard == len(recipe.steps)

    def test_every_recipe_is_playable(self, library):
        """50 道菜逐道跑一遍：不得越界、不得卡死。"""
        for recipe in library.all():
            fsm = CookingFSM()
            fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
            fsm.handle(RecommendReady(ingredients=(), recommendations=(_Rec(recipe),)))
            fsm.handle(UserIntent(intent=Intent.SELECT_DISH, args={"index": 1}))
            fsm.handle(UserIntent(intent=Intent.PREP_DONE))
            assert fsm.state == State.COOKING, recipe.name
            steps = 0
            while fsm.state == State.COOKING and steps < 50:
                fsm.handle(UserIntent(intent=Intent.NEXT))
                steps += 1
            assert fsm.state == State.DONE, recipe.name
            assert steps == len(recipe.steps), "%s 推进步数不符" % recipe.name
