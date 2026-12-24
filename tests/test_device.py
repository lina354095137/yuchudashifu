# -*- coding: utf-8 -*-
"""B7 板端适配层测试：真屏推图、触摸按下沿、aplay 播报、摄像头按需抓帧。

全部用替身，不需要板子；板端真机验证见 B7 部署记录。
"""
import time

from app.dialogue.persona import build_persona
from app.dialogue.realtime_o import OutEvent
from app.dialogue.tools import intent_from_marker
from app.dialogue.voice_loop import apply_out_event
from app.domain.recipes import RecipeLibrary, load_library
from app.events import Intent
from app.runtime.audio_device import StreamSpeaker, f32_to_s16, s16_to_f32
from app.runtime.camera_device import CameraSource
from app.runtime.display_device import DeviceScreen
from app.runtime.screen import build_page, layout
from app.runtime.touch import TouchMapper
from app.runtime.touch_device import TouchReader, map_point


# --------------------------------------------------------------------------
# 采样格式
# --------------------------------------------------------------------------
def test_f32_s16_roundtrip_keeps_amplitude():
    import struct
    pcm = struct.pack("<3f", 0.0, 0.5, -0.5)
    s16 = f32_to_s16(pcm)
    assert len(s16) == 6
    back = s16_to_f32(s16)
    vals = struct.unpack("<3f", back)
    assert abs(vals[1] - 0.5) < 0.001
    assert abs(vals[2] + 0.5) < 0.001


def test_f32_to_s16_clamps_overflow():
    import struct
    pcm = struct.pack("<2f", 8.0, -8.0)
    data = f32_to_s16(pcm, gain=4.0)
    lo, hi = struct.unpack("<2h", data)
    assert lo == 32767 and hi == -32767


def test_f32_to_s16_ignores_trailing_partial_sample():
    import struct
    pcm = struct.pack("<1f", 0.1) + b"\x00\x00"
    assert len(f32_to_s16(pcm)) == 2


def test_s16_to_f32_handles_odd_length():
    assert len(s16_to_f32(b"\x01\x02\x03")) == 4


# --------------------------------------------------------------------------
# aplay 播放器
# --------------------------------------------------------------------------
class FakeStdin:
    def __init__(self):
        self.written = []
        self.closed = False

    def write(self, data):
        self.written.append(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class FakeProc:
    def __init__(self, stdin=None):
        self.stdin = stdin
        self.terminated = False
        self.args = None

    def terminate(self):
        self.terminated = True


class FakeRunner:
    def __init__(self):
        self.calls = []
        self.procs = []

    def __call__(self, args, **kwargs):
        stdin = FakeStdin() if kwargs.get("stdin") is not None else None
        proc = FakeProc(stdin)
        proc.args = list(args)
        self.calls.append(list(args))
        self.procs.append(proc)
        return proc


def wait_until(fn, timeout=1.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.01)
    return False


def test_speaker_pipes_pcm_to_aplay():
    runner = FakeRunner()
    sp = StreamSpeaker(runner=runner)
    import struct
    sp.put(struct.pack("<100f", *([0.25] * 100)), rate=24000)
    assert wait_until(lambda: sum(len(x) for x in runner.procs[0].stdin.written) == 200)
    assert runner.calls[0][:2] == ["aplay", "-q"]
    assert "-D" in runner.calls[0] and "plughw:0,1" in runner.calls[0]
    assert "-r" in runner.calls[0] and "24000" in runner.calls[0]
    sp.stop()
    assert runner.procs[0].terminated is True


def test_speaker_stop_interrupts_and_clears_queue():
    runner = FakeRunner()
    sp = StreamSpeaker(runner=runner)
    import struct
    for _ in range(5):
        sp.put(struct.pack("<480f", *([0.1] * 480)))
    sp.stop()
    assert sp.pending() == 0


def test_speaker_play_file_uses_aplay_path():
    runner = FakeRunner()
    sp = StreamSpeaker(runner=runner)
    assert sp.play_file("/tmp/x.wav") is True
    assert runner.calls[-1][:2] == ["aplay", "-q"]
    assert runner.calls[-1][-1] == "/tmp/x.wav"


# --------------------------------------------------------------------------
# 真屏渲染
# --------------------------------------------------------------------------
class FakeDisplay:
    def __init__(self):
        self.shown = []
        self.closed = False

    def show(self, img):
        self.shown.append(img)

    def width(self):
        return 640

    def height(self):
        return 480

    def close(self):
        self.closed = True


def test_device_screen_renders_and_shows_once():
    disp = FakeDisplay()
    screen = DeviceScreen(disp, converter=lambda img: ("converted", img.size))
    model = screen.render("idle")
    assert model.page == "idle"
    assert screen.frames == 1
    assert disp.shown == [("converted", (640, 480))]


def test_device_screen_swallows_render_errors():
    class BoomDisplay(FakeDisplay):
        def show(self, img):
            raise RuntimeError("vo busy")

    screen = DeviceScreen(BoomDisplay(), converter=lambda img: img)
    model = screen.render("cooking", {"step": 1, "total": 3, "text": "切丝"})
    assert model.page == "cooking"      # 屏幕失败不影响流程
    assert screen.frames == 0


def test_device_screen_size_reads_display():
    assert DeviceScreen(FakeDisplay()).size() == (640, 480)


# --------------------------------------------------------------------------
# 触摸
# --------------------------------------------------------------------------
class FakeTouch:
    def __init__(self, samples):
        self.samples = list(samples)

    def read(self):
        return self.samples.pop(0) if self.samples else [0, 0, 0]


def test_touch_reader_fires_only_on_press_edge():
    model = layout(build_page("cooking", {"step": 1, "total": 3, "text": "切丝"}))
    mapper = TouchMapper()
    mapper.bind(model)
    btn = model.buttons[0]
    x, y = btn.rect[0] + 5, btn.rect[1] + 5
    reader = TouchReader(FakeTouch([[x, y, 1], [x, y, 1], [x, y, 1], [0, 0, 0], [x, y, 1]]),
                         mapper)
    first = reader.poll()
    assert first is not None and first.intent == btn.intent
    assert reader.poll() is None        # 按住不放不再触发
    assert reader.poll() is None
    assert reader.poll() is None        # 松开
    assert reader.poll() is not None    # 再按一次算新的一下


def test_touch_reader_ignores_blank_area_and_bad_samples():
    model = layout(build_page("idle"))
    mapper = TouchMapper()
    mapper.bind(model)
    reader = TouchReader(FakeTouch([[1, 1, 1], None, [1, 1]]), mapper)
    assert reader.poll() is None
    assert reader.poll() is None
    assert reader.poll() is None


def test_map_point_applies_scale_and_offset():
    assert map_point(320, 240) == (320.0, 240.0)
    assert map_point(160, 120, scale=(2.0, 2.0)) == (320.0, 240.0)
    assert map_point(330, 250, offset=(10, 10)) == (320.0, 240.0)


# --------------------------------------------------------------------------
# 摄像头（按需开、抓完关）
# --------------------------------------------------------------------------
class FakeImg:
    """按板端真实行为：to_jpeg() 返回**新的**、已编码的 Image；取字节用 to_bytes()。"""

    def __init__(self, jpeg: bool = False):
        self.jpeg = jpeg

    def to_jpeg(self):
        return FakeImg(jpeg=True)

    def to_bytes(self):
        return b"\xff\xd8jpeg\xff\xd9" if self.jpeg else b"\x00" * 12


class FakeCam:
    def __init__(self):
        self.closed = False

    def read(self):
        return FakeImg()

    def close(self):
        self.closed = True


def test_camera_capture_returns_jpeg_and_closes():
    cam = FakeCam()
    src = CameraSource(factory=lambda: cam)
    data = src.capture_jpeg()
    assert data.startswith(b"\xff\xd8")     # 必须是 JPEG 字节，不是 Image 对象
    assert cam.closed is True
    assert src.frames == 1


def test_camera_failure_returns_empty():
    def boom():
        raise RuntimeError("no device")

    src = CameraSource(factory=boom)
    assert src.capture_jpeg() == b""
    assert src.frames == 0


# --------------------------------------------------------------------------
# 人设与指令标记
# --------------------------------------------------------------------------
def test_persona_contains_library_and_fills_prefs():
    lib = load_library("data/recipes")
    text = build_persona(lib, prefs="不吃香菜")
    assert "不吃香菜" in text
    assert "{prefs}" not in text
    assert lib.all()[0].name in text
    assert "◾" not in text


def test_persona_without_library_tells_model_to_search():
    text = build_persona(RecipeLibrary([]))
    assert "上网" in text


def test_intent_from_marker_maps_known_tools():
    assert intent_from_marker("next").intent == Intent.NEXT
    it = intent_from_marker("select_dish", "2")
    assert it.intent == Intent.SELECT_DISH and it.args["index"] == 2
    assert intent_from_marker("find_recipe", "青椒肉丝").args["name"] == "青椒肉丝"
    assert intent_from_marker("volume", "up").intent == Intent.VOLUME_UP


def test_intent_from_marker_rejects_bad_args():
    assert intent_from_marker("select_dish", "9") is None
    assert intent_from_marker("select_dish", "abc") is None
    assert intent_from_marker("volume", "louder") is None
    assert intent_from_marker("find_recipe", "") is None
    assert intent_from_marker("nonsense") is None


# --------------------------------------------------------------------------
# 语音下行事件分发
# --------------------------------------------------------------------------
class FakeSpeaker:
    def __init__(self):
        self.puts = []

    def put(self, data, rate):
        self.puts.append((len(data), rate))


def test_apply_out_event_posts_marker_intents():
    posted = []
    n = apply_out_event(OutEvent("text", text="好，下一步 <<CMD:next>> 走起"),
                        post=posted.append)
    assert n == 1 and posted[0].intent == Intent.NEXT
    assert posted[0].origin == "voice"


def test_apply_out_event_ignores_unknown_marker():
    posted = []
    assert apply_out_event(OutEvent("text", text="<<CMD:whatever>>"), post=posted.append) == 0
    assert posted == []


def test_apply_out_event_audio_goes_to_speaker():
    import struct
    speaker = FakeSpeaker()
    apply_out_event(OutEvent("audio", audio=struct.pack("<480f", *([0.2] * 480))),
                    post=lambda x: None, speaker=speaker)
    assert speaker.puts == [(960, 24000)]


def test_apply_out_event_listen_triggers_interrupt():
    hits = []
    apply_out_event(OutEvent("listen"), post=lambda x: None, on_listen=lambda: hits.append(1))
    assert hits == [1]


# --------------------------------------------------------------------------
# 兜底话术与点击音
# --------------------------------------------------------------------------
def test_signature_recommendation_does_not_claim_ingredients():
    from app.domain.recipes import RecipeLibrary, load_library
    from app.domain.scripts import format_recommendation

    lib = load_library("data/recipes")
    rec = lib.signature(1)[0]
    line = format_recommendation(rec)
    assert "招牌" in line
    assert "你有" not in line and "做不了" not in line


# --------------------------------------------------------------------------
# 兜底：模型忘发标记时从它自己的话里认出“想做 X”
# --------------------------------------------------------------------------
def test_guess_dish_only_for_unknown_dish_in_idle():
    from app.dialogue.voice_loop import VoiceLoop
    from app.domain.recipes import load_library

    lib = load_library("data/recipes")
    known = lib.all()[0].name

    class FakeFSM:
        class state:
            value = "IDLE"

    class Eng:
        fsm = FakeFSM()

        def post(self, ev):
            pass

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=lib)
    # 库里有鱼香肉丝 → 不该联网；用库里没有的菜验证兜底识别
    assert v._guess_dish("好，咱们来做松鼠鳜鱼") == "松鼠鳜鱼"
    assert v._guess_dish("先做备料吧") is None          # 不是菜名
    assert v._guess_dish("可以做%s" % known) is None     # 库里的菜不联网
    assert v._guess_dish("好，咱们来做松鼠鳜鱼") is None  # 同一句不重复触发


def test_guess_dish_ignored_while_cooking():
    from app.dialogue.voice_loop import VoiceLoop

    class FakeFSM:
        class state:
            value = "COOKING"

    class Eng:
        fsm = FakeFSM()

        def post(self, ev):
            pass

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=object())
    assert v._guess_dish("来做鱼香肉丝") is None


def test_make_click_wav_creates_playable_file(tmp_path):
    import wave

    from app.runtime.audio_device import make_click_wav

    p = tmp_path / "click.wav"
    assert make_click_wav(p) is True
    with wave.open(str(p), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getframerate() == 48000
        assert w.getnframes() > 0
        assert len(w.readframes(w.getnframes())) > 48000 * 2 * 0.2   # 含前导静音


# --------------------------------------------------------------------------
# 视觉回调（B7 真机踩过的坑：confident_names 是属性不是方法）
# --------------------------------------------------------------------------
class FakeVLM:
    is_mock = False

    def ask(self, jpeg, prompt, max_tokens=400):
        return '{"items": [{"name": "番茄", "confidence": "high"},' \
               ' {"name": "鸡蛋", "confidence": "high"}]}'


class FakeEngine:
    def __init__(self):
        self.posted = []
        self.previews = []

    def post(self, ev):
        self.posted.append(ev)

    def set_preview(self, jpeg):
        self.previews.append(jpeg)


def test_recommend_hook_uses_confident_names_and_preview():
    from app.main import make_vision_hooks
    from app.domain.recipes import load_library

    lib = load_library("data/recipes")
    engine = FakeEngine()
    cam = FakeCam()

    class FakeCamSrc:
        def capture_jpeg(self):
            return b"\xff\xd8fake\xff\xd9"

    on_camera, _on_vision = make_vision_hooks(
        None, lib, {"engine": engine}, FakeCamSrc(), logger_fn=lambda m: None,
        vlm=FakeVLM())

    # 直接跑同步版本：线程里也是同一个 job，这里复用被测逻辑
    import threading
    t = threading.Thread(target=on_camera, args=(True, "recommend"))
    t.start()
    t.join(timeout=5)
    assert engine.previews, "抓到的画面要贴到屏幕上"
    assert engine.posted, "必须回投 RecommendReady"
    ev = engine.posted[-1]
    assert "番茄" in ev.ingredients and "鸡蛋" in ev.ingredients
    assert any(r.recipe.name == "番茄炒蛋" for r in ev.recommendations)
