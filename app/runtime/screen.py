#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 屏幕渲染（B4 / UI 升级第 1 批：纯视觉改版）。

分两层，互不污染：
1. **页面模型层**（纯 Python，无第三方依赖）：把 FSM 的 `show(page, **data)` 翻译成
   `PageModel`（分区名 / 标题 / 正文 / 进度 / 按钮 / 角标 / 告警通道）。按钮自带 Intent，
   触摸与语音映射到同一套意图（架构 D8）。本层可在任何机器上单测。
2. **渲染层**：dev profile 用 Pillow 输出 PNG，便于本机验收与截图留档；
   device profile 的真屏输出走 `display_device`，接口不变。

视觉依据 `设计说明-评审稿.md`（B 紫曜·专业 / 无图版，2026-12-29）：
- 640×480，左右安全边距 20，顶栏 40，底部按钮高 62；
- 配色语义：紫罗兰只给当前主操作，绿=可用，琥珀=需注意，红=不可用/出错；
- 整页无菜品图片、无骨架屏、无虚假进度条；图标用板载 FontAwesome5 字体；
- 字重：Regular(400) + Bold(600/700) 两套思源黑体（data/fonts 下随包上板）；
- 摄像头关 / 离线 / 到点角标常驻顶栏，任何页面不被覆盖。

注意（真机实测 2026-12-29）：板端绘制中文文本约 6–10ms/次，整页渲染约 140–190ms。
因此本层只做静态整页；倒计时/转圈等动态刷新应尽量走缓存底图局部重画（后续批次）。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, Optional

from ..domain.scripts import Scripts, trim_period
from ..events import Intent

W, H = 640, 480
PAD_X = 20
PAD_BOTTOM = 18
STATUS_H = 40
TOPBAR_H = 40
DISCLAIMER = "给意见不担责；我不做安全监护，离开厨房前请关火。"

# ---- 颜色 token（B 紫曜·专业，见设计说明 §3.1）----
BG = (0x1D, 0x15, 0x33)            # bg/base 石墨紫
PANEL = (0x24, 0x1B, 0x3E)         # bg/panel 卡片
RAISED = (0x3A, 0x2C, 0x5E)        # bg/raised 大按钮/悬浮
TINT = (0xED, 0xE7, 0xF8)          # bg/tint 浅薰衣草
TEXT_HI = (0xF7, 0xF4, 0xFF)       # text/hi
TEXT_MID = (0xC4, 0xB8, 0xE4)      # text/mid
TEXT_LOW = (0x9A, 0x8C, 0xB8)      # text/low
PRIMARY = (0xA9, 0x8B, 0xF0)       # primary 主操作
PRIMARY_LINE = (0x8B, 0x72, 0xC8)  # 选中卡片描边
LAVENDER = (0xD9, 0xC9, 0xFF)      # 步骤序号、计时、强调数字
OK = (0x7F, 0xD1, 0xA8)            # 可用/已缓存/在线
WARN = (0xFF, 0xC4, 0x6B)          # 警示/未实测/关火提醒
DANGER = (0xFF, 0x8E, 0x8E)        # 错误/不可用/离线
STROKE = (0x4A, 0x3A, 0x70)        # 常规描边
INK = (0x1C, 0x10, 0x36)           # 主按钮深色字

# 语义化浅底（由设计稿取色）
WARN_SURFACE = (0x3A, 0x2A, 0x12)
OK_SURFACE = (0x16, 0x30, 0x1F)
DANGER_SURFACE = (0x3A, 0x17, 0x1C)
NOTICE_SURFACE = (0x1B, 0x24, 0x40)
CARD_BG = (0x2B, 0x20, 0x49)          # 引导卡浅一档底色（B4 双卡）
STEP_BG = (0x4A, 0x3A, 0x7A)          # B5 序号圆底

# 兼容旧常量名（测试与外部引用）
BG_GLOW = PRIMARY
BG_MID = PANEL
BG_DEEP = BG
SURFACE = PANEL
SURFACE_2 = RAISED
TEXT_1 = TEXT_HI
TEXT_2 = TEXT_MID
TEXT_3 = TEXT_LOW
BRAND = PRIMARY
BRAND_INK = LAVENDER
BTN_FROM = PRIMARY
BTN_TO = PRIMARY
BTN_INK = INK
ALERT = DANGER
ALERT_INK = WARN
ALERT_SURFACE = WARN_SURFACE
ALERT_LINE = WARN
OK_SURFACE_ALIAS = OK_SURFACE
NOTICE_INK = TEXT_MID
BORDER = STROKE

ALERT_TIMER = "timer"      # 到点：红色通道
ALERT_SAFETY = "safety"    # 关火：琥珀告警通道
ALERT_NOTICE = "notice"    # 断网/降级：冷调，不进红色通道
ALERT_ERROR = "error"      # 数据/步骤走不通：红色错误通道


class ScreenError(RuntimeError):
    """屏幕不可用（字体缺失、无渲染后端）。"""


# --------------------------------------------------------------------------
# 页面模型（纯数据）
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Button:
    label: str
    intent: Intent
    args: dict = field(default_factory=dict)
    primary: bool = False
    rect: tuple = (0, 0, 0, 0)   # (x, y, w, h)，由 layout 填写
    style: str = ""              # ""=按 primary 推断 | mini | card


@dataclass(frozen=True)
class PageModel:
    page: str
    title: str
    lines: tuple = ()
    buttons: tuple = ()
    chips: tuple = ()            # 顶栏整词角标，如 ("摄像头 关", "网络断开")
    progress: tuple = (0, 0)     # (当前步, 总步数)，0 表示不显示
    timer_sec: Optional[int] = None
    alert: Optional[str] = None
    footer: str = DISCLAIMER
    text_size: str = "body"      # body | step | display
    preview: Optional[bytes] = None   # 保留字段：新版无图界面不渲染
    # ---- 新版视觉字段 ----
    section: str = ""            # 顶栏左侧分区名（idle 显示品牌）
    headline: str = ""           # 页面主标题 / 步骤大字
    subtitle: str = ""           # 主标题下的一行说明
    badges: tuple = ()           # ((text, tone), ...) tone: ok|warn|danger|muted|info
    cards: tuple = ()            # (dict(label, value, sub, tone), ...)
    rows: tuple = ()             # 备料行 (dict(name, amount), ...)
    points: tuple = ()           # A2 免责要点 ((tone, title, sub), ...)
    guides: tuple = ()           # B5 看不清三步引导 ((title, sub), ...)
    notice: str = ""             # 整宽提示卡（带图标）
    notice_sub: str = ""         # 提示卡第二行（如识别中「已经看到」）
    status: str = ""             # 整宽绿色状态条（如网络恢复后未中断提示）
    hint: str = ""               # 按钮上方语音提示行
    banner: str = ""             # 顶部琥珀提示条
    danger_banner: str = ""      # 顶部红色提示条（C4 断网不可用）
    muted_note: str = ""         # 弱化整宽说明条（D7 安全说明）
    icon: str = ""               # 居中页面的大图标名
    battery_pct: Optional[int] = None

    def button_intents(self) -> tuple:
        return tuple(b.intent for b in self.buttons)


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _raw_items(data: dict) -> list:
    raw = data.get("items") or []
    out = []
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            reason = str(item.get("reason") or "")
            brief = reason.split("，可以做")[0].strip()
            out.append({
                "idx": item.get("idx") or i + 1,
                "name": str(item.get("name") or ""),
                "brief": _clip(brief, 24),
                "kind": str(item.get("kind") or ""),
                "tested": item.get("tested"),
            })
        else:
            out.append({"idx": i + 1, "name": str(item), "brief": "",
                        "kind": "", "tested": None})
    return out


def _items(data: dict) -> list:
    return [(it["idx"], it["name"], it["brief"]) for it in _raw_items(data)]


WATCH_STATUS = "摄像头已打开 · 你说「不用看了」我就关"


def _step_total(d: dict) -> tuple:
    """取 (step, total)；数据脏就按 0 处理（不崩、不编）。"""
    try:
        return int(d.get("step") or 0), int(d.get("total") or 0)
    except (TypeError, ValueError):
        return 0, 0


def _parse_ingredient(text: str) -> tuple:
    """把「番茄 2个」拆成 (食材名, 用量)。"""
    raw = (text or "").strip()
    if not raw:
        return ("", "")
    parts = raw.split(None, 1)
    if len(parts) == 1:
        return (parts[0], "")
    return (parts[0], parts[1])


def build_page(page: str, data: Optional[dict] = None, *,
               camera_off: bool = False, offline: bool = False,
               timer_sec: Optional[int] = None,
               preview: Optional[bytes] = None,
               voice_off: bool = False,
               battery_pct: Optional[int] = None) -> PageModel:
    """把 show(page, **data) 翻译成页面模型。未知页给通用兜底页，绝不抛异常。"""
    d = dict(data or {})
    chips: list = []
    if camera_off:
        chips.append("摄像头 关")
    if page in ("watch_fire", "watch_result", "watch_blind", "watch_unclear") \
            and not camera_off:
        chips.append("摄像头 开")
    if voice_off:
        chips.append("语音未开")
    if offline:
        chips.append("网络断开")
    base = dict(chips=tuple(chips), timer_sec=timer_sec, preview=preview,
                battery_pct=battery_pct)

    if page == "disclaimer":
        # A2 首次开机免责：一次性讲清「给意见不担责」
        return PageModel(
            page=page, title="首次开机", section="首次开机",
            headline="先说清楚我能做什么",
            points=(
                ("ok", "给你做饭建议", "一步步陪你做，你确认了才往下走"),
                ("ok", "看火要你开口", "你说“帮我看下火”我才看，不全程盯着"),
                ("warn", "不负责安全监护", "不判断生熟，也不会自动控火"),
                ("warn", "离开厨房前", "请自己关火，这句我说几遍都不多"),
            ),
            hint="说「知道了」继续",
            buttons=(Button("知道了，开始用", Intent.ACK_DISCLAIMER, primary=True),),
            **base)
    if page == "idle":
        return PageModel(
            page=page, title="今天吃什么", section="御厨大师傅",
            headline="今天吃什么",
            subtitle="把菜摆到镜头前，或直接报个菜名",
            lines=("把菜摆到镜头前，或者直接报个菜名。",),
            buttons=(Button("开始荐菜", Intent.START_RECOMMEND, primary=True),),
            **base)
    if page == "recommend":
        raw = _raw_items(d)
        if not raw:
            seen = [str(x) for x in (d.get("ingredients") or []) if str(x).strip()]
            try:
                attempt = max(1, int(d.get("attempt") or 1))
            except (TypeError, ValueError):
                attempt = 1
            return PageModel(
                page=page, title="正在看你摆的菜", section="荐菜",
                headline="正在看你摆的菜",
                subtitle="镜头只在这一刻打开，识别完就关。",
                lines=("把菜往镜头前放一点，我先看一眼。",),
                notice="第 %d 次识别中，通常几秒钟" % attempt,
                notice_sub=("已经看到：" + "、".join(seen)) if seen else "",
                hint="不用一直举着，放稳就行 · 说「取消」可退出",
                icon="circle_notch",
                buttons=(Button("取消", Intent.CANCEL),),
                **base)
        ingredients = [str(x) for x in (d.get("ingredients") or []) if str(x).strip()]
        cards = tuple({
            "idx": it["idx"], "name": it["name"], "brief": it["brief"],
            "kind": it["kind"], "tested": it["tested"],
        } for it in raw[:3])
        lines = tuple("· %s%s" % (c["name"], ("　" + c["brief"]) if c["brief"] else "")
                      for c in cards)
        buttons = [Button("第%d个" % c["idx"], Intent.SELECT_DISH,
                          {"index": c["idx"]}, style="card")
                   for c in cards]
        buttons.append(Button("重看一次", Intent.START_RECOMMEND, primary=True))
        subtitle = ("镜头看到：" + "、".join(ingredients)) if ingredients \
            else "点一道卡片，也可以说「第一个」"
        return PageModel(
            page=page, title="今天吃什么", section="荐菜",
            headline="今天吃什么", subtitle=_clip(subtitle, 22),
            lines=lines, cards=cards, hint="说「第一个」或点卡片",
            buttons=tuple(buttons), **base)
    if page == "recommend_none":
        # B4 无匹配：如实说做不了，给两条真实出路
        return PageModel(
            page=page, title="这几样做不了", section="荐菜",
            headline="这几样做不了",
            subtitle="我拿手的菜里，没有只用这几样的。",
            cards=(
                {"label": "换个做法", "title": "报个菜名，我上网找",
                 "sub": "找到后先给你确认", "tone": "option"},
                {"label": "再摆点菜", "title": "加一两样再试",
                 "sub": "我重新看一遍", "tone": "option"},
            ),
            hint="说「教我做青椒肉丝」直接报菜名 · 说「再看看」重新识别",
            icon="search",
            buttons=(Button("再看看", Intent.START_RECOMMEND),
                     Button("报个菜名", Intent.NEW_DISH, primary=True)),
            **base)
    if page == "recommend_blurry":
        # B5 看不清：给可执行调整（机位/光线/重拍），不只是报错
        return PageModel(
            page=page, title="看不太清", section="荐菜",
            headline="看不太清",
            subtitle=Scripts.RECOMMEND_BLURRY,
            guides=(
                ("摆到镜头正前方", "距离 20–30 厘米，别贴太近"),
                ("开一下厨房灯", "油烟机灯也行，别背光"),
                ("说「再看一次」", "我重新识别一遍"),
            ),
            hint="说「再看一次」重拍 · 说「不看了」回待机",
            buttons=(Button("回待机", Intent.STOP_WATCH),
                     Button("再看一次", Intent.START_RECOMMEND, primary=True)),
            **base)
    if page == "prep":
        ingredients = [str(x) for x in (d.get("ingredients") or [])]
        prep = [str(x) for x in (d.get("prep_steps") or [])]
        rows = tuple({"name": _parse_ingredient(x)[0], "amount": _parse_ingredient(x)[1]}
                     for x in ingredients) or ({"name": "按我说的把料备齐。", "amount": ""},)
        lines = tuple(ingredients) or ("按我说的把料备齐。",)
        footer = ("再处理：" + "；".join(prep)) if prep else DISCLAIMER
        return PageModel(
            page=page, title="备料 · %s" % (d.get("name") or ""), section="备料",
            headline=str(d.get("name") or "备料"),
            subtitle="先备料，用量差不多就行",
            lines=lines, rows=rows,
            hint="备好了说一声，我就开始做菜",
            buttons=(Button("备好了，开始做", Intent.PREP_DONE, primary=True),),
            footer=footer, **base)
    if page == "cooking":
        step = int(d.get("step") or 0)
        total = int(d.get("total") or 0)
        text = str(d.get("text") or "")
        meta: list = []
        if d.get("governor"):
            meta.append("火：%s" % d["governor"])
        if d.get("done_cue"):
            meta.append("看到%s就行" % d["done_cue"])
        meta.append("离开厨房前请关火。")
        if d.get("done_cue"):
            footer = "看到%s就行" % d["done_cue"]
        elif d.get("governor"):
            footer = "火候：%s" % d["governor"]
        else:
            footer = DISCLAIMER
        if d.get("timer_alert"):
            chips.insert(0, "到点")
        badges: list = []
        if d.get("governor"):
            badges.append((str(d["governor"]), "warn"))
        if timer_sec is not None or d.get("duration"):
            badges.append(("有计时", "ok"))
        elif total:
            badges.append(("这步没找到时长", "muted"))
        cards: tuple = ()
        notice = ""
        cue = str(d.get("done_cue") or "")
        if timer_sec is not None:
            cards = (
                {"label": "时间到了" if d.get("timer_alert") else "这一步剩余",
                 "value": "%d:%02d" % divmod(max(0, int(timer_sec)), 60),
                 "sub": "到点我会提醒你",
                 "tone": "danger" if d.get("timer_alert") else "lavender"},
            )
            if cue:
                cards = cards + ({"label": "做到什么样算好", "value": cue,
                                  "sub": "", "tone": "cue"},)
        elif cue:
            notice = "这一步没有可靠时长，我不给你计时，看到%s就行" % cue
        else:
            notice = "这一步没有可靠时长，我不给你计时"
        buttons = (
            Button("这步做好了", Intent.NEXT, primary=True),
            Button("上一步", Intent.BACK),
            Button("等下", Intent.PAUSE, style="mini"),
            Button("跳过", Intent.SKIP, style="mini"),
            Button("帮我看火", Intent.WATCH_FIRE, style="mini"),
        )
        sec = ("%d / %d 步" % (step, total)) if total else "做菜"
        base["chips"] = tuple(chips)
        return PageModel(
            page=page, title="第%d步 / 共%d步" % (step, total) if total else "做菜",
            section=sec, headline=text, subtitle=str(d.get("name") or ""),
            badges=tuple(badges), cards=cards, notice=notice,
            lines=(text,), buttons=buttons, progress=(step, total),
            alert=(ALERT_TIMER if d.get("timer_alert") else None),
            text_size="step",
            footer=footer, **base)
    if page == "paused":
        return PageModel(
            page=page, title="先停一下", section="暂停",
            headline="已暂停", subtitle="说「继续」就接着来。",
            lines=("火先看着，说「继续」就接着来。",),
            notice="锅还热着：记得先关火或转小火",
            hint="说「继续」回到刚才那一步",
            icon="pause",
            buttons=(Button("继续做菜", Intent.RESUME, primary=True),
                     Button("结束，不做了", Intent.END)),
            **base)
    if page == "done":
        name = str(d.get("name") or "")
        return PageModel(
            page=page, title="做好了", section="做好了",
            headline=("%s做好了" % name) if name else "做好了",
            subtitle="装盘就能吃了",
            lines=("装盘吧。离开厨房前记得关火。",),
            banner="记得关火",
            notice="锅和灶台还热，别让小孩靠近。",
            hint="说「再来一道」或「结束」",
            icon="check",
            buttons=(Button("再来一道", Intent.START_RECOMMEND),
                     Button("关火，结束", Intent.END, primary=True)),
            alert=ALERT_SAFETY, text_size="display", **base)
    if page == "skip_confirm":
        # D6 跳过确认：把后果说清，安全由用户把握；不默认跳过
        try:
            step = int(d.get("step") or 0)
            total = int(d.get("total") or 0)
            next_step = int(d.get("next_step") or 0)
        except (TypeError, ValueError):
            step = total = next_step = 0
        text = trim_period(str(d.get("text") or ""))
        section = ("%d / %d 步" % (step, total)) if total else "跳过确认"
        # 步骤原文可能很长：先限长，保证「会被整步跳过」这句后果不被省略号吃掉
        brief = _clip(text, 16)
        subtitle = ("第 %d 步「%s」会被整步跳过，\n之后可用「上一步」回来。"
                    % (step, brief)) if brief else \
            ("第 %d 步会被整步跳过，\n之后可用「上一步」回来。" % step)
        cards = (
            {"label": "跳过去", "tone": "muted",
             "title": ("直接到第 %d 步" % next_step) if next_step else "直接到完成页"},
            {"label": "不跳过", "tone": "ok",
             "title": "回第 %d 步继续做" % step},
        )
        return PageModel(
            page=page, title="确定跳过这一步？", section=section,
            headline="确定跳过这一步？",
            subtitle=subtitle,
            banner="跳过后食材可能没熟，安全上你自己把握",
            cards=cards,
            hint="说「确定跳过」或「不跳了」",
            buttons=(Button("不跳了", Intent.CANCEL),
                     Button("确定跳过", Intent.SKIP, primary=True)),
            alert=ALERT_SAFETY, **base)
    if page == "timer_alert":
        # D7 到点：只提醒、由用户判断，不自动推进
        try:
            step = int(d.get("step") or 0)
            total = int(d.get("total") or 0)
        except (TypeError, ValueError):
            step = total = 0
        duration = str(d.get("duration") or "时间")
        cue = str(d.get("cue") or "看看好了没")
        section = ("%d / %d 步" % (step, total)) if total else "做菜"
        return PageModel(
            page=page, title="时间到了", section=section,
            headline="时间到了",
            subtitle="第 %d 步的 %s到了" % (step, duration) if step else "计时时间到了",
            notice="现在看一下锅：%s就可以下一步，还没凝固就再等一会儿。" % cue,
            muted_note="我不会替你判断生熟，也不会自己往下走",
            hint="凝固了就告诉我 · 说「再等一会儿」继续计时",
            text_size="display", alert=ALERT_TIMER,
            buttons=(Button("再等一会儿", Intent.RESUME),
                     Button("这步做好了", Intent.NEXT, primary=True)),
            **base)
    if page == "sourcing":
        name = str(d.get("name") or "")
        return PageModel(
            page=page, title="上网找 %s 的做法" % name, section="联网找做法",
            headline=name or "联网找做法",
            subtitle="正在网上找做法",
            notice="找到的做法会先给你确认，不会直接开讲",
            hint="说「取消」回到荐菜 · 检索通常要几秒",
            icon="circle_notch",
            buttons=(Button("取消", Intent.CANCEL),),
            **base)
    if page == "sourcing_failed":
        # C3 检索失败：抽不出步骤必须如实说，给「换一道 / 回去荐菜」两条路
        return PageModel(
            page=page, title="这个没找到可用做法", section="联网找做法",
            headline="这个没找到可用做法",
            subtitle="搜到的内容抽不出步骤和火候，我不会现编一个给你。",
            cards=(
                {"label": "换个说法", "title": "再报一个菜名"},
                {"label": "或者回去", "title": "看看家里有什么菜"},
            ),
            hint="说「教我做番茄炒蛋」换一道 · 说「回去荐菜」",
            icon="search",
            buttons=(Button("回去荐菜", Intent.CANCEL),
                     Button("再报一个菜名", Intent.NEW_DISH, primary=True)),
            **base)
    if page == "offline_dish":
        # C4 断网不可用：这道联网菜做不了，只推已经缓存的本地菜
        name = str(d.get("name") or "这道菜")
        dishes = [str(x) for x in (d.get("dishes") or []) if str(x).strip()][:2]
        cards = tuple({"name": n, "sub": "本地做法 · 已缓存"} for n in dishes)
        hint = (("说「做%s」改做缓存菜 · 说「回待机」" % dishes[0]) if dishes
                else "说「回待机」")
        if dishes:
            buttons = (Button("回待机", Intent.END),
                       Button("做%s" % dishes[0], Intent.NEW_DISH,
                              {"name": dishes[0]}, primary=True))
        else:
            buttons = (Button("回待机", Intent.END, primary=True),)
        return PageModel(
            page=page, title="这道我做不了", section="联网找做法",
            headline="这道我做不了",
            subtitle="%s是联网菜，没有缓存。现在只能带你做已经缓存的本地菜。" % name,
            danger_banner="现在没网，联网找做法用不了",
            cards=cards, hint=hint,
            buttons=buttons, alert=ALERT_NOTICE, **base)
    if page == "confirm":
        points = [str(x) for x in (d.get("points") or [])]
        name = str(d.get("name") or "")
        source = str(d.get("source") or Scripts.WEB_SOURCE_NOTE)
        return PageModel(
            page=page, title="确认 · %s" % name, section="联网找做法",
            headline=name or "确认做法",
            subtitle="确认后我才开始一步步教你做",
            banner=source,
            lines=tuple("· " + p for p in points) or ("步骤我念一遍。",),
            hint="确认后才开始 · 说「好了」或点下面的按钮",
            buttons=(Button("确认开始", Intent.CONFIRM_YES, primary=True),
                     Button("不做了，换一道", Intent.CONFIRM_NO)),
            footer=source, **base)
    if page in ("watch_fire", "watch_result", "watch_blind", "watch_unclear"):
        # E1–E3 看火三态：顶栏「N / M 步」+ 绿色「摄像头 开」+ 绿色状态条
        step, total = _step_total(d)
        section = ("%d / %d 步" % (step, total)) if total else "看火"
        if page == "watch_fire":
            return PageModel(
                page=page, title="看火中", section=section,
                headline="看火中", subtitle="看着锅，别走开。",
                status=WATCH_STATUS,
                lines=("看着锅，别走开。",),
                notice="我看一眼就回到原来的步骤，不会一直盯着锅",
                hint="说「好了不用看了」回到刚才那一步",
                icon="eye",
                buttons=(Button("好了不用看了", Intent.STOP_WATCH, primary=True),),
                **base)
        if page == "watch_result":
            # E1 看火结果：标题按 advice 关键词归类，没明确关键词如实说「看过了」
            advice = str(d.get("advice") or "")
            if any(k in advice for k in ("火有点大", "火太大", "火很大", "火大", "火旺")):
                headline, subtitle = "火有点大", "往小拧一点，锅底别烧红了"
            else:
                headline, subtitle = "看过了", "按建议调一下，不放心就叫我再看"
            hint = (("说「不用看了」回到第 %d 步 · 说「再帮我看着点」继续看" % step)
                    if step else "说「不用看了」退出看火 · 说「再帮我看着点」继续看")
            return PageModel(
                page=page, title="看火结果", section=section,
                headline=headline, subtitle=subtitle,
                status=WATCH_STATUS,
                notice=advice or "我没看出明显问题，继续按步骤来。",
                muted_note="我只看这一眼，不会一直盯着锅",
                hint=hint,
                buttons=(Button("不用看了", Intent.STOP_WATCH, primary=True),),
                **base)
        if page == "watch_blind":
            # E2 看不到锅：左侧占位框 + 三条可执行调整
            hint = (("挪好了说「再看一次」· 说「不用看了」回第 %d 步" % step)
                    if step else "挪好了说「再看一次」· 说「不用看了」退出看火")
            return PageModel(
                page=page, title="我看不到锅", section=section,
                headline="我看不到锅",
                subtitle="先别急着调火，按下面调整一下位置。",
                status=WATCH_STATUS,
                guides=(
                    ("往灶台挪一点", "离锅 30–40 厘米"),
                    ("镜头抬高一点", "能看到锅面和火苗根部"),
                    ("别对着窗户", "背光会看不清"),
                ),
                hint=hint,
                buttons=(Button("不用看了", Intent.STOP_WATCH),
                         Button("再看一次", Intent.WATCH_FIRE, primary=True)),
                **base)
        # E3 看不准：副标题尽量用视觉返回的原因（去掉「我看不太准，」前缀）
        sub = str(d.get("subtitle") or d.get("advice") or "").strip()
        for prefix in ("我看不太准，", "我看不太准,"):
            if sub.startswith(prefix):
                sub = sub[len(prefix):].strip()
        if not sub:
            sub = "我不瞎猜，你自己看一眼更稳。"
        hint = (("说「再看一次」重看 · 说「不用看了」回第 %d 步" % step)
                if step else "说「再看一次」重看 · 说「不用看了」退出看火")
        return PageModel(
            page=page, title="我看不太准", section=section,
            headline="我看不太准", subtitle=sub,
            status=WATCH_STATUS,
            notice="看不准的时候我不下结论。需要的话，掀开锅盖或换个角度让我再看一次。",
            hint=hint, alert=ALERT_SAFETY,
            buttons=(Button("不用看了", Intent.STOP_WATCH),
                     Button("再看一次", Intent.WATCH_FIRE, primary=True)),
            **base)
    if page == "rescue":
        symptom = str(d.get("symptom") or "别慌，先关小火。")
        return PageModel(
            page=page, title="救场", section="救场",
            headline=symptom, subtitle="先说办法，要不要看镜头你定",
            lines=(symptom,),
            notice="这是给你参考的意见，不是安全判断",
            hint="说「不用了」只听办法",
            buttons=(Button("直接说办法", Intent.CONFIRM_NO, primary=True),),
            alert=ALERT_SAFETY, **base)
    if page == "online":
        # A6 网络恢复：不自动切换当前任务，只告知能力回来
        stage = str(d.get("stage") or "").upper()
        try:
            step = int(d.get("step") or 0)
        except (TypeError, ValueError):
            step = 0
        if stage in ("COOKING", "PAUSED", "WATCH_FIRE", "RESCUE") and step:
            status = "当前这一步没有被打断，还在第 %d 步" % step
        elif stage == "PREP":
            status = "备料没有被打断，清单还在"
        elif stage == "RECOMMEND":
            status = "荐菜又能用了，菜还在镜头前就行"
        elif stage == "DONE":
            status = "这顿已经做好了，离开厨房前记得关火"
        else:
            status = "现在可以开始做饭了"
        if stage in ("COOKING", "PAUSED", "WATCH_FIRE", "RESCUE"):
            hint = "说「继续」回到做菜 · 说「帮我看下火」现在可以用了"
            label = "继续做菜"
        elif stage == "PREP":
            hint = "说「继续」回到备料"
            label = "继续备料"
        elif stage == "RECOMMEND":
            hint = "说「继续」回到荐菜"
            label = "回到荐菜"
        elif stage == "DONE":
            hint = "说「继续」回到完成页"
            label = "回到完成页"
        else:
            hint = "说「今天吃什么」现在可以荐菜了"
            label = "知道了"
        return PageModel(
            page=page, title="网好了", section="网络",
            headline="网好了",
            subtitle="看火、荐菜、联网找做法又能用了",
            status=status, hint=hint, icon="wifi",
            buttons=(Button(label, Intent.RESUME, primary=True),),
            **base)
    if page == "error":
        # A8 错误状态：数据读取失败时停在原步骤，不编造下一步
        reason = str(d.get("reason") or "菜谱数据读取失败")
        try:
            step = int(d.get("step") or 0)
        except (TypeError, ValueError):
            step = 0
        subtitle = ("%s，你的进度还停在第 %d 步。" % (reason, step)) if step \
            else ("%s，你的进度没有丢。" % reason)
        return PageModel(
            page=page, title="出错了", section="出错了",
            headline="这一步没走通",
            subtitle=subtitle,
            banner="不会自动跳步，也不会编造下一步内容",
            hint="说「再说一遍」重试 · 说「上一步」回到上一步",
            icon="warning",
            buttons=(Button("上一步", Intent.BACK),
                     Button("重试这一步", Intent.REPEAT, primary=True)),
            alert=ALERT_ERROR, **base)
    if page == "offline":
        return PageModel(
            page=page, title="网络断开", section="离线",
            headline="现在没网",
            subtitle="我只能按缓存的菜谱念步骤。",
            lines=(Scripts.OFFLINE,),
            hint="说「结束」回待机",
            buttons=(Button("回待机", Intent.END, primary=True),),
            alert=ALERT_NOTICE, **base)
    if page == "camera_off":
        return PageModel(
            page=page, title="摄像头已关", section="隐私",
            headline="摄像头已关闭", subtitle="画面不会送出去",
            lines=("要用摄像头时说「开摄像头」。",),
            notice="麦克风仍在听，所以还能用语音把它打开",
            hint="说「开摄像头」恢复 · 也可点下面的按钮",
            icon="video_slash",
            buttons=(Button("结束", Intent.END),
                     Button("开摄像头", Intent.CAMERA_ON, primary=True)),
            **base)
    # 未知页：如实显示，不崩
    body = tuple("%s=%s" % (k, v) for k, v in d.items()) or ("（无内容）",)
    return PageModel(page=page, title=page, section=page, headline=page,
                     lines=body,
                     buttons=(Button("返回", Intent.PAUSE),), **base)


# --------------------------------------------------------------------------
# 布局（与渲染分离，便于测试按钮命中）
# --------------------------------------------------------------------------
BIG_H = 62
MINI_H = 52
GAP = 10
BIG_GAP = 12

# 荐菜卡片（整卡可点）几何：最多 3 张
CARD_X = PAD_X
CARD_W = W - 2 * PAD_X
CARD_TOP = 120
CARD_H = 76
CARD_GAP = 8


def card_rect(i: int) -> tuple:
    return (CARD_X, CARD_TOP + i * (CARD_H + CARD_GAP), CARD_W, CARD_H)


def _split_pair(buttons: tuple) -> tuple:
    """把两个大按钮拆成 (左=次按钮, 右=主按钮)。"""
    prim = [b for b in buttons if b.primary or b.style == "primary"]
    secs = [b for b in buttons if b not in prim]
    left = secs[0] if secs else None
    right = prim[0] if prim else None
    return left, right


def layout(model: PageModel) -> PageModel:
    """给按钮填 rect。坐标与设计稿一致：主按钮右、次按钮左、小按钮在上。"""
    positioned: dict = {}
    page = model.page
    buttons = list(model.buttons)

    def place(btn, rect, style=None):
        if btn is None:
            return
        positioned[id(btn)] = (rect, style or btn.style)

    # 荐菜卡片：整卡可点
    card_btns = [b for b in buttons if b.style == "card"]
    for i, b in enumerate(card_btns):
        place(b, card_rect(i), "card")
    rest = [b for b in buttons if b.style != "card"]

    bottom_y = H - PAD_BOTTOM - BIG_H  # 400

    if page == "recommend" and rest and not card_btns:
        # B1 识别中：单个「取消」居中描边按钮（不抢主操作）
        place(rest[0], (180, bottom_y, 280, BIG_H), "ghost")
    elif page in ("idle", "prep", "offline", "online", "watch_fire", "rescue", "disclaimer"):
        prim = [b for b in rest if b.primary]
        secs = [b for b in rest if not b.primary]
        if prim and not secs:
            place(prim[0], (PAD_X, bottom_y, W - 2 * PAD_X, BIG_H), "primary")
        else:
            left, right = _split_pair(tuple(rest))
            if right and not left:
                place(right, (PAD_X, bottom_y, W - 2 * PAD_X, BIG_H), "primary")
    elif page == "sourcing":
        if rest:
            place(rest[0], (180, bottom_y, 280, BIG_H), "ghost")
    elif page in ("cooking", "paused", "done", "confirm", "camera_off", "recommend",
                  "recommend_none", "recommend_blurry", "sourcing_failed",
                  "offline_dish", "skip_confirm", "timer_alert", "error",
                  "watch_result", "watch_blind", "watch_unclear"):
        # 底部一对：左次、右主（跳过确认的右按钮走红色危险样式）
        left, right = _split_pair(tuple(rest))
        pair_w = (W - 2 * PAD_X - BIG_GAP) // 2
        if left is not None and right is not None:
            place(left, (PAD_X, bottom_y, pair_w, BIG_H), "secondary")
            place(right, (W - PAD_X - pair_w, bottom_y, pair_w, BIG_H),
                  "danger" if page == "skip_confirm" else "primary")
        elif right is not None:
            place(right, (PAD_X, bottom_y, W - 2 * PAD_X, BIG_H), "primary")
        elif left is not None:
            place(left, (PAD_X, bottom_y, W - 2 * PAD_X, BIG_H), "secondary")
        # cooking 的次要动作：小按钮排成一行，放在大按钮上方
        if page == "cooking":
            minis = [b for b in rest if b not in (left, right)]
            if minis:
                my = bottom_y - GAP - MINI_H
                n = len(minis)
                mw = (W - 2 * PAD_X - 8 * (n - 1)) // n
                for i, b in enumerate(minis):
                    place(b, (PAD_X + i * (mw + 8), my, mw, MINI_H), "mini")
    else:
        # 通用兜底
        prim = [b for b in rest if b.primary]
        others = [b for b in rest if not b.primary]
        y = bottom_y
        if prim:
            n = min(len(prim), 2)
            w = (W - 2 * PAD_X - BIG_GAP * (n - 1)) // n
            for i, b in enumerate(prim[:2]):
                place(b, (PAD_X + i * (w + BIG_GAP), y, w, BIG_H), "primary")
            y -= GAP + MINI_H
        if others:
            n = len(others)
            w = (W - 2 * PAD_X - 8 * (n - 1)) // n
            for i, b in enumerate(others):
                place(b, (PAD_X + i * (w + 8), y, w, MINI_H), "mini")

    out = tuple(
        Button(label=b.label, intent=b.intent, args=dict(b.args or {}),
               primary=b.primary,
               rect=positioned.get(id(b), ((0, 0, 0, 0), b.style))[0],
               style=positioned.get(id(b), ((0, 0, 0, 0), b.style))[1])
        for b in buttons
    )
    return replace(model, buttons=out)


# --------------------------------------------------------------------------
# 字体与图标
# --------------------------------------------------------------------------
_REPO_FONTS = Path(__file__).resolve().parents[2] / "data" / "fonts"

_FONT_CANDIDATES = (
    # 优先：随包上板 / 本机仓库的思源黑体，保证 dev 与板端完全一致
    str(_REPO_FONTS / "SourceHanSansCN-Regular.otf"),
    "/root/yuchu/data/fonts/SourceHanSansCN-Regular.otf",
    # 板端系统字体（MaixCAM2 实测可用）
    "/maixapp/share/font/SourceHanSansCN-Regular.otf",
    "/maixapp/share/font/sans.ttf",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/maixapp/fonts/NotoSansCJK-Regular.ttc",
    # 最后才退化到无中文字形的西文字体（只会显示方块，仅用于不崩）
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)

_BOLD_NAMES = ("SourceHanSansCN-Bold.otf",)

_ICON_CANDIDATES = (
    str(_REPO_FONTS / "FontAwesome5-Solid.woff"),
    "/root/yuchu/data/fonts/FontAwesome5-Solid.woff",
    "/maixapp/share/font/FontAwesome5-Solid+Brands+Regular.woff",
)

_SIZES = {
    # 新版层级（见设计说明 §3.2）
    "display": 44, "hero": 28, "l1": 34, "l1s": 27, "title": 30, "l2": 22,
    "aux": 19, "l3": 17, "micro": 15, "btn": 24, "btn_s": 19, "num": 34,
    # 兼容旧 key
    "step": 36, "body": 24, "h2": 30, "meta": 20, "label": 18, "timer": 34,
}

# FontAwesome 5 Free Solid 图标码位
ICONS = {
    "camera": "\uf030", "video_slash": "\uf4e2", "ban": "\uf05e",
    "wifi": "\uf1eb", "wifi_off": "\uf1eb",
    "battery_full": "\uf240", "battery_3": "\uf241", "battery_half": "\uf242",
    "battery_1": "\uf243",
    "micro": "\uf130", "micro_slash": "\uf131",
    "list": "\uf03a", "hand": "\uf25a", "hand_paper": "\uf256",
    "search": "\uf002", "fire": "\uf06d",
    "check": "\uf00c", "check_circle": "\uf058", "warning": "\uf071",
    "pause": "\uf04c", "pause_circle": "\uf28b",
    "clock": "\uf017", "eye": "\uf06e", "eye_slash": "\uf070",
    "question": "\uf059", "comment": "\uf075",
    "spinner": "\uf110", "circle_notch": "\uf1ce", "arrow_left": "\uf060",
    "bulb": "\uf0eb", "power": "\uf011", "volume": "\uf028",
    "chevron": "\uf054", "bolt": "\uf0e7", "qrcode": "\uf029",
    "utensils": "\uf2e7", "times": "\uf00d", "exclaim_circle": "\uf06a",
    "info": "\uf05a", "undo": "\uf0e2", "sync": "\uf021",
}


def _first_file(paths: Iterable[str]) -> Optional[str]:
    for p in paths:
        if p and Path(p).is_file():
            return p
    return None


def resolve_font_path(explicit: Optional[str] = None) -> str:
    found = _first_file(((explicit,) if explicit else ()) + (os.environ.get("YQ_FONT_PATH"),) + _FONT_CANDIDATES)
    if found:
        return found
    raise ScreenError("找不到中文字体：请设置 YQ_FONT_PATH 指向一个 .ttf/.ttc")


def resolve_bold_path(regular_path: str) -> str:
    """粗体：优先同目录同名 Bold，其次仓库/板端随包 Bold，找不到就退回 Regular（伪加粗兜底）。"""
    reg = Path(regular_path)
    cands = []
    for name in _BOLD_NAMES:
        cands.append(str(reg.with_name(name)))
    cands += [str(_REPO_FONTS / n) for n in _BOLD_NAMES]
    cands += ["/root/yuchu/data/fonts/%s" % n for n in _BOLD_NAMES]
    cands += [str(Path(p).parent / "msyhbd.ttc") for p in _FONT_CANDIDATES if "msyh" in p]
    found = _first_file(cands)
    return found or regular_path


def resolve_icon_path() -> Optional[str]:
    return _first_file(_ICON_CANDIDATES)


_CJK_HINTS = ("sourcehansans", "noto", "msyh", "simhei", "wqy", "cjk", "hei", "song")


def font_looks_cjk(path: str) -> bool:
    """粗判字体文件是否带中文字形（按文件名）。

    不追求严谨：目的只是**在字体退化成西文字体时大声报警**，
    避免整屏中文变成方块还以为是"渲染成功"（板上实测踩过这个坑）。
    """
    name = Path(path or "").name.lower()
    return any(h in name for h in _CJK_HINTS) or name.startswith("sans")


class FontCache:
    """字体缓存：dev（PNG）与 device（真屏）共用同一套字号、字重与字体文件。"""

    def __init__(self, font_path: Optional[str] = None) -> None:
        self.font_path = font_path
        self._paths: dict = {}
        self._fonts: dict = {}
        self._icons: dict = {}
        self._icon_fonts: dict = {}
        self._icon_path: Optional[str] = None
        self._icon_resolved = False

    # ---- 中西文 ----
    def _resolve(self) -> dict:
        if not self._paths:
            if self.font_path:
                reg = resolve_font_path(self.font_path)
            else:
                reg = resolve_font_path()
            self.font_path = reg
            self._paths = {"regular": reg, "bold": resolve_bold_path(reg)}
        return self._paths

    def get(self, size_key: str, weight: str = "regular"):
        from PIL import ImageFont
        size = _SIZES.get(size_key, 24)
        key = (size_key, weight, size)
        if key not in self._fonts:
            paths = self._resolve()
            path = paths.get(weight) or paths["regular"]
            self._fonts[key] = ImageFont.truetype(path, size)
        return self._fonts[key]

    # ---- 图标 ----
    def has_icons(self) -> bool:
        if not self._icon_resolved:
            self._icon_path = resolve_icon_path()
            self._icon_resolved = True
        return bool(self._icon_path)

    def icon_font(self, px: int):
        from PIL import ImageFont
        if not self.has_icons():
            return None
        if px not in self._icon_fonts:
            self._icon_fonts[px] = ImageFont.truetype(self._icon_path, px)
        return self._icon_fonts[px]

    def icon(self, name: str, px: int, color: tuple):
        """返回带透明底的图标小图（按名/尺寸/颜色缓存），渲染时直接 paste。"""
        key = (name, px, tuple(color))
        if key in self._icons:
            return self._icons[key]
        from PIL import Image, ImageDraw
        ch = ICONS.get(name)
        font = self.icon_font(px)
        spr = None
        if ch and font is not None:
            size = int(px * 1.5) + 6
            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            d = ImageDraw.Draw(canvas)
            d.text((size // 2, size // 2), ch, font=font,
                   fill=tuple(color) + (255,), anchor="mm")
            if name == "wifi_off":
                # FontAwesome5 没有 wifi-slash：在 wifi 上叠一道斜杠
                d.line((size * 0.2, size * 0.8, size * 0.8, size * 0.2),
                       fill=tuple(color) + (255,), width=max(2, px // 9))
            bbox = canvas.getbbox()
            if bbox:
                spr = canvas.crop(bbox)
        self._icons[key] = spr
        return spr


# --------------------------------------------------------------------------
# Screen / compose
# --------------------------------------------------------------------------
class Screen:
    """dev：每次页面变化渲染一张 PNG（同时更新 latest.png）。

    device 真屏见 `display_device.DeviceScreen`，两者共用 `compose_image`，
    所以本机看到的版式与板端一致，`render()` 的调用方无需区分。
    """

    def __init__(self, out_dir, font_path: Optional[str] = None, enabled: bool = True):
        self._out_dir = Path(out_dir)
        self.fonts = FontCache(font_path)
        self._enabled = enabled
        self._last: Optional[PageModel] = None

    @property
    def last_model(self) -> Optional[PageModel]:
        return self._last

    def render(self, page: str, data: Optional[dict] = None, *,
               save_as: Optional[str] = None, **flags) -> PageModel:
        """生成页面模型（并给按钮定位）。渲染失败不影响模型返回。"""
        model = layout(build_page(page, data, **flags))
        self._last = model
        if not self._enabled:
            return model
        try:
            img = compose_image(model, self.fonts)
            self._out_dir.mkdir(parents=True, exist_ok=True)
            img.save(self._out_dir / ("%s.png" % (save_as or model.page)))
            img.save(self._out_dir / "latest.png")
        except ScreenError:
            raise
        except Exception as e:   # 屏幕问题不能中断做菜流程
            print("[屏幕] 渲染失败：%s" % e, file=sys.stderr)
        return model


# ---- 绘制小工具 ----
def _wrap(draw, text: str, font, max_w: int) -> list:
    lines: list = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            continue
        trial = cur + ch
        if draw.textlength(trial, font=font) > max_w and cur:
            lines.append(cur)
            cur = ch
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def _fit_text(draw, text: str, font, max_w: int) -> str:
    text = str(text or "")
    if draw.textlength(text, font=font) <= max_w:
        return text
    s = text
    while len(s) > 1 and draw.textlength(s + "…", font=font) > max_w:
        s = s[:-1]
    return s + "…"


def _fit_lines(draw, text: str, font, max_w: int, max_lines: int) -> list:
    lines = _wrap(draw, str(text or ""), font, max_w)
    if len(lines) <= max_lines:
        return lines
    kept = lines[:max_lines]
    kept[-1] = _fit_text(draw, kept[-1] + "…" + "".join(lines[max_lines:]), font, max_w)
    return kept


def _icon(img, fonts: FontCache, name: str, x: float, cy: float, px: int, color: tuple,
          align: str = "left") -> int:
    """贴图标，返回实际宽度。align=left 时 x 为左边；right 为右边；center 为水平居中点。"""
    spr = fonts.icon(name, px, color)
    if spr is None:
        return 0
    if align == "right":
        x = x - spr.width
    elif align == "center":
        x = x - spr.width / 2.0
    img.paste(spr, (int(x), int(cy - spr.height / 2.0)), spr)
    return spr.width


def _pill(img, draw, fonts: FontCache, x: float, cy: float, text: str, font,
          fg: tuple, bg: Optional[tuple] = None, outline: Optional[tuple] = None,
          icon: str = "", icon_px: int = 16, pad: int = 9, h: int = 26,
          right: bool = False) -> int:
    """画胶囊/文字角标。right=True 时 x 为右边界。返回宽度。"""
    spr = fonts.icon(icon, icon_px, fg) if icon else None
    tw = draw.textlength(text, font=font)
    gap = 5 if spr is not None else 0
    w = int(pad * 2 + tw + (spr.width if spr is not None else 0) + gap)
    if right:
        x = x - w
    box = (int(x), int(cy - h / 2.0), int(x + w), int(cy + h / 2.0))
    if bg is not None or outline is not None:
        draw.rounded_rectangle(box, h // 2, fill=bg, outline=outline,
                               width=1 if outline is not None else 0)
    cx = int(x) + pad
    if spr is not None:
        img.paste(spr, (cx, int(cy - spr.height / 2.0)), spr)
        cx += spr.width + gap
    draw.text((cx, int(cy)), text, font=font, fill=fg, anchor="lm")
    return w


def _hint(img, draw, fonts: FontCache, text: str, cy: float = 376, color: tuple = TEXT_LOW,
          font_key: str = "l3"):
    """按钮上方的语音提示行（居中，前置麦克风小图标）。"""
    if not text:
        return
    font = fonts.get(font_key)
    text = _fit_text(draw, text, font, W - 2 * PAD_X - 30)
    tw = draw.textlength(text, font=font)
    spr = fonts.icon("micro", 15 if font_key == "l3" else 14, color)
    sw = (spr.width + 6) if spr is not None else 0
    x0 = (W - (tw + sw)) / 2.0
    if spr is not None:
        img.paste(spr, (int(x0), int(cy - spr.height / 2.0)), spr)
    draw.text((x0 + sw, int(cy)), text, font=font, fill=color, anchor="lm")


def _topbar(img, draw, fonts: FontCache, model: PageModel):
    """顶栏：左分区名 / 右常驻角标（电量、在线/离线、摄像头、到点）。"""
    if model.page == "idle":
        draw.rounded_rectangle((20, 11, 25, 29), 2, fill=PRIMARY)
        draw.text((34, 20), "御厨大师傅", font=fonts.get("l3", "bold"),
                  fill=TEXT_HI, anchor="lm")
    elif model.section:
        draw.text((PAD_X, 20), model.section, font=fonts.get("l3", "bold"),
                  fill=TEXT_MID, anchor="lm")

    x = W - PAD_X
    gap = 10
    chip_font = fonts.get("l3", "bold")

    # 电量（硬件 cw2015 实测可读；dev 未提供时不画，不编数字）
    if model.battery_pct is not None:
        pct = max(0, min(100, int(model.battery_pct)))
        icon = ("battery_full" if pct >= 88 else "battery_3" if pct >= 55
                else "battery_half" if pct >= 30 else "battery_1")
        w = _pill(img, draw, fonts, x, 20, "%d%%" % pct, chip_font, TEXT_MID,
                  None, None, icon, 19, pad=0, right=True)
        x -= w + gap
    # 在线 / 离线
    if "网络断开" in model.chips:
        w = _pill(img, draw, fonts, x, 20, "离线", chip_font, DANGER,
                  DANGER_SURFACE, None, "wifi_off", 16, pad=9, right=True)
        x -= w + gap
    else:
        w = _pill(img, draw, fonts, x, 20, "在线", chip_font, OK,
                  None, None, "wifi", 17, pad=0, right=True)
        x -= w + gap
    # 其它角标（到点 / 摄像头关 / 语音未开），从右往左排
    styles = {
        "摄像头 关": ("video_slash", WARN, WARN_SURFACE),
        "摄像头 开": ("camera", OK, OK_SURFACE),
        "语音未开": ("micro_slash", WARN, WARN_SURFACE),
        "到点": ("clock", DANGER, DANGER_SURFACE),
    }
    rest = [c for c in model.chips if c != "网络断开"]
    for chip in reversed(rest):
        icon, fg, bg = styles.get(chip, ("info", TEXT_MID, PANEL))
        w = _pill(img, draw, fonts, x, 20, chip, chip_font, fg, bg, None,
                  icon, 16, pad=9, right=True)
        x -= w + gap
    draw.line((0, TOPBAR_H, W, TOPBAR_H), fill=STROKE, width=1)


def _draw_button(img, draw, b: Button, fonts: FontCache):
    x, y, w, h = b.rect
    if w <= 0 or h <= 0:
        return
    style = b.style or ("primary" if b.primary else "secondary")
    if style == "primary":
        draw.rounded_rectangle((x, y, x + w, y + h), 14, fill=PRIMARY)
        font = fonts.get("btn", "bold")
        draw.text((x + w / 2.0, y + h / 2.0), _fit_text(draw, b.label, font, w - 20),
                  font=font, fill=INK, anchor="mm")
    elif style == "mini":
        draw.rounded_rectangle((x, y, x + w, y + h), 12, fill=RAISED,
                               outline=STROKE, width=1)
        font = fonts.get("btn_s", "bold")
        draw.text((x + w / 2.0, y + h / 2.0), _fit_text(draw, b.label, font, w - 12),
                  font=font, fill=TEXT_HI, anchor="mm")
    elif style == "ghost":
        draw.rounded_rectangle((x, y, x + w, y + h), 14, fill=None,
                               outline=STROKE, width=1)
        font = fonts.get("btn", "bold")
        draw.text((x + w / 2.0, y + h / 2.0), _fit_text(draw, b.label, font, w - 20),
                  font=font, fill=TEXT_HI, anchor="mm")
    elif style == "danger":
        draw.rounded_rectangle((x, y, x + w, y + h), 14, fill=DANGER_SURFACE,
                               outline=DANGER, width=1)
        font = fonts.get("btn", "bold")
        draw.text((x + w / 2.0, y + h / 2.0), _fit_text(draw, b.label, font, w - 20),
                  font=font, fill=DANGER, anchor="mm")
    else:
        draw.rounded_rectangle((x, y, x + w, y + h), 14, fill=RAISED,
                               outline=PRIMARY_LINE, width=1)
        font = fonts.get("btn", "bold")
        draw.text((x + w / 2.0, y + h / 2.0), _fit_text(draw, b.label, font, w - 20),
                  font=font, fill=TEXT_HI, anchor="mm")


def _draw_buttons(img, draw, model: PageModel, fonts: FontCache):
    for b in model.buttons:
        if b.style == "card" or b.rect[3] <= 0:
            continue
        _draw_button(img, draw, b, fonts)


def _headline_block(img, draw, fonts: FontCache, text: str, y: int,
                    font_key: str = "hero", fetch: Optional[str] = None,
                    centered: bool = False) -> int:
    """主标题（一行，超长省略）。返回占用到的 y。"""
    font = fonts.get(font_key, "bold")
    text = _fit_text(draw, text, font, W - 2 * PAD_X)
    x = W / 2.0 if centered else PAD_X
    anchor = "mm" if centered else "la"
    draw.text((x, y if centered else y), text, font=font, fill=TEXT_HI, anchor=anchor)
    return font.size


def _subtitle_line(img, draw, fonts: FontCache, text: str, cy: float, centered: bool = False,
                   color: tuple = TEXT_MID):
    if not text:
        return
    font = fonts.get("aux")
    text = _fit_text(draw, text, font, W - 2 * PAD_X)
    x = W / 2.0 if centered else PAD_X
    draw.text((x, int(cy)), text, font=font, fill=color,
              anchor="mm" if centered else "lm")


def _badges_row(img, draw, fonts: FontCache, badges: tuple, x: float, cy: float, max_w: float = 0):
    font = fonts.get("l3", "bold")
    cur = x
    for text, tone in badges:
        if tone == "ok":
            fg, bg = OK, OK_SURFACE
        elif tone == "warn":
            fg, bg = WARN, WARN_SURFACE
        elif tone == "danger":
            fg, bg = DANGER, DANGER_SURFACE
        elif tone == "muted":
            fg, bg = TEXT_LOW, PANEL
        else:
            fg, bg = LAVENDER, RAISED
        tw = draw.textlength(text, font=font)
        w = int(18 + tw)
        if max_w and cur + w > x + max_w:
            break
        draw.rounded_rectangle((int(cur), int(cy - 13), int(cur + w), int(cy + 13)),
                               13, fill=bg, outline=(STROKE if tone == "muted" else None),
                               width=1 if tone == "muted" else 0)
        draw.text((cur + 9, int(cy)), text, font=font, fill=fg, anchor="lm")
        cur += w + 8


def _notice_card(img, draw, fonts: FontCache, text: str, y: float, h: int = 52,
                 icon: str = "info", tone: str = "info") -> float:
    """整宽提示卡。返回底边 y。"""
    if not text:
        return y
    fg = LAVENDER if tone == "info" else (WARN if tone == "warn" else TEXT_MID)
    bg = PANEL if tone == "info" else (WARN_SURFACE if tone == "warn" else PANEL)
    draw.rounded_rectangle((PAD_X, int(y), W - PAD_X, int(y + h)), 14, fill=bg,
                           outline=STROKE, width=1)
    iw = _icon(img, fonts, icon, PAD_X + 16, y + h / 2.0, 18, fg)
    font = fonts.get("aux")
    tx = PAD_X + 16 + iw + 10
    text = _fit_text(draw, text, font, W - PAD_X - 14 - tx)
    draw.text((tx, int(y + h / 2.0)), text, font=font, fill=TEXT_MID, anchor="lm")
    return y + h


def _banner(img, draw, fonts: FontCache, text: str, y: float, h: int = 36,
            font_key: str = "l3") -> float:
    """顶部琥珀提示条。返回底边 y。"""
    if not text:
        return y
    draw.rounded_rectangle((PAD_X, int(y), W - PAD_X, int(y + h)), 10, fill=WARN_SURFACE)
    iw = _icon(img, fonts, "warning", PAD_X + 12, y + h / 2.0,
               15 if font_key == "l3" else 14, WARN)
    font = fonts.get(font_key, "bold")
    tx = PAD_X + 12 + iw + 8
    text = _fit_text(draw, text, font, W - PAD_X - 12 - tx)
    draw.text((tx, int(y + h / 2.0)), text, font=font, fill=WARN, anchor="lm")
    return y + h


# ---- 各页面版式 ----
def _page_disclaimer(img, draw, model: PageModel, fonts: FontCache):
    """A2 首次开机免责：主标题 + 4 条要点（绿勾=我能做，琥珀=要你知道）+ 底部主按钮。"""
    _headline_block(img, draw, fonts, model.headline or "先说清楚我能做什么", 76, "title")
    y = 130
    for tone, title, sub in (model.points or ()):
        color = OK if tone == "ok" else WARN
        _icon(img, fonts, "check" if tone == "ok" else "warning", 24, y + 13, 17, color)
        draw.text((50, y + 13), str(title), font=fonts.get("l2", "bold"),
                  fill=TEXT_HI, anchor="lm")
        if sub:
            draw.text((50, y + 37), _fit_text(draw, str(sub), fonts.get("micro"),
                                              W - 50 - PAD_X), font=fonts.get("micro"),
                      fill=TEXT_LOW, anchor="lm")
        y += 52
    _hint(img, draw, fonts, model.hint, 365)


def _page_idle(img, draw, model: PageModel, fonts: FontCache):
    _headline_block(img, draw, fonts, model.headline or "今天吃什么", 62, "display")
    _subtitle_line(img, draw, fonts, model.subtitle, 140)
    cards = (("micro", "语音说", "“今天吃什么”"), ("list", "手指点", "“帮我推荐”"))
    y0, h = 162, 78
    cw = (W - 2 * PAD_X - 16) // 2
    for i, (icon, label, value) in enumerate(cards):
        x = PAD_X + i * (cw + 16)
        draw.rounded_rectangle((x, y0, x + cw, y0 + h), 16, fill=PANEL,
                               outline=STROKE, width=1)
        iw = _icon(img, fonts, icon, x + 16, y0 + 22, 17, PRIMARY)
        draw.text((x + 16 + iw + 8, y0 + 22), label, font=fonts.get("l3"),
                  fill=TEXT_MID, anchor="lm")
        draw.text((x + 16, y0 + 54), value, font=fonts.get("l2", "bold"),
                  fill=TEXT_HI, anchor="lm")
    _hint(img, draw, fonts, "也可以说「我想做番茄炒蛋」直接报菜名", cy=276)
    _notice_card(img, draw, fonts, "镜头只在你说话或看火时打开，抓完就关",
                 298, 52, icon="video_slash")


def _recommend_card(img, draw, fonts: FontCache, c: dict, rect: tuple, selected: bool):
    x, y, w, h = rect
    draw.rounded_rectangle((x, y, x + w, y + h), 16, fill=PANEL,
                           outline=PRIMARY_LINE if selected else STROKE,
                           width=2 if selected else 1)
    draw.text((x + 20, y + h / 2.0), "%02d" % int(c.get("idx") or 0),
              font=fonts.get("l2", "bold"), fill=LAVENDER, anchor="lm")
    nx = x + 64
    name = str(c.get("name") or "")
    draw.text((nx, y + 24), name, font=fonts.get("l2", "bold"), fill=TEXT_HI, anchor="lm")
    nw = draw.textlength(name, font=fonts.get("l2", "bold"))
    kind = c.get("kind") or ""
    tested = c.get("tested")
    if kind == "full":
        badge, fg, bg = ("完全匹配" + ("·未实测" if tested is False else "")), OK, OK_SURFACE
    elif kind == "partial":
        badge, fg, bg = ("部分匹配" + ("·未实测" if tested is False else "")), WARN, WARN_SURFACE
    elif kind == "signature":
        badge, fg, bg = "招牌菜", LAVENDER, RAISED
    elif kind == "fallback":
        badge, fg, bg = "我会做", LAVENDER, RAISED
    else:
        badge, fg, bg = ("本地·未实测" if tested is False else "本地做法"), WARN, WARN_SURFACE
    bfont = fonts.get("micro", "bold")
    bx = nx + nw + 10
    bw = int(16 + draw.textlength(badge, font=bfont))
    max_bx = x + w - 14
    if bx + bw <= max_bx:
        draw.rounded_rectangle((int(bx), y + 11, int(bx + bw), y + 37), 13, fill=bg)
        draw.text((bx + 8, y + 24), badge, font=bfont, fill=fg, anchor="lm")
    brief = str(c.get("brief") or "")
    if brief:
        rfont = fonts.get("aux")
        brief = _fit_text(draw, brief, rfont, w - 64 - 14)
        draw.text((nx, y + 54), brief, font=rfont, fill=TEXT_MID, anchor="lm")


def _page_recommend(img, draw, model: PageModel, fonts: FontCache):
    if not model.cards:
        # B1 识别中：细圆环 + 两行识别卡（第几次/已看到什么）+ 取消
        _icon(img, fonts, model.icon or "circle_notch", W / 2.0, 115, 39, LAVENDER,
              align="center")
        _headline_block(img, draw, fonts, model.headline or "正在看你摆的菜", 170, "title",
                        centered=True)
        _subtitle_line(img, draw, fonts, model.subtitle, 213, centered=True)
        y0, h = 236, 96
        draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 14, fill=PANEL,
                               outline=STROKE, width=1)
        iw = _icon(img, fonts, "camera", PAD_X + 20, y0 + 36, 16, OK)
        tx = PAD_X + 20 + iw + 10
        title_font = fonts.get("l3", "bold")
        draw.text((tx, y0 + 36),
                  _fit_text(draw, model.notice, title_font, W - PAD_X - 20 - tx),
                  font=title_font, fill=TEXT_HI, anchor="lm")
        if model.notice_sub:
            sub_font = fonts.get("micro")
            draw.text((PAD_X + 20, y0 + 63),
                      _fit_text(draw, model.notice_sub, sub_font, W - 2 * PAD_X - 40),
                      font=sub_font, fill=TEXT_MID, anchor="lm")
        _hint(img, draw, fonts, model.hint, 361, font_key="micro")
        return
    _headline_block(img, draw, fonts, model.headline or "今天吃什么", 54, "hero")
    _subtitle_line(img, draw, fonts, model.subtitle, 105)
    # 卡片按钮与 cards 一一对应（layout 已给出 rect）
    card_btns = [b for b in model.buttons if b.style == "card"]
    for i, c in enumerate(model.cards):
        rect = card_btns[i].rect if i < len(card_btns) else card_rect(i)
        _recommend_card(img, draw, fonts, c, rect, selected=(i == 0))
    _hint(img, draw, fonts, model.hint, 380)


def _page_recommend_none(img, draw, model: PageModel, fonts: FontCache):
    """B4 无匹配：如实告知 + 两张引导卡（换做法 / 再摆点菜）+ 双按钮。"""
    cx = W / 2.0
    draw.ellipse((cx - 27, 88, cx + 27, 142), fill=RAISED)
    _icon(img, fonts, model.icon or "search", cx, 115, 26, TEXT_MID, align="center")
    _headline_block(img, draw, fonts, model.headline or "这几样做不了", 174, "title",
                    centered=True)
    _subtitle_line(img, draw, fonts, model.subtitle, 213, centered=True)
    y0, h, gap = 242, 96, 16
    cw = (W - 2 * PAD_X - gap) // 2
    for i, c in enumerate(list(model.cards or ())[:2]):
        x0 = PAD_X + i * (cw + gap)
        draw.rounded_rectangle((x0, y0, x0 + cw, y0 + h), 16, fill=CARD_BG,
                               outline=STROKE, width=1)
        draw.text((x0 + 17, y0 + 25),
                  _fit_text(draw, str(c.get("label") or ""), fonts.get("micro"), cw - 34),
                  font=fonts.get("micro"), fill=TEXT_LOW, anchor="lm")
        draw.text((x0 + 17, y0 + 56),
                  _fit_text(draw, str(c.get("title") or ""), fonts.get("l2", "bold"), cw - 34),
                  font=fonts.get("l2", "bold"), fill=TEXT_HI, anchor="lm")
        draw.text((x0 + 17, y0 + 82),
                  _fit_text(draw, str(c.get("sub") or ""), fonts.get("micro"), cw - 34),
                  font=fonts.get("micro"), fill=TEXT_MID, anchor="lm")
    _hint(img, draw, fonts, model.hint, 369, font_key="micro")


def _page_recommend_blurry(img, draw, model: PageModel, fonts: FontCache):
    """B5 看不清：左对齐标题 + 三步可执行调整（序号圆）+ 再看一次。"""
    _headline_block(img, draw, fonts, model.headline or "看不太清", 64, "l1")
    _subtitle_line(img, draw, fonts, model.subtitle, 129)
    for i, (title, sub) in enumerate(list(model.guides or ())[:3]):
        cy = 192 + i * 60
        draw.ellipse((PAD_X, cy - 15, PAD_X + 30, cy + 15), fill=STEP_BG)
        draw.text((PAD_X + 15, cy), str(i + 1), font=fonts.get("l3", "bold"),
                  fill=LAVENDER, anchor="mm")
        draw.text((PAD_X + 42, cy - 11), _fit_text(draw, str(title), fonts.get("l2", "bold"),
                  W - PAD_X - 42 - PAD_X), font=fonts.get("l2", "bold"),
                  fill=TEXT_HI, anchor="lm")
        draw.text((PAD_X + 42, cy + 13), _fit_text(draw, str(sub), fonts.get("micro"),
                  W - PAD_X - 42 - PAD_X), font=fonts.get("micro"),
                  fill=TEXT_MID, anchor="lm")
    _hint(img, draw, fonts, model.hint, 365, font_key="micro")


def _page_prep(img, draw, model: PageModel, fonts: FontCache):
    _headline_block(img, draw, fonts, model.headline or "备料", 54, "hero")
    _subtitle_line(img, draw, fonts, model.subtitle, 105)
    all_rows = list(model.rows or ())
    prep_text = model.footer if model.footer and model.footer != DISCLAIMER else ""
    max_rows = 4 if prep_text else 5
    overflow = max(0, len(all_rows) - max_rows)
    rows = all_rows[:max_rows]
    y = 121
    rh, gap = 42, 5
    for r in rows:
        draw.rounded_rectangle((PAD_X, y, W - PAD_X, y + rh), 12, fill=PANEL,
                               outline=STROKE, width=1)
        draw.text((PAD_X + 16, y + rh / 2.0), _fit_text(draw, str(r.get("name") or ""),
                  fonts.get("l2", "bold"), 190), font=fonts.get("l2", "bold"),
                  fill=TEXT_HI, anchor="lm")
        draw.text((PAD_X + 226, y + rh / 2.0), str(r.get("amount") or ""),
                  font=fonts.get("aux"), fill=TEXT_MID, anchor="lm")
        y += rh + gap
    # 备料预处理（原有屏幕信息保留，不丢）
    extra = ("还有 %d 样；" % overflow) if overflow else ""
    if prep_text:
        prep_text = _clip(prep_text, 36)
    if prep_text:
        _notice_card(img, draw, fonts, "%s%s" % (extra, prep_text),
                     min(y + 2, 330), 38, icon="bulb")
    elif extra:
        draw.text((W / 2.0, 356), "还有 %d 样食材，问我就行" % overflow,
                  font=fonts.get("l3"), fill=TEXT_LOW, anchor="mm")
    _hint(img, draw, fonts, model.hint, 376)


def _page_cooking(img, draw, model: PageModel, fonts: FontCache):
    if model.subtitle:
        draw.text((PAD_X, 56), _fit_text(draw, model.subtitle, fonts.get("l3"), 300),
                  font=fonts.get("l3"), fill=TEXT_MID, anchor="lm")
    if model.badges:
        _badges_row(img, draw, fonts, model.badges, PAD_X, 84)
    # 步骤大字：一行放得下用 34px，否则降到 27px（最多 3 行，不截断真实步骤）
    text = model.headline or (model.lines[0] if model.lines else "")
    max_w = W - 2 * PAD_X
    f34 = fonts.get("l1", "bold")
    if draw.textlength(text, font=f34) <= max_w:
        draw.text((PAD_X, 104), text, font=f34, fill=TEXT_HI, anchor="la")
        y = 104 + 46
    else:
        f27 = fonts.get("l1s", "bold")
        lines = _fit_lines(draw, text, f27, max_w, 3)
        y = 104
        for line in lines:
            draw.text((PAD_X, y), line, font=f27, fill=TEXT_HI, anchor="la")
            y += 35
        y += 10
    # 火候/判据提示行（左侧紫罗兰竖条 + 图标）
    if model.footer and model.footer != DISCLAIMER:
        y += 6
        draw.rounded_rectangle((PAD_X, y + 2, PAD_X + 4, y + 24), 2, fill=PRIMARY)
        iw = _icon(img, fonts, "bulb", PAD_X + 14, y + 13, 16, PRIMARY)
        tx = PAD_X + 14 + iw + 8
        hint = _fit_text(draw, model.footer, fonts.get("aux"), W - PAD_X - tx)
        draw.text((tx, y + 13), hint, font=fonts.get("aux"), fill=TEXT_MID, anchor="lm")
        y += 30
    # 计时 / 判据卡（D3）或 无时长提示卡（D4）
    if model.cards:
        ch = 78
        cy = min(max(y + 8, 236), 330 - ch)
        cards = list(model.cards)
        if len(cards) == 1:
            rects = [(PAD_X, cy, W - 2 * PAD_X, ch)]
        else:
            cw = (W - 2 * PAD_X - 16) // 2
            rects = [(PAD_X, cy, cw, ch), (PAD_X + cw + 16, cy, cw, ch)]
        for c, (cx0, cy0, cw, chh) in zip(cards, rects):
            tone = c.get("tone")
            if tone == "danger":
                draw.rounded_rectangle((cx0, cy0, cx0 + cw, cy0 + chh), 16,
                                       fill=DANGER_SURFACE, outline=DANGER, width=1)
            else:
                draw.rounded_rectangle((cx0, cy0, cx0 + cw, cy0 + chh), 16,
                                       fill=RAISED if tone == "cue" else PANEL,
                                       outline=STROKE, width=1)
            draw.text((cx0 + 16, cy0 + 16), str(c.get("label") or ""),
                      font=fonts.get("l3"), fill=TEXT_LOW, anchor="lm")
            if tone == "cue":
                vlines = _fit_lines(draw, str(c.get("value") or ""), fonts.get("l2", "bold"),
                                    cw - 32, 2)
                vy = cy0 + 40
                for vl in vlines:
                    draw.text((cx0 + 16, vy), vl, font=fonts.get("l2", "bold"),
                              fill=TEXT_HI, anchor="lm")
                    vy += 23
            else:
                vcolor = DANGER if tone == "danger" else LAVENDER
                draw.text((cx0 + 16, cy0 + 42),
                          str(c.get("value") or ""), font=fonts.get("num", "bold"),
                          fill=vcolor, anchor="lm")
                if c.get("sub"):
                    draw.text((cx0 + 16, cy0 + 65), str(c.get("sub")),
                              font=fonts.get("micro"), fill=TEXT_LOW, anchor="lm")
    elif model.notice:
        ny = min(max(y + 8, 236), 330 - 62)
        _notice_card(img, draw, fonts, model.notice, ny, 62, icon="clock")


def _page_paused(img, draw, model: PageModel, fonts: FontCache):
    # 居中暂停图标
    cx, cy = W / 2.0, 96
    draw.ellipse((cx - 26, cy - 26, cx + 26, cy + 26), fill=RAISED)
    _icon(img, fonts, "pause", cx - 8, cy, 18, TEXT_HI)
    _headline_block(img, draw, fonts, model.headline or "已暂停", 146, "hero", centered=True)
    _subtitle_line(img, draw, fonts, model.subtitle, 182, centered=True)
    _notice_card(img, draw, fonts, model.notice, 214, 56, icon="fire", tone="warn")
    _hint(img, draw, fonts, model.hint, 376)


def _page_done(img, draw, model: PageModel, fonts: FontCache):
    cx = W / 2.0
    draw.ellipse((cx - 26, 54, cx + 26, 106), fill=OK_SURFACE)
    _icon(img, fonts, "check", cx - 11, 80, 22, OK)
    _headline_block(img, draw, fonts, model.headline or "做好了", 126, "hero", centered=True)
    _subtitle_line(img, draw, fonts, model.subtitle, 162, centered=True)
    # 关火提醒卡（琥珀告警通道）
    draw.rounded_rectangle((PAD_X, 190, W - PAD_X, 292), 16, fill=WARN_SURFACE,
                           outline=WARN, width=2)
    _icon(img, fonts, "fire", 46, 234, 26, WARN)
    draw.text((86, 216), "离开厨房前", font=fonts.get("l3"), fill=WARN, anchor="lm")
    draw.text((86, 252), model.banner or "记得关火", font=fonts.get("l1", "bold"),
              fill=WARN, anchor="lm")
    if model.notice:
        _subtitle_line(img, draw, fonts, model.notice, 316, centered=True, color=TEXT_LOW)
    _hint(img, draw, fonts, model.hint, 350)


def _page_online(img, draw, model: PageModel, fonts: FontCache):
    """A6 网络恢复：绿圈 wifi + 主标题 + 绿色未中断状态条 + 继续做菜。"""
    cx = W / 2.0
    draw.ellipse((cx - 31, 87, cx + 31, 149), fill=OK_SURFACE)
    _icon(img, fonts, model.icon or "wifi", cx, 118, 30, OK, align="center")
    _headline_block(img, draw, fonts, model.headline or "网好了", 181, "l1", centered=True)
    _subtitle_line(img, draw, fonts, model.subtitle, 224, centered=True)
    if model.status:
        y0, h = 251, 32
        draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 10, fill=OK_SURFACE)
        iw = _icon(img, fonts, "check", PAD_X + 12, y0 + h / 2.0, 13, OK)
        tx = PAD_X + 12 + iw + 8
        font = fonts.get("micro", "bold")
        draw.text((tx, int(y0 + h / 2.0)),
                  _fit_text(draw, model.status, font, W - PAD_X - 12 - tx),
                  font=font, fill=OK, anchor="lm")
    _hint(img, draw, fonts, model.hint, 331, font_key="micro")


def _warning_outline(draw, cx: float, cy: float, color: tuple,
                     scale: float = 1.0, width: int = 3):
    """A8 警示三角（描边 + 感叹号，与设计稿一致；Solid 字体只有实心三角）。"""
    pts = [(cx, cy - 14 * scale), (cx + 15 * scale, cy + 11 * scale),
           (cx - 15 * scale, cy + 11 * scale), (cx, cy - 14 * scale)]
    draw.line(pts, fill=color, width=width, joint="curve")
    draw.line((cx, cy - 5 * scale, cx, cy + 3 * scale), fill=color, width=width)
    draw.ellipse((cx - 2 * scale, cy + 6 * scale, cx + 2 * scale, cy + 10 * scale),
                 fill=color)


def _page_error(img, draw, model: PageModel, fonts: FontCache):
    """A8 错误状态：红色警示圈 + 主标题 + 琥珀不跳步声明 + 上一步/重试。"""
    cx = W / 2.0
    draw.ellipse((cx - 32, 96, cx + 32, 160), fill=DANGER_SURFACE)
    _warning_outline(draw, cx, 127, DANGER)
    _headline_block(img, draw, fonts, model.headline or "这一步没走通", 191, "l1", centered=True)
    _subtitle_line(img, draw, fonts, model.subtitle, 234, centered=True)
    _banner(img, draw, fonts, model.banner, 288, 34, font_key="micro")
    _hint(img, draw, fonts, model.hint, 351, font_key="micro")


def _page_offline(img, draw, model: PageModel, fonts: FontCache):
    _headline_block(img, draw, fonts, model.headline or "现在没网", 54, "hero")
    _subtitle_line(img, draw, fonts, model.subtitle, 107)
    rows = (
        ("仍可用", OK, "缓存菜谱分步播报", "本地话术"),
        ("仍可用", OK, "暂停 / 重听 / 上一步", "本地指令"),
        ("不可用", DANGER, "荐菜、看火、救场", "需要联网"),
        ("不可用", DANGER, "联网找做法", "需要联网"),
    )
    y = 122
    for tag, tone, desc, right in rows:
        draw.rounded_rectangle((PAD_X, y, W - PAD_X, y + 42), 12,
                               fill=PANEL, outline=STROKE, width=1)
        draw.text((PAD_X + 16, y + 21), tag, font=fonts.get("l3", "bold"), fill=tone, anchor="lm")
        draw.text((PAD_X + 92, y + 21), desc, font=fonts.get("aux"), fill=TEXT_HI, anchor="lm")
        draw.text((W - PAD_X - 16, y + 21), right, font=fonts.get("micro"),
                  fill=TEXT_LOW, anchor="rm")
        y += 48
    draw.rounded_rectangle((PAD_X, 334, W - PAD_X, 360), 10, fill=NOTICE_SURFACE)
    _icon(img, fonts, "info", PAD_X + 12, 347, 14, TEXT_MID)
    draw.text((PAD_X + 34, 347), _fit_text(draw, "断网时只走缓存，不装作还能联网", fonts.get("l3"), 520),
              font=fonts.get("l3"), fill=TEXT_MID, anchor="lm")
    _hint(img, draw, fonts, model.hint, 378)


def _page_camera_off(img, draw, model: PageModel, fonts: FontCache):
    cx = W / 2.0
    draw.ellipse((cx - 28, 60, cx + 28, 116), fill=WARN_SURFACE)
    _icon(img, fonts, "video_slash", cx - 14, 88, 24, WARN)
    _headline_block(img, draw, fonts, model.headline or "摄像头已关闭", 150, "hero", centered=True)
    _subtitle_line(img, draw, fonts, model.subtitle, 186, centered=True)
    if model.notice:
        draw.rounded_rectangle((PAD_X, 214, W - PAD_X, 252), 10, fill=PANEL)
        iw = _icon(img, fonts, "micro", PAD_X + 14, 233, 16, TEXT_MID)
        tx = PAD_X + 14 + iw + 8
        draw.text((tx, 233), _fit_text(draw, model.notice, fonts.get("l3"), W - PAD_X - 14 - tx),
                  font=fonts.get("l3"), fill=TEXT_MID, anchor="lm")
    _hint(img, draw, fonts, model.hint, 376)


def _page_skip_confirm(img, draw, model: PageModel, fonts: FontCache):
    """D6 跳过确认：后果 + 安全提示 + 跳过去/不跳过两张卡（右按钮红色）。"""
    head_font = fonts.get("title", "bold")
    draw.text((PAD_X, 71), _fit_text(draw, model.headline or "确定跳过这一步？",
                                     head_font, W - 2 * PAD_X),
              font=head_font, fill=TEXT_HI, anchor="la")
    sub_font = fonts.get("aux")
    if "\n" in str(model.subtitle or ""):
        # 文案自带换行：在句子边界断行，避免折行把「上一步」拆开
        lines = [_fit_text(draw, ln, sub_font, W - 2 * PAD_X)
                 for ln in str(model.subtitle).split("\n")[:2]]
    else:
        lines = _fit_lines(draw, model.subtitle, sub_font, W - 2 * PAD_X, 2)
    for i, ln in enumerate(lines[:2]):
        draw.text((PAD_X, 130 + i * 28), ln, font=sub_font, fill=TEXT_MID, anchor="lm")
    # 琥珀安全提示条
    y0, h = 202, 34
    draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 10, fill=WARN_SURFACE)
    _warning_outline(draw, PAD_X + 18, y0 + h / 2.0, WARN, scale=0.55, width=2)
    tx = PAD_X + 32
    draw.text((tx, y0 + h / 2.0),
              _fit_text(draw, model.banner, fonts.get("micro", "bold"), W - PAD_X - 14 - tx),
              font=fonts.get("micro", "bold"), fill=WARN, anchor="lm")
    # 两张选择卡
    y0, h, gap = 252, 88, 16
    cw = (W - 2 * PAD_X - gap) // 2
    for i, c in enumerate(list(model.cards or ())[:2]):
        x0 = PAD_X + i * (cw + gap)
        draw.rounded_rectangle((x0, y0, x0 + cw, y0 + h), 16, fill=CARD_BG,
                               outline=STROKE, width=1)
        label_fg = OK if c.get("tone") == "ok" else TEXT_LOW
        draw.text((x0 + 17, y0 + 25),
                  _fit_text(draw, str(c.get("label") or ""), fonts.get("micro"), cw - 34),
                  font=fonts.get("micro"), fill=label_fg, anchor="lm")
        draw.text((x0 + 17, y0 + 55),
                  _fit_text(draw, str(c.get("title") or ""), fonts.get("l2", "bold"), cw - 34),
                  font=fonts.get("l2", "bold"), fill=TEXT_HI, anchor="lm")
    _hint(img, draw, fonts, model.hint, 365, font_key="micro")


def _page_timer_alert(img, draw, model: PageModel, fonts: FontCache):
    """D7 到点：时间到了 + 看锅提示卡 + 安全弱提示 + 再等一会儿/做好了。"""
    # 居中图标 + 主标题
    head_font = fonts.get("title", "bold")
    text = _fit_text(draw, model.headline or "时间到了", head_font, W - 2 * PAD_X)
    tw = draw.textlength(text, font=head_font)
    spr = fonts.icon("clock", 26, WARN)
    iw = spr.width if spr is not None else 0
    gap = 10 if spr is not None else 0
    x0 = (W - (iw + gap + tw)) / 2.0
    cy = 101
    if spr is not None:
        img.paste(spr, (int(x0), int(cy - spr.height / 2.0)), spr)
    draw.text((x0 + iw + gap, cy), text, font=head_font, fill=TEXT_HI, anchor="lm")
    _subtitle_line(img, draw, fonts, model.subtitle, 139, centered=True)
    # 大提示卡：看锅判断
    y0, h = 196, 88
    draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 14, fill=CARD_BG,
                           outline=STROKE, width=1)
    _warning_outline(draw, PAD_X + 31, y0 + 44, WARN, scale=0.75, width=2)
    card_font = fonts.get("aux")
    tx = PAD_X + 58
    lines = _fit_lines(draw, model.notice, card_font, W - PAD_X - 14 - tx, 2)
    for i, ln in enumerate(lines[:2]):
        draw.text((tx, 226 + i * 26), ln, font=card_font, fill=TEXT_HI, anchor="lm")
    # 安全弱提示条
    if model.muted_note:
        y0, h = 296, 34
        draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 10, fill=PANEL)
        _warning_outline(draw, PAD_X + 18, y0 + h / 2.0, TEXT_MID, scale=0.45, width=1)
        tx = PAD_X + 32
        draw.text((tx, y0 + h / 2.0),
                  _fit_text(draw, model.muted_note, fonts.get("micro"),
                            W - PAD_X - 14 - tx),
                  font=fonts.get("micro"), fill=TEXT_MID, anchor="lm")
    _hint(img, draw, fonts, model.hint, 353, font_key="micro")


def _page_sourcing(img, draw, model: PageModel, fonts: FontCache):
    """C1 检索中：只标阶段（连上/检索/整理），不做虚假进度。"""
    draw.ellipse((PAD_X, 64, PAD_X + 28, 92), outline=STEP_BG, width=3)
    head_font = fonts.get("l1", "bold")
    draw.text((61, 54), _fit_text(draw, model.headline or "联网找做法", head_font,
                                  W - 61 - PAD_X),
              font=head_font, fill=TEXT_HI, anchor="la")
    _subtitle_line(img, draw, fonts, model.subtitle or "正在网上找做法", 115)
    stages = (
        ("已连上网络", "done"),
        ("正在检索公开做法", "active"),
        ("整理成步骤和火候", "todo"),
    )
    for i, (label, kind) in enumerate(stages):
        cy = 171 + i * 44
        cx = PAD_X + 13.5
        if kind == "done":
            draw.ellipse((PAD_X, cy - 13, PAD_X + 27, cy + 13), fill=OK_SURFACE)
            _icon(img, fonts, "check", cx, cy, 13, OK, align="center")
            fg = OK
        else:
            draw.ellipse((PAD_X, cy - 13, PAD_X + 27, cy + 13), fill=RAISED)
            fg = LAVENDER if kind == "active" else TEXT_LOW
            draw.ellipse((cx - 6.5, cy - 6.5, cx + 6.5, cy + 6.5), outline=fg, width=1)
            draw.line((cx, cy, cx, cy - 4), fill=fg, width=1)
            draw.line((cx, cy, cx + 3, cy), fill=fg, width=1)
        draw.text((57, cy + 1), label, font=fonts.get("l2"), fill=fg, anchor="lm")
    # 冷调提示条（不抢红色告警通道）
    y0, h = 300, 34
    draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 10, fill=CARD_BG)
    _warning_outline(draw, PAD_X + 18, y0 + h / 2.0, TEXT_MID, scale=0.55, width=2)
    tx = PAD_X + 32
    draw.text((tx, y0 + h / 2.0),
              _fit_text(draw, model.notice, fonts.get("micro"), W - PAD_X - 14 - tx),
              font=fonts.get("micro"), fill=TEXT_MID, anchor="lm")
    _hint(img, draw, fonts, model.hint, 366, font_key="micro")


def _page_sourcing_failed(img, draw, model: PageModel, fonts: FontCache):
    """C3 检索失败：红色搜索圈 + 如实说明 + 换一道/回去荐菜两张卡。"""
    cx = W / 2.0
    draw.ellipse((cx - 28, 87, cx + 28, 143), fill=DANGER_SURFACE)
    _icon(img, fonts, model.icon or "search", cx, 115, 26, DANGER, align="center")
    _headline_block(img, draw, fonts, model.headline or "这个没找到可用做法", 171,
                    "title", centered=True)
    _subtitle_line(img, draw, fonts, model.subtitle, 211, centered=True)
    y0, h, gap = 252, 92, 16
    cw = (W - 2 * PAD_X - gap) // 2
    for i, c in enumerate(list(model.cards or ())[:2]):
        x0 = PAD_X + i * (cw + gap)
        draw.rounded_rectangle((x0, y0, x0 + cw, y0 + h), 16, fill=CARD_BG,
                               outline=STROKE, width=1)
        draw.text((x0 + 17, y0 + 23),
                  _fit_text(draw, str(c.get("label") or ""), fonts.get("micro"), cw - 34),
                  font=fonts.get("micro"), fill=TEXT_LOW, anchor="lm")
        draw.text((x0 + 17, y0 + 53),
                  _fit_text(draw, str(c.get("title") or ""), fonts.get("l2", "bold"), cw - 34),
                  font=fonts.get("l2", "bold"), fill=TEXT_HI, anchor="lm")
    _hint(img, draw, fonts, model.hint, 375, font_key="micro")


def _page_offline_dish(img, draw, model: PageModel, fonts: FontCache):
    """C4 断网不可用：红条 + 这道做不了 + 已缓存本地菜（点了直接做）。"""
    # 顶部红色提示条
    y0, h = 56, 38
    draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 10, fill=DANGER_SURFACE)
    icx = PAD_X + 18
    icy = y0 + h / 2.0
    _icon(img, fonts, "wifi", icx, icy, 15, DANGER, align="center")
    draw.line((icx - 7, icy - 6, icx + 7, icy + 6), fill=DANGER, width=2)
    tx = PAD_X + 31
    draw.text((tx, int(icy)),
              _fit_text(draw, model.danger_banner, fonts.get("micro", "bold"),
                        W - PAD_X - 14 - tx),
              font=fonts.get("micro", "bold"), fill=DANGER, anchor="lm")
    # 主标题（左对齐）+ 副标题
    head_font = fonts.get("title", "bold")
    draw.text((PAD_X, 109), _fit_text(draw, model.headline or "这道我做不了",
                                      head_font, W - 2 * PAD_X),
              font=head_font, fill=TEXT_HI, anchor="la")
    _subtitle_line(img, draw, fonts, model.subtitle, 169)
    # 已缓存本地菜
    draw.text((PAD_X, 243), "现在能做的（已缓存）", font=fonts.get("micro"),
              fill=TEXT_LOW, anchor="lm")
    y0, h, gap = 254, 84, 16
    cards = list(model.cards or ())[:2]
    cw = ((W - 2 * PAD_X - gap) // 2) if len(cards) != 1 else (W - 2 * PAD_X)
    for i, c in enumerate(cards):
        x0 = PAD_X + i * (cw + gap)
        draw.rounded_rectangle((x0, y0, x0 + cw, y0 + h), 14, fill=CARD_BG,
                               outline=STROKE, width=1)
        draw.text((x0 + 17, y0 + 28),
                  _fit_text(draw, str(c.get("name") or ""), fonts.get("l2", "bold"), cw - 34),
                  font=fonts.get("l2", "bold"), fill=TEXT_HI, anchor="lm")
        draw.text((x0 + 17, y0 + 58),
                  _fit_text(draw, str(c.get("sub") or ""), fonts.get("micro"), cw - 34),
                  font=fonts.get("micro"), fill=OK, anchor="lm")
    _hint(img, draw, fonts, model.hint, 365, font_key="micro")


def _page_confirm(img, draw, model: PageModel, fonts: FontCache):
    _banner(img, draw, fonts, model.banner or Scripts.WEB_SOURCE_NOTE, 52)
    _headline_block(img, draw, fonts, model.headline or "确认做法", 100, "hero")
    _subtitle_line(img, draw, fonts, model.subtitle, 154)
    points = [ln.lstrip("· ").strip() for ln in model.lines[:3]]
    y = 175
    for i, p in enumerate(points):
        draw.rounded_rectangle((PAD_X, y, W - PAD_X, y + 50), 12, fill=PANEL,
                               outline=STROKE, width=1)
        draw.text((PAD_X + 16, y + 25), str(i + 1), font=fonts.get("l2", "bold"),
                  fill=LAVENDER, anchor="lm")
        draw.text((PAD_X + 42, y + 25), _fit_text(draw, p, fonts.get("aux"), W - PAD_X - 42 - 14),
                  font=fonts.get("aux"), fill=TEXT_HI, anchor="lm")
        y += 56
    _hint(img, draw, fonts, model.hint, 376)


def _watch_status_bar(img, draw, fonts: FontCache, text: str):
    """E1–E3 顶栏下的绿色状态条：摄像头已打开 · 说「不用看了」我就关。"""
    if not text:
        return
    y0, h = 52, 32
    draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 10, fill=OK_SURFACE)
    iw = _icon(img, fonts, "camera", PAD_X + 14, y0 + h / 2.0, 16, OK)
    tx = PAD_X + 14 + iw + 8
    font = fonts.get("micro")
    draw.text((tx, int(y0 + h / 2.0)),
              _fit_text(draw, text, font, W - PAD_X - 14 - tx),
              font=font, fill=OK, anchor="lm")


def _dashed_round_rect(draw, box, r: float, color: tuple, width: int = 2,
                       dash: float = 7.0, gap: float = 5.0):
    """虚线圆角框（E2「没有取到锅」占位框）。"""
    import math
    x0, y0, x1, y1 = box
    r = min(r, (x1 - x0) / 2.0, (y1 - y0) / 2.0)
    pts: list = []

    def line(ax, ay, bx, by):
        n = max(1, int(math.hypot(bx - ax, by - ay)))
        for i in range(n):
            t = i / n
            pts.append((ax + (bx - ax) * t, ay + (by - ay) * t))

    def arc(cx, cy, a0, a1):
        n = max(2, int(abs(a1 - a0) / 360.0 * 2 * math.pi * r / 2.0) + 2)
        for i in range(n):
            a = math.radians(a0 + (a1 - a0) * i / n)
            pts.append((cx + math.cos(a) * r, cy + math.sin(a) * r))

    line(x0 + r, y0, x1 - r, y0)
    arc(x1 - r, y0 + r, -90, 0)
    line(x1, y0 + r, x1, y1 - r)
    arc(x1 - r, y1 - r, 0, 90)
    line(x1 - r, y1, x0 + r, y1)
    arc(x0 + r, y1 - r, 90, 180)
    line(x0, y1 - r, x0, y0 + r)
    arc(x0 + r, y0 + r, 180, 270)
    if not pts:
        return
    period = dash + gap
    acc = 0.0
    prev = pts[0]
    for p in pts[1:]:
        d = math.hypot(p[0] - prev[0], p[1] - prev[1])
        if d <= 0:
            continue
        if (acc % period) < dash:
            draw.line((prev[0], prev[1], p[0], p[1]), fill=color, width=width)
        acc += d
        prev = p


def _watch_heading(img, draw, model: PageModel, fonts: FontCache, sub_cy: int):
    """看火三态共用：左对齐 l1 主标题 + l2 副标题。"""
    head_font = fonts.get("l1", "bold")
    draw.text((PAD_X, 102),
              _fit_text(draw, model.headline, head_font, W - 2 * PAD_X),
              font=head_font, fill=TEXT_HI, anchor="la")
    sub_font = fonts.get("l2")
    draw.text((PAD_X, sub_cy),
              _fit_text(draw, model.subtitle, sub_font, W - 2 * PAD_X),
              font=sub_font, fill=TEXT_MID, anchor="lm")


def _page_watch_fire(img, draw, model: PageModel, fonts: FontCache):
    """看火刚开镜头、结果还没回来的过渡页。"""
    _watch_status_bar(img, draw, fonts, model.status)
    cx = W / 2.0
    draw.ellipse((cx - 26, 100, cx + 26, 152), fill=RAISED)
    _icon(img, fonts, "eye", cx - 11, 126, 22, LAVENDER)
    _headline_block(img, draw, fonts, model.headline or "看火中", 184, "hero", centered=True)
    _subtitle_line(img, draw, fonts, model.subtitle, 220, centered=True)
    _notice_card(img, draw, fonts, model.notice, 252, 60, icon="eye")
    _hint(img, draw, fonts, model.hint, 376)


def _page_watch_result(img, draw, model: PageModel, fonts: FontCache):
    """E1 看火结果：标题 + 琥珀火焰建议大卡 + 弱提示条 + 全宽「不用看了」。"""
    _watch_status_bar(img, draw, fonts, model.status)
    _watch_heading(img, draw, model, fonts, 164)
    y0, h = 200, 88
    draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 16, fill=CARD_BG,
                           outline=STROKE, width=1)
    _icon(img, fonts, "fire", PAD_X + 26, y0 + h / 2.0, 24, WARN)
    tx = PAD_X + 52
    card_font = fonts.get("aux")
    draw.text((tx, y0 + h / 2.0),
              _fit_text(draw, model.notice, card_font, W - PAD_X - 16 - tx),
              font=card_font, fill=TEXT_HI, anchor="lm")
    if model.muted_note:
        y1, h1 = 300, 34
        draw.rounded_rectangle((PAD_X, y1, W - PAD_X, y1 + h1), 10, fill=PANEL)
        _warning_outline(draw, PAD_X + 16, y1 + h1 / 2.0, TEXT_MID, scale=0.55, width=2)
        tx = PAD_X + 30
        draw.text((tx, int(y1 + h1 / 2.0)),
                  _fit_text(draw, model.muted_note, fonts.get("micro"),
                            W - PAD_X - 14 - tx),
                  font=fonts.get("micro"), fill=TEXT_MID, anchor="lm")
    _hint(img, draw, fonts, model.hint, 361, font_key="micro")


def _page_watch_blind(img, draw, model: PageModel, fonts: FontCache):
    """E2 看不到锅：占位虚线框 + 三条位置调整 + 不用看了/再看一次。"""
    _watch_status_bar(img, draw, fonts, model.status)
    _watch_heading(img, draw, model, fonts, 164)
    box = (PAD_X, 190, PAD_X + 228, 317)
    draw.rounded_rectangle(box, 14, fill=(0x18, 0x11, 0x2A))
    _dashed_round_rect(draw, box, 14, TEXT_LOW, width=2)
    cx = (box[0] + box[2]) / 2.0
    _icon(img, fonts, "eye_slash", cx, 240, 22, TEXT_LOW, align="center")
    draw.text((cx, 271), "没有取到锅", font=fonts.get("micro"), fill=TEXT_LOW,
              anchor="mm")
    tx = PAD_X + 240
    for i, (title, sub) in enumerate(list(model.guides or ())[:3]):
        ty = 201 + i * 46
        draw.text((tx, ty),
                  _fit_text(draw, str(title), fonts.get("l2", "bold"), W - tx - PAD_X),
                  font=fonts.get("l2", "bold"), fill=TEXT_HI, anchor="lm")
        draw.text((tx, ty + 24),
                  _fit_text(draw, str(sub), fonts.get("micro"), W - tx - PAD_X),
                  font=fonts.get("micro"), fill=TEXT_MID, anchor="lm")
    _hint(img, draw, fonts, model.hint, 350, font_key="micro")


def _page_watch_unclear(img, draw, model: PageModel, fonts: FontCache):
    """E3 看不准：琥珀描边大卡（不下结论）+ 不用看了/再看一次。"""
    _watch_status_bar(img, draw, fonts, model.status)
    _watch_heading(img, draw, model, fonts, 162)
    y0, h = 212, 88
    draw.rounded_rectangle((PAD_X, y0, W - PAD_X, y0 + h), 16, fill=WARN_SURFACE,
                           outline=WARN, width=1)
    _warning_outline(draw, PAD_X + 24, y0 + h / 2.0, WARN, scale=0.7, width=2)
    tx = PAD_X + 50
    card_font = fonts.get("aux")
    lines = _fit_lines(draw, model.notice, card_font, W - PAD_X - 16 - tx, 2)
    ly = y0 + h / 2.0 - (len(lines) - 1) * 13
    for ln in lines:
        draw.text((tx, ly), ln, font=card_font, fill=TEXT_HI, anchor="lm")
        ly += 26
    _hint(img, draw, fonts, model.hint, 348, font_key="micro")


def _page_rescue(img, draw, model: PageModel, fonts: FontCache):
    # 建议主文案（大字，最多两行）
    text = model.headline or (model.lines[0] if model.lines else "别慌，先关小火。")
    f = fonts.get("hero", "bold")
    lines = _fit_lines(draw, text, f, W - 2 * PAD_X, 2)
    y = 54
    for ln in lines:
        draw.text((PAD_X, y), ln, font=f, fill=TEXT_HI, anchor="la")
        y += 38
    _subtitle_line(img, draw, fonts, model.subtitle, y + 16)
    _notice_card(img, draw, fonts, model.notice, 200, 56, icon="warning", tone="warn")
    _hint(img, draw, fonts, model.hint, 376)


def _page_generic(img, draw, model: PageModel, fonts: FontCache):
    _headline_block(img, draw, fonts, model.headline or model.title or model.page, 70, "hero")
    y = 112
    font = fonts.get("aux")
    for text in model.lines[:6]:
        for ln in _fit_lines(draw, str(text), font, W - 2 * PAD_X, 1):
            draw.text((PAD_X, y), ln, font=font, fill=TEXT_MID, anchor="la")
            y += 26
    _hint(img, draw, fonts, model.hint, 376)


_PAGE_RENDERERS = {
    "disclaimer": _page_disclaimer,
    "idle": _page_idle,
    "recommend": _page_recommend,
    "recommend_none": _page_recommend_none,
    "recommend_blurry": _page_recommend_blurry,
    "prep": _page_prep,
    "cooking": _page_cooking,
    "paused": _page_paused,
    "done": _page_done,
    "online": _page_online,
    "error": _page_error,
    "offline": _page_offline,
    "camera_off": _page_camera_off,
    "skip_confirm": _page_skip_confirm,
    "timer_alert": _page_timer_alert,
    "sourcing": _page_sourcing,
    "sourcing_failed": _page_sourcing_failed,
    "offline_dish": _page_offline_dish,
    "confirm": _page_confirm,
    "watch_fire": _page_watch_fire,
    "watch_result": _page_watch_result,
    "watch_blind": _page_watch_blind,
    "watch_unclear": _page_watch_unclear,
    "rescue": _page_rescue,
}


def compose_image(model: PageModel, fonts: FontCache):
    """把页面模型画成一张 640×480 的 PIL 图（dev 存 PNG，device 推屏）。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    _topbar(img, draw, fonts, model)
    renderer = _PAGE_RENDERERS.get(model.page, _page_generic)
    renderer(img, draw, model, fonts)
    _draw_buttons(img, draw, model, fonts)
    return img


# --------------------------------------------------------------------------
# dev 自检：python -m app.runtime.screen
# --------------------------------------------------------------------------
def _demo() -> int:
    out = Path("run/screens")
    screen = Screen(out)
    samples = [
        ("disclaimer", {}, {"battery_pct": 82}, None),
        ("idle", {}, {"battery_pct": 82}, None),
        ("recommend", {"items": [], "ingredients": ["鸡蛋", "番茄"], "attempt": 1}, {},
         "recommend_recognizing"),
        ("recommend", {"ingredients": ["鸡蛋", "番茄", "小葱"], "items": [
            {"idx": 1, "name": "番茄炒蛋", "reason": "你有鸡蛋、番茄，可以做番茄炒蛋",
             "kind": "full", "tested": False},
            {"idx": 2, "name": "蛋炒饭", "reason": "你有鸡蛋，可以做蛋炒饭",
             "kind": "partial", "tested": False},
            {"idx": 3, "name": "紫菜蛋花汤", "reason": "你有鸡蛋，可以做紫菜蛋花汤",
             "kind": "full", "tested": False}]}, {"battery_pct": 80}, None),
        ("recommend_none", {"ingredients": ["榴莲"]}, {"battery_pct": 80}, None),
        ("recommend_blurry", {}, {"battery_pct": 78}, None),
        ("prep", {"name": "番茄炒蛋",
                  "ingredients": ["番茄 2个", "鸡蛋 3个", "盐 适量", "白糖 半勺到1勺"],
                  "prep_steps": ["番茄去皮切小块", "鸡蛋打散加一点盐"]}, {"battery_pct": 74}, None),
        ("cooking", {"name": "番茄炒蛋", "step": 2, "total": 5,
                     "text": "倒入蛋液，等边缘凝固再推", "governor": "中火",
                     "done_cue": "蛋液基本凝固，还有一点流动"},
         {"timer_sec": 72, "battery_pct": 74}, "cooking_timer"),
        ("cooking", {"name": "青椒肉丝", "step": 3, "total": 5,
                     "text": "下肉丝，快速划散到变色", "governor": "大火快炒",
                     "done_cue": "肉丝变白"},
         {"battery_pct": 74}, "cooking_no_timer"),
        ("cooking", {"name": "番茄炒蛋", "step": 2, "total": 5,
                     "text": "倒入蛋液，等边缘凝固再推", "governor": "中火",
                     "done_cue": "蛋液基本凝固", "timer_alert": True},
         {"timer_sec": 0, "battery_pct": 72}, "cooking_alert"),
        ("paused", {}, {"battery_pct": 74}, None),
        ("done", {"name": "番茄炒蛋"}, {"battery_pct": 46}, None),
        ("confirm", {"name": "青椒肉丝",
                     "points": ["里脊切细丝，加生抽和淀粉抓匀", "青椒去籽切丝，蒜切片",
                                "锅烧热放油，下肉丝划散"],
                     "source": "这是网上找的做法，我没亲手做过。"}, {"battery_pct": 76}, None),
        ("skip_confirm", {"step": 3, "total": 5, "next_step": 4,
                          "text": "下肉丝，快速划散到变色"}, {"battery_pct": 74}, None),
        ("timer_alert", {"step": 2, "total": 5, "duration": "1 分 30 秒",
                         "cue": "蛋液基本凝固"}, {"battery_pct": 74}, None),
        ("sourcing", {"name": "青椒肉丝"}, {"battery_pct": 76}, None),
        ("sourcing_failed", {}, {"battery_pct": 76}, None),
        ("offline_dish", {"name": "青椒肉丝", "dishes": ["番茄炒蛋", "蛋炒饭"]},
         {"offline": True, "battery_pct": 76}, None),
        ("watch_fire", {"step": 2, "total": 5}, {"battery_pct": 72}, "watch_fire_wait"),
        ("watch_result", {"step": 2, "total": 5,
                          "advice": "看起来火有点大，先把火拧小一圈，再看 10 秒。"},
         {"battery_pct": 72}, None),
        ("watch_blind", {"step": 2, "total": 5}, {"battery_pct": 72}, None),
        ("watch_unclear", {"step": 2, "total": 5,
                           "subtitle": "我看不太准，蒸汽挡住了锅面，我不能瞎猜。你自己看一眼更稳。"},
         {"battery_pct": 72}, None),
        ("rescue", {}, {"battery_pct": 72}, None),
        ("offline", {}, {"offline": True, "battery_pct": 64}, None),
        ("online", {"stage": "COOKING", "step": 2}, {"battery_pct": 66}, None),
        ("error", {"reason": "菜谱数据读取失败", "step": 2}, {"battery_pct": 58}, None),
        ("camera_off", {}, {"battery_pct": 80}, None),
    ]
    for page, data, flags, save_as in samples:
        m = screen.render(page, data, save_as=save_as, **flags)
        print("渲染 %-14s → %s.png（按钮 %s）" % (
            page, save_as or page, "、".join(b.label for b in m.buttons)))
    print("输出目录：%s" % out.resolve())
    return 0


if __name__ == "__main__":
    sys.exit(_demo())