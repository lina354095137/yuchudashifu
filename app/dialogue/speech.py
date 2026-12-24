#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 播报队列（B5）。

职责：把状态机的 `speak` / `play_wav` 副作用变成「待播队列」，并实现三件事：
1. **可打断**：用户一说话（全双工）就 `interrupt()`，未播出的条目立刻作废，
   不把上一句念完再听——这是全双工体验的底线；
2. **三档音量**：0/1/2 档，档位记在设备侧，播报层只给增益；
3. **告警优先**：priority 高的（到点、关火）插到队列前面，不被闲聊压住。

本模块只排队与调度，不碰硬件：dev 用打印，device 在 B7 换成 maix Player。
WAV 缓存：`cache_dir` 下按 key 找 `{key}.wav`；找不到就退回文字播报（TTS 在板端另接）。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

VOLUME_LEVELS = (0.45, 1.0, 1.5)   # 档位 → 增益（不承诺线性 dB）


@dataclass(frozen=True)
class SpeechItem:
    text: str = ""
    wav: str = ""
    priority: int = 0
    interruptible: bool = True


class SpeechQueue:
    """纯调度：入队、打断、按优先级取。线程安全性由调用方（主循环）保证。"""

    def __init__(self, volume: int = 1) -> None:
        self._items: list = []
        self._volume = 1
        self.volume = volume
        self._spoken: list = []      # 已播出记录（dev 日志/测试断言用）

    # ---- 音量 ----
    @property
    def volume(self) -> int:
        return self._volume

    @volume.setter
    def volume(self, level: int) -> None:
        try:
            lv = int(level)
        except (TypeError, ValueError):
            lv = 1
        self._volume = max(0, min(2, lv))

    @property
    def gain(self) -> float:
        return VOLUME_LEVELS[self._volume]

    # ---- 入队 ----
    def say(self, text: str, priority: int = 0, wav: str = "",
            interruptible: bool = True) -> SpeechItem:
        item = SpeechItem(text=(text or "").strip(), wav=wav,
                          priority=int(priority), interruptible=interruptible)
        if not item.text and not item.wav:
            return item
        if priority > 0:
            self._items.insert(0, item)
        else:
            self._items.append(item)
        return item

    def play_wav(self, key: str, priority: int = 0) -> SpeechItem:
        # wav 路径解析交给设备层；这里记录 key
        return self.say(text="", wav=key, priority=priority)

    def apply_effects(self, effects) -> int:
        """吸收状态机副作用（speak / play_wav），返回入队条数。"""
        n = 0
        for e in effects or ():
            if getattr(e, "kind", "") == "speak":
                self.say(e.text, priority=getattr(e, "priority", 0),
                         interruptible=getattr(e, "interruptible", True))
                n += 1
            elif getattr(e, "kind", "") == "play_wav":
                self.play_wav(e.text)
                n += 1
        return n

    # ---- 打断 ----
    def interrupt(self) -> int:
        """丢弃所有**可打断**的未播条目。返回丢弃条数。

        打断通常由「用户开始说话」触发：正在播的这一句也应当停，
        所以正在播的条目在设备层停止，这里负责清空还没播的。
        """
        keep = [x for x in self._items if not x.interruptible]
        dropped = len(self._items) - len(keep)
        self._items = keep
        return dropped

    # ---- 取播 ----
    def pop(self) -> Optional[SpeechItem]:
        if not self._items:
            return None
        item = self._items.pop(0)
        self._spoken.append(item)
        return item

    def __len__(self) -> int:
        return len(self._items)

    @property
    def spoken(self) -> tuple:
        return tuple(self._spoken)

    def clear(self) -> None:
        self._items = []
        self._spoken = []


class SpeechPlayer:
    """把 SpeechQueue 接到一个「播报后端」上（dev 打印，device 真放音）。"""

    def __init__(self, backend: Optional[Callable] = None,
                 cache_dir=None, volume: int = 1) -> None:
        self.queue = SpeechQueue(volume=volume)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._backend = backend or _print_backend

    @property
    def volume(self) -> int:
        return self.queue.volume

    @volume.setter
    def volume(self, level: int) -> None:
        self.queue.volume = level

    def say(self, text: str, **kw):
        return self.queue.say(text, **kw)

    def apply_effects(self, effects) -> int:
        return self.queue.apply_effects(effects)

    def interrupt(self) -> int:
        return self.queue.interrupt()

    def resolve_wav(self, key: str) -> Optional[str]:
        if not self.cache_dir or not key:
            return None
        p = self.cache_dir / ("%s.wav" % key)
        return str(p) if p.is_file() else None

    def step(self, once: bool = True) -> Optional[SpeechItem]:
        """播一条（dev 里同步执行）。返回播出条目，空队列返回 None。"""
        item = self.queue.pop()
        if item is None:
            return None
        wav = self.resolve_wav(item.wav) if item.wav else None
        if wav:
            self._backend(kind="wav", path=wav, gain=self.queue.gain,
                          text=item.text, interruptible=item.interruptible)
        else:
            self._backend(kind="text", path="", gain=self.queue.gain,
                          text=item.text or item.wav, interruptible=item.interruptible)
        return item

    def flush(self, limit: int = 20) -> list:
        out: list = []
        for _ in range(limit):
            item = self.step()
            if item is None:
                break
            out.append(item)
        return out


def _print_backend(kind: str, path: str, gain: float, text: str,
                   interruptible: bool) -> None:
    tag = "WAV" if kind == "wav" else "说"
    print("[%s] %s%s" % (tag, text, (" → %s" % path) if path else ""))
