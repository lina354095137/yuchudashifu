# -*- coding: utf-8 -*-
"""B5 测试：实时语音协议 / 指令分发 / 播报队列（全双工，可打断）。

B5 门槛：
- mock 服务端下的握手、上行帧、下行音频全链路协议正确；
- 工具分发在非法状态返回 ok:=false 且 step_i 不变；
- 打断清空待播队列；三档音量生效。
"""
import asyncio
import base64
import json

import pytest

from app.dialogue.realtime_o import (
    MAX_AUDIO_IN,
    InFrame,
    RTState,
    RealtimeClient,
    RealtimeError,
    RealtimeProtocol,
    build_system_prompt,
    realtime_url,
)
from app.dialogue.speech import SpeechItem, SpeechPlayer, SpeechQueue
from app.dialogue.tools import (
    TOOL_SPECS,
    ToolRegistry,
    extract_markers,
    specs,
    tool_names,
)
from app.domain.fsm import CookingFSM
from app.domain.models import recipe_from_dict
from app.domain.recipes import RecipeLibrary
from app.events import DishSelected, Intent, State, UserIntent

PROMPT = "你是做饭搭子。"


def _pcm(nbytes: int = 3200) -> bytes:
    return b"\x00" * nbytes


def _pcm_b64(nbytes: int = 3200) -> str:
    return base64.b64encode(_pcm(nbytes)).decode("ascii")


# --------------------------------------------------------------------------
# 协议状态机
# --------------------------------------------------------------------------
def test_handshake_queued_then_init_then_ready():
    p = RealtimeProtocol(PROMPT)
    assert p.receive({"type": "session.queued", "position": 3}).kind == "queued"
    ev = p.receive({"type": "session.queue_done"})
    assert ev.kind == "initializing"
    sends = p.drain_sends()
    assert sends[0]["type"] == "session.init"
    assert sends[0]["payload"]["system_prompt"] == PROMPT
    ready = p.receive({"type": "session.created", "session_id": "s-1"})
    assert ready.kind == "ready" and ready.meta["session_id"] == "s-1"
    assert p.state == RTState.READY
    assert p.drain_sends() == []


def test_protocol_rejects_out_of_order_events():
    p = RealtimeProtocol(PROMPT)
    with pytest.raises(RealtimeError):
        p.receive({"type": "session.created", "session_id": "x"})
    p2 = RealtimeProtocol(PROMPT)
    p2.receive({"type": "session.queue_done"})
    with pytest.raises(RealtimeError):
        p2.receive({"type": "session.queue_done"})


def test_output_before_ready_is_rejected():
    p = RealtimeProtocol(PROMPT)
    with pytest.raises(RealtimeError):
        p.receive({"type": "response.output.delta", "kind": "text", "text": "hi"})


def test_input_frame_requires_ready_and_valid_audio():
    p = RealtimeProtocol(PROMPT)
    with pytest.raises(RealtimeError):
        p.input_message(InFrame(_pcm()))
    p.receive({"type": "session.queue_done"})
    p.receive({"type": "session.created", "session_id": "s"})
    msg = p.input_message(InFrame(_pcm(6400)))
    assert msg["type"] == "input.append"
    assert msg["input"]["audio"] == _pcm_b64(6400)
    assert msg["input"]["video_frames"] == []
    assert msg["input"]["max_slice_nums"] == 1


def test_input_frame_rejects_bad_audio():
    p = RealtimeProtocol(PROMPT)
    p.receive({"type": "session.queue_done"})
    p.receive({"type": "session.created", "session_id": "s"})
    with pytest.raises(RealtimeError):
        p.input_message(InFrame(b""))
    with pytest.raises(RealtimeError):
        p.input_message(InFrame(b"\x00" * 6))          # 不是 4 的倍数
    with pytest.raises(RealtimeError):
        p.input_message(InFrame(_pcm(MAX_AUDIO_IN + 4)))   # 超过 1 秒


def test_input_frame_with_jpeg():
    p = RealtimeProtocol(PROMPT)
    p.receive({"type": "session.queue_done"})
    p.receive({"type": "session.created", "session_id": "s"})
    jpeg = b"\xff\xd8" + b"x" * 100 + b"\xff\xd9"
    msg = p.input_message(InFrame(_pcm(), jpeg=jpeg))
    assert len(msg["input"]["video_frames"]) == 1
    assert base64.b64decode(msg["input"]["video_frames"][0]) == jpeg
    with pytest.raises(RealtimeError):
        p.input_message(InFrame(_pcm(), jpeg=b"not-a-jpeg"))


def test_downlink_text_listen_audio():
    p = RealtimeProtocol(PROMPT)
    p.receive({"type": "session.queue_done"})
    p.receive({"type": "session.created", "session_id": "s"})
    assert p.receive({"type": "response.output.delta", "kind": "text",
                      "text": "好嘞"}).text == "好嘞"
    assert p.receive({"type": "response.output.delta", "kind": "listen"}).kind == "listen"
    audio = p.receive({"type": "response.output.delta", "kind": "audio",
                       "audio": _pcm_b64(4800)})
    assert audio.kind == "audio" and len(audio.audio) == 4800


def test_downlink_audio_validation():
    p = RealtimeProtocol(PROMPT)
    p.receive({"type": "session.queue_done"})
    p.receive({"type": "session.created", "session_id": "s"})
    with pytest.raises(RealtimeError):
        p.receive({"type": "response.output.delta", "kind": "audio", "audio": ""})
    with pytest.raises(RealtimeError):
        p.receive({"type": "response.output.delta", "kind": "audio", "audio": "!!!"})
    bad = base64.b64encode(b"\x00" * 6).decode()   # 非 4 倍数
    with pytest.raises(RealtimeError):
        p.receive({"type": "response.output.delta", "kind": "audio", "audio": bad})


def test_error_event_raises_and_closes():
    p = RealtimeProtocol(PROMPT)
    p.receive({"type": "session.queue_done"})
    p.receive({"type": "session.created", "session_id": "s"})
    with pytest.raises(RealtimeError):
        p.receive({"type": "error", "error": {"code": "rate_limit"}})
    assert p.state == RTState.CLOSED


def test_session_closed_and_close_message():
    p = RealtimeProtocol(PROMPT)
    p.receive({"type": "session.queue_done"})
    p.receive({"type": "session.created", "session_id": "s"})
    assert p.close_message("bye")["type"] == "session.close"
    assert p.state == RTState.CLOSING
    assert p.close_message() == {}                 # 不重复发
    p2 = RealtimeProtocol(PROMPT)
    p2.receive({"type": "session.queue_done"})
    p2.receive({"type": "session.created", "session_id": "s"})
    assert p2.receive({"type": "session.closed", "reason": "done"}).kind == "closed"
    assert p2.state == RTState.CLOSED


def test_unknown_event_is_ignored():
    p = RealtimeProtocol(PROMPT)
    assert p.receive({"type": "whatever"}).kind == "ignored"
    with pytest.raises(RealtimeError):
        p.receive("not json")


def test_system_prompt_includes_marker_hint():
    text = build_system_prompt("人设", extra="额外要求")
    assert "人设" in text and "额外要求" in text and "<<CMD:下一步>>" in text


def test_prompt_keeps_model_from_claiming_it_will_search_online():
    """真机：会做的菜，模型也说「这个我没做过，我上网给你找做法」。改由机器判断并播报。"""
    text = build_system_prompt("人设")
    assert "好，佛跳墙。<<CMD:找做法:佛跳墙>>" in text      # 示例只做简短确认
    assert "你：这个我没做过" not in text                    # 示例里不再出现这句话
    assert "不要说" in text and "我上网给你找做法" in text    # 明确禁止
    assert "不管在不在【菜谱库】" in text                    # 不再让模型判断在不在库里


def test_quit_words_are_taught_to_the_model_as_end():
    """真机（12/27 日志）：用户说「退出」，模型回了「好，糖醋排骨。」且没带标记，
    设备不停。要教会模型：退出/不做了 = 结束；模型若写成 <<CMD:退出>> 也要认。"""
    from app.dialogue.tools import MARKER_HINT, intent_from_marker, normalize_marker

    text = build_system_prompt("人设")
    assert "退出 / 不做了" in text
    assert "结束、退出、不做了 <<CMD:结束>>" in MARKER_HINT
    for word in ("退出", "不做了"):
        name, _ = normalize_marker(word)
        assert name == "end"
        assert intent_from_marker(name, "").intent.value == "END"


def test_audio_right_after_a_command_marker_is_not_played():
    """真机（12/27 日志）：带指令的回复里，标记文字到了之后还会再来 1~4 秒声音，
    用户听到一句英文尾巴（模型把标记念出来）。标记之后一小段时间的下行声音不播。"""
    import time
    from app.dialogue.voice_loop import VoiceLoop

    class Eng:
        def post(self, ev):
            pass

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=object())
    assert v._mute_until == 0.0
    v._pending = "好，接着下一步。<<CMD:下一步>>"
    assert v._drain_markers() == 1
    assert v._mute_until > time.monotonic()
    assert v.AUDIO_MUTE_AFTER_MARKER <= 8.0      # 不能太长，否则会吃掉下一句回复的开头
    v._pending = "先烧热锅倒油。"
    assert v._drain_markers() == 0


def _tone(seconds: float, level: float = 0.5) -> bytes:
    import array
    return array.array("f", [level] * int(24000 * seconds)).tobytes()


def test_post_marker_audio_keeps_the_sentence_tail_and_stops_at_the_pause():
    """用户反馈：标记之后的声音整块丢掉会截掉最后半个字。要留到第一个停顿为止。"""
    from app.dialogue.voice_loop import trim_after_marker

    pcm = _tone(0.3) + _tone(0.3, 0.0) + _tone(0.4)      # 收尾 + 停顿 + 念标记
    assert trim_after_marker(pcm) == pcm[: int(0.3 * 24000) * 4]


def test_post_marker_audio_without_pause_is_capped_short():
    from app.dialogue.voice_loop import trim_after_marker

    pcm = _tone(1.2)
    assert trim_after_marker(pcm) == pcm[: int(0.6 * 24000) * 4]
    assert trim_after_marker(b"") == b""


def test_post_marker_audio_with_leading_silence_is_a_new_sentence():
    """真机（12/29 日志）：标记后第一块声音开头有 ~0.48s 静音再接说话（下一句开头）。
    旧逻辑在第 80ms 就撞上这段静音，把整块切成只剩 80ms 静音，下一句开头被吞。
    明显前导静音要当作新一句，整块保留；整块静音则不用播。"""
    from app.dialogue.voice_loop import trim_after_marker

    pcm = _tone(0.48, 0.0) + _tone(0.52)
    assert trim_after_marker(pcm) == pcm
    assert trim_after_marker(_tone(1.0, 0.0)) == b""

def test_persona_library_head_no_longer_tells_model_to_say_search_online():
    from app.dialogue.persona import build_persona

    class Lib:
        @staticmethod
        def all():
            return []

    prompt = build_persona(Lib())
    assert "遇到菜名一律说「我上网给你找做法」" not in prompt
    assert "就说「这个我没做过" not in prompt


def test_truncated_marker_at_end_of_utterance_is_still_accepted():
    """真机原样日志（13:03:28）：回话被截在标记中间，结尾的 >> 没有到。
    按完整标记去认 = 模型没下指令 = 设备毫无反应。"""
    from app.dialogue.voice_loop import VoiceLoop

    posted = []

    class Eng:
        class fsm:
            class state:
                value = "IDLE"

        def post(self, ev):
            posted.append(ev)

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=object())
    assert v._flush_text("好，酸辣土豆丝。<<CMD:找做法:酸辣土豆") == 1
    assert posted[0].intent.value == "NEW_DISH"
    assert posted[0].args["name"] == "酸辣土豆"

    assert v._flush_text("好，接着下一步。<<CMD:下一步") == 1
    assert posted[1].intent.value == "NEXT"


def test_truncated_marker_is_not_accepted_while_streaming():
    """逐字接收时不能用这条宽松规则：标记只是还没收全，不是被截断。"""
    from app.dialogue.tools import extract_markers

    clean, markers = extract_markers("好。<<CMD:下一步")
    assert markers == [] and "CMD" in clean


def test_flushing_text_without_any_marker_does_nothing():
    from app.dialogue.voice_loop import VoiceLoop

    class Eng:
        class fsm:
            class state:
                value = "IDLE"

        def post(self, ev):
            raise AssertionError("不该投递任何意图")

    v = VoiceLoop(Eng(), api_key="k", url="", persona="", library=object())
    assert v._flush_text("好，酸辣土豆丝。") == 0
    assert v._flush_text("先腌黄瓜，加盐杀出水分。") == 0


def _run_voice(monkeypatch, probe_results, io_errors):
    """用假的网络探测和假的音频设备跑 run()，返回 (事件顺序, 日志)。"""
    import app.dialogue.voice_loop as vl

    monkeypatch.setattr(vl, "NETWORK_POLL", 0.01)
    order, logs = [], []
    stop = asyncio.Event()

    def probe():
        order.append("probe")
        return probe_results.pop(0) if len(probe_results) > 1 else probe_results[0]

    def io_factory():
        order.append("io")
        err = io_errors.pop(0)
        if len(io_errors) == 0:
            stop.set()          # 最后一次出错后不再重连，让 run() 收尾
        raise err

    class Eng:
        pass

    v = vl.VoiceLoop(Eng(), api_key="k", url="", persona="", library=object(),
                     io_factory=io_factory, network_probe=probe, logger=logs.append)
    asyncio.run(v.run(stop))
    return order, logs


def test_voice_waits_for_network_before_first_connection(monkeypatch):
    """真机踩过（12/27 日志）：断电开机后 Wi-Fi 比程序晚就绪，一连三次域名解析失败后
    语音再没起来。开机要等网络通了再去连。"""
    order, logs = _run_voice(monkeypatch, ["no dns", "no dns", None], [RuntimeError("x")])
    assert order == ["probe", "probe", "probe", "io"]
    assert any("网络未就绪" in m for m in logs)
    assert any("网络已就绪" in m for m in logs)


def test_dns_failure_in_session_triggers_network_wait_again(monkeypatch):
    order, logs = _run_voice(
        monkeypatch, [None],
        [OSError("[Errno -3] Temporary failure in name resolution"), RuntimeError("boom")])
    assert order == ["probe", "io", "probe", "io"]
    assert any("Temporary failure" in m for m in logs)


def test_other_failure_keeps_plain_backoff_without_network_wait(monkeypatch):
    order, _ = _run_voice(monkeypatch, [None], [RuntimeError("boom"), RuntimeError("boom")])
    assert order == ["probe", "io", "io"]


def test_realtime_url_keeps_existing_query():
    class C:
        realtime_url = "wss://api.modelbest.cn/v1/realtime?mode=video&model=X"
        model_o = "MiniCPM-o-5.5"

    class C2:
        realtime_url = "wss://api.modelbest.cn/v1/realtime"
        model_o = "MiniCPM-o-5.5"

    assert realtime_url(C()).endswith("model=X")
    # B7 现场：纯语音对话走 mode=audio（video 模式不发视频帧会被服务端断掉）
    assert "mode=audio" in realtime_url(C2())
    assert "MiniCPM-o-5.5" in realtime_url(C2())


# --------------------------------------------------------------------------
# 传输层（FakeWs，不出网）
# --------------------------------------------------------------------------
class FakeWs:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []
        self.closed = False

    async def recv(self):
        if not self.incoming:
            raise RuntimeError("no more events")
        return json.dumps(self.incoming.pop(0))

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.closed = True


def test_client_handshake_and_send_frame():
    ws = FakeWs([
        {"type": "session.queued", "position": 1},
        {"type": "session.queue_done"},
        {"type": "session.created", "session_id": "s-9"},
    ])

    async def fake_connect(url, key, timeout):
        assert key == "k-1"
        return ws

    async def run():
        c = RealtimeClient("k-1", system_prompt=PROMPT, connect=fake_connect)
        assert (await c.open()).kind == "queued"
        assert (await c.pump()).kind == "initializing"
        assert ws.sent[-1]["type"] == "session.init"
        assert (await c.pump()).kind == "ready"
        await c.send_frame(InFrame(_pcm(6400)))
        assert ws.sent[-1]["type"] == "input.append"
        await c.close()
        assert ws.sent[-1]["type"] == "session.close"
        assert ws.closed

    asyncio.run(run())


def test_client_requires_key_without_injected_connect():
    with pytest.raises(RealtimeError):
        RealtimeClient("")


def test_client_bad_json_from_server_raises():
    class BadWs(FakeWs):
        async def recv(self):
            return "{oops"

    async def fake_connect(url, key, timeout):
        return BadWs([{"type": "session.queued"}])

    async def run():
        c = RealtimeClient("k", system_prompt=PROMPT, connect=fake_connect)
        with pytest.raises(RealtimeError):
            await c.open()
    asyncio.run(run())


# --------------------------------------------------------------------------
# 工具分发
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


def _cooking_fsm():
    lib = _lib()
    fsm = CookingFSM(online=True)
    fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    fsm.handle(DishSelected(recipe=lib.all()[0]))
    fsm.handle(UserIntent(Intent.PREP_DONE))
    return fsm


def test_tool_specs_are_complete_and_unique():
    names = tool_names()
    assert len(names) >= 18 and len(set(names)) == len(names)
    for item in specs():
        assert item["name"] and item["description"]
    assert "next" in TOOL_SPECS and "confirm_yes" in TOOL_SPECS


def test_extract_markers_strips_and_orders():
    clean, markers = extract_markers("好嘞，第2步。  <<CMD:next>>")
    assert clean == "好嘞，第2步。"
    assert markers == [("next", "")]
    clean2, markers2 = extract_markers("<<CMD:select_dish:2>><<CMD:find_recipe:青椒肉丝>>")
    assert clean2 == ""
    assert markers2 == [("select_dish", "2"), ("find_recipe", "青椒肉丝")]
    assert extract_markers("没问题") == ("没问题", [])


def test_extract_markers_accepts_chinese_and_spaced_names():
    """真机：模型写成 <<CMD:find recipe:…>> 或中文 <<CMD:找做法:…>> 都必须认。"""
    assert extract_markers("这个我没做过。<<CMD:find recipe:佛跳墙>>")[1] == [
        ("find_recipe", "佛跳墙")]
    assert extract_markers("好嘞。<<CMD:找做法:佛跳墙>>")[1] == [("find_recipe", "佛跳墙")]
    assert extract_markers("<<CMD:下一步>>")[1] == [("next", "")]
    assert extract_markers("<<CMD:大声>>")[1] == [("volume", "up")]
    assert extract_markers("<<CMD:小声>>")[1] == [("volume", "down")]


def test_tool_next_advances_only_in_cooking():
    fsm = _cooking_fsm()
    reg = ToolRegistry(fsm)
    before = fsm.step_index
    r = reg.call("next")
    assert r.ok and r.step_index == before + 1

    fsm2 = CookingFSM(online=True)
    fsm2.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    assert fsm2.state == State.SOURCING
    r2 = ToolRegistry(fsm2).call("next")
    assert r2.ok is False
    assert fsm2.step_index == 0 and fsm2.state == State.SOURCING


def test_tool_confirm_yes_gated_on_confirm_state():
    fsm = _cooking_fsm()
    reg = ToolRegistry(fsm)
    r = reg.call("confirm_yes")
    assert r.ok is False                     # 做菜中不能「确认草稿」
    assert fsm.state == State.COOKING


def test_tool_argument_validation():
    fsm = _cooking_fsm()
    reg = ToolRegistry(fsm)
    assert reg.call("select_dish").ok is False
    assert reg.call("select_dish", {"index": "x"}).ok is False
    assert reg.call("select_dish", {"index": 9}).ok is False
    assert reg.call("find_recipe", {"name": "  "}).ok is False
    assert reg.call("volume", {"dir": "sideways"}).ok is False
    assert reg.call("nope").ok is False
    assert fsm.state == State.COOKING


def test_tool_volume_changes_level():
    fsm = _cooking_fsm()
    reg = ToolRegistry(fsm)
    up = reg.call("volume", {"dir": "up"})
    assert up.ok and any("音量" in e.text for e in up.effects if e.kind == "speak")
    down = reg.call("volume", {"dir": "down"})
    assert down.ok


def test_no_tool_can_move_step_index_illegally():
    """遍历所有工具：在 IDLE 下调用都不得改动 step_i（刚性规则 1 的入口防线）。"""
    fsm = CookingFSM(online=True)
    reg = ToolRegistry(fsm)
    for name in tool_names():
        args = {"index": 1} if name == "select_dish" else \
               {"name": "青椒肉丝"} if name == "find_recipe" else \
               {"dir": "up"} if name == "volume" else {}
        reg.call(name, args)
        assert fsm.step_index == 0, name


def test_dispatch_text_runs_markers_in_order():
    fsm = _cooking_fsm()
    reg = ToolRegistry(fsm)
    clean, results = reg.dispatch_text("好，第二道了。<<CMD:next>>")
    assert "CMD" not in clean
    assert len(results) == 1 and results[0].ok
    assert fsm.step_index == 1


def test_dispatch_user_text_parses_local_words():
    fsm = _cooking_fsm()
    reg = ToolRegistry(fsm)
    assert reg.dispatch_user_text("好了").ok is True
    assert fsm.step_index == 1
    assert reg.dispatch_user_text("糊了").ok is True
    assert fsm.state == State.RESCUE
    r = reg.dispatch_user_text("今天天气不错")
    assert r.ok is False
    assert fsm.state == State.RESCUE


# --------------------------------------------------------------------------
# 播报队列
# --------------------------------------------------------------------------
def test_queue_orders_priority_first():
    q = SpeechQueue()
    q.say("普通1")
    q.say("到点", priority=2)
    q.say("普通2")
    assert q.pop().text == "到点"
    assert q.pop().text == "普通1"


def test_interrupt_drops_unspoken_but_keeps_non_interruptible():
    q = SpeechQueue()
    q.say("甲")
    q.say("乙", interruptible=False)
    q.say("丙")
    assert q.interrupt() == 2
    assert len(q) == 1
    assert q.pop().text == "乙"


def test_volume_three_levels_and_clamp():
    q = SpeechQueue(volume=1)
    assert q.gain == 1.0
    q.volume = 2
    assert q.gain == 1.5
    q.volume = 0
    assert q.gain == 0.45
    q.volume = 99
    assert q.volume == 2
    q.volume = -3
    assert q.volume == 0


def test_apply_effects_enqueues_speak_and_wav():
    q = SpeechQueue()
    class E:
        def __init__(self, kind, text=""):
            self.kind, self.text, self.priority, self.interruptible = kind, text, 0, True

    assert q.apply_effects([E("speak", "先备料"), E("play_wav", "timer"),
                            E("show")]) == 2
    assert len(q) == 2
    assert q.pop().text == "先备料"
    assert q.pop().wav == "timer"


def test_player_prints_text_when_wav_missing(tmp_path):
    seen = []
    player = SpeechPlayer(backend=lambda **kw: seen.append(kw), cache_dir=tmp_path)
    player.say("备好了说一声")
    player.say("", wav="timer")
    player.flush()
    assert seen[0]["kind"] == "text" and "备好了" in seen[0]["text"]
    assert seen[1]["kind"] == "text" and seen[1]["text"] == "timer"


def test_player_plays_cached_wav(tmp_path):
    (tmp_path / "timer.wav").write_bytes(b"RIFF")
    seen = []
    player = SpeechPlayer(backend=lambda **kw: seen.append(kw), cache_dir=tmp_path)
    player.queue.play_wav("timer")
    player.flush()
    assert seen[0]["kind"] == "wav"
    assert seen[0]["path"].endswith("timer.wav")


def test_full_duplex_interrupt_then_new_command():
    """用户插话 → 清掉未播 → 新指令照常推进。"""
    fsm = _cooking_fsm()
    player = SpeechPlayer(backend=lambda **kw: None)
    reg = ToolRegistry(fsm)
    fsm_effects = fsm.handle(UserIntent(Intent.REPEAT))
    assert player.apply_effects(fsm_effects) >= 1
    assert len(player.queue) >= 1
    assert player.interrupt() >= 1                    # 用户开口
    assert len(player.queue) == 0
    clean, results = reg.dispatch_text("好。<<CMD:next>>")
    assert results[0].ok
    player.apply_effects(results[0].effects)
    assert len(player.queue) >= 1
    item = player.queue.pop()
    assert item is not None and "CMD" not in (item.text or "")
