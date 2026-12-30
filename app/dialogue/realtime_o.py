#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · MiniCPM-o 实时语音通道（B5，全双工）。

**协议以板端官方套件为准**（2026-12-24 从 `/maixapp/modelbest/current/apps/
map_omni_cam2/map_demos/realtime.py` 实读，不是猜的）：

    连接   wss://api.modelbest.cn/v1/realtime?mode=video&model=MiniCPM-o-4.5-Realtime
    鉴权   Authorization: Bearer <YQ_API_KEY>
    下行   session.queued / session.queue_update / session.queue_done
           session.created / response.output.delta / error / session.closed
    上行   session.init {payload:{system_prompt}}
           input.append {input:{audio:<b64 16k float32>, video_frames:[<b64 jpeg>], max_slice_nums:1}}
           session.close {reason}
    音频   上行 16 kHz 单声道 float32（单帧 ≤ 1s，字节数 %4==0）；下行 24 kHz float32

关键事实与设计后果：
1. **协议里没有 tool call 通道**，只有 text / listen / audio 三类输出。
   所以意图不靠「模型调用工具」，而是：模型按人设说话，同时在**文本**里带回
   `<<CMD:next>>` 这类标记（见 tools.py 的 MARKER），由本地确定性地解析并驱动状态机。
   模型的音频只负责「说」，推进权始终在状态机 + 用户（架构 D3）。
2. 全双工由服务端 VAD + 板端 AEC 共同保证（B7 复用官方 `o5_vendor/audio_io.py`）；
   本地打断 = 丢弃待播音频 + 立即上送新一帧，不等上一轮说完。
3. 本模块只做「协议状态机 + 传输」，不做任何业务判断，便于脱离网络单测。
"""
from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional
from urllib.parse import quote

DEFAULT_URL = ("wss://api.modelbest.cn/v1/realtime"
               "?mode=audio&model=MiniCPM-o-5.5")
MAX_AUDIO_IN = 16000 * 4          # 上行单帧上限：16k 单声道 float32 × 1 秒
MAX_AUDIO_OUT = 24000 * 4 * 5     # 下行单块上限：24k float32 × 5 秒
MAX_JPEG = 512 * 1024


class RealtimeError(RuntimeError):
    """协议/状态错误（未握手就发音频、帧格式不对、服务端报错等）。"""


class RTState(str, Enum):
    WAITING = "waiting"            # 排队中
    INITIALIZING = "initializing"  # 已发 session.init
    READY = "ready"                # 可收发
    CLOSING = "closing"
    CLOSED = "closed"


@dataclass(frozen=True)
class OutEvent:
    """从服务端事件翻译来的、业务层看得懂的事件。"""
    kind: str                     # queued | initializing | ready | text | listen | audio | error | closed
    text: str = ""
    audio: bytes = b""            # float32 24kHz 小端
    meta: dict = field(default_factory=dict)


@dataclass(frozen=True)
class InFrame:
    """一帧上行：音频必填，视频帧可选（F2 看菜时带图）。"""
    audio_f32_16k: bytes
    jpeg: bytes = b""


HARD_RULES = """【三条硬规矩，优先于下面所有人设】
1. 用户报菜名 / 说想做某道菜时（只要说出了菜名，不管在不在【菜谱库】）：
   - 只回一句很短的确认，比如「好，佛跳墙。」，**句尾**再加标记；
   - **不要说**「这个我没做过」「我上网给你找做法」「可以上网找」这类话：
     这道菜会不会做、要不要上网，由机器自己判断并播报，轮不到你判断；
   - 用户**只是报了菜名**时，一个字步骤都不要讲，也不要说「一般是这样做」；
   - 之后用户问怎么做、下一步放什么：这道菜在【菜谱库】里，就按库里的步骤一步一步带做，
     说的时候和屏幕上显示的当前步骤保持一致；不在库里的，就说
     「做法屏幕上有，跟着屏幕做就行」，不要自己编步骤。
2. 用户下了指令（好了/下一步/停一下/继续/看火/关摄像头/结束/退出…），文本末尾必须带对应标记。
   「退出」「不做了」「不想做了」「关掉」「回待机」都是要结束做菜，用「结束」那个标记；「取消」「回去荐菜」用「取消」标记，
   这时**不要**回「好，某道菜。」，那是用户报菜名时的答法。
3. 标记是给程序看的暗号，用户只能听到人话：**绝对不许把标记念出来**，
   也不许念出字母或英文单词，也不要解释这个标记是什么。

【照这样答（示例）】
用户：我想做佛跳墙
你：好，佛跳墙。<<CMD:找做法:佛跳墙>>
用户：好了 / 下一步
你：好，接着下一步。<<CMD:下一步>>
用户：帮我看看火
你：我给你瞅一眼。<<CMD:看火>>
用户：停一下
你：行，火先看着。<<CMD:暂停>>
用户：退出 / 不做了
你：好，今天先到这儿。<<CMD:结束>>
用户：知道了（首次开机的免责页）
你：好，开始用。<<CMD:知道了>>
"""


def build_system_prompt(persona: str, *, extra: str = "") -> str:
    """硬规矩 + 人设 + 指令标记协议。标记只出现在文本里，不进音频。"""
    from .tools import MARKER_HINT
    base = (persona or "").strip()
    return "\n".join(x for x in (HARD_RULES, base, MARKER_HINT, (extra or "").strip()) if x)


class RealtimeProtocol:
    """纯协议状态机：吃 JSON 事件，吐 OutEvent；需要回发的消息放进 to_send。"""

    def __init__(self, system_prompt: str) -> None:
        self.system_prompt = system_prompt
        self.state = RTState.WAITING
        self.session_id: Optional[str] = None
        self.to_send: list = []

    # ---- 上行 ----
    def drain_sends(self) -> list:
        out, self.to_send = self.to_send, []
        return out

    def open_message(self) -> dict:
        return {"type": "session.init", "payload": {"system_prompt": self.system_prompt}}

    def input_message(self, frame: InFrame) -> dict:
        if self.state != RTState.READY:
            raise RealtimeError("会话未就绪（当前 %s），不能上送音频" % self.state.value)
        audio = frame.audio_f32_16k
        if not isinstance(audio, bytes) or not audio:
            raise RealtimeError("音频为空")
        if len(audio) % 4:
            raise RealtimeError("音频必须是 16k float32（字节数能被 4 整除）")
        if len(audio) > MAX_AUDIO_IN:
            raise RealtimeError("单帧音频超过 1 秒上限（%d 字节）" % len(audio))
        video: list = []
        if frame.jpeg:
            jpeg = frame.jpeg
            if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
                raise RealtimeError("视频帧不是 JPEG")
            if len(jpeg) > MAX_JPEG:
                raise RealtimeError("视频帧超过 512 KiB")
            video.append(base64.b64encode(jpeg).decode("ascii"))
        return {"type": "input.append", "input": {
            "audio": base64.b64encode(audio).decode("ascii"),
            "video_frames": video,
            "max_slice_nums": 1,
        }}

    def close_message(self, reason: str = "user_stop") -> dict:
        if self.state in (RTState.CLOSED, RTState.CLOSING):
            return {}
        self.state = RTState.CLOSING
        return {"type": "session.close", "reason": reason}

    # ---- 下行 ----
    def receive(self, event: Any) -> OutEvent:
        if isinstance(event, (str, bytes)):
            try:
                event = json.loads(event)
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise RealtimeError("服务端事件不是合法 JSON")
        if not isinstance(event, dict):
            raise RealtimeError("服务端事件不是对象")
        kind = event.get("type")

        if kind in ("session.queued", "session.queue_update"):
            if self.state != RTState.WAITING:
                return OutEvent("ignored")
            return OutEvent("queued", meta={"position": event.get("position")})

        if kind == "session.queue_done":
            if self.state in (RTState.CLOSING, RTState.CLOSED):
                return OutEvent("ignored")
            if self.state != RTState.WAITING:
                raise RealtimeError("排队完成事件出现在 %s，协议异常" % self.state.value)
            self.to_send.append(self.open_message())
            self.state = RTState.INITIALIZING
            return OutEvent("initializing")

        if kind == "session.created":
            if self.state in (RTState.CLOSING, RTState.CLOSED):
                return OutEvent("ignored")
            if self.state in (RTState.WAITING,):
                raise RealtimeError("会话创建事件出现在排队前，协议异常")
            self.state = RTState.READY
            self.session_id = event.get("session_id")
            return OutEvent("ready", meta={"session_id": self.session_id})

        if kind == "response.output.delta":
            if self.state == RTState.CLOSING:
                return OutEvent("ignored")
            if self.state != RTState.READY:
                raise RealtimeError("未就绪就收到输出（当前 %s）" % self.state.value)
            return self._delta(event)

        if kind == "error":
            self.state = RTState.CLOSED
            err = event.get("error") or {}
            raise RealtimeError("服务端错误：%s %s" % (
                err.get("code", "unknown"), err.get("message", "")))

        if kind == "session.closed":
            self.state = RTState.CLOSED
            return OutEvent("closed", meta={"reason": event.get("reason")})

        return OutEvent("ignored")

    @staticmethod
    def _delta(event: dict) -> OutEvent:
        kind = event.get("kind")
        if kind == "text":
            return OutEvent("text", text=str(event.get("text") or ""))
        if kind == "listen":
            return OutEvent("listen")
        if kind == "audio":
            encoded = event.get("audio")
            if not isinstance(encoded, str) or not encoded:
                raise RealtimeError("下行音频缺失")
            try:
                pcm = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                raise RealtimeError("下行音频 base64 非法")
            if len(pcm) % 4 or len(pcm) > MAX_AUDIO_OUT:
                raise RealtimeError("下行音频不是 24k float32 或超长")
            return OutEvent("audio", audio=pcm)
        return OutEvent("ignored")


class RealtimeClient:
    """传输层：把 websockets 的收发接到 RealtimeProtocol 上。

    connect 可注入（单测传 FakeWs），便于不起网络就验证握手/上送/收包顺序。
    """

    def __init__(self, api_key: str, url: str = DEFAULT_URL,
                 system_prompt: str = "", connect=None, max_wait: float = 12.0):
        if not api_key and connect is None:
            raise RealtimeError("缺少 YQ_API_KEY")
        self._key = (api_key or "").strip()
        self._url = url
        self._connect = connect or _default_connect
        self._max_wait = max_wait
        self.protocol = RealtimeProtocol(system_prompt)
        self._ws = None

    @property
    def state(self) -> RTState:
        return self.protocol.state

    async def open(self) -> OutEvent:
        """建连并把排队的开场事件收到 ready（或返回当前事件）。"""
        self._ws = await self._connect(self._url, self._key, self._max_wait)
        return await self.pump()

    async def pump(self) -> OutEvent:
        """收一个服务端事件 → 翻译 → 回发协议要求的消息。"""
        if self._ws is None:
            raise RealtimeError("尚未建立连接")
        raw = await self._ws.recv()
        ev = self.protocol.receive(raw)
        for msg in self.protocol.drain_sends():
            await self._ws.send(json.dumps(msg, ensure_ascii=False))
        return ev

    async def send_frame(self, frame: InFrame) -> None:
        if self._ws is None:
            raise RealtimeError("尚未建立连接")
        await self._ws.send(json.dumps(self.protocol.input_message(frame),
                                       ensure_ascii=False))

    async def close(self, reason: str = "user_stop") -> None:
        if self._ws is None:
            return
        msg = self.protocol.close_message(reason)
        if msg:
            await self._ws.send(json.dumps(msg, ensure_ascii=False))
        try:
            await self._ws.close()
        finally:
            self._ws = None


async def _default_connect(url: str, api_key: str, timeout: float):
    """真实连接（板端 websockets）；头参数名按版本兼容。

    SSL：板上实测（systemd 环境）偶尔报 `unable to get local issuer certificate`，
    显式用 certifi 的 CA 包（板端已装）即可稳定；没有 certifi 时退回系统默认。
    """
    import websockets
    major = int(websockets.__version__.split(".")[0])
    header_key = "additional_headers" if major >= 14 else "extra_headers"
    options = {header_key: {"Authorization": "Bearer %s" % api_key}}
    ctx = _ssl_context()
    if ctx is not None and url.startswith("wss://"):
        options["ssl"] = ctx
    return await websockets.connect(url, max_size=2 << 20,
                                    open_timeout=timeout, **options)


def _ssl_context():
    try:
        import ssl

        try:
            import certifi
            return ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            return ssl.create_default_context()
    except Exception:
        return None


def realtime_url(cfg) -> str:
    """拼连接串。cfg 里若已带查询串则原样使用。"""
    url = getattr(cfg, "realtime_url", "") or DEFAULT_URL
    if "?" in url:
        return url
    model = quote(getattr(cfg, "model_o", "MiniCPM-o-5.5"))
    return "%s?mode=audio&model=%s" % (url, model)
