# -*- coding: utf-8 -*-
"""B8 本地语音合成（VoxCPM2）测试：SSE 解析、WAV 落盘、缓存与队列。

全用替身，不出网、不出声。
"""
import base64
import json
import time
import wave

import pytest

from app.dialogue.tts import TTSError, TtsQueue, VoxCPM2TTS, cache_path


def make_wav_bytes(ms: int = 50, rate: int = 24000) -> bytes:
    import array
    import io

    frames = array.array("h", [0] * int(rate * ms / 1000))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames.tobytes())
    return buf.getvalue()


class FakeResponse:
    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for line in self._lines:
            yield (line + "\n").encode("utf-8")


def sse_for(wav_bytes: bytes, chunks: int = 2):
    step = max(1, len(wav_bytes) // chunks)
    lines = []
    for i in range(0, len(wav_bytes), step):
        part = wav_bytes[i:i + step]
        lines.append("data: " + json.dumps(
            {"type": "speech.audio.delta", "audio": base64.b64encode(part).decode()}))
    lines.append("data: " + json.dumps({"type": "speech.audio.done"}))
    return lines


def test_synthesize_writes_valid_wav(tmp_path):
    wav = make_wav_bytes()
    tts = VoxCPM2TTS("k", opener=lambda req, timeout: FakeResponse(sse_for(wav)))
    out = tmp_path / "a.wav"
    assert tts.synthesize("你好", out) is True
    with wave.open(str(out)) as w:
        assert w.getnchannels() == 1
        assert w.getnframes() > 0


def test_synthesize_without_key_raises(tmp_path):
    tts = VoxCPM2TTS("")
    with pytest.raises(TTSError):
        tts.synthesize("你好", tmp_path / "x.wav")


def test_synthesize_incomplete_stream_fails(tmp_path):
    lines = ["data: " + json.dumps({"type": "speech.audio.delta",
                                    "audio": base64.b64encode(b"RIFF").decode()})]
    tts = VoxCPM2TTS("k", opener=lambda req, timeout: FakeResponse(lines))
    with pytest.raises(TTSError):
        tts.synthesize("你好", tmp_path / "y.wav")


def test_synthesize_rejects_non_wav(tmp_path):
    bad = b"NOTAWAVEFILE1234"
    tts = VoxCPM2TTS("k", opener=lambda req, timeout: FakeResponse(sse_for(bad, 1)))
    with pytest.raises(TTSError):
        tts.synthesize("你好", tmp_path / "z.wav")


def test_cache_path_is_stable_and_distinct(tmp_path):
    a = cache_path(tmp_path, "第2步，翻炒。")
    b = cache_path(tmp_path, "第2步，翻炒。")
    c = cache_path(tmp_path, "第3步，装盘。")
    assert a == b and a != c and a.suffix == ".wav"


def test_cache_path_changes_with_voice_tag(tmp_path):
    a = cache_path(tmp_path, "第2步，翻炒。", "aaaa1111")
    b = cache_path(tmp_path, "第2步，翻炒。", "bbbb2222")
    assert a != b
    assert a == cache_path(tmp_path, "第2步，翻炒。", "aaaa1111")


def test_synthesize_sends_fixed_reference_voice(tmp_path):
    seen = {}
    wav = make_wav_bytes()

    def opener(req, timeout):
        seen["payload"] = json.loads(req.data.decode("utf-8"))
        return FakeResponse(sse_for(wav))

    ref = make_wav_bytes()
    tts = VoxCPM2TTS("k", opener=opener, ref_audio=ref)
    assert tts.voice_tag
    assert tts.synthesize("你好", tmp_path / "r.wav") is True
    assert seen["payload"]["ref_audio"] == (
        "data:audio/wav;base64," + base64.b64encode(ref).decode("ascii"))


class FakeSpeaker:
    def __init__(self):
        self.played = []
        self.stopped = 0

    def play_file_blocking(self, path):
        self.played.append(path)

    def stop(self):
        self.stopped += 1


def test_tts_queue_reuses_cache_and_plays_in_order(tmp_path):
    calls = {"n": 0}
    wav = make_wav_bytes()

    def opener(req, timeout):
        calls["n"] += 1
        return FakeResponse(sse_for(wav))

    tts = VoxCPM2TTS("k", opener=opener)
    sp = FakeSpeaker()
    q = TtsQueue(tts, sp, cache_dir=tmp_path)
    q.say("第一句")
    q.say("第二句")
    q.say("第一句")          # 命中缓存，不再请求
    deadline = time.time() + 5
    while time.time() < deadline and len(sp.played) < 3:
        time.sleep(0.02)
    q.close()
    assert len(sp.played) == 3
    assert calls["n"] == 2
    assert sp.played[0] == sp.played[2]


def test_tts_queue_interrupt_clears_pending(tmp_path):
    tts = VoxCPM2TTS("k", opener=lambda req, timeout: FakeResponse(sse_for(make_wav_bytes())))
    sp = FakeSpeaker()
    q = TtsQueue(tts, sp, cache_dir=tmp_path)
    q.interrupt()
    assert q.pending() == 0
    q.close()
