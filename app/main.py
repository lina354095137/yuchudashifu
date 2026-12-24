#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 主运行时装配入口（B0 最小骨架）。

B0 只负责「可启动、可观测」：加载配置、初始化日志、打印启动摘要。
后续批次按架构 §6.3 在此装配 FSM、屏幕、语音等服务与主循环。

启动方式：
    cd yuchu
    python -m app.main          # dev profile，纯本地，无需 Key
"""
from __future__ import annotations

import logging
import os
import sys
from typing import Optional

from .config import AppConfig, ConfigError, find_env_file, load_config

logger = logging.getLogger("yuchu")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stderr,
    )


def build_startup_summary(cfg: AppConfig) -> str:
    """启动摘要。铁律：不打印任何 Key 明文。"""
    bocha_state = "已配置" if cfg.bocha_api_key else "未配置"
    model_key_state = "已配置" if cfg.api_key else "未配置"
    return (
        "御厨大师傅启动 | profile=%s | offline=%s | api_base=%s"
        " | 视觉=%s | 文本=%s | 实时语音=%s | 模型Key=%s | 博查Key=%s"
        % (cfg.profile, "是" if cfg.offline else "否", cfg.api_base,
           cfg.model_v, cfg.model_text, cfg.model_o, model_key_state, bocha_state)
    )


def main() -> int:
    try:
        cfg = load_config(env=os.environ, env_file=find_env_file())
    except ConfigError as e:
        # 日志系统尚未建立，直接落 stderr；返回码 2 表示配置错误
        print("[配置错误] %s" % e, file=sys.stderr)
        return 2

    setup_logging(cfg.log_level)
    logger.info(build_startup_summary(cfg))
    if cfg.env_file_used:
        logger.info("已加载 .env：%s（值不打印）", cfg.env_file_used)
    if cfg.offline:
        logger.info("YQ_OFFLINE=1：纯本地链路，云端能力默认关闭")
    logger.info("B0 骨架就绪：FSM / 屏幕 / 语音将在后续批次装配")
    return 0


if __name__ == "__main__":
    sys.exit(main())
