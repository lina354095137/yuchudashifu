#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 指令词表与歧义消解（B2）。

依据 PRD §3.10：
- §3.10.1 指令表（主词 + 同义词 + 可用状态）；
- §3.10.2 「好了」歧义按**状态**消解，不靠猜；
- §3.10.3 误识别兜底（未识别不改变状态）。

用途：架构 §6.2 明确 parse_intent 只用于**离线模式与日志复盘**；主链路走
o 的 tool call。因此本模块保持纯函数、无副作用，方便单测与离线复用。
"""
from __future__ import annotations

import re
from typing import Optional

from ..events import Intent, State

# ---- 词表：(Intent, 同义词列表)。匹配按「长词优先」避免「好了」被「好」抢先 ----
TABLE = [
    (Intent.WAKE, ["大师傅", "小厨"]),
    (Intent.ACK_DISCLAIMER, ["知道了开始用", "知道了", "开始用", "明白了"]),
    (Intent.START_RECOMMEND, ["今天吃什么", "帮我推荐个菜", "推荐个菜", "看看能做什么", "吃什么好", "再看看", "再看一次", "重看一次", "重新看", "重新识别"]),
    (Intent.CONFIRM_NO, ["不行", "换一道", "不要这个", "重新找", "不用了", "算了"]),
    (Intent.CANCEL, ["取消", "取消吧", "回去荐菜", "不找了", "不跳了"]),
    (Intent.CONFIRM_YES, ["可以", "行", "就这个做法", "确认", "开始吧", "试试"]),
    (Intent.STOP_WATCH, ["好了不用看了", "不用看了", "别看了", "看完了", "不看了"]),
    (Intent.WATCH_FIRE, ["帮我看下火", "看下火", "火是不是太大", "火大不大", "看火",
                         "再帮我看一眼"]),
    (Intent.RESCUE, ["糊了", "咸了", "太咸", "水放多了", "粘锅了", "焦了"]),
    (Intent.ASK_DURATION, ["这步要多久", "还要多久", "几分钟", "要多久"]),
    (Intent.REPEAT, ["再说一遍", "没听清", "重复", "再说一次"]),
    (Intent.SKIP, ["跳过这步", "这步不用", "略过", "跳过", "确定跳过"]),
    (Intent.BACK, ["上一步", "回去", "刚才那步", "前一步"]),
    (Intent.PAUSE, ["等下", "停一下", "等会儿", "稍等", "等一下"]),
    (Intent.RESUME, ["继续", "接着来", "接着做", "再等一会儿", "再等会儿", "再等等"]),
    (Intent.CAMERA_OFF, ["关摄像头", "关掉镜头", "别看了", "关镜头"]),
    (Intent.CAMERA_ON, ["开摄像头", "打开镜头", "开镜头"]),
    (Intent.VOLUME_UP, ["大声点", "声音大一点", "听不清", "大点声"]),
    (Intent.VOLUME_DOWN, ["小声点", "声音小一点", "小点声"]),
    (Intent.END, ["结束", "不做了", "退出", "关掉", "回待机"]),
    (Intent.PREP_DONE, ["备好了", "齐了", "弄完了"]),
    (Intent.NEXT, ["下一步", "可以了", "做完了"]),
]

# 「好了」是歧义词：本体不绑定单一 Intent，按状态消解
AMBIGUOUS_WORD = "好了"

# 数字选菜
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
           "1": 1, "2": 2, "3": 3, "4": 4, "5": 5}
_SELECT_PAT = re.compile(r"(?:就|要|选)?第?\s*([一二三四五1-5])\s*(?:个|道)?")
_NEW_DISH_PAT = re.compile(
    r"(?:我想做|教我做|做个|做|想做|要做)\s*([^\s，。！？,.!?]{1,10})")


def _norm(text: str) -> str:
    """归一化：去首尾空白、全角标点转半角、合并空白。"""
    t = (text or "").strip()
    t = t.replace("？", "?").replace("！", "!").replace("，", ",").replace("。", ".")
    t = re.sub(r"\s+", "", t)
    return t


def is_ambiguous_yes(text: str) -> bool:
    """是否为歧义肯定词「好了」（含「好」「行」单字极短形式）。"""
    t = _norm(text)
    return t in (AMBIGUOUS_WORD, "好", "行")


def resolve_yes(state: State) -> Optional[Intent]:
    """PRD §3.10.2：「好了」在各状态下的唯一语义。"""
    if state == State.PREP:
        return Intent.PREP_DONE
    if state == State.COOKING:
        return Intent.NEXT
    if state == State.PAUSED:
        return Intent.RESUME          # 恢复，不推进
    if state == State.WATCH_FIRE:
        return Intent.STOP_WATCH
    if state == State.RESCUE:
        return Intent.NEXT            # 返回陪做
    if state in (State.SOURCING, State.CONFIRM):
        return Intent.CONFIRM_YES
    if state == State.IDLE:
        return None                   # 不响应，改为重问
    if state == State.DONE:
        return None
    return None


def parse_intent(text: str, state: State) -> Optional[Intent]:
    """文本 → Intent。无法识别返回 None（**绝不猜**，状态保持不变）。

    顺序：先按长词匹配明确指令，再处理「好了」歧义，最后尝试「我想做 X」。
    """
    t = _norm(text)
    if not t:
        return None

    # 0) 状态相关的同词消解：看火页里「再看一次」= 重跑看火；荐菜页里才是重新识别
    if state == State.WATCH_FIRE and ("再看一次" in t or "再帮我看一眼" in t):
        return Intent.WATCH_FIRE

    # 1) 明确指令：按同义词长度降序，避免短词吃掉长词
    best = None
    best_len = 0
    for intent, words in TABLE:
        for w in words:
            if w in t and len(w) > best_len:
                best, best_len = intent, len(w)
    if best is not None and best_len >= 2:
        # 「看下火」既是 WATCH_FIRE 也含在 STOP_WATCH 里：长词优先已处理
        return best

    # 2) 「好了」歧义
    if is_ambiguous_yes(t):
        resolved = resolve_yes(state)
        if resolved is None and state == State.IDLE:
            # PRD §3.10.2：IDLE 说「好了」不执行任何动作，只让 FSM 重问一句。
            # 用 NEXT 承载这次「无效肯定」——FSM 在 IDLE 收到 NEXT 只播重问。
            return Intent.NEXT
        return resolved

    # 3) 报菜名
    m = _NEW_DISH_PAT.search(t)
    if m:
        return Intent.NEW_DISH

    # 4) 文档只给 1 字指令（"好""行"）已在上面处理；其余不猜
    return None


def parse_args(text: str, intent: Intent) -> dict:
    """提取意图参数（当前只有选菜序号与菜名）。"""
    t = _norm(text)
    if intent == Intent.SELECT_DISH:
        m = _SELECT_PAT.search(t)
        if m:
            return {"index": _CN_NUM.get(m.group(1))}
        return {}
    if intent == Intent.NEW_DISH:
        m = _NEW_DISH_PAT.search(t)
        if m:
            return {"name": m.group(1)}
        return {}
    return {}


def parse(text: str, state: State):
    """一步到位：返回 (Intent|None, args)。选菜意图在这里补齐序号。"""
    t = _norm(text)
    if not t:
        return None, {}
    # 选菜：仅 RECOMMEND 状态识别数字
    if state == State.RECOMMEND:
        m = _SELECT_PAT.fullmatch(t) or _SELECT_PAT.match(t)
        if m and _CN_NUM.get(m.group(1)):
            return Intent.SELECT_DISH, {"index": _CN_NUM[m.group(1)]}
    intent = parse_intent(text, state)
    if intent is None:
        return None, {}
    return intent, parse_args(text, intent)
