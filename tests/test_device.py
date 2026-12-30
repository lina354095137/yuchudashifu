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
    assert intent_from_marker("知道了").intent == Intent.ACK_DISCLAIMER
    assert intent_from_marker("ack_disclaimer").intent == Intent.ACK_DISCLAIMER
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
# 本地播报 -> 官方 AudioIO 扬声器（与实时下行共用唯一 aplay）
# --------------------------------------------------------------------------
class _FakeOfficialSpeaker:
    def __init__(self):
        self.puts = []

    def put(self, pcm, rate):
        self.puts.append((len(pcm), rate))


class _FakeAudioIO:
    def __init__(self):
        self.speaker = _FakeOfficialSpeaker()
        self.starts = 0

    def start_speaker(self):
        self.starts += 1
        return self.speaker


def test_audio_io_wav_player_pushes_resampled_pcm_to_official_speaker(tmp_path):
    """真机（12/29）：实时会话的官方 aplay 独占声卡，本地 TTS 另起 aplay 一律 EBUSY，
    备料/步骤播报完全没声。改为把 WAV 转成 24k 塞进官方 Speaker（同一条 aplay）。"""
    import wave
    from app.runtime.audio_device import AudioIOWavPlayer

    path = tmp_path / "line.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"\x00\x10" * 4800)        # 48k 下 0.1s
    io = _FakeAudioIO()
    logs = []
    player = AudioIOWavPlayer(io, logger=logs.append)
    assert player.play_file_blocking(str(path)) is True
    assert io.starts == 1
    total = sum(n for n, _ in io.speaker.puts)
    assert total == 2400 * 2                     # 24k 下同样 0.1s
    assert all(rate == 24000 for _, rate in io.speaker.puts)
    assert logs == []


def test_audio_io_wav_player_logs_failure(tmp_path):
    from app.runtime.audio_device import AudioIOWavPlayer

    logs = []
    player = AudioIOWavPlayer(_FakeAudioIO(), logger=logs.append)
    assert player.play_file_blocking(str(tmp_path / "missing.wav")) is False
    assert any("播放 WAV 失败" in s for s in logs)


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
# 模型没发标记时：不猜（从模型自己的话里猜菜名，真机踩过大坑）
# --------------------------------------------------------------------------
def test_no_marker_means_no_intent():
    from app.dialogue.voice_loop import VoiceLoop

    posted = []

    class FakeFSM:
        class state:
            value = "IDLE"

    class Eng:
        fsm = FakeFSM()

        def post(self, ev):
            posted.append(ev)

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=object())
    assert v._flush_text("因为做了三十年灶台活儿，最懂一日三餐的滋味。") == 0
    assert v._flush_text("家里有什么食材？想做番茄炒蛋还是青椒肉丝？") == 0
    assert posted == []


def test_marker_with_space_is_recognised():
    """真机原样：模型写成 <<CMD:find recipe:佛跳墙>>，必须能认出来。"""
    from app.dialogue.voice_loop import VoiceLoop

    posted = []

    class FakeFSM:
        class state:
            value = "RECOMMEND"

    class Eng:
        fsm = FakeFSM()

        def post(self, ev):
            posted.append(ev)

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=object())
    assert v._flush_text("这个我没做过，我上网给你找做法。<<CMD:find recipe:佛跳墙>>") == 1
    assert posted[0].intent.value == "NEW_DISH"
    assert posted[0].args["name"] == "佛跳墙"


def test_drop_backlog_empties_queue_and_counts():
    import asyncio

    from app.dialogue.voice_loop import drop_backlog

    async def run():
        q = asyncio.Queue(maxsize=64)
        for i in range(5):
            q.put_nowait(b"\x00" * 32000)
        assert drop_backlog(q) == 5
        assert q.empty()
        assert drop_backlog(q) == 0
    asyncio.run(run())


def test_sender_paces_frames_instead_of_bursting():
    """真机（input_rate_exceeded）：连上后一口气把攒下的音频全发出去，被服务端断开。"""
    import asyncio
    import time

    from app.dialogue.voice_loop import VoiceLoop

    class Eng:
        class fsm:
            class state:
                value = "IDLE"

        def post(self, ev):
            pass

    class FakeClient:
        def __init__(self):
            self.times = []

        async def send_frame(self, frame):
            self.times.append(time.monotonic())

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=object())
    v.MIN_SEND_INTERVAL = 0.2
    v.SILENT_RATIO = 0.5            # 本用例只测节奏，不触发丢帧

    async def run():
        q = asyncio.Queue(maxsize=64)
        for _ in range(4):
            q.put_nowait((b"\x01\x00" * 16000, time.monotonic(), 100.0))   # 有声帧，不会被当成静音丢掉
        client = FakeClient()
        task = asyncio.ensure_future(v._sender(client, q))
        deadline = time.monotonic() + 5
        while len(client.times) < 4 and not task.done() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        task.cancel()
        return client.times

    times = asyncio.run(run())
    assert len(times) == 4
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert min(gaps) >= 0.12           # 间隔被拉开，不再是一次性发完（留出系统计时误差）
    assert max(gaps) < 1.0


def test_send_interval_leaves_margin_below_server_limit():
    """板上实验：贴着 1.0 秒发也会被服务端按 input_rate_exceeded 断开，必须留余量。"""
    from app.dialogue.voice_loop import VoiceLoop

    assert VoiceLoop.MIN_SEND_INTERVAL > 1.0


def test_speaking_flag_tracks_loud_frames():
    """主循环靠它决定要不要碰摄像头：有人说话时不拍（开关摄像头会卡断麦克风采集）。"""
    import asyncio
    import time

    from app.dialogue.voice_loop import VoiceLoop

    class Eng:
        class fsm:
            class state:
                value = "IDLE"

        def post(self, ev):
            pass

    class FakeClient:
        async def send_frame(self, frame):
            pass

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=object())
    v.MIN_SEND_INTERVAL = 0.01
    v.SILENT_RATIO = 0.5            # 不触发丢帧，只看「说话」标记

    async def run():
        q = asyncio.Queue(maxsize=64)
        for rms in (100.0, 110.0, 100.0, 900.0):     # 三帧底噪 + 一帧人声
            q.put_nowait((b"\x01\x00" * 16000, time.monotonic(), rms))
        task = asyncio.ensure_future(v._sender(FakeClient(), q))
        deadline = time.monotonic() + 3
        while not v.speaking and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        task.cancel()                                  # 说话标记一旦出现就停，其余帧不必发完
    asyncio.run(run())
    assert v.speaking is True
    v.voice_active_until = 0.0
    assert v.speaking is False


def _frame(rms, tag=b"a"):
    return (tag * 32000, 0.0, rms)


def test_trim_backlog_drops_silent_frames_first_and_keeps_order():
    from app.dialogue.voice_loop import trim_backlog

    floor = 100.0
    frames = [_frame(500, b"1"), _frame(20, b"2"), _frame(800, b"3"), _frame(30, b"4")]
    kept, quiet, forced = trim_backlog(frames[0], frames[1:], floor,
                                       silent_ratio=2.5, max_backlog=8)
    assert [f[0][:1] for f in kept] == [b"1", b"3"]   # 有声帧按先后顺序保留
    assert (quiet, forced) == (2, 0)


def test_trim_backlog_forces_dropping_loudest_backlog_kept():
    from app.dialogue.voice_loop import trim_backlog

    frames = [_frame(100 + i) for i in range(10)]      # 全是说话声，底噪 20（限值 50）
    kept, quiet, forced = trim_backlog(frames[0], frames[1:], 20.0,
                                       silent_ratio=2.5, max_backlog=8)
    assert len(kept) == 7                              # 最多落后 max_backlog - 1 帧
    assert quiet == 0 and forced == 3
    assert min(f[2] for f in kept) >= 103               # 丢的是音量最小的几帧


def test_trim_backlog_keeps_everything_when_not_behind():
    from app.dialogue.voice_loop import trim_backlog

    kept, quiet, forced = trim_backlog(_frame(20), [], 100.0, silent_ratio=2.5, max_backlog=8)
    assert len(kept) == 1 and (quiet, forced) == (0, 0)


def test_frame_rms_digital_silence_is_zero_and_louder_is_bigger():
    from array import array

    from app.dialogue.voice_loop import frame_rms

    assert frame_rms(b"\x00" * 32000) == 0.0
    assert frame_rms(array("h", [3000, -3000] * 8000).tobytes()) > \
        frame_rms(array("h", [300, -300] * 8000).tobytes())
    assert frame_rms(b"") == 0.0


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
