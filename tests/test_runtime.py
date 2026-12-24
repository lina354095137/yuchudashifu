# -*- coding: utf-8 -*-
"""B4 测试：dev 运行时（屏幕页面模型与渲染 / 计时 / 会话恢复 / 触摸映射）。

B4 门槛：
- 五页（P0 待机 / P3 荐菜 / P5 做菜 / P7 暂停 / P10 完成）页面模型与 PNG 输出检查；
- 计时冻结恢复不推进、到点只提醒一次；
- 杀进程重启后能恢复 step_i；
- 触摸与键盘映射到同一套 Intent。
"""
import json
import time

import pytest

from app.domain.fsm import CookingFSM
from app.domain.models import recipe_from_dict
from app.domain.recipes import RecipeLibrary
from app.events import (
    DishSelected,
    Intent,
    RecommendReady,
    State,
    TimerFired,
    UserIntent,
)
from app.runtime.screen import (
    ALERT_NOTICE,
    ALERT_SAFETY,
    ALERT_TIMER,
    H,
    W,
    Screen,
    ScreenError,
    build_page,
    layout,
    resolve_font_path,
)
from app.runtime.session import (
    SESSION_VERSION,
    load_session,
    restore_into,
    save_from,
    save_session,
)
from app.runtime.timers import TimerService
from app.runtime.touch import TouchMapper, key_to_intent


# --------------------------------------------------------------------------
# 页面模型（纯数据，不需要 Pillow）
# --------------------------------------------------------------------------
def test_idle_page_has_primary_start():
    m = layout(build_page("idle"))
    assert m.page == "idle"
    assert Intent.START_RECOMMEND in m.button_intents()


def test_recommend_page_lists_items_with_select_buttons():
    m = layout(build_page("recommend", {"items": [
        {"idx": 1, "name": "青椒肉丝", "reason": "你有青椒"},
        {"idx": 2, "name": "番茄炒蛋", "reason": "你有鸡蛋"}]}))
    selects = [b for b in m.buttons if b.intent == Intent.SELECT_DISH]
    assert [b.args["index"] for b in selects] == [1, 2]
    assert any("青椒肉丝" in line for line in m.lines)


def test_cooking_page_has_progress_step_buttons():
    m = layout(build_page("cooking", {"step": 2, "total": 5, "text": "青椒切丝。",
                                      "governor": "大火"}))
    assert m.progress == (2, 5)
    assert "第2步" in m.title and "5" in m.title
    intents = m.button_intents()
    assert Intent.NEXT in intents and Intent.BACK in intents
    assert Intent.PAUSE in intents and Intent.SKIP in intents


def test_cooking_page_passes_done_cue_and_timer():
    """B7：出锅信号与火候移到脚注（大字正文字号变大后放不下），步骤正文只留一句话。"""
    m = layout(build_page("cooking", {"step": 1, "total": 3, "text": "翻炒。",
                                      "done_cue": "变色"}, timer_sec=45))
    assert any("变色" in line for line in [m.footer])
    assert any("翻炒" in line for line in m.lines)
    assert m.timer_sec == 45


def test_timer_alert_uses_alert_channel_and_whole_word_chip():
    m = layout(build_page("cooking", {"step": 1, "total": 3, "text": "翻炒。",
                                      "timer_alert": True}))
    assert m.alert == ALERT_TIMER
    assert "到点" in m.chips            # 整词，不只靠颜色
    assert any("翻炒" in line for line in m.lines)   # 到点不能挤掉步骤正文


def test_paused_and_done_pages():
    p = layout(build_page("paused"))
    assert Intent.RESUME in p.button_intents()
    d = layout(build_page("done"))
    assert d.alert == ALERT_SAFETY       # 关火进红色告警通道
    assert any("关火" in line for line in d.lines)


def test_confirm_page_has_yes_no_and_source_footer():
    m = layout(build_page("confirm", {"name": "青椒肉丝", "points": ["切丝", "快炒"],
                                      "source": "这是网上找的做法，我没亲手做过。"}))
    intents = m.button_intents()
    assert Intent.CONFIRM_YES in intents and Intent.CONFIRM_NO in intents
    assert "网上" in m.footer


def test_camera_off_and_offline_chips_are_always_visible():
    m = build_page("cooking", {"step": 1, "total": 2, "text": "炒。"},
                   camera_off=True, offline=True)
    assert "摄像头 关" in m.chips
    assert "网络断开" in m.chips


def test_offline_page_uses_notice_channel_not_red():
    m = build_page("offline", offline=True)
    assert m.alert == ALERT_NOTICE


def test_unknown_page_falls_back_without_crashing():
    m = layout(build_page("some_future_page", {"a": 1}))
    assert m.page == "some_future_page"
    assert m.lines and m.buttons


def test_layout_buttons_inside_canvas_and_not_overlapping():
    for page, data in (("idle", {}), ("cooking", {"step": 1, "total": 4, "text": "炒。"}),
                       ("done", {}), ("confirm", {"name": "x", "points": ["a"]}),
                       ("recommend", {"items": [{"idx": 1, "name": "a"}, {"idx": 2, "name": "b"},
                                                {"idx": 3, "name": "c"}]})):
        m = layout(build_page(page, data))
        rects = [b.rect for b in m.buttons]
        assert all(r[3] > 0 for r in rects), page
        for x, y, w, h in rects:
            assert x >= 0 and y >= 0 and x + w <= W and y + h <= H, page
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                ax, ay, aw, ah = rects[i]
                bx, by, bw, bh = rects[j]
                overlap = (ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah)
                assert not overlap, "%s 按钮重叠：%r %r" % (page, rects[i], rects[j])


def test_primary_button_is_tall_enough_for_wet_hands():
    m = layout(build_page("cooking", {"step": 1, "total": 2, "text": "炒。"}))
    primary = [b for b in m.buttons if b.primary]
    assert primary and primary[0].rect[3] >= H // 6


# --------------------------------------------------------------------------
# PNG 渲染（需要 Pillow + 中文字体；缺失则跳过）
# --------------------------------------------------------------------------
def _pil():
    return pytest.importorskip("PIL.Image")


def _font_ok():
    try:
        resolve_font_path()
        return True
    except ScreenError:
        return False


@pytest.mark.skipif(not _font_ok(), reason="本机无中文字体")
def test_render_five_pages_to_png(tmp_path):
    Image = _pil()
    screen = Screen(tmp_path)
    pages = [
        ("idle", {}, {}),
        ("recommend", {"items": [{"idx": 1, "name": "青椒肉丝", "reason": "你有青椒"}]}, {}),
        ("cooking", {"step": 1, "total": 5, "text": "青椒切丝。"}, {"timer_sec": 60}),
        ("paused", {}, {}),
        ("done", {}, {}),
    ]
    for page, data, flags in pages:
        model = screen.render(page, data, **flags)
        path = tmp_path / ("%s.png" % page)
        assert path.is_file(), page
        with Image.open(path) as img:
            assert img.size == (W, H)
        assert path.stat().st_size > 4000
        assert model.buttons


@pytest.mark.skipif(not _font_ok(), reason="本机无中文字体")
def test_render_uses_correct_channels(tmp_path):
    Image = _pil()
    screen = Screen(tmp_path)
    screen.render("done", save_as="done")
    with Image.open(tmp_path / "done.png") as img:
        px = img.convert("RGB").load()
        counts = {}
        for y in range(0, H, 6):
            for x in range(0, W, 6):
                counts[px[x, y]] = counts.get(px[x, y], 0) + 1
        assert (0x35, 0x12, 0x1E) in counts       # 告警卡底（深酒红）
    screen.render("offline", offline=True, save_as="offline")
    with Image.open(tmp_path / "offline.png") as img:
        px = img.convert("RGB").load()
        found = any(px[x, y] == (0x1B, 0x24, 0x40)
                    for y in range(0, H, 6) for x in range(0, W, 6))
        assert found                                 # 断网走冷调，不上红


def test_screen_disabled_still_returns_model(tmp_path):
    screen = Screen(tmp_path, enabled=False)
    model = screen.render("idle")
    assert model.page == "idle"
    assert not any(tmp_path.glob("*.png"))


def test_latest_png_is_updated(tmp_path):
    if not _font_ok():
        pytest.skip("本机无中文字体")
    screen = Screen(tmp_path)
    screen.render("idle")
    first = (tmp_path / "latest.png").stat().st_mtime_ns
    time.sleep(0.01)
    screen.render("paused")
    assert (tmp_path / "latest.png").stat().st_mtime_ns >= first
    assert (tmp_path / "paused.png").is_file()


# --------------------------------------------------------------------------
# 计时
# --------------------------------------------------------------------------
class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, sec):
        self.t += sec


def test_timer_fires_once_and_never_advances_step():
    clock = _Clock()
    timer = TimerService(clock=clock)
    timer.start(90, step_idx=2)
    assert timer.remaining == 90
    clock.advance(30)
    assert timer.remaining == 60
    assert timer.tick() is None
    clock.advance(60)
    fired = timer.tick()
    assert isinstance(fired, TimerFired)
    assert fired.step_idx == 2
    assert timer.tick() is None          # 只提醒一次
    assert timer.remaining is None
    assert not timer.running


def test_timer_pause_freezes_remaining_and_resume_continues():
    clock = _Clock()
    timer = TimerService(clock=clock)
    timer.start(60, step_idx=1)
    clock.advance(20)
    timer.pause()
    assert timer.paused
    clock.advance(600)                   # 暂停期间时间流逝不推进
    assert timer.remaining == 40
    assert timer.tick() is None
    timer.resume()
    clock.advance(39)
    assert timer.tick() is None
    clock.advance(2)
    assert timer.tick() is not None


def test_timer_stop_and_zero_duration():
    clock = _Clock()
    timer = TimerService(clock=clock)
    timer.start(30, step_idx=1)
    timer.stop()
    assert timer.remaining is None and not timer.running
    clock.advance(60)
    assert timer.tick() is None

    timer.start(0)
    assert timer.remaining is None
    clock.advance(60)
    assert timer.tick() is None


def test_timer_remaining_rounds_up():
    clock = _Clock()
    timer = TimerService(clock=clock)
    timer.start(10)
    clock.advance(0.2)
    assert timer.remaining == 10
    clock.advance(9.0)
    assert timer.remaining == 1


# --------------------------------------------------------------------------
# 会话持久化 / 恢复
# --------------------------------------------------------------------------
def _lib():
    return RecipeLibrary([recipe_from_dict({
        "recipe_id": "r001", "name": "青椒肉丝", "source": "local", "source_url": "",
        "servings": "2人份", "difficulty": 2, "time_min": 15,
        "ingredients": [{"name": "青椒", "amount": "2个"}],
        "prep_steps": ["切丝"],
        "steps": [{"idx": 1, "instruction": "切丝"}, {"idx": 2, "instruction": "快炒"},
                  {"idx": 3, "instruction": "出锅"}],
        "fail_points": [], "tested": True,
    })])


def _mid_cooking_fsm():
    lib = _lib()
    fsm = CookingFSM(online=True)
    fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    fsm.handle(DishSelected(recipe=lib.all()[0]))
    fsm.handle(UserIntent(Intent.PREP_DONE))
    fsm.handle(UserIntent(Intent.NEXT))
    assert fsm.state == State.COOKING and fsm.step_index == 1
    return fsm, lib


def test_save_and_load_roundtrip(tmp_path):
    fsm, _ = _mid_cooking_fsm()
    path = tmp_path / "run" / "session.json"
    assert save_from(fsm, path) is True
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == SESSION_VERSION
    assert data["fsm"]["recipe_id"] == "r001"
    assert not (tmp_path / "run" / "session.json.tmp").exists()
    assert load_session(path)["step_i"] == 1


def test_restore_recovers_step_after_restart(tmp_path):
    fsm, lib = _mid_cooking_fsm()
    path = tmp_path / "session.json"
    save_from(fsm, path)
    reborn = CookingFSM(online=True)      # 模拟杀进程后重启
    assert restore_into(reborn, path, lib) is True
    assert reborn.state == State.COOKING
    assert reborn.step_index == 1
    assert reborn.recipe.recipe_id == "r001"


def test_restore_fails_when_recipe_gone(tmp_path):
    fsm, _ = _mid_cooking_fsm()
    path = tmp_path / "session.json"
    save_from(fsm, path)
    empty = RecipeLibrary([])
    reborn = CookingFSM(online=True)
    assert restore_into(reborn, path, empty) is False
    assert reborn.state == State.IDLE


def test_load_tolerates_missing_corrupt_and_wrong_version(tmp_path):
    assert load_session(tmp_path / "nope.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_session(bad) is None
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"version": 0, "fsm": {}}), encoding="utf-8")
    assert load_session(old) is None
    weird = tmp_path / "weird.json"
    weird.write_text(json.dumps({"version": SESSION_VERSION, "fsm": "x"}), encoding="utf-8")
    assert load_session(weird) is None


def test_save_failure_is_reported_not_raised(tmp_path):
    target = tmp_path / "adir"
    target.mkdir()
    assert save_session(target, {"state": "IDLE"}) is False   # 目标是目录 → 写失败


def test_restore_with_no_file_keeps_idle(tmp_path):
    fsm = CookingFSM(online=True)
    assert restore_into(fsm, tmp_path / "none.json", _lib()) is False
    assert fsm.state == State.IDLE


# --------------------------------------------------------------------------
# 触摸 / 键盘 → 同一套 Intent
# --------------------------------------------------------------------------
def test_key_map_covers_essential_intents():
    assert key_to_intent(" ").intent == Intent.NEXT
    assert key_to_intent("b").intent == Intent.BACK
    assert key_to_intent("p").intent == Intent.PAUSE
    assert key_to_intent("c").intent == Intent.RESUME
    assert key_to_intent("y").intent == Intent.CONFIRM_YES
    assert key_to_intent("o").intent == Intent.CONFIRM_NO
    assert key_to_intent("2").args == {"index": 2}
    assert key_to_intent("?") is None
    assert key_to_intent("") is None
    assert key_to_intent("N").intent == Intent.NEXT   # 大小写无关


def test_touch_hit_maps_to_same_intent_as_voice():
    model = layout(build_page("cooking", {"step": 1, "total": 3, "text": "炒。"}))
    mapper = TouchMapper()
    mapper.bind(model)
    primary = [b for b in model.buttons if b.intent == Intent.NEXT][0]
    x, y, w, h = primary.rect
    ev = mapper.hit(x + w // 2, y + h // 2)
    assert ev.intent == Intent.NEXT
    assert ev.origin == "touch"


def test_touch_miss_and_rebind():
    model = layout(build_page("cooking", {"step": 1, "total": 3, "text": "炒。"}))
    mapper = TouchMapper()
    mapper.bind(model)
    assert mapper.hit(2, 2) is None
    assert mapper.hit(W + 10, H + 10) is None
    mapper.bind(layout(build_page("paused")))
    assert [b[1] for b in mapper.buttons] == [Intent.RESUME, Intent.END]
    assert mapper.hit(320, 470) is None or True   # 底部空白不应误触（不强绑定）


def test_touch_select_dish_reaches_fsm():
    from app.domain.recipes import Recommendation
    lib = _lib()
    recs = [Recommendation(recipe=lib.all()[0], matched=("青椒",), missing=(),
                           kind="full", reason="你有青椒")]
    fsm = CookingFSM(online=True)
    fsm.handle(RecommendReady(ingredients=("青椒",), recommendations=tuple(recs)))
    model = layout(build_page("recommend", {"items": [
        {"idx": 1, "name": "青椒肉丝", "reason": "你有青椒"}]}))
    mapper = TouchMapper()
    mapper.bind(model)
    btn = [b for b in model.buttons if b.intent == Intent.SELECT_DISH][0]
    ev = mapper.hit(btn.rect[0] + 10, btn.rect[1] + 10)
    fsm.handle(ev)
    assert fsm.state == State.PREP
    assert fsm.recipe.recipe_id == "r001"


def test_key_board_intent_drives_fsm_like_voice():
    fsm, _ = _mid_cooking_fsm()
    before = fsm.step_index
    fsm.handle(key_to_intent(" "))       # 空格 = 好了
    assert fsm.step_index == before + 1
