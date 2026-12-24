#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 触摸输入（B7）。

板端 `touchscreen.TouchScreen.read()` 返回 `[x, y, pressed]`，**只有按下状态、没有抬起事件**，
所以本层负责把连续的采样压成「一次按下 = 一个意图」，避免按住不放连续触发下一步。

坐标事实：屏幕 640×480，与 UI 同尺寸，默认 1:1 映射。个别批次屏幕坐标可能有偏移，
用 `scale`/`offset` 两个参数现场标定，不写死在业务里。
"""
from __future__ import annotations

from typing import Callable, Optional

from ..events import UserIntent
from .touch import TouchMapper


def map_point(x: float, y: float, scale=(1.0, 1.0), offset=(0.0, 0.0)) -> tuple:
    """设备坐标 → UI 坐标（先乘比例再减偏移）。"""
    sx, sy = scale
    ox, oy = offset
    return (float(x) * float(sx) - ox, float(y) * float(sy) - oy)


class TouchReader:
    """轮询触摸设备，产出「按下沿」对应的 UserIntent。"""

    def __init__(self, device, mapper: TouchMapper, scale=(1.0, 1.0),
                 offset=(0.0, 0.0), reader: Optional[Callable] = None) -> None:
        self._device = device
        self._mapper = mapper
        self._scale = scale
        self._offset = offset
        self._read = reader or (lambda: device.read())
        self._down = False
        self.last_point: Optional[tuple] = None

    def poll(self) -> Optional[UserIntent]:
        """一次采样。按下沿且命中按钮 → 返回意图；其余情况（含松开、点空白）返回 None。"""
        try:
            sample = self._read()
        except Exception:
            return None
        if not sample or len(sample) < 3:
            return None
        x, y, pressed = sample[0], sample[1], sample[2]
        if not pressed:
            self._down = False
            return None
        if self._down:            # 按住不放：只在按下那一刻算一次
            return None
        self._down = True
        pt = map_point(x, y, self._scale, self._offset)
        self.last_point = pt
        return self._mapper.hit(*pt)
