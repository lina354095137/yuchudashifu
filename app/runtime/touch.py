#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 触摸 / 键盘输入映射（B4 / 架构 D8）。

同一套 Intent，两条输入通道：
- 触摸：屏幕上按钮自带 rect，点在哪就命中哪个 Intent（`TouchMapper`）；
- 键盘（本机 dev 调试）：单个字符映射到同一批 Intent。

两条通道产出的都是 `UserIntent`，状态机不需要知道自己收到的是手还是嘴。
"""
from __future__ import annotations

from typing import Optional

from ..events import Intent, UserIntent

# dev 键盘映射（只用于本机调试；真机以触摸为主）
KEY_INTENTS = {
    "z": Intent.ACK_DISCLAIMER,
    " ": Intent.NEXT,
    "n": Intent.NEXT,
    "b": Intent.BACK,
    "p": Intent.PAUSE,
    "c": Intent.RESUME,
    "r": Intent.REPEAT,
    "s": Intent.SKIP,
    "d": Intent.PREP_DONE,
    "y": Intent.CONFIRM_YES,
    "o": Intent.CONFIRM_NO,
    "w": Intent.WATCH_FIRE,
    "t": Intent.STOP_WATCH,
    "f": Intent.RESCUE,
    "k": Intent.CAMERA_ON,
    "m": Intent.CAMERA_OFF,
    "+": Intent.VOLUME_UP,
    "-": Intent.VOLUME_DOWN,
    "e": Intent.END,
    "q": Intent.END,
    "g": Intent.START_RECOMMEND,
    "1": Intent.SELECT_DISH,
    "2": Intent.SELECT_DISH,
    "3": Intent.SELECT_DISH,
}


def key_to_intent(key: str) -> Optional[UserIntent]:
    """键盘 → 意图。数字键带 index 参数（选第几道菜）。"""
    if not key:
        return None
    k = key[0].lower() if len(key) >= 1 else ""
    if k not in KEY_INTENTS:
        return None
    args = {"index": int(k)} if k in "123" else {}
    return UserIntent(KEY_INTENTS[k], args, origin="text")


class TouchMapper:
    """把屏幕坐标翻译成 Intent。必须先 bind 当前页（按钮 rect 来自 PageModel）。"""

    def __init__(self) -> None:
        self._buttons: tuple = ()

    def bind(self, model) -> None:
        self._buttons = tuple(
            (b.rect, b.intent, dict(b.args))
            for b in getattr(model, "buttons", ()) or ()
            if b.rect and b.rect[2] > 0 and b.rect[3] > 0
        )

    @property
    def buttons(self) -> tuple:
        return self._buttons

    def hit(self, x: float, y: float) -> Optional[UserIntent]:
        """点在按钮内 → 该按钮的 Intent；点在空白处 → None（不改任何状态）。"""
        for (bx, by, bw, bh), intent, args in self._buttons:
            if bx <= x <= bx + bw and by <= y <= by + bh:
                return UserIntent(intent, dict(args), origin="touch")
        return None
