#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 看火 / 救场（B6 / F6）。

铁律（PRD F6 / 架构 §5.2 刚性规则 1）：
- 视觉只**播报**，绝不改 step_i；
- 看不到锅就直说看不到，不编造火候；
- 置信不足必须带不确定性措辞（「我看不太准」），不许给确定口吻的危险建议；
- 失败返回 `visible=False`，由上层说「看不到」，不抛异常。

输出结构对齐 FSM 的 VisionReady：visible / confidence / advice。
"""
from __future__ import annotations

from dataclasses import dataclass

from .vlm import VLM, VLMError, parse_json_object

CONFIDENCE_LEVELS = ("high", "medium", "low")
UNCERTAIN = "我看不太准，"

WOK_PROMPT = """只看这张画面里真实能看到的东西，判断锅里的火候或是否需要救场。
只输出 JSON：{"visible":true,"confidence":"high|medium|low",
"findings":["观察到的现象"],"advice":"一句话建议"}
必须区分「看到」和「猜到」：只有画面里真的能看到火苗/灶火，才可以说火开着或火大；
画面里没有火苗、看不到锅、或者看不清，就让 visible=false，findings 只写实际看到的，
不要根据常识补全，不要给出你没看到依据的判断。"""

RESCUE_PROMPT = """用户说菜出了问题（{symptom}），看锅判断怎么救。
只输出 JSON：{"visible":true,"confidence":"high|medium|low",
"findings":["现象"],"advice":"一句话建议"}
看不到锅就让 visible=false，不要瞎猜。"""

MAX_ADVICE = 40


@dataclass(frozen=True)
class FireFinding:
    visible: bool = False
    confidence: str = "low"
    findings: tuple = ()
    advice: str = ""
    note: str = ""
    is_mock: bool = False

    def to_vision_kwargs(self, kind: str = "wok") -> dict:
        """直接喂给 events.VisionReady。"""
        return {"kind": kind, "visible": self.visible,
                "advice": self.advice, "confidence": self.confidence}


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "yes", "1", "是")


def _trim(text: str, limit: int = MAX_ADVICE) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= limit else t[:limit] + "…"


def inspect(vlm: VLM, jpeg: bytes, *, symptom: str = "") -> FireFinding:
    """单帧判断。失败返回 visible=False（上层说看不到）。"""
    prompt = RESCUE_PROMPT.replace("{symptom}", symptom) if symptom else WOK_PROMPT
    try:
        data = parse_json_object(vlm.ask(jpeg, prompt))
    except VLMError as e:
        return FireFinding(note="判断失败：%s" % e, is_mock=getattr(vlm, "is_mock", False))
    except Exception as e:   # 外部边界
        return FireFinding(note="判断异常：%s" % e, is_mock=getattr(vlm, "is_mock", False))

    visible = _truthy(data.get("visible", False))
    confidence = str(data.get("confidence") or "").strip().lower()
    if confidence not in CONFIDENCE_LEVELS:
        confidence = "low"
    findings = data.get("findings") or []
    if not isinstance(findings, list):
        findings = []
    findings = tuple(_trim(str(x)) for x in findings if str(x).strip())[:3]
    advice = _trim(str(data.get("advice") or ""))

    if not visible:
        return FireFinding(visible=False, confidence="low", findings=findings,
                           advice="", note="画面里没看清锅",
                           is_mock=getattr(vlm, "is_mock", False))

    if confidence == "low":
        advice = _trim((UNCERTAIN + advice) if advice else UNCERTAIN + "你自己再确认下。")
    elif not advice:
        advice = "我没看出明显问题，继续按步骤来。"
    return FireFinding(visible=True, confidence=confidence, findings=findings,
                       advice=advice, is_mock=getattr(vlm, "is_mock", False))
