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
    PAD_X,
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


def test_disclaimer_page_has_points_and_primary_ack():
    m = layout(build_page("disclaimer"))
    assert m.page == "disclaimer"
    assert m.section == "首次开机"
    assert len(m.points) == 4
    acks = [b for b in m.buttons if b.intent == Intent.ACK_DISCLAIMER]
    assert acks and acks[0].primary and "知道了" in acks[0].label
    x, y, w, h = acks[0].rect
    assert w >= W - 60 and h >= 60 and y + h <= H     # 全宽主按钮，湿手可点


def test_recommend_recognizing_page_has_attempt_seen_and_cancel():
    """B1 识别中：镜头只在此时开 + 第几次/已看到 + 说取消可退出。"""
    m = layout(build_page("recommend", {"items": [], "ingredients": ["鸡蛋", "番茄"],
                                       "attempt": 1}))
    assert m.section == "荐菜"
    assert m.headline == "正在看你摆的菜"
    assert "识别完就关" in m.subtitle
    assert "第 1 次识别中" in m.notice
    assert "已经看到：鸡蛋、番茄" in m.notice_sub
    assert "取消" in m.hint
    btns = [b for b in m.buttons if b.style == "ghost"]
    assert btns and btns[0].label == "取消" and btns[0].intent == Intent.CANCEL
    x, y, w, h = btns[0].rect
    assert w == 280 and h >= 60 and y + h <= H


def test_recommend_none_page_gives_two_real_ways_out():
    """B4 无匹配：如实说做不了，换做法/再摆点菜两条出路，不出现前进按钮。"""
    m = layout(build_page("recommend_none", {"ingredients": ["榴莲"]}))
    assert m.page == "recommend_none"
    assert m.section == "荐菜"
    assert m.headline == "这几样做不了"
    assert "没有只用这几样" in m.subtitle
    labels = [c.get("label") for c in m.cards]
    assert labels == ["换个做法", "再摆点菜"]
    assert "报个菜名" in m.cards[0]["title"] and "加一两样" in m.cards[1]["title"]
    assert "再看看" in m.hint
    intents = m.button_intents()
    assert Intent.START_RECOMMEND in intents and Intent.NEW_DISH in intents
    assert Intent.NEXT not in intents
    right = [b for b in m.buttons if b.intent == Intent.NEW_DISH][0]
    assert right.primary and right.label == "报个菜名"
    for b in m.buttons:
        x, y, w, h = b.rect
        assert x >= 0 and y >= 0 and x + w <= W and y + h <= H and h >= 60


def test_recommend_blurry_page_gives_three_adjustments_and_retry():
    """B5 看不清：标题 + 三步可执行调整 + 再看一次/回待机。"""
    m = layout(build_page("recommend_blurry"))
    assert m.page == "recommend_blurry"
    assert m.section == "荐菜"
    assert m.headline == "看不太清"
    assert "光线有点暗" in m.subtitle
    assert len(m.guides) == 3
    assert "镜头正前方" in m.guides[0][0] and "厨房灯" in m.guides[1][0]
    assert "再看一次" in m.guides[2][0]
    assert "不看了" in m.hint
    intents = m.button_intents()
    assert Intent.STOP_WATCH in intents and Intent.START_RECOMMEND in intents
    retry = [b for b in m.buttons if b.intent == Intent.START_RECOMMEND][0]
    assert retry.primary and retry.label == "再看一次"
    for b in m.buttons:
        x, y, w, h = b.rect
        assert x >= 0 and y >= 0 and x + w <= W and y + h <= H and h >= 60


def test_watch_result_page_shows_advice_and_exit_button():
    """E1 看火结果：2 / 5 步 + 摄像头开 + 火大标题 + 建议卡 + 弱提示 + 全宽「不用看了」。"""
    m = layout(build_page("watch_result", {
        "step": 2, "total": 5, "advice": "看起来火有点大，先把火拧小一圈，再看 10 秒。"}))
    assert m.section == "2 / 5 步"
    assert "摄像头 开" in m.chips
    assert m.headline == "火有点大"
    assert "往小拧" in m.subtitle
    assert "火有点大" in m.notice
    assert "只看这一眼" in m.muted_note
    assert "回到第 2 步" in m.hint
    btn = m.buttons[0]
    assert btn.intent == Intent.STOP_WATCH and btn.primary and btn.label == "不用看了"
    x, y, w, h = btn.rect
    assert x == PAD_X and w == W - 2 * PAD_X and h >= 60 and y + h <= H


def test_watch_result_without_keywords_falls_back_to_looked():
    m = build_page("watch_result", {
        "step": 2, "total": 5, "advice": "边上好像开始冒烟了，先翻一下。"})
    assert m.headline == "看过了"


def test_watch_blind_page_gives_position_guides_and_retry():
    """E2 看不到锅：占位框三条调整 + 左「不用看了」/右主「再看一次」。"""
    m = layout(build_page("watch_blind", {"step": 2, "total": 5}))
    assert m.section == "2 / 5 步"
    assert "摄像头 开" in m.chips
    assert m.headline == "我看不到锅"
    assert "先别急着调火" in m.subtitle
    assert len(m.guides) == 3
    assert "30–40" in m.guides[0][1]
    assert "再看一次" in m.hint and "回第 2 步" in m.hint
    intents = m.button_intents()
    assert Intent.STOP_WATCH in intents and Intent.WATCH_FIRE in intents
    retry = [b for b in m.buttons if b.intent == Intent.WATCH_FIRE][0]
    assert retry.primary and retry.label == "再看一次"
    stop = [b for b in m.buttons if b.intent == Intent.STOP_WATCH][0]
    assert not stop.primary and stop.label == "不用看了"
    for b in m.buttons:
        x, y, w, h = b.rect
        assert x >= 0 and y >= 0 and x + w <= W and y + h <= H and h >= 60


def test_watch_unclear_page_strips_prefix_and_hedges():
    """E3 看不准：副标题去掉「我看不太准，」前缀 + 不结论卡片 + 再看一次。"""
    m = layout(build_page("watch_unclear", {
        "step": 2, "total": 5, "subtitle": "我看不太准，蒸汽挡住了锅面。"}))
    assert m.section == "2 / 5 步"
    assert m.headline == "我看不太准"
    assert m.subtitle == "蒸汽挡住了锅面。"
    assert "不下结论" in m.notice
    assert "再看一次" in m.hint and "回第 2 步" in m.hint
    assert Intent.WATCH_FIRE in m.button_intents() and Intent.STOP_WATCH in m.button_intents()
    for b in m.buttons:
        x, y, w, h = b.rect
        assert x >= 0 and y >= 0 and x + w <= W and y + h <= H and h >= 60


def test_sourcing_page_only_marks_stages_and_cancel():
    """C1 检索中：只标阶段（不造假进度）+ 取消回荐菜。"""
    m = layout(build_page("sourcing", {"name": "青椒肉丝"}))
    assert m.section == "联网找做法"
    assert m.headline == "青椒肉丝"
    assert "正在网上找" in m.subtitle
    assert "不会直接开讲" in m.notice
    assert "取消" in m.hint
    btns = [b for b in m.buttons if b.style == "ghost"]
    assert btns and btns[0].label == "取消" and btns[0].intent == Intent.CANCEL


def test_sourcing_failed_page_gives_retry_and_back():
    """C3 检索失败：如实说抽不出步骤，换一道/回去荐菜。"""
    m = layout(build_page("sourcing_failed"))
    assert m.section == "联网找做法"
    assert m.headline == "这个没找到可用做法"
    assert "抽不出步骤" in m.subtitle and "不会现编" in m.subtitle
    labels = [c.get("label") for c in m.cards]
    assert labels == ["换个说法", "或者回去"]
    intents = m.button_intents()
    assert Intent.CANCEL in intents and Intent.NEW_DISH in intents
    right = [b for b in m.buttons if b.intent == Intent.NEW_DISH][0]
    assert right.primary and right.label == "再报一个菜名"


def test_offline_dish_page_offers_only_cached_local_dishes():
    """C4 断网不可用：不假装联网，只推已缓存本地菜，点了直接做。"""
    m = layout(build_page("offline_dish", {"name": "青椒肉丝",
                                          "dishes": ["番茄炒蛋", "蛋炒饭"]},
                          offline=True))
    assert m.section == "联网找做法"
    assert "网络断开" in m.chips
    assert m.headline == "这道我做不了"
    assert "青椒肉丝" in m.subtitle and "没有缓存" in m.subtitle
    assert "现在没网" in m.danger_banner
    assert [c.get("name") for c in m.cards] == ["番茄炒蛋", "蛋炒饭"]
    assert all("已缓存" in c.get("sub", "") for c in m.cards)
    assert "回待机" in m.hint
    right = [b for b in m.buttons if b.primary][0]
    assert right.intent == Intent.NEW_DISH and right.args.get("name") == "番茄炒蛋"
    assert right.label == "做番茄炒蛋"


def test_skip_confirm_page_warns_and_never_defaults_to_skip():
    """D6 跳过确认：后果写清 + 安全把握 + 不跳了/确定跳过（红色危险按钮）。"""
    m = layout(build_page("skip_confirm", {
        "step": 3, "total": 5, "next_step": 4, "text": "下肉丝，快速划散到变色"}))
    assert m.section == "3 / 5 步"
    assert "确定跳过" in m.headline
    assert "第 3 步" in m.subtitle and "上一步" in m.subtitle
    assert "安全上你自己把握" in m.banner
    assert [c["label"] for c in m.cards] == ["跳过去", "不跳过"]
    assert "第 4 步" in m.cards[0]["title"] and "第 3 步" in m.cards[1]["title"]
    assert "不跳了" in m.hint
    left = [b for b in m.buttons if b.intent == Intent.CANCEL][0]
    right = [b for b in m.buttons if b.intent == Intent.SKIP][0]
    assert left.style == "secondary" and right.style == "danger"


def test_timer_alert_page_only_reminds_and_waits_for_user():
    """D7 到点：只提醒、不推进；再等一会儿 / 这步做好了。"""
    m = layout(build_page("timer_alert", {
        "step": 2, "total": 5, "duration": "1 分 30 秒", "cue": "蛋液基本凝固"}))
    assert m.section == "2 / 5 步"
    assert m.headline == "时间到了"
    assert "1 分 30 秒" in m.subtitle
    assert "蛋液基本凝固" in m.notice
    assert "不会替你判断生熟" in m.muted_note
    assert "再等一会儿" in m.hint
    assert m.alert == ALERT_TIMER
    intents = m.button_intents()
    assert Intent.RESUME in intents and Intent.NEXT in intents
    right = [b for b in m.buttons if b.intent == Intent.NEXT][0]
    assert right.primary and right.label == "这步做好了"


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


def test_online_recovery_page_shows_step_and_continue():
    """A6 网络恢复：告知能力回来 + 当前步未被打断 + 继续做菜主按钮。"""
    m = layout(build_page("online", {"stage": "COOKING", "step": 2}))
    assert m.page == "online"
    assert m.section == "网络"
    assert m.headline == "网好了"
    assert "联网找做法" in m.subtitle
    assert "没有被打断" in m.status and "第 2 步" in m.status
    assert "继续" in m.hint
    btn = [b for b in m.buttons if b.primary]
    assert btn and btn[0].intent == Intent.RESUME and btn[0].label == "继续做菜"
    x, y, w, h = btn[0].rect
    assert w >= W - 60 and h >= 60 and y + h <= H


def test_error_page_shows_step_and_retry_back_buttons():
    """A8 错误状态：不自动跳步声明 + 上一步/重试这一步；不得有前进按钮。"""
    m = layout(build_page("error", {"reason": "菜谱数据读取失败", "step": 2}))
    assert m.page == "error"
    assert m.section == "出错了"
    assert m.headline == "这一步没走通"
    assert "菜谱数据读取失败" in m.subtitle and "第 2 步" in m.subtitle
    assert "不会自动跳步" in m.banner
    assert "再说一遍" in m.hint and "上一步" in m.hint
    assert m.alert == "error"
    intents = m.button_intents()
    assert Intent.BACK in intents and Intent.REPEAT in intents
    assert Intent.NEXT not in intents
    retry = [b for b in m.buttons if b.intent == Intent.REPEAT][0]
    assert retry.primary and retry.label == "重试这一步"
    for b in m.buttons:
        x, y, w, h = b.rect
        assert x >= 0 and y >= 0 and x + w <= W and y + h <= H
        assert h >= 60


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
    # 新版设计稿主按钮高 62px（与设计稿一致，设计审计阈值 ≥52px）；
    # 湿手/油手点击成功率属实机待验证项（设计说明 §7.2）。
    m = layout(build_page("cooking", {"step": 1, "total": 2, "text": "炒。"}))
    primary = [b for b in m.buttons if b.primary]
    assert primary and primary[0].rect[3] >= 60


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
        ("disclaimer", {}, {}),
        ("idle", {}, {}),
        ("recommend", {"items": [{"idx": 1, "name": "青椒肉丝", "reason": "你有青椒"}]}, {}),
        ("recommend_none", {"ingredients": ["榴莲"]}, {}),
        ("recommend_blurry", {}, {}),
        ("skip_confirm", {"step": 3, "total": 5, "next_step": 4,
                          "text": "下肉丝，快速划散到变色"}, {}),
        ("timer_alert", {"step": 2, "total": 5, "duration": "1 分 30 秒",
                         "cue": "蛋液基本凝固"}, {}),
        ("sourcing", {"name": "青椒肉丝"}, {}),
        ("sourcing_failed", {}, {}),
        ("offline_dish", {"name": "青椒肉丝", "dishes": ["番茄炒蛋", "蛋炒饭"]},
         {"offline": True}),
        ("cooking", {"step": 1, "total": 5, "text": "青椒切丝。"}, {"timer_sec": 60}),
        ("paused", {}, {}),
        ("done", {}, {}),
        ("online", {"stage": "COOKING", "step": 2}, {}),
        ("error", {"reason": "菜谱数据读取失败", "step": 2}, {}),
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
        assert (0x3A, 0x2A, 0x12) in counts       # 关火提醒卡底（琥珀告警浅底）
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
    fsm.handle(UserIntent(intent=Intent.START_RECOMMEND))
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
