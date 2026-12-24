#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 屏幕渲染（B4）。

分两层，互不污染：
1. **页面模型层**（纯 Python，无第三方依赖）：把 FSM 的 `show(page, **data)` 翻译成
   `PageModel`（标题 / 正文 / 进度 / 按钮 / 角标 / 告警通道）。按钮自带 Intent，
   触摸与语音映射到同一套意图（架构 D8）。本层可在任何机器上单测。
2. **渲染层**：dev profile 用 Pillow 输出 PNG，便于本机验收与截图留档；
   device profile 的真屏输出在 B7 接 maix display，接口不变。

视觉依据 `04-screen-ui/A-tokens.md`（A 紫色品牌）：
- 640×480，左右安全边距 20，底 18；
- 告警五层线索：整词 + 图标位 + 2.5 px 描边 + 提亮文字 + 颜色，本层至少保证
  文案整词、描边、文字提亮三层，颜色不作为唯一线索；
- 摄像头关 / 网络断常驻顶栏角标，任何页面不被覆盖。
"""
from __future__ import annotations

import io
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from ..domain.scripts import Scripts
from ..events import Intent

W, H = 640, 480
PAD_X = 20
PAD_BOTTOM = 18
STATUS_H = 50
DISCLAIMER = "给意见不担责；我不做安全监护，离开厨房前请关火。"

# ---- 颜色 token（A 紫色品牌）----
BG_GLOW = (0x4A, 0x31, 0x80)
BG_MID = (0x2B, 0x1B, 0x4E)
BG_DEEP = (0x17, 0x0F, 0x2B)
SURFACE = (0x37, 0x28, 0x58)
SURFACE_2 = (0x3C, 0x2C, 0x5C)
TEXT_1 = (0xF8, 0xF3, 0xFF)
TEXT_2 = (0xCD, 0xBB, 0xEA)
TEXT_3 = (0xB7, 0xA6, 0xD8)
BRAND = (0xB9, 0x8C, 0xFF)
BRAND_INK = (0xE7, 0xDA, 0xFF)
BTN_FROM = (0xCD, 0xAE, 0xFF)
BTN_TO = (0x9C, 0x6B, 0xFF)
BTN_INK = (0x1C, 0x10, 0x36)
ALERT = (0xFF, 0x7D, 0x6E)
ALERT_INK = (0xFF, 0xC4, 0xBC)
ALERT_SURFACE = (0x35, 0x12, 0x1E)
ALERT_LINE = (0xFF, 0x9D, 0x92)
OK = (0x62, 0xE3, 0xAC)
NOTICE_INK = (0xC9, 0xD6, 0xF2)
NOTICE_SURFACE = (0x1B, 0x24, 0x40)
BORDER = (0x4A, 0x3D, 0x68)

ALERT_TIMER = "timer"      # 到点：红色通道
ALERT_SAFETY = "safety"    # 关火：红色通道
ALERT_NOTICE = "notice"    # 断网/降级：冷调，不进红色通道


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
    preview: Optional[bytes] = None   # 刚抓到的一帧 JPEG（让用户看见「我看的是什么」）

    def button_intents(self) -> tuple:
        return tuple(b.intent for b in self.buttons)


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _items(data: dict) -> list:
    raw = data.get("items") or []
    out = []
    for i, item in enumerate(raw):
        if isinstance(item, dict):
            reason = str(item.get("reason") or "")
            # 理由里「可以做X」与本行菜名重复，去掉；再按一行能放下的长度收敛
            brief = reason.split("，可以做")[0].strip()
            out.append((item.get("idx") or i + 1, str(item.get("name") or ""),
                        _clip(brief, 16)))
        else:
            out.append((i + 1, str(item), ""))
    return out


def build_page(page: str, data: Optional[dict] = None, *,
               camera_off: bool = False, offline: bool = False,
               timer_sec: Optional[int] = None,
               preview: Optional[bytes] = None,
               voice_off: bool = False) -> PageModel:
    """把 show(page, **data) 翻译成页面模型。未知页给通用兜底页，绝不抛异常。"""
    d = dict(data or {})
    chips: list = []
    if camera_off:
        chips.append("摄像头 关")
    if voice_off:
        chips.append("语音未开")
    if offline:
        chips.append("网络断开")
    base = dict(chips=tuple(chips), timer_sec=timer_sec, preview=preview)

    if page == "idle":
        return PageModel(
            page=page, title="想做点什么？",
            lines=("把菜摆到镜头前，或者直接报个菜名。",),
            buttons=(Button("开始做饭", Intent.START_RECOMMEND, primary=True),),
            **base)
    if page == "recommend":
        items = _items(d)
        lines = tuple("· %s%s" % (name, ("　" + reason) if reason else "") for _, name, reason in items) \
            or ("把菜往镜头前放一点，我先看一眼。",)
        buttons = [
            Button("第%d个" % idx, Intent.SELECT_DISH, {"index": idx})
            for idx, _, _ in items[:3]
        ]
        buttons.append(Button("重看一次", Intent.START_RECOMMEND))
        return PageModel(page=page, title="能做的菜", lines=lines,
                         buttons=tuple(buttons), **base)
    if page == "prep":
        ingredients = [str(x) for x in (d.get("ingredients") or [])]
        prep = [str(x) for x in (d.get("prep_steps") or [])]
        lines = tuple(ingredients) or ("按我说的把料备齐。",)
        footer = ("再处理：" + "；".join(prep)) if prep else DISCLAIMER
        return PageModel(page=page, title="备料 · %s" % (d.get("name") or ""),
                         lines=lines,
                         buttons=(Button("备好了", Intent.PREP_DONE, primary=True),),
                         footer=footer, **base)
    if page == "cooking":
        step = int(d.get("step") or 0)
        total = int(d.get("total") or 0)
        # 正文只放「这一步做什么」；火候/出锅信号进脚注，避免大字挤掉关键信息
        meta: list = []
        if d.get("governor"):
            meta.append("火：%s" % d["governor"])
        if d.get("done_cue"):
            meta.append("看到%s就行" % d["done_cue"])
        meta.append("离开厨房前请关火。")
        lines: list = [str(d.get("text") or "")]
        if d.get("timer_alert"):
            chips.insert(0, "到点")
        buttons = (
            Button("好了", Intent.NEXT, primary=True),
            Button("上一步", Intent.BACK),
            Button("等下", Intent.PAUSE),
            Button("跳过", Intent.SKIP),
            Button("帮我看火", Intent.WATCH_FIRE),
        )
        return PageModel(
            page=page, title="第%d步 / 共%d步" % (step, total) if total else "做菜",
            lines=tuple(lines), buttons=buttons, progress=(step, total),
            alert=(ALERT_TIMER if d.get("timer_alert") else None),
            text_size="step", chips=tuple(chips), timer_sec=timer_sec,
            preview=preview,
            footer=" · ".join(meta))
    if page == "paused":
        return PageModel(
            page=page, title="先停一下",
            lines=("火先看着，说「继续」就接着来。",),
            buttons=(Button("继续", Intent.RESUME, primary=True),
                     Button("结束", Intent.END)),
            **base)
    if page == "done":
        return PageModel(
            page=page, title="做好了",
            lines=("装盘吧。离开厨房前记得关火。",),
            buttons=(Button("再来一道", Intent.START_RECOMMEND, primary=True),
                     Button("结束", Intent.END)),
            alert=ALERT_SAFETY, text_size="display", **base)
    if page == "sourcing":
        return PageModel(
            page=page, title="上网找 %s 的做法" % (d.get("name") or ""),
            lines=("正在找，找不到我就直说。",),
            buttons=(Button("等下", Intent.PAUSE),),
            **base)
    if page == "confirm":
        points = [str(x) for x in (d.get("points") or [])]
        return PageModel(
            page=page, title="确认 · %s" % (d.get("name") or ""),
            lines=tuple("· " + p for p in points) or ("步骤我念一遍。",),
            buttons=(Button("可以", Intent.CONFIRM_YES, primary=True),
                     Button("换一道", Intent.CONFIRM_NO)),
            footer=str(d.get("source") or Scripts.WEB_SOURCE_NOTE), **base)
    if page == "watch_fire":
        return PageModel(
            page=page, title="看火中",
            lines=("看着锅，别走开。",),
            buttons=(Button("好了不用看了", Intent.STOP_WATCH, primary=True),),
            **base)
    if page == "rescue":
        return PageModel(
            page=page, title="救场",
            lines=(str(d.get("symptom") or "别慌，先关小火。"),),
            buttons=(Button("直接说办法", Intent.CONFIRM_NO, primary=True),),
            alert=ALERT_SAFETY, **base)
    if page == "offline":
        return PageModel(
            page=page, title="网络断开",
            lines=(Scripts.OFFLINE,),
            buttons=(Button("结束", Intent.END),),
            alert=ALERT_NOTICE, **base)
    if page == "camera_off":
        return PageModel(
            page=page, title="摄像头已关",
            lines=("要用摄像头时说「开摄像头」。",),
            buttons=(Button("结束", Intent.END),),
            **base)
    # 未知页：如实显示，不崩
    body = tuple("%s=%s" % (k, v) for k, v in d.items()) or ("（无内容）",)
    return PageModel(page=page, title=page, lines=body,
                     buttons=(Button("返回", Intent.PAUSE),), **base)


# --------------------------------------------------------------------------
# 布局（与渲染分离，便于测试按钮命中）
# --------------------------------------------------------------------------
MINI_H = 46
BIG_H = 84
GAP = 10


def layout(model: PageModel) -> PageModel:
    """给按钮填 rect。大按钮在下、mini 按钮在上；并排不超过 2 个大按钮。"""
    primaries = [b for b in model.buttons if b.primary]
    minis = [b for b in model.buttons if not b.primary]
    y = H - PAD_BOTTOM - 16 - 6          # 从脚注往上
    positioned: dict = {}

    if primaries:
        y -= BIG_H
        n = min(len(primaries), 2)
        w = (W - 2 * PAD_X - GAP * (n - 1)) // n
        for i, b in enumerate(primaries):
            positioned[id(b)] = (PAD_X + i * (w + GAP), y, w, BIG_H)
        y -= GAP
    if minis:
        y -= MINI_H
        n = len(minis)
        w = (W - 2 * PAD_X - 8 * (n - 1)) // n
        for i, b in enumerate(minis):
            positioned[id(b)] = (PAD_X + i * (w + 8), y, w, MINI_H)

    buttons = tuple(
        Button(label=b.label, intent=b.intent, args=b.args, primary=b.primary,
               rect=positioned.get(id(b), (0, 0, 0, 0)))
        for b in model.buttons
    )
    return PageModel(
        page=model.page, title=model.title, lines=model.lines, buttons=buttons,
        chips=model.chips, progress=model.progress, timer_sec=model.timer_sec,
        alert=model.alert, footer=model.footer, text_size=model.text_size,
        preview=model.preview)


# --------------------------------------------------------------------------
# 渲染（Pillow）
# --------------------------------------------------------------------------
_FONT_CANDIDATES = (
    # 板端（MaixCAM2）实测可用：思源黑体；sans.ttf 同为中文可显示字体（B7 验证）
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

_SIZES = {"display": 54, "step": 36, "body": 24, "h2": 30,
          "btn": 29, "meta": 20, "label": 18, "micro": 16, "timer": 46}


def resolve_font_path(explicit: Optional[str] = None) -> str:
    for cand in ((explicit,) if explicit else ()) + (os.environ.get("YQ_FONT_PATH"),) + _FONT_CANDIDATES:
        if cand and Path(cand).is_file():
            return cand
    raise ScreenError("找不到中文字体：请设置 YQ_FONT_PATH 指向一个 .ttf/.ttc")


_CJK_HINTS = ("sourcehansans", "noto", "msyh", "simhei", "wqy", "cjk", "hei", "song")


def font_looks_cjk(path: str) -> bool:
    """粗判字体文件是否带中文字形（按文件名）。

    不追求严谨：目的只是**在字体退化成西文字体时大声报警**，
    避免整屏中文变成方块还以为是"渲染成功"（板上实测踩过这个坑）。
    """
    name = Path(path or "").name.lower()
    return any(h in name for h in _CJK_HINTS) or name.startswith("sans")


class FontCache:
    """字体缓存：dev（PNG）与 device（真屏）共用同一套字号与字体文件。"""

    def __init__(self, font_path: Optional[str] = None) -> None:
        self.font_path = font_path
        self._fonts: dict = {}

    def get(self, size_key: str):
        from PIL import ImageFont
        size = _SIZES.get(size_key, 24)
        key = (size_key, size)
        if key not in self._fonts:
            if self.font_path is None:
                self.font_path = resolve_font_path()
            self._fonts[key] = ImageFont.truetype(self.font_path, size)
        return self._fonts[key]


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


def compose_image(model: PageModel, fonts: FontCache):
    """把页面模型画成一张 640×480 的 PIL 图（dev 存 PNG，device 推屏）。"""
    from PIL import Image, ImageDraw

    img = _background()
    draw = ImageDraw.Draw(img)

    # 顶栏：品牌名 + 常驻角标
    draw.text((PAD_X, 14), "御厨大师傅", font=fonts.get("label"), fill=TEXT_3)
    x = W - PAD_X
    for chip in reversed(model.chips):
        f = fonts.get("label")
        w = draw.textlength(chip, font=f) + 20
        x -= w
        _chip(draw, (x, 10, x + w, 40), chip, f)
        x -= 8

    # 标题 + 进度
    big_title = model.text_size == "display"
    draw.text((PAD_X, 50 if big_title else 54), model.title,
              font=fonts.get("display" if big_title else "h2"), fill=TEXT_1)
    y = 126 if big_title else 94
    if model.progress and model.progress[1]:
        cur, total = model.progress
        bar_y = 96
        draw.rounded_rectangle((PAD_X, bar_y, W - PAD_X, bar_y + 8), 4, fill=SURFACE_2)
        w = int((W - 2 * PAD_X) * min(1.0, cur / float(total)))
        if w > 0:
            draw.rounded_rectangle((PAD_X, bar_y, PAD_X + max(w, 8), bar_y + 8), 4,
                                   fill=(ALERT if model.alert == ALERT_TIMER else BRAND))
        y = bar_y + 22

    if model.timer_sec:
        _timer_card(draw, model.timer_sec, fonts.get("timer"), fonts.get("label"))

    # 镜头预览：把「我刚看到的那一帧」贴出来，用户才知道系统在看什么
    photo_size = (232, 174) if model.page in ("recommend", "prep") else (168, 126)
    photo_box = _preview_card(img, model.preview, fonts, photo_size) if model.preview else None

    # 正文区（到第一个按钮上方）；有计时卡/预览图时正文让位，不重叠
    btn_top = min((b.rect[1] for b in model.buttons if b.rect[3]), default=H - 100)
    body_bottom = btn_top - GAP
    right = W - PAD_X
    if photo_box is not None:
        right = min(right, photo_box[0] - 14)
    if model.timer_sec and photo_box is None and (right - PAD_X) > 420:
        right = W - PAD_X - 174 - 14
    box = (PAD_X, y, right, body_bottom)
    if model.alert == ALERT_NOTICE:
        _alert_card(draw, box, fonts.get("body"), model.lines, "body",
                    NOTICE_SURFACE, NOTICE_INK, NOTICE_INK, None, dashed=False)
    elif model.alert == ALERT_SAFETY:
        _alert_card(draw, box, fonts.get("step") if model.text_size == "step"
                    else fonts.get("body"), model.lines, model.text_size,
                    ALERT_SURFACE, ALERT_LINE, ALERT_INK, None)
    else:
        # 到点（ALERT_TIMER）只靠顶栏整词角标 + 进度条变色，正文仍留给步骤
        _body(draw, box, model, fonts.get(model.text_size),
              small_font=fonts.get("meta") if model.text_size == "step" else None)

    # 按钮
    for b in model.buttons:
        if b.rect[3]:
            _button(img, draw, b, fonts.get("btn"), fonts.get("meta"))
    if model.footer:
        draw.text((PAD_X, H - PAD_BOTTOM - 14), model.footer,
                  font=fonts.get("micro"), fill=TEXT_3)
    return img


def _background():
    from PIL import Image
    small = Image.new("RGB", (64, 48))
    px = small.load()
    for y in range(48):
        for x in range(64):
            # 右上偏亮 → 左下偏暗
            t = (x / 63.0 * 0.45 + (1 - y / 47.0) * 0.55)
            px[x, y] = _mix(BG_DEEP, BG_MID, min(1.0, t * 0.7))
            if y < 14 and x > 34:
                px[x, y] = _mix(px[x, y], BG_GLOW, 0.45)
    return small.resize((W, H), Image.BILINEAR)


def _mix(a, b, t: float):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def _chip(draw, box, text, font, fill=ALERT_SURFACE, ink=ALERT_INK):
    draw.rounded_rectangle(box, 9, fill=fill)
    draw.text((box[0] + 10, box[1] + 7), text, font=font, fill=ink)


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


def _body(draw, box, model: PageModel, font, small_font=None):
    """正文。第一行是「这一步做什么」（大字），其余是火候/出锅信号（小字）。"""
    x0, y0, x1, y1 = box
    max_w = x1 - x0
    y = y0 + 6
    shown = 0
    last = (x0, y)
    for i, text in enumerate(model.lines):
        f = font if (i == 0 or small_font is None) else small_font
        line_h = int(f.size * (1.3 if model.text_size == "step" else 1.5))
        for sub in _wrap(draw, text, f, max_w):
            if y + line_h > y1:
                _ellipsis(draw, font, last)
                return
            draw.text((x0, y), sub, font=f, fill=TEXT_1 if i == 0 else TEXT_2)
            last = (x0 + draw.textlength(sub, font=f) + 4, y)
            y += line_h
            shown += 1
    if shown == 0:
        draw.text((x0, y), "…", font=font, fill=TEXT_2)


def _ellipsis(draw, font, at):
    """被裁掉的行在末尾补省略号，而不是另起一行。"""
    draw.text(at, "…", font=font, fill=TEXT_3)


def _alert_card(draw, box, font, lines: Iterable[str], text_size: str,
                surface, line_color, ink, pulse_color=None, dashed: bool = True):
    x0, y0, x1, y1 = box
    draw.rounded_rectangle((x0, y0, x1, y1), 22, fill=surface,
                           outline=line_color, width=2 if dashed else 1)
    if pulse_color:
        draw.rounded_rectangle((x0, y0 + 18, x0 + 5, y1 - 18), 2, fill=pulse_color)
    line_h = int(font.size * (1.3 if text_size == "step" else 1.5))
    y = y0 + 22
    for text in lines:
        for sub in _wrap(draw, str(text), font, x1 - x0 - 44):
            if y + line_h > y1 - 10:
                return
            draw.text((x0 + 26, y), sub, font=font, fill=ink)
            y += line_h
        y += 6


def _timer_card(draw, seconds: int, font, label_font):
    x1 = W - PAD_X
    x0 = x1 - 174
    draw.rounded_rectangle((x0, 104, x1, 196), 22, fill=SURFACE, outline=BORDER, width=1)
    draw.text((x0 + 18, 116), "这步还剩", font=label_font, fill=TEXT_3)
    m, s = divmod(max(0, int(seconds)), 60)
    draw.text((x0 + 18, 142), "%d:%02d" % (m, s), font=font, fill=BRAND_INK)


def _preview_card(img, jpeg: bytes, fonts, size=(232, 174)):
    """右上贴一帧镜头画面（等比裁切 + 圆角边框）。解码失败就静默跳过。

    返回贴图框 (x0, y0, x1, y1)，供正文让位；失败返回 None。
    """
    try:
        from PIL import Image, ImageDraw, ImageOps
        photo = Image.open(io.BytesIO(jpeg)).convert("RGB")
    except Exception:
        return None
    w, h = size
    x1 = W - PAD_X
    y0 = 56
    x0 = x1 - w
    box = (x0, y0, x1, y0 + h)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(box, 10, fill=SURFACE)
    inner = (w - 6, h - 6)
    img.paste(ImageOps.fit(photo, inner, method=Image.BILINEAR), (x0 + 3, y0 + 3))
    draw.rounded_rectangle(box, 10, outline=BORDER, width=2)
    draw.text((x0 + 8, y0 + h - 22), "镜头里", font=fonts.get("micro"), fill=TEXT_2)
    return box


def _button(img, draw, b: Button, font, meta_font):
    from PIL import Image, ImageDraw
    x0, y0, x1, y1 = b.rect[0], b.rect[1], b.rect[0] + b.rect[2], b.rect[1] + b.rect[3]
    if b.primary:
        w, h = x1 - x0, y1 - y0
        grad = Image.new("RGB", (w, h))
        for yy in range(h):
            grad.paste(_mix(BTN_FROM, BTN_TO, yy / float(max(1, h - 1))), (0, yy, w, yy + 1))
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), 20, fill=255)
        img.paste(grad, (x0, y0), mask)
        tw = draw.textlength(b.label, font=font)
        draw.text(((x0 + x1 - tw) / 2, y0 + (h - font.size) / 2 - 2),
                  b.label, font=font, fill=BTN_INK)
    else:
        draw.rounded_rectangle((x0, y0, x1, y1), 14, fill=SURFACE,
                               outline=(0x5A, 0x4A, 0x7A), width=2)
        tw = draw.textlength(b.label, font=meta_font)
        draw.text(((x0 + x1 - tw) / 2, y0 + (b.rect[3] - meta_font.size) / 2),
                  b.label, font=meta_font, fill=TEXT_1)


# --------------------------------------------------------------------------
# dev 自检：python -m app.runtime.screen
# --------------------------------------------------------------------------
def _demo() -> int:
    out = Path("run/screens")
    screen = Screen(out)
    samples = [
        ("idle", {}, {}, None),
        ("recommend", {"items": [
            {"idx": 1, "name": "青椒肉丝", "reason": "你有青椒、里脊"},
            {"idx": 2, "name": "番茄炒蛋", "reason": "你有番茄、鸡蛋"}]}, {}, None),
        ("prep", {"name": "青椒肉丝",
                  "ingredients": ["猪里脊 200克", "青椒 2个", "生抽 1勺"],
                  "prep_steps": ["里脊切丝腌十分钟"]}, {}, None),
        ("cooking", {"step": 2, "total": 5, "text": "青椒去籽切丝，蒜切片。",
                     "governor": "大火"}, {"timer_sec": 90}, "cooking_timer"),
        ("cooking", {"step": 3, "total": 5, "text": "锅烧热放油，下肉丝快速划散，变白就盛出来。",
                     "governor": "中大火", "done_cue": "肉丝变白", "timer_alert": True},
         {}, "cooking_alert"),
        ("confirm", {"name": "青椒肉丝",
                     "points": ["里脊切细丝，加生抽和淀粉抓匀", "青椒去籽切丝，蒜切片",
                                "锅烧热放油，下肉丝划散"],
                     "source": "这是网上找的做法，我没亲手做过。"}, {}, None),
        ("paused", {}, {}, None),
        ("done", {}, {}, None),
        ("offline", {}, {"offline": True, "camera_off": True}, None),
    ]
    for page, data, flags, save_as in samples:
        m = screen.render(page, data, save_as=save_as, **flags)
        print("渲染 %-14s → %s.png（按钮 %s）" % (
            page, save_as or page, "、".join(b.label for b in m.buttons)))
    print("输出目录：%s" % out.resolve())
    return 0


if __name__ == "__main__":
    sys.exit(_demo())
