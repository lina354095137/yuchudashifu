#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 板端音频输出（B7）。

为什么用 `aplay` 管道而不是 `maix.audio.Player`：
板上官方套件 `map_omni_cam2/device/cam2_audio.py` 的实测结论（2026-12 真机）——
`Player.play()` 播放整块时持有 GIL，会把采集线程与主循环一起卡住（音频断、mic 丢 20%+）。
官方因此改为 `aplay` 子进程管道，本模块采用同一做法，并保持「可打断」语义：
新的播报/新的一轮对话到来时 `stop()` 立刻结束当前进程，不等上一句说完。

数据格式事实（realtime_o.py 同源）：
- 下行 TTS 音频：24 kHz 单声道 **float32** 小端；
- 上行麦克风：16 kHz 单声道 **int16**（官方 AudioIO 的 unit）；
两者互转在本文件完成，纯 Python 实现，本机无 numpy 也能单测。
"""
from __future__ import annotations

import array
import os
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Callable, Optional


# --------------------------------------------------------------------------
# 采样格式互转
# --------------------------------------------------------------------------
def f32_to_s16(pcm: bytes, gain: float = 1.0) -> bytes:
    """float32 小端 → int16 小端，乘增益并限幅（超范围不爆音）。"""
    usable = len(pcm) - (len(pcm) % 4)
    src = array.array("f")
    src.frombytes(pcm[:usable])
    if sys.byteorder == "big":
        src.byteswap()
    out = array.array("h", bytes(2 * len(src)))
    g = float(gain)
    for i, v in enumerate(src):
        s = v * g
        if s > 1.0:
            s = 1.0
        elif s < -1.0:
            s = -1.0
        out[i] = int(s * 32767.0)
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def s16_to_f32(pcm: bytes, gain: float = 1.0) -> bytes:
    """int16 小端（麦克风采集）→ float32 小端（实时协议要求的上行格式）。"""
    usable = len(pcm) - (len(pcm) % 2)
    src = array.array("h")
    src.frombytes(pcm[:usable])
    if sys.byteorder == "big":
        src.byteswap()
    out = array.array("f", bytes(4 * len(src)))
    g = float(gain)
    for i, v in enumerate(src):
        out[i] = v / 32768.0 * g
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


# --------------------------------------------------------------------------
# 播放器
# --------------------------------------------------------------------------
def _spawn(args, **kwargs):
    return subprocess.Popen(args, **kwargs)


def make_click_wav(path, freq: float = 1000.0, ms: int = 300,
                   rate: int = 48000, gain: float = 0.8,
                   lead_ms: int = 200) -> bool:
    """生成一声提示音：前面留一小段静音，再响。

    板上实测（2026-12-24）：≤150ms 的短音经常\"听不到\"——功放/编解码唤醒有延迟，
    开头被吞掉了；补 200ms 前导静音 + 300ms 音本体就稳定可闻。
    """
    import math
    import wave

    if not path:
        return False
    try:
        import os
        d = os.path.dirname(str(path))
        if d:
            os.makedirs(d, exist_ok=True)
        n = int(rate * ms / 1000.0)
        lead = [0] * int(rate * max(0, int(lead_ms)) / 1000.0)
        frames = array.array("h", lead)
        for i in range(n):
            # 两端做淡入淡出，避免爆音
            env = min(1.0, i / max(1, n * 0.1), (n - i) / max(1, n * 0.2))
            frames.append(int(32767 * gain * env * math.sin(2 * math.pi * freq * i / rate)))
        if sys.byteorder == "big":
            frames.byteswap()
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(frames.tobytes())
        return True
    except Exception:
        return False


class StreamSpeaker:
    """`aplay` 流式播放器：put 音频块即可播，stop 立刻停（打断）。

    设备名默认 `plughw:0,1`——板上实测（`aplay -l`）唯一播放设备是
    `card 0 device 1`，用默认设备会报 `audio open error: No such file or directory`；
    plughw 自带重采样，所以 24k 的 TTS 直接写也能响。
    """

    def __init__(self, runner: Optional[Callable] = None, aplay: str = "aplay",
                 rate: int = 24000, logger=None,
                 device: Optional[str] = None) -> None:
        self._runner = runner or _spawn
        self._aplay = aplay
        self._rate = int(rate)
        self._device = device or os.environ.get("YQ_AUDIO_DEV", "plughw:0,1")
        self._proc = None
        self._rate_cur = 0
        self._queue: deque = deque()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._log = logger or (lambda msg: None)
        self.played_bytes = 0

    # ---- 内部 ----
    def _ensure_proc(self, rate: int) -> None:
        if self._proc is not None and self._rate_cur == rate:
            return
        self._close_proc()
        self._proc = self._runner(
            [self._aplay, "-q", "-D", self._device, "-t", "raw", "-f", "S16_LE",
             "-r", str(int(rate)), "-c", "1"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        self._rate_cur = int(rate)

    def _close_proc(self) -> None:
        proc, self._proc = self._proc, None
        self._rate_cur = 0
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass

    def _writer(self) -> None:
        while self._running:
            with self._lock:
                chunk = self._queue.popleft() if self._queue else None
                proc = self._proc
            if chunk is None:
                time.sleep(0.01)
                continue
            if proc is None or proc.stdin is None:
                continue
            try:
                proc.stdin.write(chunk)
                proc.stdin.flush()
                self.played_bytes += len(chunk)
            except (BrokenPipeError, OSError, ValueError):
                self._log("音频管道中断，丢弃一块（%d 字节）" % len(chunk))
                self._close_proc()

    # ---- 对外 ----
    def put(self, pcm_f32: bytes, rate: Optional[int] = None,
            gain: float = 1.0) -> int:
        """塞入一块 float32 PCM，返回实际排队的 int16 字节数。"""
        data = f32_to_s16(pcm_f32, gain)
        if not data:
            return 0
        rate_i = int(rate or self._rate)
        with self._lock:
            self._ensure_proc(rate_i)
            self._queue.append(data)
            if not self._running:
                self._running = True
                self._thread = threading.Thread(target=self._writer, name="yq-speaker",
                                                daemon=True)
                self._thread.start()
        return len(data)

    def pending(self) -> int:
        with self._lock:
            return len(self._queue)

    def stop(self) -> None:
        """打断：清空未播块并结束 aplay。"""
        with self._lock:
            self._queue.clear()
            self._running = False
            thread, self._thread = self._thread, None
            self._close_proc()
        if thread is not None:
            thread.join(timeout=1.0)

    def play_file(self, path: str, gain: float = 1.0) -> bool:
        """播放一个 WAV 文件（本地兜底播报）。gain 由 aplay 前的 -v 不生效，交由上层音量。"""
        self.stop()
        try:
            proc = self._runner([self._aplay, "-q", "-D", self._device, str(path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return proc is not None
        except Exception as e:
            self._log("播放 WAV 失败：%s" % e)
            return False

    def play_file_blocking(self, path: str, timeout: float = 60.0) -> bool:
        """播完再返回（本地 TTS 排队时用，避免后一句把前一句掐掉）。"""
        self.stop()
        try:
            proc = self._runner([self._aplay, "-q", "-D", self._device, str(path)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if proc is None:
                return False
            wait = getattr(proc, "wait", None)
            if wait is not None:
                wait(timeout=timeout)
            return True
        except Exception as e:
            self._log("播放 WAV 失败：%s" % e)
            return False

    def close(self) -> None:
        self.stop()
