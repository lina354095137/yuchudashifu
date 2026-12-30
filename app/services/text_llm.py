#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 文本模型客户端（B3 / F7 抽取段）。

职责：把「菜名 + 几条网页文本」→ 结构化菜谱草稿 dict（未经 Schema 校验）。

铁律（PRD C7 / R9）：
- 只抽取原文里有的东西，**不补全、不编造**；抽不到就返回空 steps；
- 本层不做「靠常识脑补第几步」的事，是否可用由 web_recipe 的 Schema 校验裁定；
- 失败抛 TextLLMError，绝不用半成品冒充结果；
- Mock 显式标注 is_mock，界面如实说明「演示模式」。

依赖只用标准库。
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Callable, Optional


class TextLLMError(RuntimeError):
    """文本模型不可用或返回不可解析。"""


EXTRACT_SYSTEM_PROMPT = (
    "你是菜谱结构化抽取器。只从用户提供的网页文本中抽取信息，"
    "严禁凭常识补全、严禁编造步骤或用量。"
    "只输出 JSON 对象，不要任何解释文字。"
)

EXTRACT_USER_TEMPLATE = """菜名：{dish}

下面是检索到的网页文本：
---
{sources}
---

请输出 JSON，字段如下：
{{
  "name": "菜名（原文写法）",
  "servings": "份量，原文没写就空字符串",
  "difficulty": 1到5的整数或 null,
  "time_min": 总时长分钟整数或 null,
  "ingredients": [{{"name": "食材名", "amount": "用量原文"}}],
  "prep_steps": ["备料步骤原文"],
  "steps": [{{"idx": 1, "instruction": "该步原文", "fire_hint": "火力描述或 null",
             "duration_sec": 整数秒或 null, "done_cue": "判断好了的依据或 null"}}],
  "fail_points": [{{"symptom": "失败现象", "advice": "补救建议"}}]
}}

硬性要求：
1. steps 必须来自原文，idx 从 1 连续递增，不得合并或新增步骤；
2. 原文没给出时长就填 null，不要估算；
3. ingredients 至少要有原文出现的食材；
4. 如果原文根本不是做菜步骤，返回 {{"steps": []}}。
"""


class TextLLM:
    """抽取接口。失败抛 TextLLMError；返回 dict（可能含空 steps）。"""

    name: str = "base"
    is_mock: bool = False

    def extract_recipe(self, dish: str, sources) -> dict:
        raise NotImplementedError


# --------------------------------------------------------------------------
# Mock：本机开发与离线演示
# --------------------------------------------------------------------------
_MOCK_QINGJIAO_ROUSI = {
    "name": "青椒肉丝",
    "servings": "2人份",
    "difficulty": 2,
    "time_min": 20,
    "ingredients": [
        {"name": "猪里脊", "amount": "200克"},
        {"name": "青椒", "amount": "2个"},
        {"name": "生抽", "amount": "1勺", "substitutable": True, "substitute": "酱油"},
        {"name": "淀粉", "amount": "1勺", "substitutable": True, "substitute": "玉米淀粉"},
        {"name": "蒜", "amount": "2瓣", "substitutable": True, "substitute": "葱姜"},
        {"name": "盐", "amount": "适量"},
    ],
    "prep_steps": ["里脊切细丝，加生抽和淀粉抓匀腌十分钟", "青椒去籽切丝，蒜切片"],
    "steps": [
        {"idx": 1, "instruction": "里脊切细丝，加生抽和淀粉抓匀，腌十分钟。",
         "fire_hint": None, "duration_sec": None, "done_cue": None},
        {"idx": 2, "instruction": "青椒去籽切丝，蒜切片。",
         "fire_hint": None, "duration_sec": None, "done_cue": None},
        {"idx": 3, "instruction": "锅烧热放油，下肉丝快速划散，变白就盛出来。",
         "fire_hint": "中大火", "duration_sec": None, "done_cue": "肉丝变白"},
        {"idx": 4, "instruction": "锅里留底油，下蒜片和青椒丝，大火炒到断生。",
         "fire_hint": "大火", "duration_sec": None, "done_cue": "青椒变深绿"},
        {"idx": 5, "instruction": "倒回肉丝，加盐和一点生抽，翻匀出锅。",
         "fire_hint": "大火", "duration_sec": None, "done_cue": None},
    ],
    "fail_points": [
        {"symptom": "肉丝发柴", "advice": "腌的时候加淀粉，下锅时间别太长。"},
        {"symptom": "青椒出水", "advice": "火开大一点，快炒别焖。"},
    ],
}

_NUMBERED = re.compile(r"^\s*(?:第\s*)?(\d{1,2})\s*[.、)）:：]\s*(.+?)\s*$")
_INGREDIENT_LINE = re.compile(r"^\s*(?:用料|主料|食材|原料)\s*[：:]\s*(.+)$")
_AMOUNT = re.compile(
    r"^(?P<name>.+?)\s+(?P<amount>[\d.~/\-]+\s*[^\s]*|适量|少许|少量|一把|一撮)$")


def _split_ingredients(line: str) -> list:
    items: list = []
    for chunk in re.split(r"[、,，;；]", line):
        chunk = chunk.strip()
        if not chunk:
            continue
        m = _AMOUNT.match(chunk)
        if m:
            items.append({"name": m.group("name").strip(), "amount": m.group("amount").strip()})
        else:
            items.append({"name": chunk, "amount": ""})
    return items


def _extract_from_text(text: str) -> dict:
    """从网页原文里按行抽取：编号步骤 + 用料行。抽不齐就返回空 steps。"""
    steps: list = []
    ingredients: list = []
    for line in text.splitlines():
        m = _NUMBERED.match(line)
        if m:
            steps.append({"idx": int(m.group(1)), "instruction": m.group(2).strip()})
            continue
        m = _INGREDIENT_LINE.match(line)
        if m and not ingredients:
            ingredients = _split_ingredients(m.group(1))
    if len(steps) < 2 or not ingredients:
        return {"steps": []}
    return {"ingredients": ingredients, "steps": steps}


class MockTextLLM(TextLLM):
    """确定性的本地抽取：已知菜走内置样例，其余按编号步骤机械抽取。"""

    name = "mock"
    is_mock = True

    def extract_recipe(self, dish: str, sources) -> dict:
        name = (dish or "").strip()
        if name == "青椒肉丝":
            return json.loads(json.dumps(_MOCK_QINGJIAO_ROUSI))   # 深拷贝，防外部改写样例
        text = "\n".join(getattr(s, "text", "") or "" for s in (sources or ()))
        data = _extract_from_text(text)
        data["name"] = name
        return data


# --------------------------------------------------------------------------
# 真实：MiniCPM 文本模型（OpenAI 兼容 /chat/completions）
# --------------------------------------------------------------------------
def _default_post_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    from . import ssl_context

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        # 带一点响应体：只看 400 无法判断是内容太长、模型名不对还是参数不合规
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        raise TextLLMError("文本模型返回 HTTP %s %s" % (e.code, detail))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise TextLLMError("文本模型连接失败：%s" % e)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise TextLLMError("文本模型返回的不是合法 JSON")
    if not isinstance(data, dict):
        raise TextLLMError("文本模型返回结构异常")
    return data


def _strip_fence(text: str) -> str:
    """剥掉模型爱加的 ```json 围栏。"""
    t = (text or "").strip()
    if not t.startswith("```"):
        return t
    t = t[3:]
    if t[:4].lower() == "json":
        t = t[4:]
    if t.endswith("```"):
        t = t[:-3]
    return t.strip()


class HttpTextLLM(TextLLM):
    """MiniCPM5-2B 等 OpenAI 兼容接口的抽取客户端。"""

    name = "http"
    is_mock = False

    def __init__(self, api_base: str, model: str, api_key: str,
                 timeout: float = 40,                 # 板上实测：长网页 20s 会读超时
                 post_json: Optional[Callable] = None) -> None:
        self._endpoint = (api_base or "").rstrip("/") + "/chat/completions"
        self._model = model
        self._api_key = (api_key or "").strip()
        self._timeout = timeout
        self._post = post_json or _default_post_json

    def extract_recipe(self, dish: str, sources) -> dict:
        name = (dish or "").strip()
        if not name:
            raise TextLLMError("菜名为空")
        if not self._api_key:
            raise TextLLMError("未配置模型 Key（YQ_API_KEY）")
        text = "\n\n".join(getattr(s, "text", "") or "" for s in (sources or ()))
        if not text.strip():
            raise TextLLMError("没有可供抽取的网页文本")
        payload = {
            "model": self._model,
            "temperature": 0,
            # 不能带 response_format=json_object：板上实测 MiniCPM5-2B 会返回**空 content**
            # （finish_reason=stop、content=''）。靠提示词约束 + 本地剥 ``` 围栏即可。
            "messages": [
                {"role": "system", "content": EXTRACT_SYSTEM_PROMPT},
                {"role": "user", "content": EXTRACT_USER_TEMPLATE.format(
                    dish=name, sources=text[:6000])},
            ],
        }
        headers = {
            "Authorization": "Bearer %s" % self._api_key,
            "Content-Type": "application/json",
        }
        try:
            raw = self._post(self._endpoint, payload, headers, self._timeout)
        except TextLLMError:
            raise
        except Exception as e:   # 外部边界
            raise TextLLMError("文本模型请求失败：%s" % e)
        return _parse_chat_completion(raw)


def _parse_chat_completion(raw: dict) -> dict:
    try:
        content = raw["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise TextLLMError("文本模型返回缺少 choices[0].message.content")
    if not isinstance(content, str) or not content.strip():
        raise TextLLMError("文本模型返回内容为空")
    try:
        data = json.loads(_strip_fence(content))
    except json.JSONDecodeError:
        raise TextLLMError("文本模型输出不是合法 JSON")
    if not isinstance(data, dict):
        raise TextLLMError("文本模型输出不是 JSON 对象")
    return data


# --------------------------------------------------------------------------
# 工厂
# --------------------------------------------------------------------------
def make_text_llm(cfg) -> TextLLM:
    """按配置装配文本模型；未配置 Key 时退回 Mock（显式标注 is_mock）。"""
    if not getattr(cfg, "api_key", ""):
        return MockTextLLM()
    return HttpTextLLM(
        api_base=getattr(cfg, "api_base", ""),
        model=getattr(cfg, "model_text", "MiniCPM5-2B"),
        api_key=cfg.api_key,
    )
