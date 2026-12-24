# -*- coding: utf-8 -*-
"""B6 测试：视觉链路（食材识别 / 看火 / 救场单帧）。

B6 门槛：mock 图像 → 结构化输出正确；失败返回空且不抛；低置信必带不确定性措辞；
视觉结果只播报、不改 step_i。
"""
import json

import pytest

from app.domain.fsm import CookingFSM
from app.events import Intent, State, UserIntent, VisionReady
from app.vision.ingredients import IngredientGuess, phrase, recognize
from app.vision.vlm import MockVLM, VLMApi, VLMError, make_vlm, parse_json_object
from app.vision.wok import UNCERTAIN, inspect

JPEG = b"\xff\xd8" + b"\x00" * 64 + b"\xff\xd9"


class _FakeVLM:
    is_mock = False
    name = "fake"

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def ask(self, jpeg, prompt, max_tokens=400):
        self.calls.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


# --------------------------------------------------------------------------
# vlm 基础
# --------------------------------------------------------------------------
def test_parse_json_object_tolerates_fence_and_noise():
    assert parse_json_object('```json\n{"a":1}\n```') == {"a": 1}
    assert parse_json_object('说一句 {"a":2} 结束') == {"a": 2}
    with pytest.raises(VLMError):
        parse_json_object("完全不是 JSON")
    with pytest.raises(VLMError):
        parse_json_object("")


def test_api_client_requires_key_and_jpeg():
    vlm = VLMApi("https://api.x/v1", "m", "")
    with pytest.raises(VLMError):
        vlm.ask(JPEG, "看食材")
    vlm2 = VLMApi("https://api.x/v1", "m", "k")
    with pytest.raises(VLMError):
        vlm2.ask(b"not-jpeg", "看食材")


def test_api_client_builds_openai_style_payload():
    seen = {}

    def fake_post(url, payload, headers, timeout):
        seen["url"] = url
        seen["payload"] = payload
        return {"choices": [{"message": {"content": '{"items":[]}'}}]}

    vlm = VLMApi("https://api.x/v1", "MiniCPM-V", "k", post_json=fake_post)
    assert vlm.ask(JPEG, "看食材") == '{"items":[]}'
    assert seen["url"].endswith("/chat/completions")
    content = seen["payload"]["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


def test_make_vlm_uses_mock_without_key():
    class C:
        api_key = ""
        api_base = "https://api.x/v1"
        model_v = "MiniCPM-V"

    class C2(C):
        api_key = "k"

    assert isinstance(make_vlm(C()), MockVLM)
    assert isinstance(make_vlm(C2()), VLMApi)
    assert make_vlm(C()).is_mock is True


# --------------------------------------------------------------------------
# 食材识别
# --------------------------------------------------------------------------
def test_recognize_mock_items():
    r = recognize(MockVLM(), JPEG)
    assert r.is_mock is True
    assert "青椒" in r.names
    assert r.confident_names == ("青椒",)
    assert "青椒" in r.spoken


def test_recognize_dedupes_and_caps_items():
    reply = json.dumps({"items": [
        {"name": "青椒", "confidence": "high"},
        {"name": "青椒", "confidence": "high"},
        {"name": "茄子", "confidence": "medium"},
        {"name": "土豆", "confidence": "high"},
    ]}, ensure_ascii=False)
    r = recognize(_FakeVLM(reply), JPEG, max_items=2)
    assert r.names == ("青椒", "茄子")


def test_recognize_failures_return_empty_without_raising():
    assert recognize(_FakeVLM(VLMError("超时")), JPEG).items == ()
    assert recognize(_FakeVLM("我看到了很多东西"), JPEG).items == ()
    assert recognize(_FakeVLM("{}"), JPEG).items == ()
    assert recognize(_FakeVLM(json.dumps({"items": []})), JPEG).items == ()
    assert recognize(_FakeVLM(RuntimeError("炸了")), JPEG).note


def test_recognize_normalizes_bad_confidence_to_low():
    reply = json.dumps({"items": [{"name": "青椒", "confidence": "很高"}]},
                       ensure_ascii=False)
    r = recognize(_FakeVLM(reply), JPEG)
    assert r.items[0].confidence == "low"
    assert r.has_uncertain is True


def test_phrase_states_uncertainty_explicitly():
    text = phrase([IngredientGuess("青椒", "high"), IngredientGuess("里脊", "low")])
    assert "青椒" in text
    assert "拿不准" in text          # 低置信必须带不确定措辞
    assert "拿不准" in phrase([IngredientGuess("里脊", "medium")])


# --------------------------------------------------------------------------
# 看火 / 救场
# --------------------------------------------------------------------------
def test_wok_mock_returns_structural_fields():
    f = inspect(MockVLM(), JPEG)
    assert f.visible is True
    assert f.confidence in ("high", "medium", "low")
    assert f.advice and f.findings


def test_wok_not_visible_returns_empty_advice():
    f = inspect(_FakeVLM(json.dumps({"visible": False, "advice": "看起来很大火"})), JPEG)
    assert f.visible is False
    assert f.advice == ""            # 没看到就不给建议


def test_wok_low_confidence_must_be_hedged():
    reply = json.dumps({"visible": True, "confidence": "low",
                        "advice": "关火"}, ensure_ascii=False)
    f = inspect(_FakeVLM(reply), JPEG)
    assert f.confidence == "low"
    assert f.advice.startswith(UNCERTAIN)


def test_wok_high_confidence_keeps_advice():
    reply = json.dumps({"visible": True, "confidence": "high",
                        "advice": "往小拧一点火。"}, ensure_ascii=False)
    f = inspect(_FakeVLM(reply), JPEG)
    assert f.advice == "往小拧一点火。"


def test_wok_failures_return_not_visible():
    f = inspect(_FakeVLM(VLMError("断网")), JPEG)
    assert f.visible is False and f.note
    f2 = inspect(_FakeVLM(RuntimeError("炸了")), JPEG)
    assert f2.visible is False and f2.note


def test_rescue_prompt_carries_symptom():
    vlm = _FakeVLM(json.dumps({"visible": True, "confidence": "high", "advice": "换锅。"}))
    inspect(vlm, JPEG, symptom="糊了")
    assert "糊了" in vlm.calls[0]


def test_finding_maps_to_vision_event():
    f = inspect(MockVLM(), JPEG)
    kwargs = f.to_vision_kwargs("wok")
    assert kwargs["kind"] == "wok" and kwargs["confidence"] == f.confidence


# --------------------------------------------------------------------------
# 与状态机联动：视觉只播报，不改 step_i
# --------------------------------------------------------------------------
def test_vision_never_moves_step_index():
    fsm = CookingFSM(online=True)
    fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    fsm._recipe = type("R", (), {"steps": [object(), object()]})()   # 造一个最小菜谱
    fsm._state = State.COOKING
    fsm._step_i = 0
    for conf in ("high", "medium", "low"):
        fsm.handle(VisionReady(kind="wok", visible=True, advice="火大", confidence=conf))
        assert fsm.step_index == 0


def test_low_confidence_wok_speech_uses_hedge():
    fsm = CookingFSM(online=True)
    fsm._state = State.WATCH_FIRE
    fsm._bypass_from = State.COOKING
    effs = fsm.handle(VisionReady(kind="wok", visible=True,
                                  advice="火大", confidence="low"))
    spoken = "".join(e.text for e in effs if e.kind == "speak")
    assert "不太准" in spoken
