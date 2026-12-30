# 御厨大师傅 · services 层：F7 检索与抽取 / 文本模型 / 网络探活
from __future__ import annotations

import ssl
from typing import Optional


def ssl_context() -> Optional[ssl.SSLContext]:
    """HTTPS 用的 SSL 上下文。

    板上实测：systemd 环境下系统 CA 找不到签发者（日志里是
    `unable to get local issuer certificate`），同一段代码在 root 交互 shell 却正常。
    必须显式用 certifi 的 CA 包；没有 certifi 才退回系统默认。
    """
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()
