#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 全双工语音运行器（B7）。

链路（全部按板上官方套件实读，不猜）：
    麦克风（官方 AudioIO，AEC 已开） → int16 16k → float32 16k → input.append
    服务端 response.output.delta → audio（float32 24k）→ 扬声器直接播
                                → text（含 <<CMD:xx>>）→ 丢给本地状态机
                                → listen（用户开口）→ 立刻打断播报（全双工语义）

线程模型：
- 本模块跑在自己的 asyncio 循环线程里（`main` 用 `threading.Thread` 起）；
- **不直接碰状态机/屏幕**：所有意图通过 `engine.post(UserIntent)` 投递，主循环 drain；
- 麦克风回调在采集线程里，只往 asyncio 队列塞字节，不阻塞。

降级策略（如实告知，不假装能用）：
- 没有 `YQ_API_KEY` → 不启动语音，屏幕/触摸照常用（`main` 负责判断）；
- 连不上/鉴权失败 → 记日志并退避重连，做菜流程不受影响。
"""
from __future__ import annotations

import asyncio
import os
import sys
import traceback
from typing import Callable, Optional

from ..events import UserIntent
from ..runtime.audio_device import f32_to_s16, s16_to_f32
from .realtime_o import InFrame, OutEvent, RealtimeClient, RealtimeError, build_system_prompt
from .tools import extract_markers, intent_from_marker

DEFAULT_MAP_APP = "/maixapp/modelbest/current/apps/map_omni_cam2"


def apply_out_event(ev: OutEvent, *, post: Callable, speaker=None,
                    on_listen: Optional[Callable] = None,
                    gain: float = 1.0,
                    logger: Optional[Callable] = None) -> int:
    """把一个下行事件变成动作。返回投递的意图个数（纯逻辑，便于单测）。"""
    log = logger or (lambda msg: None)
    if ev.kind == "text":
        _clean, markers = extract_markers(ev.text)
        if ev.text:
            log("[听到模型] %s" % ev.text[:80])
        posted = 0
        for name, raw in markers:
            intent = intent_from_marker(name, raw)
            if intent is None:
                log("忽略无法识别的指令标记：%s:%s" % (name, raw))
                continue
            post(intent)
            posted += 1
        return posted
    if ev.kind == "listen":
        # 板上实测：listen 是每秒一次的状态心跳，不代表"用户抢话"，不能据此掐播放
        log("· 服务端侦听状态")
        if on_listen is not None:
            on_listen()
        return 0
    if ev.kind == "audio":
        if ev.audio:
            log("♪ 下行音频 %d 字节" % len(ev.audio))
        if speaker is not None and ev.audio:
            try:
                speaker.put(f32_to_s16(ev.audio, gain), 24000)
            except Exception as e:
                log("播放下行音频失败：%s" % e)
        return 0
    return 0


def load_audio_io(app_dir: Optional[str] = None):
    """加载板上官方 AudioIO（含应用层 AEC）。缺套件时抛 RuntimeError，由上层降级。"""
    base = app_dir or os.environ.get("YQ_MAP_APP", DEFAULT_MAP_APP)
    if not os.path.isdir(base):
        raise RuntimeError("找不到官方套件目录：%s（YQ_MAP_APP 可覆盖）" % base)
    if base not in sys.path:
        sys.path.insert(0, base)
    from device.o5_vendor.audio_io import AudioIO  # noqa: E402
    return AudioIO(input_volume=100, output_volume=80,
                   aec_mode="subband", mic_duck=0.2)


class VoiceLoop:
    """一条全双工语音会话（含断线重连）。"""

    def __init__(self, engine, *, api_key: str, url: str, persona: str,
                 io_factory: Optional[Callable] = None,
                 connect: Optional[Callable] = None,
                 logger: Optional[Callable] = None,
                 volume_gain: float = 1.0,
                 mic_gain: Optional[float] = None,
                 library=None) -> None:
        self.engine = engine
        self.library = library
        self._last_guess = ""
        self._key = (api_key or "").strip()
        self._url = url
        self._persona = persona
        self._io_factory = io_factory or load_audio_io
        self._connect = connect
        self._log = logger or (lambda msg: None)
        self._gain = volume_gain
        self._mic_gain = float(os.environ.get("YQ_MIC_GAIN", 3.0)) if mic_gain is None else float(mic_gain)
        self._io = None
        self._speaker = None
        self.ready = False

    # ---- 打断 ----
    def interrupt(self) -> None:
        """用户开口：停掉扬声器里未播完的 TTS（全双工的底线）。"""
        if self._speaker is not None:
            try:
                self._speaker.stop()
            except Exception:
                pass

    # ---- 主循环 ----
    async def run(self, stop: Optional[asyncio.Event] = None) -> None:
        stop = stop or asyncio.Event()
        backoff = 2.0
        while not stop.is_set():
            try:
                await self._session(stop)
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.ready = False
                self._log("语音会话中断（%.0fs 后重连）：%s" % (backoff, e))
                if os.environ.get("YQ_VOICE_DEBUG"):
                    traceback.print_exc()
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(30.0, backoff * 2)

    async def _session(self, stop: asyncio.Event) -> None:
        io = self._io_factory()
        self._io = io
        self._speaker = io.start_speaker()
        loop = asyncio.get_running_loop()
        units: "asyncio.Queue" = asyncio.Queue(maxsize=64)

        def on_unit(unit, _t):
            # 采集线程 → asyncio：丢帧总比卡住采集好
            try:
                loop.call_soon_threadsafe(units.put_nowait, unit)
            except Exception:
                pass

        io.set_on_unit(on_unit)
        io.start_mic()

        client = RealtimeClient(self._key, self._url,
                                build_system_prompt(self._persona),
                                connect=self._connect)
        sender = None
        try:
            ev = await client.open()
            while ev.kind not in ("ready", "error"):
                if ev.kind == "closed":
                    raise RealtimeError("会话在就绪前被关闭")
                ev = await client.pump()
            self.ready = True
            self._log("语音已就绪（全双工）")
            sender = loop.create_task(self._sender(client, units))
            self._pending = ""
            buf: list = []
            last_text = 0.0
            while not stop.is_set():
                try:
                    ev = await asyncio.wait_for(client.pump(), timeout=0.5)
                except asyncio.TimeoutError:
                    if (loop.time() - last_text) > 2.5 and (buf or self._pending):
                        # 一段话结束：先兜底识别"想做 X"（模型忘发标记时唯一机会）
                        self._flush_text("".join(buf) + self._pending)
                        buf = []
                        self._pending = ""
                    continue
                if ev.kind == "text":
                    # 逐字下发 + 音频分片交错：用**常驻缓冲**拼接，凑齐 >> 立刻解析
                    self._pending += (ev.text or "")
                    posted_now = self._drain_markers()
                    if len(self._pending) > 400:
                        self._pending = self._pending[-200:]
                    last_text = loop.time()
                    continue
                if ev.kind == "listen":
                    continue          # listen 只是状态心跳，不打断也不结束一段话
                # 注意：**不能**在 audio 事件时 flush——实时链路里音频分片会和文字交错到达，
                # 一遇到音频就 flush 会把 <<CMD:...>> 切成两半（真机踩过两次）。
                apply_out_event(ev, post=self.engine.post, speaker=self._speaker,
                                # 官方链路不在 listen 时掐掉播放（AEC 自己处理回声）；
                                # 板上实测 listen 每秒都会来，一打断就永远听不到整句。
                                on_listen=None, gain=self._gain,
                                logger=self._log)
                if ev.kind == "closed":
                    if buf:
                        self._flush_text("".join(buf))
                        buf = []
                    self._log("服务端关闭会话：%s" % (ev.meta or {}))
                    break
                if ev.kind == "error":
                    self._log("服务端报错：%s" % (ev.meta or {}))
        finally:
            self.ready = False
            if sender is not None:
                sender.cancel()
            try:
                await client.close("session_end")
            except Exception:
                pass
            for fn in (io.stop_mic, io.stop_speaker):
                try:
                    fn()
                except Exception:
                    pass
            self._io = None
            self._speaker = None

    def _drain_markers(self) -> int:
        """从常驻缓冲里捞出**已经闭合**的指令标记并投递。"""
        from .tools import MARKER_RE, intent_from_marker
        posted = 0
        while True:
            m = MARKER_RE.search(self._pending)
            if not m:
                break
            name = (m.group(1) or "").lower()
            raw = (m.group(2) or "").strip()
            self._pending = self._pending[:m.start()] + self._pending[m.end():]
            intent = intent_from_marker(name, raw)
            if intent is None:
                self._log("忽略无法识别的标记：%s:%s" % (name, raw))
                continue
            self._log("模型指令 → %s%s" % (intent.intent.value, ("：" + raw) if raw else ""))
            self.engine.post(intent)
            posted += 1
        return posted

    def _flush_text(self, text: str) -> int:
        """整段模型文本到齐后再解析标记。

        为什么必须攒：服务端逐字下发 text delta，`<<CMD:find_recipe:鱼香肉丝>>`
        这种标记会被切成好几段，逐段解析永远匹配不到（真机踩过）。
        """
        text = (text or "").strip()
        if not text:
            return 0
        from .tools import extract_markers
        clean, markers = extract_markers(text)
        if clean:
            self._log("[模型] %s" % clean[:100])
        posted = 0
        for name, raw in markers:
            intent = intent_from_marker(name, raw)
            if intent is None:
                self._log("忽略无法识别的指令标记：%s:%s" % (name, raw))
                continue
            self._log("模型指令 → %s" % intent.intent.value)
            self.engine.post(intent)
            posted += 1
        if posted == 0:
            guess = self._guess_dish(clean)
            if guess:
                self._log("模型没发标记，本地兜底判定：想做「%s」→ 联网找做法" % guess)
                self.engine.post(intent_from_marker("find_recipe", guess))
                posted += 1
        return posted

    _DISH_BAD = ("饭", "菜", "什么", "这个", "那个", "一道", "一个",
                 "备料", "步骤", "一遍", "一下", "起来", "下去", "好的", "这样")

    def _guess_dish(self, clean: str) -> Optional[str]:
        """兜底：模型忘了发标记时，从它自己的话里认出"想做 X"。

        只在前置状态是空闲/荐菜时生效，且 X 必须**不在**本地菜谱库——
        在库里的菜应由状态机自己带做，不该跑去联网。
        """
        if self.library is None:
            return None
        try:
            if self.engine.fsm.state.value not in ("IDLE", "RECOMMEND"):
                return None
        except Exception:
            return None
        import re
        pattern = re.compile(r"(?:做|吃|来个|来一道|整一个|做一道)(?:个|一道|一个)?([\u4e00-\u9fa5]{2,6})")
        for m in pattern.finditer(clean or ""):
            name = m.group(1).strip()
            if len(name) < 2 or any(b in name for b in self._DISH_BAD):
                continue
            if name == getattr(self, "_last_guess", ""):
                continue
            if self.library.find_by_name(name) is not None:
                continue
            self._last_guess = name
            return name
        return None

    async def _sender(self, client: RealtimeClient, units) -> None:
        sent = 0
        while True:
            unit = await units.get()
            try:
                # 板上麦克风电平偏低（实测 rms≈800/32768），软件补增益再上行
                await client.send_frame(InFrame(s16_to_f32(unit, self._mic_gain)))
                sent += 1
                if sent % 10 == 1:
                    self._log("上行音频第 %d 块（%d 字节，增益 %.1f）"
                              % (sent, len(unit), self._mic_gain))
            except RealtimeError:
                continue
            except Exception as e:
                self._log("上行音频发送失败：%s" % e)
                return


def start_voice_thread(engine, cfg, library, *, logger=None) -> Optional[dict]:
    """在后台线程起一条语音会话。返回 {"thread","stop","loop"}；没 Key 返回 None。"""
    from .persona import build_persona
    from .realtime_o import realtime_url

    if not getattr(cfg, "api_key", ""):
        return None
    voice = VoiceLoop(engine, api_key=cfg.api_key, url=realtime_url(cfg),
                      persona=build_persona(library), logger=logger, library=library)
    state: dict = {}

    def runner():
        loop = asyncio.new_event_loop()
        state["loop"] = loop
        stop = asyncio.Event()
        state["stop"] = stop
        try:
            loop.run_until_complete(voice.run(stop))
        except Exception as e:
            if logger:
                logger("语音线程退出：%s" % e)
        finally:
            loop.close()

    import threading
    th = threading.Thread(target=runner, name="yq-voice", daemon=True)
    state["thread"] = th
    state["voice"] = voice
    th.start()
    return state
