# -*- coding: utf-8 -*-
"""B3 测试：F7 联网找做法（检索 → 抽取 → Schema 校验 → CONFIRM）。

B3 门槛：本文件全部用例通过；且「失败绝不编造」「未确认不得进 PREP/COOKING」被锁死。
"""
import json

import pytest

from app.config import load_config
from app.domain.models import recipe_from_dict
from app.domain.recipes import RecipeLibrary
from app.domain.scripts import Scripts
from app.events import (
    Intent,
    NetChanged,
    State,
    UserIntent,
    WebDraftFailed,
    WebDraftReady,
)
from app.domain.fsm import CookingFSM
from app.services.search_providers import (
    MOCK_URL,
    BochaSearchProvider,
    MockSearchProvider,
    SearchError,
    SearchProvider,
    SearchResult,
    make_search_provider,
    parse_bocha_response,
)
from app.services.text_llm import (
    HttpTextLLM,
    MockTextLLM,
    TextLLM,
    TextLLMError,
    make_text_llm,
)
from app.services.web_recipe import (
    MOCK_SOURCE_NOTE,
    RecipeDraft,
    WebRecipeError,
    WebRecipeService,
    fetch_draft_event,
    local_fallbacks,
    relevant_results,
)


# --------------------------------------------------------------------------
# 测试替身
# --------------------------------------------------------------------------
class _FixedProvider(SearchProvider):
    name = "fixed"
    is_mock = False

    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    def search(self, query, count=5):
        self.calls.append(query)
        return self._results[:count]


class _BoomProvider(SearchProvider):
    name = "boom"

    def search(self, query, count=5):
        raise SearchError("网络不通")


class _CrashProvider(SearchProvider):
    name = "crash"

    def search(self, query, count=5):
        raise RuntimeError("未预料的异常")


class _EmptyProvider(SearchProvider):
    name = "empty"

    def search(self, query, count=5):
        return []


class _FixedLLM(TextLLM):
    name = "fixed"

    def __init__(self, data):
        self._data = data
        self.seen = []

    def extract_recipe(self, dish, sources):
        self.seen.append((dish, list(sources)))
        return self._data


class _BoomLLM(TextLLM):
    name = "boom"

    def extract_recipe(self, dish, sources):
        raise TextLLMError("模型超时")


def _recipe_dict(rid, name, main="青菜"):
    return {
        "recipe_id": rid,
        "name": name,
        "source": "local",
        "source_url": "",
        "servings": "2人份",
        "difficulty": 1,
        "time_min": 10,
        "ingredients": [{"name": main, "amount": "一把"}],
        "prep_steps": ["洗净"],
        "steps": [
            {"idx": 1, "instruction": "热锅", "duration_sec": 30},
            {"idx": 2, "instruction": "下锅炒", "duration_sec": None},
        ],
        "fail_points": [],
        "tested": False,
    }


def _library():
    return RecipeLibrary([
        recipe_from_dict(_recipe_dict("r001", "清炒青菜")),
        recipe_from_dict(_recipe_dict("r002", "蒜蓉青菜")),
        recipe_from_dict(_recipe_dict("r003", "青椒土豆丝", main="土豆")),
    ])


def _good_payload(steps=None):
    return {
        "name": "青椒肉丝",
        "servings": "2人份",
        "difficulty": 2,
        "time_min": 20,
        "ingredients": [{"name": "猪里脊", "amount": "200克"}],
        "prep_steps": ["切丝"],
        "steps": steps or [
            {"idx": 1, "instruction": "切丝腌制。"},
            {"idx": 2, "instruction": "大火快炒。"},
        ],
        "fail_points": [],
    }


# --------------------------------------------------------------------------
# 检索层
# --------------------------------------------------------------------------
def test_mock_provider_only_knows_one_dish():
    p = MockSearchProvider()
    assert p.is_mock is True
    results = p.search("青椒肉丝 做法 步骤")
    assert len(results) == 1
    assert results[0].url == MOCK_URL
    assert "青椒" in results[0].text
    assert p.search("红烧肉 做法 步骤") == []
    assert p.calls[-1] == "红烧肉 做法 步骤"


def test_mock_provider_respects_count_zero():
    assert MockSearchProvider().search("青椒肉丝", count=0) == []


def test_search_result_text_joins_non_empty_parts():
    r = SearchResult(title="标题", url="u", snippet="", content="正文")
    assert r.text == "标题\n正文"


def test_bocha_without_key_raises():
    with pytest.raises(SearchError):
        BochaSearchProvider("", "https://api.bocha.cn/v1/web-search").search("青椒肉丝")


def test_bocha_parses_webpages():
    def fake_request(url, payload, headers, timeout):
        assert payload["query"] == "青椒肉丝 做法 步骤"
        assert headers["Authorization"] == "Bearer k-123"
        return {"code": 200, "data": {"webPages": {"value": [
            {"name": "青椒肉丝做法", "url": "https://a.com/1",
             "snippet": "摘要1", "summary": "正文1"},
            {"name": "无链接条目", "snippet": "应被跳过"},
            {"name": "青椒肉丝做法2", "url": "https://b.com/2", "snippet": "摘要2"},
        ]}}}

    p = BochaSearchProvider("k-123", "https://x", 5, request_json=fake_request)
    results = p.search("青椒肉丝 做法 步骤")
    assert [r.url for r in results] == ["https://a.com/1", "https://b.com/2"]
    assert results[0].content == "正文1"


def test_bocha_respects_count_limit():
    def fake_request(url, payload, headers, timeout):
        return {"code": 200, "data": {"webPages": {"value": [
            {"name": "t%d" % i, "url": "https://x/%d" % i} for i in range(5)
        ]}}}

    p = BochaSearchProvider("k", "https://x", 5, request_json=fake_request)
    assert len(p.search("青椒肉丝", count=2)) == 2


def test_bocha_error_code_and_bad_shape_raise():
    def err_code(url, payload, headers, timeout):
        return {"code": 401, "msg": "unauthorized"}

    with pytest.raises(SearchError):
        BochaSearchProvider("k", "https://x", 5, request_json=err_code).search("青椒肉丝")

    def no_data(url, payload, headers, timeout):
        return {"code": 200}

    with pytest.raises(SearchError):
        BochaSearchProvider("k", "https://x", 5, request_json=no_data).search("青椒肉丝")


def test_bocha_no_webpages_returns_empty():
    def empty(url, payload, headers, timeout):
        return {"code": 200, "data": {}}

    p = BochaSearchProvider("k", "https://x", 5, request_json=empty)
    assert p.search("青椒肉丝") == []


def test_bocha_request_exception_wrapped_as_search_error():
    def boom(url, payload, headers, timeout):
        raise RuntimeError("socket closed")

    p = BochaSearchProvider("k", "https://x", 5, request_json=boom)
    with pytest.raises(SearchError):
        p.search("青椒肉丝")


def test_parse_bocha_rejects_non_list_value():
    with pytest.raises(SearchError):
        parse_bocha_response({"code": 200, "data": {"webPages": {"value": "bad"}}})


class _FakeResp:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_real_search_passes_ssl_context(monkeypatch):
    """板端回归：systemd 里系统 CA 不可用，HTTPS 必须显式带 certifi 上下文。"""
    import urllib.request

    seen = {}

    def fake_urlopen(req, timeout=None, context=None):
        seen["context"] = context
        return _FakeResp(b'{"code":200,"data":{"webPages":{"value":[]}}}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    from app.services.search_providers import _default_request_json
    _default_request_json("https://api.bocha.cn/v1/web-search", {"query": "x"},
                          {"Authorization": "Bearer k"}, 5)
    assert seen["context"] is not None


def test_real_text_llm_passes_ssl_context(monkeypatch):
    import urllib.request

    seen = {}

    def fake_urlopen(req, timeout=None, context=None):
        seen["context"] = context
        return _FakeResp(b'{"choices":[{"message":{"content":"{}"}}]}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    from app.services.text_llm import _default_post_json
    _default_post_json("https://api.modelbest.cn/v1/chat/completions",
                       {"messages": []}, {"Authorization": "Bearer k"}, 5)
    assert seen["context"] is not None


def test_make_search_provider_switches_by_config():
    assert isinstance(make_search_provider(load_config(env={})), MockSearchProvider)
    assert isinstance(
        make_search_provider(load_config(env={"YQ_SEARCH_PROVIDER": "mock"})),
        MockSearchProvider)
    real = make_search_provider(load_config(
        env={"YQ_BOCHA_API_KEY": "k-1", "YQ_PROFILE": "device"}))
    assert isinstance(real, BochaSearchProvider)
    assert real.is_mock is False
    with pytest.raises(SearchError):
        make_search_provider(load_config(env={"YQ_SEARCH_PROVIDER": "google"}))


# --------------------------------------------------------------------------
# 抽取层
# --------------------------------------------------------------------------
def test_mock_llm_known_dish_is_complete():
    data = MockTextLLM().extract_recipe("青椒肉丝", [])
    assert len(data["steps"]) == 5
    assert [s["idx"] for s in data["steps"]] == [1, 2, 3, 4, 5]
    assert len(data["ingredients"]) >= 4


def test_mock_llm_does_not_leak_mutable_sample():
    llm = MockTextLLM()
    first = llm.extract_recipe("青椒肉丝", [])
    first["steps"].clear()
    second = llm.extract_recipe("青椒肉丝", [])
    assert len(second["steps"]) == 5


def test_mock_llm_extracts_numbered_text():
    text = "番茄炒蛋\n用料：番茄 2个、鸡蛋 3个\n1. 番茄切块。\n2. 鸡蛋打散。\n3. 一起下锅炒。"
    data = MockTextLLM().extract_recipe("番茄炒蛋", [SearchResult("t", "u", content=text)])
    assert [s["idx"] for s in data["steps"]] == [1, 2, 3]
    assert [i["name"] for i in data["ingredients"]] == ["番茄", "鸡蛋"]
    assert data["name"] == "番茄炒蛋"


def test_mock_llm_returns_empty_steps_when_text_useless():
    prose = SearchResult("t", "u", content="这道菜很好吃，值得一试，没什么诀窍。")
    data = MockTextLLM().extract_recipe("神秘菜", [prose])
    assert data["steps"] == []


def test_http_llm_without_key_raises():
    llm = HttpTextLLM("https://api.x/v1", "MiniCPM5-2B", "")
    with pytest.raises(TextLLMError):
        llm.extract_recipe("青椒肉丝", [SearchResult("t", "u", content="正文")])


def test_http_llm_parses_fenced_json():
    def fake_post(url, payload, headers, timeout):
        assert url == "https://api.x/v1/chat/completions"
        assert payload["model"] == "MiniCPM5-2B"
        return {"choices": [{"message": {
            "content": "```json\n" + json.dumps(_good_payload(), ensure_ascii=False) + "\n```"}}]}

    llm = HttpTextLLM("https://api.x/v1", "MiniCPM5-2B", "k", post_json=fake_post)
    data = llm.extract_recipe("青椒肉丝", [SearchResult("t", "u", content="正文")])
    assert data["name"] == "青椒肉丝"


def test_http_llm_bad_output_raises():
    def not_json(url, payload, headers, timeout):
        return {"choices": [{"message": {"content": "我不知道"}}]}

    llm = HttpTextLLM("https://api.x/v1", "m", "k", post_json=not_json)
    with pytest.raises(TextLLMError):
        llm.extract_recipe("青椒肉丝", [SearchResult("t", "u", content="正文")])

    def no_choices(url, payload, headers, timeout):
        return {}

    with pytest.raises(TextLLMError):
        HttpTextLLM("https://api.x/v1", "m", "k", post_json=no_choices).extract_recipe(
            "青椒肉丝", [SearchResult("t", "u", content="正文")])


def test_http_llm_needs_source_text():
    def never(url, payload, headers, timeout):
        raise AssertionError("不该发起请求")

    llm = HttpTextLLM("https://api.x/v1", "m", "k", post_json=never)
    with pytest.raises(TextLLMError):
        llm.extract_recipe("青椒肉丝", [])


def test_make_text_llm_switches_by_key():
    assert MockTextLLM().is_mock is True
    assert isinstance(make_text_llm(load_config(env={})), MockTextLLM)
    assert isinstance(make_text_llm(load_config(env={"YQ_API_KEY": "k"})), HttpTextLLM)


# --------------------------------------------------------------------------
# 服务层：draft
# --------------------------------------------------------------------------
def _mock_service():
    provider = MockSearchProvider()
    llm = MockTextLLM()
    return WebRecipeService(provider, llm), provider


def test_draft_success_builds_web_recipe():
    svc, provider = _mock_service()
    draft = svc.draft("青椒肉丝")
    r = draft.recipe
    assert isinstance(draft, RecipeDraft)
    assert r.source == "web"
    assert r.source_url == MOCK_URL
    assert r.tested is False
    assert r.recipe_id.startswith("web-")
    assert len(r.steps) == 5
    assert r.steps[0].idx == 1
    assert draft.key_points and len(draft.key_points) <= 3
    assert MOCK_SOURCE_NOTE in draft.source_note
    assert draft.is_mock is True
    assert MOCK_URL in draft.sources
    assert "青椒肉丝" in provider.calls[0] and "做法" in provider.calls[0]


def test_draft_recipe_id_is_deterministic():
    a, _ = _mock_service()
    b, _ = _mock_service()
    assert a.draft("青椒肉丝").recipe.recipe_id == b.draft("青椒肉丝").recipe.recipe_id


def test_draft_short_key_points_are_truncated():
    long_step = {"idx": 1, "instruction": "把锅烧到冒青烟再下油然后把肉丝倒进去快速划散"},
    svc = WebRecipeService(_FixedProvider([SearchResult("青椒肉丝的做法", "https://a/1", content="正文")]),
                           _FixedLLM(_good_payload(steps=list(long_step) + [
                               {"idx": 2, "instruction": "盛出备用。"}])))
    draft = svc.draft("青椒肉丝")
    assert all(len(p) <= 19 for p in draft.key_points)


def test_draft_empty_dish_rejected():
    svc, _ = _mock_service()
    with pytest.raises(WebRecipeError) as e:
        svc.draft("   ")
    assert e.value.code == "invalid_query"


def test_draft_no_result():
    svc, _ = _mock_service()
    with pytest.raises(WebRecipeError) as e:
        svc.draft("红烧肉")
    assert e.value.code == "no_result"


def test_draft_search_failure():
    svc = WebRecipeService(_BoomProvider(), MockTextLLM())
    with pytest.raises(WebRecipeError) as e:
        svc.draft("青椒肉丝")
    assert e.value.code == "search_failed"

    svc2 = WebRecipeService(_CrashProvider(), MockTextLLM())
    with pytest.raises(WebRecipeError) as e2:
        svc2.draft("青椒肉丝")
    assert e2.value.code == "search_failed"


def test_draft_llm_failure():
    svc = WebRecipeService(_FixedProvider([SearchResult("青椒肉丝的做法", "https://a/1", content="1. 甲\n2. 乙")]),
                           _BoomLLM())
    with pytest.raises(WebRecipeError) as e:
        svc.draft("青椒肉丝")
    assert e.value.code == "extraction_failed"


def test_draft_empty_steps_is_extraction_failure_not_fabrication():
    svc = WebRecipeService(_FixedProvider([SearchResult("青椒肉丝的做法", "https://a/1", content="正文")]),
                           _FixedLLM({"name": "青椒肉丝", "ingredients": [{"name": "肉"}],
                                      "steps": []}))
    with pytest.raises(WebRecipeError) as e:
        svc.draft("青椒肉丝")
    assert e.value.code == "extraction_failed"
    assert "不编" in str(e.value)


def test_draft_schema_violation_is_extraction_failure():
    bad = _good_payload(steps=[{"idx": 1, "instruction": "甲"}, {"idx": 3, "instruction": "乙"}])
    svc = WebRecipeService(_FixedProvider([SearchResult("青椒肉丝的做法", "https://a/1", content="正文")]),
                           _FixedLLM(bad))
    with pytest.raises(WebRecipeError) as e:
        svc.draft("青椒肉丝")
    assert e.value.code == "extraction_failed"
    assert "不合规" in str(e.value)


def test_draft_ignores_model_reported_source_url():
    payload = _good_payload()
    payload["source_url"] = "https://model-made-up.example/x"
    payload["tested"] = True
    svc = WebRecipeService(
        _FixedProvider([SearchResult("青椒肉丝的做法", "https://real-site/1", content="正文")]),
        _FixedLLM(payload))
    draft = svc.draft("青椒肉丝")
    assert draft.recipe.source_url == "https://real-site/1"
    assert draft.recipe.tested is False


def test_draft_uses_only_pages_with_text():
    svc = WebRecipeService(
        _FixedProvider([SearchResult("青椒肉丝（空页）", "https://empty/1"),
                        SearchResult("青椒肉丝（有正文）", "https://full/2", content="1. 甲\n2. 乙")]),
        _FixedLLM(_good_payload()))
    draft = svc.draft("青椒肉丝")
    assert draft.sources == ("https://full/2",)


def test_draft_all_empty_pages_is_no_result():
    svc = WebRecipeService(_FixedProvider([SearchResult("青椒肉丝（空页）", "https://empty/1")]),
                           _FixedLLM(_good_payload()))
    with pytest.raises(WebRecipeError) as e:
        svc.draft("青椒肉丝")
    assert e.value.code == "no_result"


# --------------------------------------------------------------------------
# 找到的网页必须和菜名对得上（真机：搜「哪个」也「成功」，确认页菜名是「脚」）
# --------------------------------------------------------------------------
def test_draft_irrelevant_pages_are_not_reported_as_found():
    svc = WebRecipeService(
        _FixedProvider([SearchResult("脚的保养方法大全", "https://x/1", content="1. 甲\n2. 乙")]),
        _FixedLLM(_good_payload()))
    with pytest.raises(WebRecipeError) as e:
        svc.draft("哪个")
    assert e.value.code == "no_result"
    assert "没搜到" in str(e.value)


def test_draft_drops_irrelevant_pages_but_keeps_relevant_ones():
    svc = WebRecipeService(
        _FixedProvider([SearchResult(" unrelated page ", "https://x/1", content="1. 甲\n2. 乙"),
                        SearchResult("佛跳墙的家常做法", "https://y/2", content="1. 甲\n2. 乙")]),
        _FixedLLM(_good_payload()))
    draft = svc.draft("我想做佛跳墙的做法")
    assert draft.sources == ("https://y/2",)
    assert draft.recipe.source_url == "https://y/2"


def test_draft_relevance_accepts_synonym_naming():
    svc = WebRecipeService(
        _FixedProvider([SearchResult("番茄炒蛋的做法", "https://y/2", content="1. 甲\n2. 乙")]),
        _FixedLLM(_good_payload()))
    assert svc.draft("西红柿炒蛋").sources == ("https://y/2",)


def test_relevant_results_requires_at_least_two_chars():
    assert relevant_results([SearchResult("脚的做法", "u")], "脚") == []
# --------------------------------------------------------------------------
def test_local_fallbacks_prefer_exact_name():
    lib = _library()
    out = local_fallbacks(lib, "蒜蓉青菜")
    assert len(out) == 1
    assert out[0].recipe.name == "蒜蓉青菜"
    assert out[0].kind == "fallback"


def test_local_fallbacks_unknown_name_returns_limited_and_deterministic():
    lib = _library()
    a = local_fallbacks(lib, "青椒炒蛋", limit=2)
    b = local_fallbacks(lib, "青椒炒蛋", limit=2)
    assert len(a) == 2
    assert [x.recipe.name for x in a] == [x.recipe.name for x in b]
    assert all(x.reason for x in a)


def test_local_fallbacks_without_library_or_limit():
    assert local_fallbacks(None, "青椒肉丝") == []
    assert local_fallbacks(_library(), "青椒肉丝", limit=0) == []


# --------------------------------------------------------------------------
# 事件桥接 + FSM 集成（F7 全链路）
# --------------------------------------------------------------------------
def test_fetch_draft_event_success():
    svc, _ = _mock_service()
    ev = fetch_draft_event(svc, "青椒肉丝", _library())
    assert isinstance(ev, WebDraftReady)
    assert ev.draft.recipe.source == "web"


def test_fetch_draft_event_failure_carries_local_fallbacks():
    svc, _ = _mock_service()
    ev = fetch_draft_event(svc, "红烧肉", _library())
    assert isinstance(ev, WebDraftFailed)
    assert ev.fallbacks and len(ev.fallbacks) <= 3
    assert "红烧肉" in ev.reason


def _fsm():
    return CookingFSM(online=True)


def test_f7_full_path_requires_confirm_before_prep():
    fsm = _fsm()
    effs = fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    assert fsm.state == State.SOURCING
    assert any(e.kind == "start_sourcing" for e in effs)

    svc, _ = _mock_service()
    ready = fetch_draft_event(svc, "青椒肉丝", _library())
    effs = fsm.handle(ready)
    assert fsm.state == State.CONFIRM
    assert fsm.recipe is None                     # 草稿未确认前不进 recipe
    assert any("网上" in e.text for e in effs if e.kind == "speak")
    assert any(e.kind == "show" and e.page == "confirm" for e in effs)

    # 刚性规则 2：CONFIRM 期间 NEXT 无效
    assert fsm.handle(UserIntent(Intent.NEXT)) == []
    assert fsm.state == State.CONFIRM
    assert fsm.step_index == 0
    assert fsm.recipe is None

    effs = fsm.handle(UserIntent(Intent.CONFIRM_YES))
    assert fsm.state == State.PREP
    assert fsm.recipe is not None
    assert fsm.recipe.source == "web"
    assert any(Scripts.WEB_SOURCE_NOTE in e.text for e in effs if e.kind == "speak")

    fsm.handle(UserIntent(Intent.PREP_DONE))
    assert fsm.state == State.COOKING
    assert fsm.step_index == 0


def test_f7_confirm_no_drops_draft():
    fsm = _fsm()
    fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    svc, _ = _mock_service()
    fsm.handle(fetch_draft_event(svc, "青椒肉丝", _library()))
    assert fsm.state == State.CONFIRM
    fsm.handle(UserIntent(Intent.CONFIRM_NO))
    assert fsm.state == State.RECOMMEND
    assert fsm.handle(UserIntent(Intent.CONFIRM_YES)) == []   # 草稿没了，不能再确认


def test_f7_failure_falls_back_to_local_recommendations():
    fsm = _fsm()
    fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "红烧肉"}))
    svc, _ = _mock_service()
    ev = fetch_draft_event(svc, "红烧肉", _library())
    effs = fsm.handle(ev)
    assert fsm.state == State.RECOMMEND
    # C3：先如实告知检索失败；「回去荐菜」才回到本地保底菜
    assert any(e.kind == "show" and e.page == "sourcing_failed" for e in effs)
    assert any(Scripts.WEB_FAILED in e.text for e in effs if e.kind == "speak")
    effs = fsm.handle(UserIntent(Intent.CANCEL))
    assert any(e.kind == "show" and e.page == "recommend" for e in effs)
    # 保底推荐可被选中，且选中后是本地菜
    effs = fsm.handle(UserIntent(Intent.SELECT_DISH, {"index": 1}))
    assert fsm.state == State.PREP
    assert fsm.recipe.source == "local"


def test_sourcing_cancel_returns_to_recommend_and_drops_late_draft():
    """C1：检索中取消回荐菜，不结束会话；迟到的草稿不得再进确认。"""
    fsm = _fsm()
    fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "佛跳墙"}))
    assert fsm.state == State.SOURCING
    effs = fsm.handle(UserIntent(Intent.CANCEL))
    assert fsm.state == State.RECOMMEND
    assert any(e.kind == "show" and e.page == "recommend" for e in effs)
    svc, _ = _mock_service()
    late = fetch_draft_event(svc, "青椒肉丝", _library())
    assert fsm.handle(late) == []
    assert fsm.state == State.RECOMMEND


def test_f7_offline_blocked_before_sourcing():
    fsm = CookingFSM(online=False)
    effs = fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    assert fsm.state == State.IDLE
    assert not any(e.kind == "start_sourcing" for e in effs)
    assert any(Scripts.WEB_OFFLINE in e.text for e in effs if e.kind == "speak")
    show_eff = [e for e in effs if e.kind == "show"][-1]
    assert show_eff.page == "offline_dish"      # C4 断网不可用页
    assert show_eff.data.get("name") == "青椒肉丝"


def test_f7_draft_arriving_after_net_loss_is_dropped():
    fsm = _fsm()
    fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    fsm.handle(NetChanged(online=False))
    assert fsm.state == State.RECOMMEND
    svc, _ = _mock_service()
    assert fsm.handle(fetch_draft_event(svc, "青椒肉丝", _library())) == []
    assert fsm.state == State.RECOMMEND


def test_trim_period_removes_trailing_punctuation():
    from app.domain.scripts import trim_period
    assert trim_period("切丝腌制。") == "切丝腌制"
    assert trim_period("翻匀出锅；") == "翻匀出锅"
    assert trim_period("  ") == ""
    assert trim_period(None) == ""


def test_f7_steps_ending_with_period_do_not_double_punctuate():
    """网页步骤普遍自带句号；播报模板再加句号就成「。。」。"""
    fsm = _fsm()
    fsm.handle(UserIntent(Intent.NEW_DISH, {"name": "青椒肉丝"}))
    svc, _ = _mock_service()
    fsm.handle(fetch_draft_event(svc, "青椒肉丝", _library()))
    fsm.handle(UserIntent(Intent.CONFIRM_YES))
    effs = fsm.handle(UserIntent(Intent.PREP_DONE))
    lines = [e.text for e in effs if e.kind == "speak"]
    assert lines
    assert not any("。。" in line for line in lines)
    back = fsm.handle(UserIntent(Intent.BACK))
    fsm.handle(UserIntent(Intent.NEXT))
    effs = fsm.handle(UserIntent(Intent.NEXT))
    assert not any("。。" in e.text for e in effs + back if e.kind == "speak")
