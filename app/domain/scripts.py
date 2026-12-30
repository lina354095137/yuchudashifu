#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 话术模板库（B2）。

来源：PRD §3.11 话术脚本库（模板级）+ §3.7 人设 + §6.2 免责口径。
人设硬约束：短句、动词开头、一次只说一件事、单条 ≤ 3 句、不卖萌不堆形容词。

本模块只做「模板 → 文本」，不产生状态变更；任何 TTS 只能照读，不得改写。
"""
from __future__ import annotations

from typing import Optional


class Scripts:
    """话术模板集合。{xxx} 为占位符。"""

    # ---- §3.11.1 开场与唤醒 ----
    WAKE_ACK = "在。"
    FIRST_BOOT = "我是做饭搭子，给意见不担责。我不负责安全监护，离开厨房前请关火。"
    SESSION_START = "想做点什么？把菜摆到镜头前，或者直接报个菜名。"
    IDLE_PROMPT = "你是想开始做饭吗？"

    # ---- §3.11.2 荐菜 ----
    RECOMMEND_ONE = "你有{ingredients}，可以做{name}{duration}。要不要试试？"
    RECOMMEND_MANY = "能做{count}道：{items}。说数字就行。"
    RECOMMEND_PARTIAL = "没有{missing}的话，用{substitute}也行，味道会偏{flavor}。"
    RECOMMEND_NONE = "这几样我拿手的菜里做不了。要不你换个菜名，我上网给你找找？"
    RECOMMEND_BLURRY = "把菜往镜头前放一点，光线有点暗。"

    # ---- §3.11.3 备料 ----
    PREP_START = "先备料。{ingredients}。备好了说一声「好了」。"
    PREP_UNIT_ANSWER = "{explanation}。差不多就行，不用太精确。"
    PREP_DONE = "好，开始做。"

    # ---- §3.11.4 分步播报 ----
    STEP = "第{idx}步，{instruction}。{fire}做完说「好了」。"
    STEP_TIMED = "第{idx}步，{instruction}。{fire}大概{duration}。我帮你计时。"
    TIMER_FIRED = "{duration}到了，{cue}"
    STEP_BACK = "回到第{idx}步，{instruction}。"
    STEP_REPEAT = "再说一遍：第{idx}步，{instruction}。"
    STEP_SKIP = "这步先跳过，直接到第{idx}步。"
    STEP_LAST_DONE = "做好了吗？说「好了」我就给你收尾。"

    # ---- §3.11.5 看火 ----
    FIRE_HIGH = "看起来火有点大，往小拧一点。"
    FIRE_BURNING = "边上好像开始冒烟了，先翻一下。"
    FIRE_UNSURE = "我看不太准，你自己再确认下。"
    FIRE_CANT_SEE = "我看不到锅，把我往灶台方向挪一下，或者镜头抬高一点。"
    FIRE_STILL_CANT_SEE = "还是看不到，这个我没法判断。"
    FIRE_EXIT = "好，先不看了，回到第{idx}步。"

    # ---- §3.11.6 救场 ----
    RESCUE_FROM_STEP = "{advice}"
    RESCUE_GENERIC = "这个我没实操过，只能给个通用建议：{advice}。"
    RESCUE_HOPELESS = "这道救不回来了，重点是锅先离火。下次{prevention}。"
    RESCUE_ASK_LOOK = "要我帮你看一眼吗？"

    # ---- §3.11.7 收尾、离线与免责 ----
    DONE = "做好了，装盘吧。离开厨房前记得关火。"
    OFFLINE = "现在没网，我只能按缓存菜谱念步骤。等网好了我再告诉你。"
    ONLINE_BACK = "网好了，看火和找菜又能用了。"
    RAW_FOOD_QUESTION = "这个我看不准，肉类切开看断面，或者用筷子戳一下确认，安全第一。"

    # ---- F7 联网找做法 ----
    WEB_FOUND = "我找到的做法是{points}，大概{count}步，可以吗？"
    WEB_SOURCE_NOTE = "这是网上找的做法，我没亲手做过。"
    WEB_FAILED = "网上没找到能用的做法，我不编。要不换一道我会的菜？"
    WEB_OFFLINE = "现在没网，找不了做法。要不从我会的菜里挑一个？"

    # ---- 指令与兜底 ----
    NOT_UNDERSTOOD_1 = "没听清，再说一遍。"
    NOT_UNDERSTOOD_2 = "没听清。你可以说「{opt1}」，或者说「{opt2}」。"
    PAUSED = "好，先停一下。说「继续」就接着来。"
    RESUMED = "接着来。第{idx}步，{instruction}。"
    SESSION_END = "行，那就到这儿。"
    NOT_IN_COOKING = "现在还没开始做菜。"
    NO_DURATION = "这步没写时长，我不瞎猜。"
    # ---- A2 首次开机免责 ----
    DISCLAIMER_ACK = "好，开始用。"
    DISCLAIMER_REMIND = "先点「知道了，开始用」，或者对我说「知道了」。"
    # ---- A8 错误状态 ----
    DATA_ERROR = "{reason}，你的进度还停在第{idx}步。"

    @staticmethod
    def fill(template: str, **kwargs) -> str:
        """安全填充：缺字段时保留原占位符而不是抛异常（板端不能因话术崩）。"""
        out = template
        for k, v in kwargs.items():
            out = out.replace("{%s}" % k, str(v))
        return out


def fmt_duration(seconds: Optional[int]) -> str:
    """秒 → 口语时长。None/0 返回空串（不承诺时长，PRD A3）。"""
    if not seconds:
        return ""
    if seconds < 60:
        return "%d秒" % seconds
    m, s = divmod(seconds, 60)
    if s == 0:
        return "%d分钟" % m
    return "%d分%d秒" % (m, s)


def trim_period(text: Optional[str]) -> str:
    """去掉句尾标点，避免拼进话术模板后出现「。。」。只动标点，不动内容。"""
    t = (text or "").strip()
    while t and t[-1] in "。．.；;，,":
        t = t[:-1].rstrip()
    return t


def format_step_line(step, total: int) -> str:
    """单步播报（有时长才说时长，PRD A3）。"""
    fire = ("%s。" % step.fire_hint) if step.fire_hint else ""
    if step.duration_sec:
        return Scripts.fill(
            Scripts.STEP_TIMED,
            idx=step.idx, instruction=trim_period(step.instruction), fire=fire,
            duration=fmt_duration(step.duration_sec),
        )
    return Scripts.fill(
        Scripts.STEP, idx=step.idx, instruction=trim_period(step.instruction), fire=fire)


def format_recommendation(rec) -> str:
    """荐菜话术：只用推荐结果里已有的事实，不额外承诺。"""
    duration = ("，大概%d分钟" % rec.recipe.time_min) if rec.recipe.time_min else ""
    if getattr(rec, "kind", "") == "signature":
        return "%s是我的招牌%s。要不要试试？" % (rec.recipe.name, duration)
    if not rec.matched:      # 主料都得靠替代时，不硬说「你有…」
        return "按你现有的菜，可以做%s%s。要不要试试？" % (rec.recipe.name, duration)
    return Scripts.fill(
        Scripts.RECOMMEND_ONE,
        ingredients="、".join(rec.matched),
        name=rec.recipe.name,
        duration=duration,
    )
