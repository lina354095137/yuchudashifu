#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 摄像头适配（B7）。

隐私纪律（PRD §2.5）：摄像头**召唤式**——只在需要看菜/看火时开一次、抓一帧、立刻关，
不后台常开。因此本类不提供"保持打开"的接口，故意让常开变得别扭。

板上事实：640×480，打开 272ms、首帧 46ms、连续 17.2fps（B7 探针实测）。
抓一帧即刻释放，开销约 0.3s，用户说"帮我看下火"时完全可接受。
"""
from __future__ import annotations

import threading
from typing import Callable, Optional


def _default_factory(size=(640, 480)):
    from maix import camera

    return camera.Camera(width=size[0], height=size[1])


class CameraSource:
    """开一次 → 抓一帧 JPEG → 立刻关。失败返回空字节（上层如实说"看不到"）。"""

    def __init__(self, factory: Optional[Callable] = None, size=(640, 480),
                 logger=None) -> None:
        self._factory = factory or (lambda: _default_factory(size))
        self._size = size
        self._log = logger or (lambda msg: None)
        self._lock = threading.Lock()   # 看菜/看火/用户开镜头可能并发，串行化抓帧
        self.frames = 0

    def capture_jpeg(self) -> bytes:
        with self._lock:
            cam = None
            try:
                cam = self._factory()
                img = cam.read()
                # 板上实测（MaixCAM2，maix 4.x）：to_jpeg() **返回一个新的、已编码的 Image**，
                # 原图不变；取字节要对该返回值调用 to_bytes()。
                jpeg_img = img.to_jpeg() if hasattr(img, "to_jpeg") else img
                data = jpeg_img.to_bytes() if hasattr(jpeg_img, "to_bytes") else b""
                if not data or not data[:2] == b"\xff\xd8":
                    self._log("抓帧不是 JPEG（%d 字节），丢弃" % len(data or b""))
                    return b""
                self.frames += 1
                return bytes(data)
            except Exception as e:
                self._log("摄像头抓帧失败：%s" % e)
                return b""
            finally:
                if cam is not None:
                    try:
                        cam.close()
                    except Exception:
                        pass
