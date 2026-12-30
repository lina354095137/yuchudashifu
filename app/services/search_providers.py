#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""御厨大师傅 · 网页检索提供方（B3 / F7 第一段）。

职责边界：
- 只负责「把菜名换成几条网页摘要」，**不做任何抽取或改写**；
- 拿不到就是拿不到：网络/鉴权/结构异常一律抛 SearchError，绝不返回伪造条目；
- Mock 与真实 provider 共用同一接口，业务层零感知切换（架构 §6.3 可替换设计）；
- 每个 provider 显式声明 is_mock，界面与日志如实标注（总原则 3「不冒充能力」）。

依赖只用标准库（urllib），板端无需额外安装。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional


class SearchError(RuntimeError):
    """检索失败（含未配置 Key、网络不通、返回结构异常）。"""


@dataclass(frozen=True)
class SearchResult:
    """单条检索结果。content 为正文摘要，供抽取层使用。"""
    title: str
    url: str
    snippet: str = ""
    content: str = ""

    @property
    def text(self) -> str:
        """拼成一段可喂给抽取层的文本（标题 + 摘要 + 正文，去空行）。"""
        parts = [p.strip() for p in (self.title, self.snippet, self.content) if p and p.strip()]
        return "\n".join(parts)


class SearchProvider:
    """检索接口。实现方必须保证：失败抛 SearchError，空结果返回 []。"""

    name: str = "base"
    is_mock: bool = False

    def search(self, query: str, count: int = 5) -> list:
        raise NotImplementedError


# --------------------------------------------------------------------------
# Mock：固定一篇「青椒肉丝」文档，供本机开发与演示兜底
# --------------------------------------------------------------------------
MOCK_URL = "https://demo.local/recipe/qingjiao-rousi"
MOCK_PAGE_TEXT = """青椒肉丝的家常做法
用料：猪里脊 200克、青椒 2个、生抽 1勺、淀粉 1勺、蒜 2瓣、盐 适量
1. 里脊切细丝，加生抽和淀粉抓匀，腌十分钟。
2. 青椒去籽切丝，蒜切片。
3. 锅烧热放油，下肉丝快速划散，变白就盛出来。
4. 锅里留底油，下蒜片和青椒丝，大火炒到断生。
5. 倒回肉丝，加盐和一点生抽，翻匀出锅。
"""


class MockSearchProvider(SearchProvider):
    """本机开发用：只认青椒肉丝，其它菜名如实返回空（不硬凑）。"""

    name = "mock"
    is_mock = True

    def __init__(self) -> None:
        self.calls: list = []   # 记录调用，便于单测断言查询词

    def search(self, query: str, count: int = 5) -> list:
        q = (query or "").strip()
        self.calls.append(q)
        if count <= 0:
            return []
        if "青椒肉丝" not in q:
            return []
        return [SearchResult(
            title="青椒肉丝的家常做法（模拟样例）",
            url=MOCK_URL,
            snippet="里脊切丝腌制，青椒切丝大火快炒，肉丝回锅翻匀出锅。",
            content=MOCK_PAGE_TEXT,
        )][:count]


# --------------------------------------------------------------------------
# 博查（Bocha）真实检索
# --------------------------------------------------------------------------
def _default_request_json(url: str, payload: dict, headers: dict, timeout: float) -> dict:
    """POST JSON 并解析响应。任何传输层问题转 SearchError（便于上层统一处理）。"""
    from . import ssl_context

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context()) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise SearchError("检索服务返回 HTTP %s" % e.code)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SearchError("检索服务连接失败：%s" % e)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SearchError("检索服务返回的不是合法 JSON")
    if not isinstance(data, dict):
        raise SearchError("检索服务返回结构异常")
    return data


class BochaSearchProvider(SearchProvider):
    """博查 Web Search API（https://api.bocha.cn/v1/web-search）。"""

    name = "bocha"
    is_mock = False

    def __init__(self, api_key: str, endpoint: str,
                 timeout: float = 8,
                 request_json: Optional[Callable] = None) -> None:
        self._api_key = (api_key or "").strip()
        self._endpoint = endpoint
        self._timeout = timeout
        self._request = request_json or _default_request_json

    def search(self, query: str, count: int = 5) -> list:
        q = (query or "").strip()
        if not q:
            raise SearchError("查询词为空")
        if count <= 0:
            return []
        if not self._api_key:
            raise SearchError("未配置博查 Key（YQ_BOCHA_API_KEY）")
        payload = {"query": q, "summary": True, "count": int(count)}
        headers = {
            "Authorization": "Bearer %s" % self._api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            raw = self._request(self._endpoint, payload, headers, self._timeout)
        except SearchError:
            raise
        except Exception as e:   # 外部边界：任何异常都不得冒泡成崩溃
            raise SearchError("检索请求失败：%s" % e)
        return parse_bocha_response(raw, count)


def parse_bocha_response(raw: dict, count: int = 5) -> list:
    """解析博查返回。结构异常抛 SearchError；无结果返回 []。"""
    code = raw.get("code")
    if code not in (None, 0, 200, "200"):
        raise SearchError("检索服务返回错误 code=%s，msg=%s" % (code, raw.get("msg")))
    data = raw.get("data")
    if not isinstance(data, dict):
        raise SearchError("检索服务返回缺少 data")
    web = data.get("webPages")
    if web is None:
        return []
    if not isinstance(web, dict):
        raise SearchError("检索服务返回 webPages 结构异常")
    values = web.get("value") or []
    if not isinstance(values, list):
        raise SearchError("检索服务返回 webPages.value 结构异常")
    results: list = []
    for item in values:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("link") or "").strip()
        if not url:
            continue
        results.append(SearchResult(
            title=str(item.get("name") or item.get("title") or "").strip(),
            url=url,
            snippet=str(item.get("snippet") or "").strip(),
            content=str(item.get("summary") or item.get("content") or "").strip(),
        ))
        if len(results) >= count:
            break
    return results


# --------------------------------------------------------------------------
# 工厂
# --------------------------------------------------------------------------
def make_search_provider(cfg) -> SearchProvider:
    """按配置装配检索提供方。

    - provider=mock 或未配置 Key → MockSearchProvider（显式标注 is_mock）；
    - provider=bocha → 真实检索；未知取值直接报错，不静默降级成 mock。
    """
    provider = (getattr(cfg, "search_provider", "bocha") or "bocha").strip().lower()
    if provider == "mock":
        return MockSearchProvider()
    if provider == "bocha":
        if not getattr(cfg, "bocha_api_key", ""):
            return MockSearchProvider()
        return BochaSearchProvider(
            cfg.bocha_api_key, cfg.bocha_endpoint, cfg.search_timeout)
    raise SearchError("未知检索服务：%r（可选 mock / bocha）" % provider)
