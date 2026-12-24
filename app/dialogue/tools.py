#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 工具（指令）注册与分发（B5）。

为什么不是「模型调用工具」：板端实测协议（见 realtime_o.py）只有 text / listen / audio
三类输出，没有 tool-call 通道。所以本文件承担两件事：

1. **指令协议**：人设里要求模型在下指令时于文本末尾附 `<<CMD:xxx>>` 标记，
   本文件负责提取标记、剔除标记后的干净文本（用于显示/日志），并分发到状态机；
2. **工具注册表**：每个工具 = 名称 + 参数 + 目标 Intent + 前置条件说明。
   状态不合法时一律 `ok=False` 且 **step_i 不变**（刚性规则 1 的入口防线）。

另外保留 `dispatch_user_text()`：把用户原话直接喂给 B2 的词表解析（离线兜底、本机调试、
以及将来接入真实工具通道时复用同一套分发）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from ..domain.commands import parse as parse_local
from ..events import Intent, State, UserIntent

# 真机踩过：模型有时会把标记写成 [CMD:x] 或 【CMD:x】或带空格 << CMD:x >>，都要认
MARKER_RE = re.compile(
    r"[<\[【]{1,2}\s*CMD\s*:\s*([a-z_]+)\s*(?::\s*([^>\]】]*))?\s*[>\]】]{1,2}",
    re.IGNORECASE)

MARKER_HINT = """说话要短、动词开头、一次只说一件事。除此之外，如果用户这句话是在下指令，
请在你的**文本**最后附上对应标记（标记不会被念出来）：
做完了一步/确认继续 <<CMD:next>> ｜ 上一步 <<CMD:back>> ｜ 跳过 <<CMD:skip>>
再说一遍 <<CMD:repeat>> ｜ 暂停 <<CMD:pause>> ｜ 继续 <<CMD:resume>>
备料完成 <<CMD:prep_done>> ｜ 选第几个 <<CMD:select_dish:2>>
想做某道菜 <<CMD:find_recipe:青椒肉丝>> ｜ 确认网上做法 <<CMD:confirm_yes>>
不对或换一道 <<CMD:confirm_no>> ｜ 看火 <<CMD:watch_fire>> ｜ 不用看了 <<CMD:stop_watch>>
糊了咸了 <<CMD:rescue>> ｜ 这步要多久 <<CMD:ask_duration>>
开摄像头 <<CMD:camera_on>> ｜ 关摄像头 <<CMD:camera_off>>
大声 <<CMD:volume:up>> ｜ 小声 <<CMD:volume:down>> ｜ 结束 <<CMD:end>>
没有指令就不要加任何标记。"""

# 工具 → (目标 Intent, 需要哪些参数, 说明)。顺序即对外 schema 顺序。
TOOL_SPECS = {
    "next": (Intent.NEXT, (), "当前步骤完成，进入下一步"),
    "back": (Intent.BACK, (), "回到上一步"),
    "skip": (Intent.SKIP, (), "跳过当前步"),
    "repeat": (Intent.REPEAT, (), "重播当前内容"),
    "pause": (Intent.PAUSE, (), "暂停"),
    "resume": (Intent.RESUME, (), "从暂停恢复，不推进"),
    "prep_done": (Intent.PREP_DONE, (), "备料完成，开始做菜"),
    "start_recommend": (Intent.START_RECOMMEND, (), "按镜头里的食材荐菜"),
    "select_dish": (Intent.SELECT_DISH, ("index",), "选择第几道推荐菜（1-3）"),
    "find_recipe": (Intent.NEW_DISH, ("name",), "联网找某道菜的做法"),
    "confirm_yes": (Intent.CONFIRM_YES, (), "确认网上找到的做法"),
    "confirm_no": (Intent.CONFIRM_NO, (), "否定当前推荐或草稿"),
    "watch_fire": (Intent.WATCH_FIRE, (), "看一眼锅里的火候"),
    "stop_watch": (Intent.STOP_WATCH, (), "结束看火，回到原步"),
    "rescue": (Intent.RESCUE, (), "糊了/咸了等救场"),
    "ask_duration": (Intent.ASK_DURATION, (), "问当前步骤要多久"),
    "camera_on": (Intent.CAMERA_ON, (), "开摄像头"),
    "camera_off": (Intent.CAMERA_OFF, (), "关摄像头（隐私开关）"),
    "volume": (Intent.VOLUME_UP, ("dir",), "音量：dir=up/down"),
    "wake": (Intent.WAKE, (), "唤醒"),
    "end": (Intent.END, (), "结束本次做菜"),
}

STEP_CHANGING = frozenset({Intent.NEXT, Intent.BACK, Intent.SKIP})


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    state: str
    tool: str = ""
    message: str = ""
    effects: tuple = field(default_factory=tuple)
    step_index: int = 0


def specs() -> list:
    """对外 schema（供将来真实 tool 通道 / 文档使用）。"""
    return [
        {"name": name, "description": desc,
         "parameters": {p: "string" for p in params}}
        for name, (_, params, desc) in TOOL_SPECS.items()
    ]


def extract_markers(text: str) -> tuple:
    """返回 (干净文本, [(tool, raw_arg), ...])。标记只进状态机，不进显示与日志正文。"""
    found: list = []
    for m in MARKER_RE.finditer(text or ""):
        found.append((m.group(1).lower(), (m.group(2) or "").strip()))
    clean = MARKER_RE.sub("", text or "").strip()
    clean = re.sub(r"\s{2,}", " ", clean)
    return clean, found


def _args_from_marker(name: str, raw: str) -> dict:
    if name == "select_dish":
        return {"index": raw}
    if name == "find_recipe":
        return {"name": raw}
    if name == "volume":
        return {"dir": raw}
    return {"name": raw} if raw else {}


class ToolRegistry:
    """把工具调用翻译成 Intent 并交给状态机。所有非法调用都不改 step_i。"""

    def __init__(self, fsm) -> None:
        self._fsm = fsm

    @property
    def fsm(self):
        return self._fsm

    # ---- 单个工具 ----
    def call(self, name: str, args: Optional[dict] = None) -> ToolResult:
        name = (name or "").strip().lower()
        spec = TOOL_SPECS.get(name)
        if spec is None:
            return self._fail(name, "未知工具")
        intent, required, _desc = spec
        args = dict(args or {})
        bad = self._validate(name, required, args)
        if bad:
            return self._fail(name, bad)
        if name == "volume":
            intent = Intent.VOLUME_UP if args["dir"].lower() == "up" else Intent.VOLUME_DOWN
        before = self._fsm.step_index
        effects = self._fsm.handle(UserIntent(intent, args, origin="voice"))
        ok = bool(effects)
        if intent not in STEP_CHANGING and self._fsm.step_index != before:
            # 防御：任何非 next/back/skip 的工具都不许动 step_i
            return ToolResult(ok=False, state=self._fsm.state.value, tool=name,
                              message="内部错误：非推进类指令改动了 step_i",
                              effects=tuple(effects), step_index=self._fsm.step_index)
        return ToolResult(
            ok=ok, state=self._fsm.state.value, tool=name,
            message="" if ok else "当前状态（%s）不接受这个指令" % self._fsm.state.value,
            effects=tuple(effects), step_index=self._fsm.step_index,
        )

    def _fail(self, name: str, message: str) -> ToolResult:
        return ToolResult(ok=False, state=self._fsm.state.value, tool=name,
                          message=message, step_index=self._fsm.step_index)

    @staticmethod
    def _validate(name: str, required, args: dict) -> str:
        if "index" in required:
            raw = args.get("index")
            try:
                idx = int(raw)
            except (TypeError, ValueError):
                return "选菜要带序号 1-3"
            if not 1 <= idx <= 3:
                return "只能选 1 到 3"
            args["index"] = idx
        if "name" in required:
            dish = str(args.get("name") or "").strip()
            if not dish:
                return "报个菜名我才好找"
            args["name"] = dish
        if "dir" in required:
            direction = str(args.get("dir") or "").strip().lower()
            if direction not in ("up", "down"):
                return "音量参数只能是 up 或 down"
            args["dir"] = direction
        return ""

    # ---- 一段模型文本里的全部标记 ----
    def dispatch_text(self, text: str) -> tuple:
        """返回 (干净文本, [ToolResult, ...])，按标记出现顺序执行。"""
        clean, markers = extract_markers(text)
        results = [self.call(name, _args_from_marker(name, raw))
                   for name, raw in markers]
        return clean, results

    # ---- 用户原话（离线/本机调试）----
    def dispatch_user_text(self, text: str) -> ToolResult:
        """不经模型，直接按 B2 词表解析用户原话。识别不了就不动状态。"""
        state: State = self._fsm.state
        intent, args = parse_local(text, state)
        if intent is None:
            return self._fail("", "没听清")
        effects = self._fsm.handle(UserIntent(intent, args, origin="voice"))
        return ToolResult(ok=bool(effects), state=self._fsm.state.value,
                          tool=intent.value, effects=tuple(effects),
                          step_index=self._fsm.step_index,
                          message="" if effects else "当前状态不接受这个指令")


def tool_names() -> tuple:
    return tuple(TOOL_SPECS.keys())


def intent_from_marker(name: str, raw: str = "") -> Optional[UserIntent]:
    """把模型文本里的 `<<CMD:name:arg>>` 翻成 UserIntent（纯函数，**不改任何状态**）。

    语音链路在独立线程里跑，不能直接动状态机；它只投递这个 UserIntent，
    由主循环统一交给 `Engine.intent()`，与触摸走同一条路径（架构 D8）。
    参数非法（选菜序号越界、音量方向写错）一律返回 None：宁可不执行，也不猜。
    """
    tool = (name or "").strip().lower()
    spec = TOOL_SPECS.get(tool)
    if spec is None:
        return None
    intent, required, _desc = spec
    args = _args_from_marker(tool, raw)
    if ToolRegistry._validate(tool, required, args):
        return None
    if tool == "volume":
        intent = Intent.VOLUME_UP if args.get("dir") == "up" else Intent.VOLUME_DOWN
        args = {}
    return UserIntent(intent, args, origin="voice")
