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
import array
import math
import os
import socket
import sys
import time
import traceback
from collections import deque
from typing import Callable, Optional
from urllib.parse import urlparse

from ..events import UserIntent
from ..runtime.audio_device import f32_to_s16, s16_to_f32
from .realtime_o import InFrame, OutEvent, RealtimeClient, RealtimeError, build_system_prompt
from .tools import extract_markers, intent_from_marker

DEFAULT_MAP_APP = "/maixapp/modelbest/current/apps/map_omni_cam2"
NETWORK_POLL = 2.0        # 网络没好时多久再探一次
PROBE_TIMEOUT = 5.0       # 单次探测最多等多久（域名解析可能卡住）


def probe_network(url: str) -> Optional[str]:
    """语音服务器的域名现在能不能解析。能解析返回 None，否则返回失败原因。"""
    host = urlparse(url).hostname or ""
    try:
        socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as e:
        return str(e)
    return None


def _is_dns_failure(err: BaseException) -> bool:
    text = str(err)
    return isinstance(err, socket.gaierror) or any(
        k in text for k in ("name resolution", "getaddrinfo", "nodename", "Name or service"))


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


def frame_rms(unit: bytes) -> float:
    """一帧 int16 音频的音量（每 4 个采样取 1 个，够分辨安静和说话）。"""
    a = array.array("h")
    a.frombytes(unit[: len(unit) // 2 * 2])
    picked = a[::4]
    if not picked:
        return 0.0
    return math.sqrt(sum(v * v for v in picked) / len(picked))


ENV_FRAME = 480            # 音量统计单位：20 毫秒（24k 采样）
ENV_FRAME_BYTES = ENV_FRAME * 4


def speech_envelope(pcm: bytes) -> list:
    """float32 声音 → 每 20 毫秒一帧的音量列表。"""
    a = array.array("f")
    a.frombytes(pcm[: len(pcm) // 4 * 4])
    out = []
    for i in range(0, len(a) - ENV_FRAME + 1, ENV_FRAME):
        seg = a[i:i + ENV_FRAME:4]
        out.append(math.sqrt(sum(v * v for v in seg) / len(seg)))
    return out


def trim_after_marker(pcm: bytes, *, silence: float = 0.15,
                      rel: float = 0.06, max_play: float = 0.6,
                      lead_gap: float = 0.2) -> bytes:
    """指令标记之后到的声音，保留到第一个停顿为止。

    这段声音 = 这句话没放完的收尾 + 模型念标记的声音。文字比声音先到，所以标记文字到了
    之后声音还会再来一会儿。收尾和念标记之间如果有一段安静，就在安静处停；
    找不到停顿就最多只放 max_play 秒，宁可少放也不让英文尾巴漏出来。

    真机踩过（12/29）：下一句回复开头自带 ~0.5s 静音，旧逻辑只跳过 80ms 就在这段静音里
    “找到停顿”，把整块 1s 切成只剩 80ms 静音——下一句开头被吞，用户听到异常停顿。
    现在先找到说话起点再判断：起点前有 >= lead_gap 的静音，就是新一句的开头，整块保留。
    """
    env = speech_envelope(pcm)
    if not env:
        return b""
    peak = max(env)
    if peak <= 0:
        return b""
    start = None
    for i, v in enumerate(env):
        if v >= peak * rel:
            start = i
            break
    if start is None:
        return b""                     # 整块都是静音，没有要保留的话
    if start * 0.02 >= lead_gap:
        return pcm                     # 明显的前导静音：新一句的开头，不是标记尾巴
    run = 0
    for i in range(start + 1, len(env)):
        if env[i] < peak * rel:
            run += 1
            if run * 0.02 >= silence:
                return pcm[:(i - run + 1) * ENV_FRAME_BYTES]
        else:
            run = 0
    cap = (start + int(max_play / 0.02)) * ENV_FRAME_BYTES
    return pcm[:min(len(pcm), cap)]


def drain_queue(units) -> list:
    """把队列里现有的帧按先后顺序取出来（不等待）。"""
    out = []
    while True:
        try:
            out.append(units.get_nowait())
        except asyncio.QueueEmpty:
            return out


def drop_backlog(units) -> int:
    """清空队列里积压的音频，返回丢弃块数。

    真机踩过（input_rate_exceeded）：连接要排队 3~5 秒，这期间麦克风攒下 4~5 块音频；
    连上后发送任务一口气全发出去，超过服务端限速，每次都在连上 1 秒后被断开。
    过期的音频没有对话价值，连上时直接丢掉。
    """
    return len(drain_queue(units))


def trim_backlog(current, waiting, floor, *, silent_ratio: float, max_backlog: int) -> tuple:
    """发送比采集慢时会越落越远，这里决定丢哪些帧来追上进度。

    帧格式 (音频, 采集时刻, 音量)。规则：
    - 没落后（手里只有 1 帧）什么都不丢；
    - 落后了：先丢「安静帧」（音量不到底噪 silent_ratio 倍）——静音丢了不影响听辨；
    - 落后到 max_backlog 帧：安静帧不够丢，就再丢音量最小的有声帧。
    返回 (保留的帧（按先后顺序）, 丢掉的安静帧数, 强制丢掉的有声帧数)。
    """
    frames = [current] + list(waiting)
    if len(frames) < 2:
        return frames, 0, 0
    limit = floor * silent_ratio if floor is not None else None
    quiet = [f for f in frames if limit is not None and f[2] <= limit]
    loud = [f for f in frames if f not in quiet]
    forced = 0
    if len(frames) >= max_backlog:
        forced = len(frames) - (max_backlog - 1) - len(quiet)
        if forced > 0:
            loud = sorted(loud, key=lambda f: f[2])[forced:]
        else:
            forced = 0
    kept = [f for f in frames if f in loud]
    return kept, len(quiet), forced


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
                 network_probe: Optional[Callable] = None,
                 volume_gain: float = 1.0,
                 mic_gain: Optional[float] = None,
                 library=None,
                 audio_io=None,
                 tts_gate: Optional[Callable] = None) -> None:
        self.engine = engine
        self.library = library
        self._key = (api_key or "").strip()
        self._url = url
        self._persona = persona
        self._io_factory = io_factory or load_audio_io
        self._audio_io = audio_io          # 可选：与本地 TTS 共用的官方 AudioIO
        self._tts_gate = tts_gate          # 可选：本地播报正在出声时返回 True
        self._connect = connect
        self._log = logger or (lambda msg: None)
        self._probe = network_probe or (lambda: probe_network(self._url))
        self._gain = volume_gain
        self._mic_gain = float(os.environ.get("YQ_MIC_GAIN", 3.0)) if mic_gain is None else float(mic_gain)
        self._io = None
        self._speaker = None
        self.ready = False
        self._trace = deque(maxlen=40)   # 最近几次上行发送的时序，排查服务端限速用
        self.voice_active_until = 0.0    # monotonically：在此之前都算有人正在说话
        self._mute_until = 0.0          # monotonically：在此之前到达的下行声音要裁剪
        self._mute_trimmed = False     # 标记之后的第一块声音已经裁过，后面的整块不播
        self._tts_suppress_open = False  # 本地播报中：下行声音整块略过（避免排到 TTS 之后）
        self._pending = ""             # 常驻文本缓冲：逐字下发的标记在这里拼齐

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
        # 真机踩过（12/27 日志）：断电开机后 Wi-Fi 比程序晚就绪，一连三次「域名解析失败」后
        # 语音就再没起来，设备看着正常却完全不回话。所以开机先等网络，域名解析通了再连。
        wait_network = True
        while not stop.is_set():
            if wait_network:
                await self._wait_for_network(stop)
            wait_network = False
            try:
                await self._session(stop)
                backoff = 2.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.ready = False
                self._log("语音会话中断（%.0fs 后重连）：%s" % (backoff, e))
                if "input_rate_exceeded" in str(e):
                    self._dump_trace("服务端报 input_rate_exceeded")
                if os.environ.get("YQ_VOICE_DEBUG"):
                    traceback.print_exc()
                wait_network = _is_dns_failure(e)
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(30.0, backoff * 2)

    async def _wait_for_network(self, stop: asyncio.Event) -> None:
        """网络不通就等，每 NETWORK_POLL 秒再探一次；等到了或要退出才返回。"""
        waited = 0.0
        reason = await self._probe_once()
        while reason is not None and not stop.is_set():
            if waited == 0 or int(waited) % 20 == 0:
                self._log("网络未就绪，稍后再连接语音（已等 %.0f 秒）：%s" % (waited, reason))
            try:
                await asyncio.wait_for(stop.wait(), timeout=NETWORK_POLL)
            except asyncio.TimeoutError:
                pass
            waited += NETWORK_POLL
            reason = await self._probe_once()
        if waited:
            self._log("网络已就绪（等了 %.0f 秒），开始连接语音" % waited)

    async def _probe_once(self) -> Optional[str]:
        loop = asyncio.get_running_loop()
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(None, self._probe), timeout=PROBE_TIMEOUT)
        except asyncio.TimeoutError:
            return "网络检测超时"

    async def _session(self, stop: asyncio.Event) -> None:
        io = self._audio_io if self._audio_io is not None else self._io_factory()
        self._io = io
        self._speaker = io.start_speaker()
        loop = asyncio.get_running_loop()
        units: "asyncio.Queue" = asyncio.Queue(maxsize=64)

        def on_unit(unit, _t):
            # 采集线程 → asyncio：丢帧总比卡住采集好。带上采集时刻和音量，供发送时判断新旧与安静与否
            try:
                loop.call_soon_threadsafe(units.put_nowait, (unit, time.monotonic(), frame_rms(unit)))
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
            dropped = drop_backlog(units)
            if dropped:
                self._log("丢弃连接期间积压的 %d 块音频" % dropped)
            sender = loop.create_task(self._sender(client, units))
            self._pending = ""
            buf: list = []
            last_text = 0.0
            last_tick = loop.time()
            while not stop.is_set():
                now = loop.time()
                if now - last_tick > 1.5:
                    # 这个循环正常每 0.5 秒转一圈；转不动说明整个线程被卡住了
                    self._log("语音线程卡顿 %.1f 秒" % (now - last_tick))
                last_tick = now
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
                if ev.kind == "audio" and self._tts_gate is not None and self._tts_gate():
                    # 本地播报（备料/步骤）正走同一个官方扬声器：让本地话说完。
                    # 否则这声模型回复会排到 TTS 后面几十秒才响，或和 TTS 抢喇叭。
                    if not self._tts_suppress_open:
                        self._tts_suppress_open = True
                        self._log("本地播报中，略过模型下行声音")
                    continue
                self._tts_suppress_open = False
                if ev.kind == "audio" and time.monotonic() < self._mute_until:
                    # 真机实测（12/27）：一句话的声音先到、指令标记的文字后到；标记文字之后
                    # 还会再来约 1~2 秒声音，里面前一小截是这句话没放完的收尾，
                    # 后面是模型把标记（CMD…）念出来的部分，用户听着是句英文尾巴。
                    # 整块丢掉会截掉最后半个字（用户反馈），所以只播到第一个停顿为止。
                    keep = b"" if self._mute_trimmed else trim_after_marker(ev.audio or b"")
                    self._mute_trimmed = True
                    self._log("指令标记之后的声音：原 %d 字节，播 %d 字节，音量 %s" % (
                        len(ev.audio or b""), len(keep),
                        " ".join("%d" % (v * 1000) for v in speech_envelope(ev.audio or b""))))
                    if not keep:
                        continue
                    ev = OutEvent("audio", audio=keep)
                # 注意：**不能**在 audio 事件时 flush——实时链路里音频分片会和文字交错到达，
                # 一遇到音频就 flush 会把 <<CMD:...>> 切成两半（真机踩过两次）。
                apply_out_event(ev, post=self.engine.post, speaker=self._speaker,
                                # 官方链路不在 listen 时掐掉播放（AEC 自己处理回声）；
                                # 板上实测 listen 每秒都会来，一打断就永远听不到整句。
                                on_listen=None, gain=self._gain,
                                logger=self._log)
                if ev.kind == "closed":
                    # 服务端可能把回话截在标记中间就关会话：缓冲里剩的也要按「说完」兜底解析
                    if buf or self._pending:
                        self._flush_text("".join(buf) + self._pending)
                        buf = []
                        self._pending = ""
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
        from .tools import MARKER_RE, intent_from_marker, normalize_marker
        posted = 0
        while True:
            m = MARKER_RE.search(self._pending)
            if not m:
                break
            name, raw = normalize_marker(m.group(1), m.group(2) or "")
            self._pending = self._pending[:m.start()] + self._pending[m.end():]
            intent = intent_from_marker(name, raw)
            if intent is None:
                self._log("忽略无法识别的标记：%s:%s" % (name, raw))
                continue
            self._log("模型指令 → %s%s" % (intent.intent.value, ("：" + raw) if raw else ""))
            self.engine.post(intent)
            posted += 1
        if posted:
            self._mute_until = time.monotonic() + self.AUDIO_MUTE_AFTER_MARKER
            self._mute_trimmed = False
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
        clean, markers = extract_markers(text, allow_truncated=True)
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
            # 反例（真机踩过）：曾经从模型自己的话里猜「想做 X」兜底，
            # 结果把「因为做了三十年灶台活儿」猜成菜名「了三十年灶台」，
            # 屏幕上出现英文、搜到不相干的菜、甚至把别道菜的步骤当成本次做法。
            # 模型的话不是用户的需求：没发标记就什么都不做。
            self._log("模型这段没带指令标记，不猜")
        return posted

    # 服务端口径是「每秒最多 1 帧，突发 2 帧」，但实测**贴着 1.0 秒发也会被断开**
    # （板上实验：间隔 1.0 秒，5 秒到 13 分钟内必断；间隔 1.2 秒，同期不断）。
    # 所以留一成余量按 1.1 秒发；由此每 11 秒落后 1 帧，靠 trim_backlog 丢安静帧追回来。
    MIN_SEND_INTERVAL = 1.1
    SILENT_RATIO = 2.5     # 音量不到环境底噪 2.5 倍的帧算「安静帧」，落后时优先丢
    MAX_BACKLOG = 8        # 最多落后 8 帧（约 9 秒）；到了就不管安不安静都丢
    VOICE_HOLD = 1.5       # 听到人声后，这一段时间内都算「正在说话」
    AUDIO_MUTE_AFTER_MARKER = 5.0   # 指令标记之后这么多秒内的下行声音不播（模型会把标记念出来）

    @property
    def speaking(self) -> bool:
        """最近是否有人说话（供主循环决定要不要碰摄像头）。"""
        return time.monotonic() < self.voice_active_until

    def _trace_send(self, interval: float, age: float, cost: float, queued: int) -> None:
        """记下最近几次发送的时序；异常的那几次顺手落日志，断开时整体再打一遍。

        注意：按 1.1 秒发送后，「手里攒着 1~2 帧、音频放了 2 秒多」是常态，不算异常。
        """
        self._trace.append((interval, age, cost, queued))
        if (interval < self.MIN_SEND_INTERVAL - 0.05 or cost > 0.3
                or queued >= self.MAX_BACKLOG):
            self._log("上行异常时序：%s" % self._trace_line((interval, age, cost, queued)))

    @staticmethod
    def _trace_line(t: tuple) -> str:
        return "间隔%.2f 音频已放%.2f 发送耗时%.2f 积压%d" % t

    def _dump_trace(self, why: str) -> None:
        self._log("%s｜最近发送时序：%s" % (
            why, " ; ".join(self._trace_line(t) for t in list(self._trace)[-12:])))

    async def _sender(self, client: RealtimeClient, units) -> None:
        loop = asyncio.get_running_loop()
        last_send = None
        sent = 0
        # 环境底噪 = 最近 30 帧里最小的一帧：说话声只在短时间内存在，不会把它抬高
        levels = deque(maxlen=30)
        dropped_quiet = dropped_forced = 0

        def note_drop(quiet: int, forced: int) -> None:
            nonlocal dropped_quiet, dropped_forced
            dropped_quiet += quiet
            dropped_forced += forced
            if (dropped_quiet + dropped_forced) % 20 < quiet + forced:
                self._log("为跟上进度已丢弃 %d 帧安静音频、%d 帧有声音频（底噪 %.0f）"
                          % (dropped_quiet, dropped_forced, min(levels) if levels else 0))

        while True:
            item = await units.get()
            waiting = drain_queue(units)
            levels.extend(f[2] for f in (item,) + tuple(waiting))
            kept, quiet, forced = trim_backlog(
                item, waiting, min(levels), silent_ratio=self.SILENT_RATIO,
                max_backlog=self.MAX_BACKLOG)
            if max(f[2] for f in (item,) + tuple(waiting)) > min(levels) * self.SILENT_RATIO:
                # 有人正在说话：主循环据此暂停镜头预览（开关摄像头会把麦克风卡出断口）
                self.voice_active_until = time.monotonic() + self.VOICE_HOLD
            for f in kept[1:]:
                units.put_nowait(f)
            if quiet or forced:
                note_drop(quiet, forced)
            if not kept:
                continue
            unit, captured = kept[0][0], kept[0][1]
            if last_send is not None:
                wait = self.MIN_SEND_INTERVAL - (loop.time() - last_send)
                if wait > 0:
                    await asyncio.sleep(wait)
            now = time.monotonic()
            interval = now - last_send if last_send is not None else -1.0
            try:
                # 板上麦克风电平偏低（实测 rms≈800/32768），软件补增益再上行
                await client.send_frame(InFrame(s16_to_f32(unit, self._mic_gain)))
                # 间隔从「发送完成」起算：网络卡住时 send_frame 会等缓冲区排空，
                # 若从发送开始起算，等完立刻再发，几帧就会挤在一起到达服务端
                last_send = time.monotonic()
                sent += 1
                self._trace_send(interval, last_send - captured, last_send - now, units.qsize())
                if last_send - now > 0.5:
                    self._log("上行被网络阻塞 %.1f 秒" % (last_send - now))
                if sent % 10 == 1:
                    self._log("上行音频第 %d 块（%d 字节，增益 %.1f）"
                              % (sent, len(unit), self._mic_gain))
            except RealtimeError:
                last_send = time.monotonic()
                continue
            except Exception as e:
                self._log("上行音频发送失败：%s" % e)
                return


def start_voice_thread(engine, cfg, library, *, logger=None,
                       audio_io=None, tts_gate=None) -> Optional[dict]:
    """在后台线程起一条语音会话。返回 {"thread","stop","loop"}；没 Key 返回 None。"""
    from .persona import build_persona
    from .realtime_o import realtime_url

    if not getattr(cfg, "api_key", ""):
        return None
    voice = VoiceLoop(engine, api_key=cfg.api_key, url=realtime_url(cfg),
                      persona=build_persona(library), logger=logger, library=library,
                      audio_io=audio_io, tts_gate=tts_gate)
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
