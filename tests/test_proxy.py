"""Tavily 兼容搜索代理（app/tavily_proxy.py）单元测试。

用 TestClient 走完整 ASGI 链路，monkeypatch 掉真实网络转发
（tavily_proxy._run_with_retry 与 httpx.get），聚焦鉴权、参数解析、
错误映射与各端点行为。
"""
import json

import mcp_server
import pytest
import tavily_proxy
from fastapi.testclient import TestClient
from tavily_proxy import proxy_app

TOKEN = "proxy-secret-123"


@pytest.fixture(autouse=True)
def _isolate_search_cache():
    """隔离 search 响应缓存：每个测试独立，避免缓存命中跨测试串扰。"""
    mcp_server._search_cache.clear()
    yield
    mcp_server._search_cache.clear()


@pytest.fixture(autouse=True)
def _isolate_research_store(tmp_path, monkeypatch):
    """隔离 research 存储：测试提交/查询写入独立 SQLite，避免污染真实 data/。"""
    from research_store import ResearchStore

    store = ResearchStore(db_path=str(tmp_path / "proxy_research_test.db"), migrate=False)
    monkeypatch.setattr(mcp_server, "research_store", store)
    mcp_server._research_keys.clear()
    yield
    mcp_server._research_keys.clear()
    store.close_all_connections()


class _FakeClient:
    """假 TavilyClient：记录最近一次调用参数并返回官方风格响应。"""

    def __init__(self):
        self.last: dict = {}

    def search(self, **kwargs):
        self.last = dict(kwargs)
        return {
            "query": kwargs.get("query"),
            "results": [{"title": "t", "content": "c", "url": "u"}],
            "response_time": 0.12,
            "request_id": "rid-1",
            "usage": {"credits": 1},
        }

    def extract(self, **kwargs):
        self.last = dict(kwargs)
        return {"results": [{"url": "https://example.com", "raw_content": "x"}],
                "response_time": 0.1, "request_id": "rid-e", "usage": {"credits": 1}}

    def crawl(self, **kwargs):
        self.last = dict(kwargs)
        return {"results": [{"url": "https://example.com"}],
                "response_time": 0.1, "request_id": "rid-c", "usage": {"credits": 1}}

    def map(self, **kwargs):
        self.last = dict(kwargs)
        return {"results": [{"url": "https://example.com"}],
                "response_time": 0.1, "request_id": "rid-m", "usage": {"credits": 1}}

    def research(self, **kwargs):
        self.last = dict(kwargs)
        return {"request_id": "rid-r", "status": "pending",
                "input": kwargs.get("input"), "model": kwargs.get("model", "auto")}

    def get_research(self, request_id):
        return {"request_id": request_id, "status": "completed", "content": "report"}


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


@pytest.fixture
def proxy_env(monkeypatch):
    """默认环境：空 token（不鉴权）+ 假转发（_run_with_retry 直接调假 client）。"""
    holder = {"client": _FakeClient()}

    def _fake_retry(endpoint, fn, on_success=None, source=None, **kwargs):
        resp = fn(holder["client"])
        if on_success is not None:
            on_success("tvly-***", resp)
        return json.dumps(resp, ensure_ascii=False)

    monkeypatch.setattr(tavily_proxy, "_run_with_retry", _fake_retry)
    monkeypatch.setattr(tavily_proxy, "_fresh_settings", lambda: {"proxy_token": ""})
    return holder


def _client() -> TestClient:
    return TestClient(proxy_app)


def _set_token(monkeypatch, token: str):
    monkeypatch.setattr(tavily_proxy, "_fresh_settings", lambda: {"proxy_token": token})


# ── 鉴权 ───────────────────────────────────────────────────────
def test_auth_required_when_token_set(proxy_env, monkeypatch):
    _set_token(monkeypatch, TOKEN)
    c = _client()
    # 无 Authorization → 401
    assert c.post("/search", json={"query": "hello"}).status_code == 401
    # 错误 token → 401
    r = c.post("/search", json={"query": "hello"}, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    # 正确 Bearer → 200
    r = c.post("/search", json={"query": "hello"}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    # 错误响应为 Tavily 风格 {"detail": {"error": ...}}
    assert "detail" in c.post("/search", json={"query": "x"}).json()


def test_auth_via_body_api_key(proxy_env, monkeypatch):
    _set_token(monkeypatch, TOKEN)
    r = _client().post("/search", json={"query": "hello", "api_key": TOKEN})
    assert r.status_code == 200


def test_no_auth_when_token_empty(proxy_env):
    assert _client().post("/search", json={"query": "hello"}).status_code == 200


def test_token_change_picked_up_without_restart(monkeypatch):
    """回归：面板设置密钥后代理无需重启，鉴权即时生效（settings 缓存热刷新）。"""
    monkeypatch.setattr(
        tavily_proxy, "_run_with_retry",
        lambda ep, fn, on_success=None, source=None, **kwargs: json.dumps({"results": []}, ensure_ascii=False),
    )
    state = {"token": ""}
    monkeypatch.setattr(tavily_proxy, "_fresh_settings", lambda: {"proxy_token": state["token"]})
    c = _client()
    # 未设置密钥：开放
    assert c.post("/search", json={"query": "hello"}).status_code == 200
    # 面板设置密钥后（模拟 config.json 变更被 _fresh_settings 感知）
    state["token"] = TOKEN
    # 无密钥 / 错密钥 → 401
    assert c.post("/search", json={"query": "hello"}).status_code == 401
    assert c.post("/search", json={"query": "hello"},
                  headers={"Authorization": "Bearer wrong"}).status_code == 401
    # 正确密钥 → 200
    r = c.post("/search", json={"query": "hello"},
               headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200


# ── /search ────────────────────────────────────────────────────
def test_search_get_405(proxy_env):
    assert _client().get("/search").status_code == 405


def test_search_missing_query_400(proxy_env):
    r = _client().post("/search", json={})
    assert r.status_code == 400
    assert "detail" in r.json()


def test_search_ok_and_include_usage_forced(proxy_env):
    r = _client().post("/search", json={"query": "test", "max_results": 3})
    assert r.status_code == 200
    data = r.json()
    assert data["results"][0]["title"] == "t"
    assert proxy_env["client"].last["query"] == "test"
    assert proxy_env["client"].last["max_results"] == 3
    # 强制 include_usage=True：保证本地积分落账
    assert proxy_env["client"].last["include_usage"] is True


def test_search_type_normalization(proxy_env):
    _client().post("/search", json={
        "query": "q", "max_results": "10", "chunks_per_source": "2",
        "include_answer": "true", "include_raw_content": "markdown",
        "include_images": "true",
    })
    last = proxy_env["client"].last
    assert last["max_results"] == 10
    assert last["chunks_per_source"] == 2
    assert last["include_answer"] is True
    assert last["include_raw_content"] == "markdown"
    assert last["include_images"] is True


def test_search_clamps_chunks_per_source(proxy_env):
    """search 的 chunks_per_source 越界钳制到 1-3（官方 search 上限 3）。"""
    _client().post("/search", json={"query": "q", "chunks_per_source": 10})
    assert proxy_env["client"].last["chunks_per_source"] == 3
    _client().post("/search", json={"query": "q", "chunks_per_source": 0})
    assert proxy_env["client"].last["chunks_per_source"] == 1


def test_extract_clamps_chunks_per_source(proxy_env):
    """extract 的 chunks_per_source 越界钳制到 1-5，避免透传官方 400。"""
    _client().post("/extract", json={"urls": ["https://example.com"], "chunks_per_source": 10})
    assert proxy_env["client"].last["chunks_per_source"] == 5
    _client().post("/extract", json={"urls": ["https://example.com"], "chunks_per_source": 0})
    assert proxy_env["client"].last["chunks_per_source"] == 1


# ── 错误映射 ───────────────────────────────────────────────────
def _set_retry_error(monkeypatch, payload: dict):
    monkeypatch.setattr(
        tavily_proxy, "_run_with_retry",
        lambda ep, fn, on_success=None, source=None, **kwargs: json.dumps(payload, ensure_ascii=False),
    )


def test_error_pool_empty_503(proxy_env, monkeypatch):
    _set_retry_error(monkeypatch, {"error": "No active API keys in pool. Add keys via CLI or dashboard."})
    r = _client().post("/search", json={"query": "x"})
    assert r.status_code == 503
    assert "error" in r.json()["detail"]


def test_error_auth_401(proxy_env, monkeypatch):
    _set_retry_error(monkeypatch, {"error": "Unauthorized: invalid api key"})
    assert _client().post("/search", json={"query": "x"}).status_code == 401


def test_error_quota_432(proxy_env, monkeypatch):
    _set_retry_error(monkeypatch, {"error": "This request exceeds your plan's set usage limit. Please upgrade your plan."})
    assert _client().post("/search", json={"query": "x"}).status_code == 432


def test_error_rate_429(proxy_env, monkeypatch):
    _set_retry_error(monkeypatch, {"error": "Your request has been blocked due to excessive requests."})
    assert _client().post("/search", json={"query": "x"}).status_code == 429


def test_error_rate_429_has_retry_after_header(proxy_env, monkeypatch):
    """429 响应携带 Retry-After 头（值来自 _run_with_retry 错误 JSON），客户端可正确退避。"""
    _set_retry_error(monkeypatch, {
        "error": "Your request has been blocked due to excessive requests.",
        "retry_after": 12.0,
    })
    r = _client().post("/search", json={"query": "x"})
    assert r.status_code == 429
    assert r.headers.get("Retry-After") == "12.0"


def test_error_rate_429_retry_after_defaults_to_1(proxy_env, monkeypatch):
    """429 无 retry_after 字段：Retry-After 头用 1 秒兜底。"""
    _set_retry_error(monkeypatch, {"error": "Your request has been blocked due to excessive requests."})
    r = _client().post("/search", json={"query": "x"})
    assert r.status_code == 429
    assert r.headers.get("Retry-After") == "1"


def test_error_other_500(proxy_env, monkeypatch):
    _set_retry_error(monkeypatch, {"error": "boom"})
    assert _client().post("/search", json={"query": "x"}).status_code == 500


def test_error_bad_request_400(proxy_env, monkeypatch):
    _set_retry_error(monkeypatch, {"error": "400 Bad Request: invalid search_depth"})
    assert _client().post("/search", json={"query": "x"}).status_code == 400


# ── /extract /crawl /map ───────────────────────────────────────
def test_extract_missing_urls_400(proxy_env):
    assert _client().post("/extract", json={}).status_code == 400


def test_extract_ok(proxy_env):
    r = _client().post("/extract", json={"urls": ["https://example.com"], "extract_depth": "basic"})
    assert r.status_code == 200
    assert proxy_env["client"].last["include_usage"] is True
    assert proxy_env["client"].last["urls"] == ["https://example.com"]


def test_crawl_missing_url_400(proxy_env):
    assert _client().post("/crawl", json={}).status_code == 400


def test_crawl_ok(proxy_env):
    r = _client().post("/crawl", json={"url": "https://example.com", "max_depth": 2})
    assert r.status_code == 200
    assert proxy_env["client"].last["max_depth"] == 2


def test_map_missing_url_400(proxy_env):
    assert _client().post("/map", json={}).status_code == 400


def test_map_ok(proxy_env):
    r = _client().post("/map", json={"url": "https://example.com"})
    assert r.status_code == 200
    assert proxy_env["client"].last["include_usage"] is True


def _active_key():
    from key_pool import ApiKey

    return ApiKey(
        key="tvly-raw", masked="tvly-****abcd", is_active=True, is_exhausted=False,
        request_count=0, error_count=0, credits_used=0, credits_limit=0,
        last_used_at=0, added_at=0, last_error="",
    )


# ── /research ─────────────────────────────────────────────────
def test_research_missing_input_400(proxy_env):
    r = _client().post("/research", json={})
    assert r.status_code == 400
    assert "detail" in r.json()


def test_research_submit_ok_and_pins_key(proxy_env, monkeypatch, tmp_path):
    """提交成功：返回 request_id，并把 request_id→key 映射写入 SQLite（供状态查询用同一 key）。"""
    mcp_server._research_keys.clear()
    r = _client().post("/research", json={
        "input": "q", "model": "mini", "output_length": "long",
        "max_sources": "5", "unknown_field": "ignored",
    })
    assert r.status_code == 200
    data = r.json()
    assert data["request_id"] == "rid-r"
    assert data["status"] == "pending"
    # 参数白名单透传与归一化（未在字段内的参数被忽略）
    last = proxy_env["client"].last
    assert last["input"] == "q"
    assert last["model"] == "mini"
    assert last["output_length"] == "long"
    assert last["max_sources"] == 5
    assert "unknown_field" not in last
    # request_id→key 映射已写入（内存 + SQLite）
    assert (mcp_server._research_keys.get("rid-r") or {}).get("masked") == "tvly-***"
    entry = mcp_server.research_store.get_research_key("rid-r")
    assert entry is not None and entry["masked"] == "tvly-***"
    mcp_server._research_keys.clear()


def test_research_auth_required(proxy_env, monkeypatch):
    _set_token(monkeypatch, TOKEN)
    c = _client()
    assert c.post("/research", json={"input": "q"}).status_code == 401
    r = c.post("/research", json={"input": "q"}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200


def test_research_files_passthrough(proxy_env):
    """官方 files 附件（base64）参数经代理透传（仅 REST，MCP 侧不加）。"""
    files = [
        {"name": "q1-report.md", "data": "aGVsbG8gd29ybGQ=", "type": "base64"},
    ]
    r = _client().post("/research", json={"input": "q", "files": files})
    assert r.status_code == 200
    last = proxy_env["client"].last
    assert last["files"] == files


def test_research_status_pinned_key(proxy_env, monkeypatch, tmp_path):
    """状态查询优先用提交时的同一 key（任务按 key 隔离）。"""
    used: dict = {}
    # 先提交：写入 request_id→key 映射（内存 + SQLite）
    mcp_server._research_keys.clear()
    _client().post("/research", json={"input": "q"})
    # 状态查询：_client_for 应收到 pinned ApiKey 的 raw key
    monkeypatch.setattr(tavily_proxy.pool, "get_key", lambda masked: _active_key())
    monkeypatch.setattr(
        tavily_proxy, "_client_for",
        lambda key, project_id=None: (used.setdefault("raw", key), _FakeClient())[1],
    )
    r = _client().get("/research/rid-r")
    assert r.status_code == 200
    assert r.json()["status"] == "completed"
    assert used.get("raw") == "tvly-raw"  # 用了提交时的 key（_active_key 的明文）
    mcp_server._research_keys.clear()


def test_research_status_no_mapping_404(proxy_env, monkeypatch):
    """无映射（未知 request_id）：404 明确错误，不再回退池轮询（用其他 key 必 404）。"""
    r = _client().get("/research/rid-unknown")
    assert r.status_code == 404
    assert "error" in r.json()["detail"]
    assert "未找到" in r.json()["detail"]["error"]


# ── P1 复查：research 状态轮询限流信号与 pinned 冷却（审查项 5/6）──
def test_research_status_rate_limited_429(proxy_env, monkeypatch, tmp_path):
    """pinned key 冷却（RateLimitedError）：/research/{id} 返回 HTTP 429 + Retry-After 头。"""
    from key_pool import RateLimitedError

    mcp_server._save_research_key("rid-rl", "tvly-rl***")

    def fake_remaining(masked):
        raise RateLimitedError(18.0)

    monkeypatch.setattr(tavily_proxy.pool, "get_key", lambda masked: _active_key())
    monkeypatch.setattr(tavily_proxy.pool, "rate_limit_remaining", fake_remaining)
    r = _client().get("/research/rid-rl")
    assert r.status_code == 429
    assert r.headers.get("Retry-After") == "18.0"
    assert "error" in r.json()["detail"]
    mcp_server._research_keys.clear()


def test_research_status_pinned_cooldown_429(proxy_env, monkeypatch, tmp_path):
    """pinned key 处于 429 冷却：返回 429 + Retry-After（剩余冷却），不直接发请求。"""
    mcp_server._save_research_key("rid-cool", "tvly-pinned***")
    monkeypatch.setattr(tavily_proxy.pool, "get_key", lambda masked: _active_key())
    monkeypatch.setattr(tavily_proxy.pool, "rate_limit_remaining", lambda masked: 12.0)
    r = _client().get("/research/rid-cool")
    assert r.status_code == 429
    assert r.headers.get("Retry-After") == "12.0"
    mcp_server._research_keys.clear()


# ── P2-4.4：pinned key 不可用 → 404 明确错误（不再池回退）────────
def test_research_status_pinned_key_unavailable_404(proxy_env, monkeypatch):
    """pinned key 删除/不存在：404 明确错误，不回退池轮询。"""
    mcp_server._save_research_key("rid-gone", "tvly-gone***")
    monkeypatch.setattr(tavily_proxy.pool, "get_key", lambda masked: None)
    r = _client().get("/research/rid-gone")
    assert r.status_code == 404
    assert "已不可用" in r.json()["detail"]["error"]
    mcp_server._research_keys.clear()


def test_research_status_pinned_key_inactive_404(proxy_env, monkeypatch):
    """pinned key 停用/耗尽：404 明确错误。"""
    from key_pool import ApiKey

    inactive = ApiKey(
        key="tvly-raw", masked="tvly-****abcd", is_active=False, is_exhausted=False,
        request_count=0, error_count=0, credits_used=0, credits_limit=0,
        last_used_at=0, added_at=0, last_error="",
    )
    mcp_server._save_research_key("rid-inact", "tvly-****abcd")
    monkeypatch.setattr(tavily_proxy.pool, "get_key", lambda masked: inactive)
    r = _client().get("/research/rid-inact")
    assert r.status_code == 404
    mcp_server._research_keys.clear()


# ── P2-4.2：GET /research/{id} 错误映射（对齐 _call）───────────
class _ErrClient:
    """get_research 抛指定异常的假 client。"""

    def __init__(self, exc):
        self._exc = exc

    def get_research(self, request_id):
        raise self._exc


def _patch_status_client(monkeypatch, exc):
    """pinned 有效（活跃/未耗尽/无冷却），get_research 抛 exc。"""
    mcp_server._save_research_key("rid-err", "tvly-err***")
    monkeypatch.setattr(tavily_proxy.pool, "get_key", lambda masked: _active_key())
    monkeypatch.setattr(tavily_proxy.pool, "rate_limit_remaining", lambda masked: 0.0)
    monkeypatch.setattr(tavily_proxy, "_client_for", lambda key, project_id=None: _ErrClient(exc))


def test_research_status_error_mapping_401(proxy_env, monkeypatch):
    """官方 401（认证失效）：映射 HTTP 401。"""
    from requests.exceptions import HTTPError

    resp = _FakeResp(401, {"detail": {"error": "Unauthorized: invalid api key"}})
    _patch_status_client(monkeypatch, HTTPError("401 Client Error: Unauthorized", response=resp))
    r = _client().get("/research/rid-err")
    assert r.status_code == 401
    mcp_server._research_keys.clear()


def test_research_status_error_mapping_404(proxy_env, monkeypatch):
    """官方 404（任务不存在/用错 key）：透传 HTTP 404。"""
    from requests.exceptions import HTTPError

    resp = _FakeResp(404, {})
    _patch_status_client(monkeypatch, HTTPError("404 Client Error: Not Found", response=resp))
    r = _client().get("/research/rid-err")
    assert r.status_code == 404
    mcp_server._research_keys.clear()


def test_research_status_error_mapping_429_retry_after(proxy_env, monkeypatch):
    """官方 429：映射 HTTP 429 + 透传 Retry-After 头。"""
    exc = Exception("Your request has been blocked due to excessive requests.")
    exc.retry_after = 7.5
    _patch_status_client(monkeypatch, exc)
    r = _client().get("/research/rid-err")
    assert r.status_code == 429
    assert r.headers.get("Retry-After") == "7.5"
    mcp_server._research_keys.clear()


def test_research_status_error_mapping_432(proxy_env, monkeypatch):
    """官方 432（额度耗尽）：映射 HTTP 432。"""
    exc = Exception("This request exceeds your plan's set usage limit. Please upgrade your plan.")
    _patch_status_client(monkeypatch, exc)
    r = _client().get("/research/rid-err")
    assert r.status_code == 432
    mcp_server._research_keys.clear()


def test_research_status_error_mapping_500_fallback(proxy_env, monkeypatch):
    """其他异常：500 兜底。"""
    _patch_status_client(monkeypatch, Exception("boom"))
    r = _client().get("/research/rid-err")
    assert r.status_code == 500
    mcp_server._research_keys.clear()


# ── P1-1：/search 响应缓存（命中不转发、不记账）───────────────
def test_proxy_search_cache_hit_skips_forward(proxy_env, monkeypatch):
    """命中缓存：不再转发官方（_run_with_retry 不调用、不记账），直接返回缓存结果。"""
    calls = {"n": 0}

    def counting_retry(ep, fn, on_success=None, source=None, **kw):
        calls["n"] += 1
        return json.dumps(fn(proxy_env["client"]), ensure_ascii=False)

    monkeypatch.setattr(tavily_proxy, "_run_with_retry", counting_retry)
    c = _client()
    r1 = c.post("/search", json={"query": "proxy-cache-probe"})
    assert r1.status_code == 200
    assert calls["n"] == 1
    r2 = c.post("/search", json={"query": "proxy-cache-probe"})
    assert r2.status_code == 200
    assert r2.json() == r1.json()   # 命中返回缓存值
    assert calls["n"] == 1          # 未再转发官方（不消耗配额、不记账）


def test_proxy_search_cache_parameters_do_not_share(proxy_env, monkeypatch):
    """参数不同不串缓存：topic/时间参数参与缓存键（news 不与 general 串）。"""
    calls = {"n": 0}

    def counting_retry(ep, fn, on_success=None, source=None, **kw):
        calls["n"] += 1
        return json.dumps(fn(proxy_env["client"]), ensure_ascii=False)

    monkeypatch.setattr(tavily_proxy, "_run_with_retry", counting_retry)
    c = _client()
    c.post("/search", json={"query": "proxy-param", "topic": "general"})
    c.post("/search", json={"query": "proxy-param", "topic": "news"})
    c.post("/search", json={"query": "proxy-param", "topic": "general"})  # 命中 general
    c.post("/search", json={"query": "proxy-param", "topic": "news"})     # 命中 news
    assert calls["n"] == 2
    c.post("/search", json={"query": "proxy-param", "max_results": 20})   # 新参数 → miss
    assert calls["n"] == 3


def test_proxy_search_error_response_not_cached(proxy_env, monkeypatch):
    """错误响应不写缓存：同参数后续请求仍会转发（不会返回过期错误）。"""
    state = {"mode": "error"}

    def flaky_retry(ep, fn, on_success=None, source=None, **kw):
        if state["mode"] == "error":
            return json.dumps({"error": "boom"}, ensure_ascii=False)
        return json.dumps(fn(proxy_env["client"]), ensure_ascii=False)

    monkeypatch.setattr(tavily_proxy, "_run_with_retry", flaky_retry)
    c = _client()
    r1 = c.post("/search", json={"query": "proxy-flaky"})
    assert r1.status_code == 500
    state["mode"] = "ok"
    r2 = c.post("/search", json={"query": "proxy-flaky"})
    assert r2.status_code == 200  # 未命中错误缓存，重新转发成功


# ── P1-3：代理 project_id 口径统一（本地 "" ↔ 官方不注入 X-Project-ID）──
def test_proxy_search_does_not_inject_x_project_id(monkeypatch):
    """代理转发不注入 X-Project-ID：真实 _run_with_retry 链路下 TavilyClient
    收到的 project_id 为 None（本地记账 project_id='' 对应官方无 project）。"""
    captured = {}

    class _C:
        def __init__(self, key, **kwargs):
            captured["project_id"] = kwargs.get("project_id")

        def search(self, **kw):
            return {"query": kw["query"], "results": [{"title": "t", "url": "u", "content": "c"}]}

    monkeypatch.setattr(tavily_proxy.pool, "next_available_key", lambda ep: ("tvly-raw", "tvly-***"))
    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "_apply_default_timeout", lambda c: None)
    monkeypatch.setattr(mcp_server, "_patch_error_headers", lambda c: None)
    monkeypatch.setattr(tavily_proxy, "_record", lambda *a, **k: None)
    monkeypatch.setattr(tavily_proxy, "_fresh_settings", lambda: {"proxy_token": ""})
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": "proj-1"})
    r = _client().post("/search", json={"query": "no-proj"})
    assert r.status_code == 200
    assert r.json()["results"][0]["title"] == "t"
    # 配置了 mcp_project_id 但代理请求不注入（本地记账 project_id="" 与官方口径一致）
    assert captured["project_id"] is None
