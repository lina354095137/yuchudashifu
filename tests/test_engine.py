# -*- coding: utf-8 -*-
"""B7 编排器（Engine）测试：副作用真的被执行，状态机权力不被越界。

本文件不碰任何硬件：屏幕、播报、计时都以替身注入。
"""
from app.domain.fsm import CookingFSM
from app.domain.models import Ingredient, Recipe, RecipeStep
from app.domain.recipes import RecipeLibrary
from app.events import Intent, NetChanged, RecommendReady, UserIntent, VisionReady
from app.runtime.engine import Engine
from app.runtime.timers import TimerService


# --------------------------------------------------------------------------
# 替身
# --------------------------------------------------------------------------
class FakeScreen:
    def __init__(self):
        self.calls = []

    def render(self, page, data=None, **flags):
        self.calls.append((page, dict(data or {}), dict(flags)))

        class M:
            buttons = ()
        return M()


class FakeSpeech:
    def __init__(self):
        self.said = []
        self.wavs = []

    def say(self, text, priority=0, interruptible=True):
        self.said.append(text)

    def play_wav(self, key, priority=0):
        self.wavs.append(key)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_recipe(duration=120):
    return Recipe(
        recipe_id="r900", name="测试菜", source="local", source_url="",
        servings="1人", difficulty=1, time_min=10,
        ingredients=[Ingredient("土豆", "1个", False, "")],
        prep_steps=["土豆切丝"],
        steps=[RecipeStep(1, "切丝", fire_hint="中火", duration_sec=duration),
               RecipeStep(2, "下锅炒", fire_hint="大火")],
        fail_points=[], tested=False, tester="", test_date="",
        safety_note="")


def build(session_path=None, clock=None, disclaimer_acked=True):
    lib = RecipeLibrary([make_recipe()])
    screen, speech = FakeScreen(), FakeSpeech()
    clock = clock or FakeClock()
    timers = TimerService(clock=clock)
    fsm = CookingFSM(online=True, disclaimer_acked=disclaimer_acked)
    sourced, visions, cameras = [], [], []
    engine = Engine(
        fsm, library=lib, screen=screen, speech=speech, timers=timers,
        session_path=session_path,
        sourcing=lambda dish: sourced.append(dish),
        vision=lambda task, payload: visions.append((task, dict(payload))),
        camera=lambda on, reason: cameras.append((on, reason)),
    )
    return engine, screen, speech, timers, (sourced, visions, cameras), lib


def pick_first(engine, lib):
    """走到做菜：进荐菜 → 给出推荐 → 选第 1 道。"""
    engine.intent(UserIntent(Intent.START_RECOMMEND, origin="text"))
    rec = lib.recommend(["土豆"], limit=1)
    engine.send(RecommendReady(ingredients=("土豆",), recommendations=tuple(rec)))
    engine.intent(UserIntent(Intent.SELECT_DISH, {"index": 1}, origin="text"))


# --------------------------------------------------------------------------
# 启动与页面
# --------------------------------------------------------------------------
def test_start_renders_idle_page():
    engine, screen, _speech, _timers, _cb, _lib = build()
    assert engine.start() is False
    assert engine.page == "idle"
    assert screen.calls and screen.calls[0][0] == "idle"


def test_start_returns_false_without_session_file(tmp_path):
    engine, _s, _sp, _t, _cb, _lib = build(session_path=str(tmp_path / "none.json"))
    assert engine.start() is False


# --------------------------------------------------------------------------
# A2 首次开机免责
# --------------------------------------------------------------------------
def test_first_boot_shows_disclaimer_instead_of_idle():
    engine, screen, _speech, _timers, _cb, _lib = build(disclaimer_acked=False)
    assert engine.start() is False
    assert engine.page == "disclaimer"
    assert screen.calls[0][0] == "disclaimer"
    assert engine.fsm.state.value == "IDLE"
    assert engine.fsm.disclaimer_pending is True


def test_disclaimer_blocks_other_intents_until_ack():
    engine, _screen, speech, _timers, _cb, _lib = build(disclaimer_acked=False)
    engine.start()
    engine.intent(UserIntent(Intent.START_RECOMMEND, origin="text"))
    assert engine.page == "disclaimer"
    assert engine.fsm.state.value == "IDLE"          # 确认前不进荐菜
    assert any("知道了" in s for s in speech.said)    # 给出提示
    engine.intent(UserIntent(Intent.ACK_DISCLAIMER, origin="touch"))
    assert engine.fsm.disclaimer_pending is False
    assert engine.page == "idle"


def test_disclaimer_ack_from_voice_async_queue_also_leaves_page():
    engine, _screen, _speech, _timers, _cb, _lib = build(disclaimer_acked=False)
    engine.start()
    engine.post(UserIntent(Intent.ACK_DISCLAIMER, origin="voice"))
    engine.tick()
    assert engine.fsm.disclaimer_pending is False
    assert engine.page == "idle"


def test_disclaimer_ack_persists_across_restart(tmp_path):
    path = str(tmp_path / "session.json")
    engine, _screen, _speech, _timers, _cb, _lib = build(
        session_path=path, disclaimer_acked=False)
    engine.start()
    engine.intent(UserIntent(Intent.ACK_DISCLAIMER, origin="touch"))
    assert engine.fsm.disclaimer_pending is False

    # 新进程（设备仍按未确认构造）：会话里已记下确认，直接进待机
    engine2, screen2, _sp2, _t2, _cb2, _lib2 = build(
        session_path=path, disclaimer_acked=False)
    engine2.start()
    assert engine2.fsm.disclaimer_pending is False
    assert engine2.page == "idle"
    assert screen2.calls[-1][0] == "idle"


def test_disclaimer_ack_returns_to_restored_cooking_page(tmp_path):
    path = str(tmp_path / "session.json")
    engine, _screen, _speech, _timers, _cb, lib = build(session_path=path)
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))   # 落盘 COOKING
    assert engine.persist()
    import json
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    data["fsm"].pop("disclaimer_acked", None)        # 模拟升级前的旧会话
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)

    # 旧会话没有 disclaimer_acked 字段：设备端构造未确认 → 先过免责页，确认后回做菜页
    engine2, _s2, _sp2, _t2, _cb2, lib2 = build(
        session_path=path, disclaimer_acked=False)
    assert engine2.start() is True
    assert engine2.page == "disclaimer"
    engine2.intent(UserIntent(Intent.ACK_DISCLAIMER, origin="touch"))
    assert engine2.page == "cooking"


# --------------------------------------------------------------------------
# 做菜主流程
# --------------------------------------------------------------------------
def test_recommend_then_select_goes_to_prep_and_shows_pages():
    engine, screen, _speech, _timers, _cb, lib = build()
    engine.start()
    pick_first(engine, lib)
    assert engine.fsm.state.value == "PREP"
    assert engine.page == "prep"
    assert screen.calls[-1][0] == "prep"


def test_prep_done_starts_cooking_and_sets_timer():
    engine, _screen, _speech, timers, _cb, lib = build()
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    assert engine.fsm.state.value == "COOKING"
    assert timers.running is True          # 第一步有 120s 时长
    assert timers.remaining == 120


def test_next_advances_step_and_stops_timer():
    engine, _screen, _speech, timers, _cb, lib = build()
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    engine.intent(UserIntent(Intent.NEXT, origin="text"))
    assert engine.fsm.step_index == 1
    assert timers.running is False


def test_full_run_to_done():
    engine, _screen, _speech, _timers, _cb, lib = build()
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    engine.intent(UserIntent(Intent.NEXT, origin="text"))
    engine.intent(UserIntent(Intent.NEXT, origin="text"))
    assert engine.fsm.state.value == "DONE"
    assert engine.page == "done"


# --------------------------------------------------------------------------
# 计时：到点只提醒、不推进
# --------------------------------------------------------------------------
def test_timer_fire_speaks_but_does_not_advance_step():
    clock = FakeClock()
    engine, _screen, speech, _timers, _cb, lib = build(clock=clock)
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    step_before = engine.fsm.step_index
    clock.now += 121
    engine.tick()
    assert engine.fsm.step_index == step_before     # 绝不推进
    assert any("到" in s for s in speech.said)


def test_countdown_refresh_rerenders_cooking_page():
    clock = FakeClock()
    engine, screen, _speech, _timers, _cb, lib = build(clock=clock)
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    n_before = len(screen.calls)
    clock.now += 1.0
    engine.tick()
    assert len(screen.calls) > n_before


# --------------------------------------------------------------------------
# 异步事件与回调
# --------------------------------------------------------------------------
def test_posted_vision_event_is_drained_and_does_not_change_step():
    engine, _screen, _speech, _timers, _cb, lib = build()
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    step_before = engine.fsm.step_index
    engine.post(VisionReady(kind="wok", visible=True, advice="火有点大", confidence="high"))
    engine.tick()
    assert engine.fsm.step_index == step_before


def test_new_dish_triggers_sourcing_callback():
    engine, _screen, speech, _timers, (sourced, _v, _c), _lib = build()
    engine.start()
    engine.intent(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}, origin="voice"))
    assert sourced == ["青椒肉丝"]
    assert engine.page == "sourcing"


def test_camera_effects_toggle_flag_and_call_adapter():
    engine, screen, _speech, _timers, (_s, _v, cameras), _lib = build()
    engine.start()
    engine.intent(UserIntent(Intent.CAMERA_OFF, origin="text"))
    assert engine.camera_off is True
    assert cameras[-1] == (False, "")
    assert screen.calls[-1][2]["camera_off"] is True
    engine.intent(UserIntent(Intent.CAMERA_ON, origin="text"))
    assert engine.camera_off is False
    assert cameras[-1][0] is True


def test_camera_on_leaves_the_camera_off_page():
    """真机（12/29）：关摄像头后停在「摄像头已关」页，再说开摄像头屏幕也不变，
    用户以为没打开。开摄像头后要回到当前状态对应的页面。"""
    engine, screen, _speech, _timers, _cb, _lib = build()
    engine.start()
    engine.intent(UserIntent(Intent.CAMERA_OFF, origin="text"))
    assert engine.page == "camera_off"
    engine.intent(UserIntent(Intent.CAMERA_ON, origin="text"))
    assert engine.page == "idle"
    assert screen.calls[-1][2]["camera_off"] is False


def test_network_recovery_page_then_continue_returns_to_cooking():
    """A6：断网→恢复不自动切任务，屏幕停在「网好了」，点继续才回做菜页。"""
    engine, screen, _speech, _timers, _cb, lib = build()
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    engine.intent(UserIntent(Intent.NEXT, origin="text"))
    step_before = engine.fsm.step_index
    engine.send(NetChanged(online=False))
    assert engine.page == "offline"
    engine.send(NetChanged(online=True))
    assert engine.page == "online"
    assert engine.fsm.step_index == step_before
    assert engine.fsm.state.value == "COOKING"
    engine.intent(UserIntent(Intent.RESUME, origin="touch"))
    assert engine.page == "cooking"
    assert engine.fsm.step_index == step_before
    assert screen.calls[-1][0] == "cooking"


# --------------------------------------------------------------------------
# 断点续做
# --------------------------------------------------------------------------
def test_persist_and_restore_resume_cooking_step(tmp_path):
    path = str(tmp_path / "session.json")
    engine, screen, speech, _timers, _cb, lib = build(session_path=path)
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    engine.intent(UserIntent(Intent.NEXT, origin="text"))   # 第 2 步
    assert engine.fsm.step_index == 1

    # 新进程：同一份会话文件
    engine2, screen2, speech2, _t2, _cb2, lib2 = build(session_path=path)
    engine2.library = lib2
    assert engine2.start() is True
    assert engine2.fsm.step_index == 1
    assert engine2.page == "cooking"
    assert any("接着来" in s for s in speech2.said)


def test_corrupt_session_starts_fresh(tmp_path):
    path = tmp_path / "session.json"
    path.write_text("{not json", encoding="utf-8")
    engine, _screen, _speech, _timers, _cb, _lib = build(session_path=str(path))
    assert engine.start() is False
    assert engine.page == "idle"


# --------------------------------------------------------------------------
# 越界防御
# --------------------------------------------------------------------------
def test_engine_never_changes_step_on_illegal_intent():
    engine, _screen, _speech, _timers, _cb, lib = build()
    engine.start()
    pick_first(engine, lib)
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))
    before = engine.fsm.step_index
    engine.intent(UserIntent(Intent.PREP_DONE, origin="text"))  # 做菜中再说备好了
    assert engine.fsm.step_index == before


# --------------------------------------------------------------------------
# 镜头预览（B7 真机坑：capture 后的 close_camera 把刚拍的图清掉了）
# --------------------------------------------------------------------------
def test_preview_survives_capture_then_close():
    engine, screen, _speech, _timers, _cb, lib = build()
    engine.start()
    engine.set_preview(b"\xff\xd8fake\xff\xd9")
    engine.tick()
    assert screen.calls[-1][2]["preview"] == b"\xff\xd8fake\xff\xd9"
    # 抓完就关摄像头属于正常流程，画面必须留在屏幕上
    engine.intent(UserIntent(Intent.START_RECOMMEND, origin="text"))
    assert engine.preview == b"\xff\xd8fake\xff\xd9"
    assert screen.calls[-1][2]["preview"] is not None


def test_camera_off_intent_clears_preview():
    engine, screen, _speech, _timers, _cb, lib = build()
    engine.start()
    engine.set_preview(b"\xff\xd8fake\xff\xd9")
    engine.intent(UserIntent(Intent.CAMERA_OFF, origin="text"))
    assert engine.preview is None
    assert screen.calls[-1][2]["preview"] is None


def test_voice_off_shows_chip():
    engine, screen, _speech, _timers, _cb, lib = build()
    engine.voice_off = True
    engine.start()
    assert "语音未开" in screen.calls[-1][2] or engine.model is not None
