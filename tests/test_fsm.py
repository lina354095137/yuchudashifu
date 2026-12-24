# -*- coding: utf-8 -*-
"""B2 测试：状态机转移表全覆盖 + 非法转移断言 + 「好了」歧义 + 快照恢复。

B2 门槛：全部用例通过。用例直接对应架构 §5.2 转移表与 PRD §3.10.2 歧义表，
每一行都必须有对应用例，避免「代码一套、文档一套」。
"""
import json
from pathlib import Path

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

    def test_skip_advances(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.SKIP))
        assert fsm.step_index == 1

    def test_skip_on_last_step_finishes(self, fixture_recipe):
        fsm = to_cooking(CookingFSM(), fixture_recipe)
        fsm.handle(UserIntent(intent=Intent.NEXT))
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
        for it in (Intent.BACK, Intent.SKIP, Intent.ASK_DURATION, Intent.WATCH_FIRE):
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
        fsm.handle(NetChanged(online=False))
        effs = fsm.handle(NetChanged(online=True))
        assert fsm.online is True
        assert any("网好了" in t for t in texts(effs))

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
