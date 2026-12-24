#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 视觉模型客户端（B6）。

只用「单帧 + 一句话提问 → 结构化 JSON」这一种用法，不做多轮对话：
- 板端 447MB 内存，每帧都独立判断，判完即弃（PRD §2.5 召唤式开摄像头）；
- 返回原文由调用方校验，本层不猜测、不补全；
- 无 Key 时用 MockVLM，显式 `is_mock=True`，界面与日志如实标注。

接口与 MiniCPM-V 的 OpenAI 兼容 chat/completions 对齐（图片走 image_url data URI）。
"""
from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from typing import Callable, Optional


class VLMError(RuntimeError):
    """视觉模型不可用或返回不可解析。"""


class VLM:
    name = "base"
    is_mock = False

    def ask(self, jpeg: bytes, prompt: str, max_tokens: int = 400) -> str:
        raise NotImplementedError


# --------------------------------------------------------------------------
# Mock：确定性的固定回答，供本机开发与离线演示
# --------------------------------------------------------------------------
_MOCK_INGREDIENTS = {
    "items": [
        {"name": "青椒", "confidence": "high"},
        {"name": "猪里脊", "confidence": "medium"},
        {"name": "蒜", "confidence": "low"},
    ]
}
_MOCK_WOK = {
    "visible": True,
    "confidence": "medium",
    "findings": ["油面有轻微烟", "边缘略深"],
    "advice": "火有点大，往小拧一点，先翻一下。",
}


class MockVLM(VLM):
    name = "mock"
    is_mock = True

    def ask(self, jpeg: bytes, prompt: str, max_tokens: int = 400) -> str:
        if "食材" in prompt:
            return json.dumps(_MOCK_INGREDIENTS, ensure_ascii=False)
        if "火" in prompt or "救" in prompt:
            return json.dumps(_MOCK_WOK, ensure_ascii=False)
        return "{}"


# --------------------------------------------------------------------------
# 真实客户端
# --------------------------------------------------------------------------
def _default_post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise VLMError("视觉模型返回 HTTP %s" % e.code)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise VLMError("视觉模型连接失败：%s" % e)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise VLMError("视觉模型返回的不是合法 JSON")
    if not isinstance(data, dict):
        raise VLMError("视觉模型返回结构异常")
    return data


class VLMApi(VLM):
    name = "api"
    is_mock = False

    def __init__(self, api_base: str, model: str, api_key: str,
                 timeout: float = 20,
                 post_json: Optional[Callable] = None) -> None:
        self._endpoint = (api_base or "").rstrip("/") + "/chat/completions"
        self._model = model
        self._api_key = (api_key or "").strip()
        self._timeout = timeout
        self._post = post_json or _default_post_json

    def ask(self, jpeg: bytes, prompt: str, max_tokens: int = 400) -> str:
        if not self._api_key:
            raise VLMError("未配置模型 Key（YQ_API_KEY）")
        if not jpeg or not jpeg.startswith(b"\xff\xd8"):
            raise VLMError("需要一张 JPEG 帧")
        uri = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
        payload = {
            "model": self._model,
            "temperature": 0,
            "max_tokens": max_tokens,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": uri}},
                ],
            }],
        }
        headers = {"Authorization": "Bearer %s" % self._api_key,
                   "Content-Type": "application/json"}
        try:
            raw = self._post(self._endpoint, payload, headers, self._timeout)
        except VLMError:
            raise
        except Exception as e:   # 外部边界
            raise VLMError("视觉模型请求失败：%s" % e)
        try:
            content = raw["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise VLMError("视觉模型返回缺少 choices[0].message.content")
        if isinstance(content, list):   # 部分实现返回分段结构
            content = "".join(str(x.get("text", "")) for x in content
                              if isinstance(x, dict))
        if not isinstance(content, str) or not content.strip():
            raise VLMError("视觉模型返回内容为空")
        return content.strip()


def make_vlm(cfg) -> VLM:
    """无 Key → Mock（显式标注）；有 Key → 真模型。"""
    if not getattr(cfg, "api_key", ""):
        return MockVLM()
    return VLMApi(getattr(cfg, "api_base", ""),
                  getattr(cfg, "model_v", "MiniCPM-V-4.7-35B-A3B"),
                  cfg.api_key)


# --------------------------------------------------------------------------
# 共用：把模型输出解析成 JSON 对象（容忍 ```json 围栏与前后废话）
# --------------------------------------------------------------------------
def parse_json_object(text: str) -> dict:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t[3:]
        if t[:4].lower() == "json":
            t = t[4:]
        if t.endswith("```"):
            t = t[:-3]
        t = t.strip()
    if not t:
        raise VLMError("模型没有给出内容")
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        start, end = t.find("{"), t.rfind("}")
        if start < 0 or end <= start:
            raise VLMError("模型输出不是 JSON")
        try:
            data = json.loads(t[start:end + 1])
        except json.JSONDecodeError:
            raise VLMError("模型输出不是 JSON")
    if not isinstance(data, dict):
        raise VLMError("模型输出不是 JSON 对象")
    return data
