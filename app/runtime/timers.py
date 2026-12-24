#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 计时服务（B4 / PRD F3）。

约定：
- 用**单调时钟**（time.monotonic），系统校时/改时间不影响倒计时；
- 到点只产出一条 TimerFired，**绝不推进 step_i**（推进权只在用户 "好了"）；
- 暂停时冻结剩余时间，继续时按剩余时间接着走，不重头也不跳；
- 无时长的步骤不启动计时（PRD A3：不承诺时长）。
"""
from __future__ import annotations

import math
import time
from typing import Callable, Optional

from ..events import TimerFired


class TimerService:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._deadline: Optional[float] = None
        self._remaining: float = 0.0
        self._step_idx: int = 0
        self._fired: bool = False

    # ---- 状态 ----
    @property
    def running(self) -> bool:
        return self._deadline is not None

    @property
    def paused(self) -> bool:
        return self._deadline is None and self._remaining > 0 and not self._fired

    @property
    def step_idx(self) -> int:
        return self._step_idx

    @property
    def remaining(self) -> Optional[int]:
        """剩余秒数（向上取整）；没有计时返回 None。"""
        if self._deadline is not None:
            return max(0, int(math.ceil(self._deadline - self._clock())))
        if self._remaining > 0 and not self._fired:
            return max(0, int(math.ceil(self._remaining)))
        return None

    # ---- 控制 ----
    def start(self, seconds: int, step_idx: int = 0) -> None:
        """开始（或重设）计时。seconds<=0 视为「这步不计时」。"""
        self.reset()
        if not seconds or seconds <= 0:
            return
        self._deadline = self._clock() + float(seconds)
        self._remaining = float(seconds)
        self._step_idx = int(step_idx)

    def stop(self) -> None:
        self.reset()

    def pause(self) -> None:
        if self._deadline is not None:
            self._remaining = max(0.0, self._deadline - self._clock())
            self._deadline = None

    def resume(self) -> None:
        if self._deadline is None and self._remaining > 0 and not self._fired:
            self._deadline = self._clock() + self._remaining

    def reset(self) -> None:
        self._deadline = None
        self._remaining = 0.0
        self._step_idx = 0
        self._fired = False

    def tick(self) -> Optional[TimerFired]:
        """驱动一次。到点且有计时在跑 → 返回 TimerFired（只返回一次）。"""
        if self._deadline is None or self._fired:
            return None
        if self._clock() >= self._deadline:
            self._fired = True
            self._deadline = None
            self._remaining = 0.0
            return TimerFired(step_idx=self._step_idx)
        return None
