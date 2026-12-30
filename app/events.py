#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 事件 / 意图 / 副作用定义（B2）。

设计依据：
- PRD §3.10 指令词表与冲突优先级（"好了"歧义按状态消解）；
- 架构 §5.2 状态转移表、§6.2 关键接口；
- 架构 D8：屏幕点击与语音映射到同一套 Intent，两条通道不会各说各话。

分层铁律：本文件只放数据结构，不 import 任何硬件/网络模块。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class State(str, Enum):
    """状态（PRD §5.2 / 架构 §5.1）。"""
    IDLE = "IDLE"
    RECOMMEND = "RECOMMEND"
    SOURCING = "SOURCING"     # F7 检索中
    CONFIRM = "CONFIRM"       # F7 待用户确认
    PREP = "PREP"             # 备料
    COOKING = "COOKING"       # 分步陪做
    WATCH_FIRE = "WATCH_FIRE"  # 旁路：看火
    RESCUE = "RESCUE"         # 旁路：救场
    PAUSED = "PAUSED"         # 旁路：暂停
    DONE = "DONE"


class Intent(str, Enum):
    """用户意图（PRD §3.10.1 指令表）。"""
    WAKE = "WAKE"
    ACK_DISCLAIMER = "ACK_DISCLAIMER"     # 首次开机免责页「知道了，开始用」（A2）
    START_RECOMMEND = "START_RECOMMEND"   # 今天吃什么
    NEW_DISH = "NEW_DISH"                 # 我想做 X / 教我做 X
    SELECT_DISH = "SELECT_DISH"           # 第一个 / 就这个
    PREP_DONE = "PREP_DONE"               # 备好了
    NEXT = "NEXT"                         # 好了 / 下一步
    BACK = "BACK"                         # 上一步
    REPEAT = "REPEAT"                     # 再说一遍
    SKIP = "SKIP"                         # 跳过这步
    PAUSE = "PAUSE"                       # 等下
    RESUME = "RESUME"                     # 继续
    ASK_DURATION = "ASK_DURATION"         # 这步要多久
    WATCH_FIRE = "WATCH_FIRE"             # 帮我看下火
    STOP_WATCH = "STOP_WATCH"             # 好了不用看了
    RESCUE = "RESCUE"                     # 糊了 / 咸了
    CONFIRM_YES = "CONFIRM_YES"           # 确认开始（F7）
    CONFIRM_NO = "CONFIRM_NO"             # 不对 / 换一道
    CAMERA_OFF = "CAMERA_OFF"
    CAMERA_ON = "CAMERA_ON"
    VOLUME_UP = "VOLUME_UP"
    VOLUME_DOWN = "VOLUME_DOWN"
    END = "END"                           # 结束
    CANCEL = "CANCEL"                     # 取消当前识别/检索（B1/C1/C3）


# --------------------------------------------------------------------------
# 事件
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class UserIntent:
    """来自语音（tool call 解析后）或屏幕点击的统一意图入口（D8）。"""
    intent: Intent
    args: dict = field(default_factory=dict)
    origin: str = "voice"  # voice | touch | text


@dataclass(frozen=True)
class RecommendReady:
    """荐菜结果就绪（由视觉+本地匹配产出）。"""
    ingredients: tuple = ()
    recommendations: tuple = ()   # tuple[Recommendation]


@dataclass(frozen=True)
class DishSelected:
    """选定的菜谱（本地命中或联网草稿确认后）。"""
    recipe: Any = None
    note: str = ""   # 如「网上找的做法，我没亲手做过」


@dataclass(frozen=True)
class WebDraftReady:
    """F7 草稿就绪，进入 CONFIRM 等用户确认。"""
    draft: Any = None
    key_points: tuple = ()
    source_note: str = ""


@dataclass(frozen=True)
class WebDraftFailed:
    """F7 失败：不编造，回 RECOMMEND 并用本地菜保底。"""
    reason: str = ""
    fallbacks: tuple = ()


@dataclass(frozen=True)
class TimerFired:
    """计时到点（只提醒，不推进；PRD F3）。"""
    step_idx: int = 0


@dataclass(frozen=True)
class VisionReady:
    """视觉结果（看火/救场）。只产生播报，绝不改 step_i。"""
    kind: str = "wok"        # wok | rescue
    visible: bool = True
    advice: str = ""
    confidence: str = "low"  # low | medium | high


@dataclass(frozen=True)
class NetChanged:
    """联网状态变化（架构 D5：能力开关，不是独占状态）。"""
    online: bool = True


@dataclass(frozen=True)
class IdleTick:
    """静默计时（会话超时）。"""
    silent_sec: int = 0


# --------------------------------------------------------------------------
# 副作用（唯一出口）
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Effect:
    """副作用统一结构。

    kind 取值：speak | play_wav | show | start_timer | stop_timer
               open_camera | close_camera | run_vision | inject_model
               persist | close_session | start_sourcing
    """
    kind: str
    text: str = ""
    page: str = ""
    data: dict = field(default_factory=dict)
    seconds: int = 0
    priority: int = 0
    interruptible: bool = True

    def __repr__(self) -> str:  # 便于测试断言阅读
        extra = ""
        if self.text:
            extra = " %r" % self.text
        elif self.page:
            extra = " page=%s" % self.page
        elif self.seconds:
            extra = " %ds" % self.seconds
        return "Effect(%s%s)" % (self.kind, extra)


# 常用副作用构造器（避免各处手写 kind 字符串拼错）
def speak(text: str, priority: int = 0) -> Effect:
    return Effect(kind="speak", text=text, priority=priority)


def play_wav(key: str, priority: int = 0) -> Effect:
    return Effect(kind="play_wav", text=key, priority=priority)


def show(page: str, **data) -> Effect:
    return Effect(kind="show", page=page, data=data)


def start_timer(seconds: int, step_idx: int = 0) -> Effect:
    return Effect(kind="start_timer", seconds=seconds, data={"step_idx": step_idx})


def stop_timer() -> Effect:
    return Effect(kind="stop_timer")


def open_camera(reason: str) -> Effect:
    return Effect(kind="open_camera", text=reason)


def close_camera() -> Effect:
    return Effect(kind="close_camera")


def run_vision(task: str, **payload) -> Effect:
    return Effect(kind="run_vision", text=task, data=payload)


def inject_model(text: str) -> Effect:
    return Effect(kind="inject_model", text=text)


def persist() -> Effect:
    return Effect(kind="persist")


def start_sourcing(dish: str) -> Effect:
    return Effect(kind="start_sourcing", text=dish)
