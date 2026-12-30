#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 本地语音合成（B8，VoxCPM2）。

为什么需要它：板上实时链路（MiniCPM-o）只负责**对话**，状态机自己的话
（「第2步…」「到点了」「火先看着」）在语音模式下原先只写日志，用户听不到。
官方套件 `map_voxcpm_cam2/map_demos/speech.py` 用的是同一个 HTTP 接口，本模块照其实测行为实现：

    POST https://api.modelbest.cn/v1/audio/speech
    {"model":"VoxCPM2","input":"文字","response_format":"wav"}
    → SSE：data:{"type":"speech.audio.delta","audio":"<base64 wav 分片>"}
          data:{"type":"speech.audio.done"}

产出是完整 WAV，按文本 md5 缓存到磁盘，同一句话不重复合成。

音色一致性（真机踩过 12/29）：不传 `ref_audio` 时 VoxCPM2 会按每句话的文本随机抽音色，
同一台设备上一会儿女声、一会儿男声、一会儿带口音的男声（板上缓存 46 条音高从 96Hz 到 343Hz）。
所以每次合成都带同一段参考音频 `data/voice/chef_ref.wav`（取自实时模型本人的一段干净下行声音，
与对话音色一致），缓存 key 也带上参考音频指纹，换参考音色后旧缓存自动作废。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
from collections import deque
from pathlib import Path
from time import monotonic
from typing import Callable, Optional
from urllib.request import Request

DEFAULT_URL = "https://api.modelbest.cn/v1/audio/speech"
MODEL = "VoxCPM2"
MAX_OUTPUT = 32 * 1024 * 1024
DEFAULT_REF_AUDIO = Path(__file__).resolve().parents[2] / "data" / "voice" / "chef_ref.wav"


class TTSError(RuntimeError):
    """合成失败（网络/鉴权/服务端错误）。调用方应静默降级，不能打断做菜。"""


def load_ref_audio(ref_audio=None):
    """读取固定参考音色 WAV。返回 (wav 字节, 指纹)；缺失/非法时返回 (b"", "")。"""
    src = ref_audio
    if src is None:
        src = os.environ.get("YQ_TTS_REF_AUDIO") or DEFAULT_REF_AUDIO
    if isinstance(src, (bytes, bytearray)):
        data = bytes(src)
    else:
        try:
            data = Path(str(src)).read_bytes()
        except OSError:
            return b"", ""
    if len(data) < 12 or not data.startswith(b"RIFF") or data[8:12] != b"WAVE":
        return b"", ""
    return data, hashlib.md5(data).hexdigest()[:8]


def cache_path(cache_dir, text: str, voice_tag: str = "") -> Path:
    key_src = (text or "").strip()
    if voice_tag:
        key_src = voice_tag + "\n" + key_src
    key = hashlib.md5(key_src.encode("utf-8")).hexdigest()[:16]
    return Path(cache_dir) / ("%s.wav" % key)


class VoxCPM2TTS:
    """最小可用的 VoxCPM2 客户端（同步、阻塞；调用方放进后台线程）。"""

    def __init__(self, api_key: str, url: str = DEFAULT_URL, model: str = MODEL,
                 opener: Optional[Callable] = None, timeout: float = 120.0,
                 ref_audio=None) -> None:
        self._key = (api_key or "").strip()
        self._url = url
        self._model = model
        self._timeout = timeout
        self._opener = opener or _default_opener
        self._ref_bytes, self.voice_tag = load_ref_audio(ref_audio)
        self.requests = 0

    def available(self) -> bool:
        return bool(self._key)

    def synthesize(self, text: str, out_path) -> bool:
        """合成到 out_path（原子替换）。失败抛 TTSError。"""
        if not self.available():
            raise TTSError("未配置 API Key")
        text = (text or "").strip()
        if not text:
            raise TTSError("文本为空")
        payload = {"model": self._model, "input": text, "response_format": "wav"}
        if self._ref_bytes:
            payload["ref_audio"] = ("data:audio/wav;base64,"
                                    + base64.b64encode(self._ref_bytes).decode("ascii"))
        req = Request(self._url, data=json.dumps(payload).encode("utf-8"), method="POST",
                      headers={"Content-Type": "application/json",
                               "Authorization": "Bearer %s" % self._key})
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".part")
        _cleanup(tmp)          # 上次断电/中断可能留下半截 .part，不能接着往后追加
        total = 0
        done = False
        self.requests += 1
        try:
            with self._opener(req, timeout=self._timeout) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else raw.strip()
                    if not line.startswith("data: "):
                        continue
                    try:
                        ev = json.loads(line[6:])
                    except json.JSONDecodeError:
                        continue
                    kind = ev.get("type")
                    if kind == "speech.audio.done":
                        done = True
                        break
                    if kind == "speech.audio.delta":
                        chunk = ev.get("audio") or ev.get("delta") or ""
                        if not isinstance(chunk, str):
                            raise TTSError("音频分片格式不对")
                        data = base64.b64decode(chunk)
                        total += len(data)
                        if total > MAX_OUTPUT:
                            raise TTSError("合成结果过大")
                        with tmp.open("ab") as fh:
                            fh.write(data)
                    elif kind == "error":
                        raise TTSError("服务端返回错误")
        except TTSError:
            _cleanup(tmp)
            raise
        except Exception as e:
            _cleanup(tmp)
            raise TTSError("合成请求失败：%s" % e)
        if not done or total < 12:
            _cleanup(tmp)
            raise TTSError("合成未完成（%d 字节）" % total)
        with tmp.open("rb") as fh:
            head = fh.read(12)
        if not head.startswith(b"RIFF") or head[8:12] != b"WAVE":
            _cleanup(tmp)
            raise TTSError("返回不是 WAV")
        os.replace(tmp, out)
        return True


def _cleanup(p: Path) -> None:
    try:
        if p.exists():
            p.unlink()
    except OSError:
        pass


def _default_opener(req, timeout: float):
    """板上实测：systemd 环境下系统 CA 找不到签发者，必须显式用 certifi 的 CA 包。"""
    import ssl

    from urllib.request import urlopen

    ctx = None
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    return urlopen(req, timeout=timeout, context=ctx)


class TtsQueue:
    """后台合成 + 顺序播放。`say()` 不阻塞主循环；`interrupt()` 立刻闭嘴。

    陈旧语句必须丢：合成一句话要 1~2 秒，攒着播就会出现「旧台词压过新状态」
    （真机踩过：镜头画面早换了，嘴里还在说上一页的话）。
    """

    MAX_PENDING = 3      # 最多排队几句，超了丢最旧的
    MAX_AGE = 5.0        # 排队超过这个秒数的直接不播了

    def __init__(self, tts: VoxCPM2TTS, speaker, cache_dir,
                 logger: Optional[Callable] = None) -> None:
        self.tts = tts
        self.speaker = speaker
        self.cache_dir = Path(cache_dir)
        self._log = logger or (lambda msg: None)
        self._items: deque = deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._running = True
        self._thread = threading.Thread(target=self._worker, name="yq-tts", daemon=True)
        self._thread.start()

    def say(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        with self._lock:
            self._items.append((text, monotonic()))
            while len(self._items) > self.MAX_PENDING:
                old, _ts = self._items.popleft()
                self._log("播报排队过长，丢弃旧句：%s" % old[:20])
        self._wake.set()

    def pending(self) -> int:
        with self._lock:
            return len(self._items)

    def interrupt(self) -> None:
        with self._lock:
            self._items.clear()
        try:
            self.speaker.stop()
        except Exception:
            pass

    def close(self) -> None:
        self._running = False
        self._wake.set()
        self.interrupt()

    def _worker(self) -> None:
        while self._running:
            self._wake.wait(timeout=0.5)
            self._wake.clear()
            while self._running:
                with self._lock:
                    if not self._items:
                        break
                    text, queued_at = self._items.popleft()
                if monotonic() - queued_at > self.MAX_AGE:
                    self._log("播报过期（%.1fs），跳过：%s"
                              % (monotonic() - queued_at, text[:20]))
                    continue
                path = cache_path(self.cache_dir, text,
                                  getattr(self.tts, "voice_tag", ""))
                try:
                    if not path.is_file():
                        self.tts.synthesize(text, path)
                except TTSError as e:
                    self._log("本地合成失败（跳过这句）：%s" % e)
                    continue
                try:
                    ok = self.speaker.play_file_blocking(str(path))
                    if ok is False:
                        self._log("播报播放失败：%s" % text[:20])
                except Exception as e:
                    self._log("播放失败：%s" % e)
