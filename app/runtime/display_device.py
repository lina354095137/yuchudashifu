#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 真屏渲染（B7）。

事实（2026-12-24 上板实测，板 10.48.187.141）：
- 板端 `display.Display()` 在 launcher 占用 VO 时报 `VO init failed`；
  必须先 `systemctl stop launcher`（部署脚本与 systemd 单元已固化这一步）；
- 屏幕 **640×480 横屏**，与 `04-screen-ui` 的版面完全一致，无需旋转；
- 板端自带 Pillow 12，因此**真屏与 dev 共用同一套排版代码**（`screen.compose_image`），
  本机看到的版式就是板上的版式，不存在"两套 UI 各画一版"的偏差；
- 图像上屏路径：PIL.Image → numpy(RGB) → `maix.image.cv2image(arr, bgr=False)` → `disp.show()`。
"""
from __future__ import annotations

import sys
from typing import Callable, Optional

from .screen import FontCache, PageModel, build_page, compose_image, layout


class DeviceScreen:
    """真屏渲染器：接口与 `screen.Screen` 完全一致（render 返回 PageModel）。

    device / converter 都可注入，单测里用假对象验证「排版 → 上图 → 上屏」三段流程，
    不需要真的板子。
    """

    def __init__(self, device, fonts: Optional[FontCache] = None,
                 converter: Optional[Callable] = None, enabled: bool = True) -> None:
        self._device = device
        self.fonts = fonts or FontCache()
        self._converter = converter or pil_to_maix_image
        self._enabled = enabled
        self._last: Optional[PageModel] = None
        self.frames = 0

    @property
    def last_model(self) -> Optional[PageModel]:
        return self._last

    def size(self) -> tuple:
        try:
            return int(self._device.width()), int(self._device.height())
        except Exception:
            return (0, 0)

    def render(self, page: str, data: Optional[dict] = None, *,
               save_as: Optional[str] = None, **flags) -> PageModel:
        """生成页面模型并推屏。屏幕出错只记日志，绝不中断做菜流程。"""
        model = layout(build_page(page, data, **flags))
        self._last = model
        if not self._enabled:
            return model
        try:
            self._device.show(self._converter(compose_image(model, self.fonts)))
            self.frames += 1
        except Exception as e:
            print("[屏幕] 真屏渲染失败：%s" % e, file=sys.stderr)
        return model

    def close(self) -> None:
        try:
            self._device.close()
        except Exception:
            pass


def pil_to_maix_image(pil_img):
    """PIL.Image → maix.image.Image。板端 numpy 与 cv2image 均在（B7 实测）。"""
    from maix import image as mimage

    try:
        import numpy as np
    except ImportError:                     # 板端有 numpy；没有则退回逐字节拷贝
        np = None
    rgb = pil_img.convert("RGB")
    if np is None:
        return mimage.from_bytes(rgb.tobytes(), rgb.width, rgb.height,
                                 format=mimage.Format.FMT_RGB888)
    arr = np.asarray(rgb, dtype=np.uint8)
    return mimage.cv2image(arr, bgr=False, copy=True)


def open_maix_display():
    """打开真屏。launcher 未让位时抛 RuntimeError，由调用方决定重试或退出。"""
    from maix import display

    try:
        return display.Display()
    except Exception as e:
        raise RuntimeError(
            "屏幕初始化失败（%s）。多半是 launcher 仍占用显示："
            "先执行 systemctl stop launcher" % e)
