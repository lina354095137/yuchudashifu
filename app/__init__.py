#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 板端主应用包。

分层边界（架构 §6.1）：
- app/domain   纯业务逻辑（状态机/菜谱/话术），只用标准库，x86 可全测；
- app/runtime  设备相关（屏幕/音频/摄像头/触摸），dev profile 用替身；
- app/dialogue 语音协议与分发（o Realtime / asr / tts / tools）；
- app/vision   视觉识别（MiniCPM-V 客户端 / 食材 / 看火）；
- app/services 应用服务（F7 检索与抽取 / 文本模型 / 网络）。
"""
