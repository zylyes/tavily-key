"""MCP 服务器测试：Bearer 鉴权中间件、工具调用（mock client）、research 流式回退。"""
import asyncio
import json
import threading

import mcp_server
import pytest
from key_pool import ApiKey
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient


@pytest.fixture(autouse=True)
def _isolate_research_keys(tmp_path, monkeypatch):
    """隔离 research 任务存储：所有测试写入独立 SQLite，避免污染真实 data/。

    research_store 单例替换为指向临时库的实例（关闭兼容迁移，避免把真实
    data/ 的旧 JSON 导入临时库）；内存映射/看板缓存清空。
    """
    from research_store import ResearchStore

    store = ResearchStore(db_path=str(tmp_path / "research_test.db"), migrate=False)
    monkeypatch.setattr(mcp_server, "research_store", store)
    mcp_server._research_keys.clear()
    yield
    mcp_server._research_keys.clear()
    mcp_server._research_task_cache.clear()
    store.close_all_connections()


@pytest.fixture(autouse=True)
def _isolate_search_cache():
    """隔离 search 响应缓存：每个测试独立，避免缓存命中跨测试串扰。"""
    mcp_server._search_cache.clear()
    yield
    mcp_server._search_cache.clear()


def _inner_app():
    async def hello(request):
        return JSONResponse({"ok": True})

    return Starlette(routes=[Route("/", hello)])


def test_bearer_auth_requires_token():
    app = mcp_server._wrap_bearer_auth(_inner_app(), "sekret")
    client = TestClient(app)
    assert client.get("/").status_code == 401
    r = client.get("/", headers={"Authorization": "Bearer sekret"})
    assert r.status_code == 200
    r = client.get("/", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401


def test_is_client_error():
    from tavily import BadRequestError

    # SDK 对 HTTP 400 抛 BadRequestError → 客户端错误
    assert mcp_server._is_client_error(BadRequestError("invalid search_depth")) is True
    # 消息兜底：含 400 Bad Request / bad request
    assert mcp_server._is_client_error(Exception("400 Bad Request for url")) is True
    assert mcp_server._is_client_error(Exception("Bad request: missing parameter")) is True
    # 服务器侧错误不计为客户端错误
    assert mcp_server._is_client_error(TimeoutError("request timed out")) is False
    assert mcp_server._is_client_error(Exception("Internal Server Error")) is False
    assert mcp_server._is_client_error(Exception("This request exceeds your plan's set usage limit")) is False
    assert mcp_server._is_client_error(Exception("Unauthorized: invalid api key")) is False


def test_is_dns_error():
    """DNS 解析失败判定：消息含 getaddrinfo/name resolution 等即识别。"""
    assert mcp_server._is_dns_error(Exception("getaddrinfo failed for api.tavily.com")) is True
    assert mcp_server._is_dns_error(Exception("All connection attempts failed: Name resolution failed")) is True
    assert mcp_server._is_dns_error(Exception("temporary failure in name resolution")) is True
    assert mcp_server._is_dns_error(Exception("[Errno -2] Name or service not known")) is True
    # 非 DNS 错误不误判
    assert mcp_server._is_dns_error(Exception("432 plan limit exceeded")) is False
    assert mcp_server._is_dns_error(Exception("request timed out")) is False
    assert mcp_server._is_dns_error(Exception("429 Too Many Requests")) is False


def test_bearer_auth_disabled_when_no_token():
    app = mcp_server._wrap_bearer_auth(_inner_app(), "")
    client = TestClient(app)
    assert client.get("/").status_code == 200


def test_bearer_auth_hot_reload_token(monkeypatch):
    """token=None（main 调用方式）：中间件每次请求热读配置，改 token 无需重启。"""
    app = mcp_server._wrap_bearer_auth(_inner_app())
    client = TestClient(app)
    # 初始未配置 token → 放行
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_token": ""})
    assert client.get("/").status_code == 200
    # 面板设置 token → 立即生效（无需重启）
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_token": "hot-token"})
    assert client.get("/").status_code == 401
    assert client.get("/", headers={"Authorization": "Bearer hot-token"}).status_code == 200
    assert client.get("/", headers={"Authorization": "Bearer wrong"}).status_code == 401
    # 清空 token → 恢复放行
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_token": ""})
    assert client.get("/").status_code == 200


def test_bearer_auth_passes_through_lifespan(monkeypatch):
    """纯 ASGI 包装透传 lifespan：内层 app 的 lifespan 正常触发。

    streamable-http 模式依赖 Starlette lifespan 调用 session manager.run() 初始化
    task_group；此前用外层 Starlette + Mount 包裹会阻断内层 lifespan，导致每个
    POST /mcp 都 500 "Task group is not initialized"（回归测试）。
    """
    import contextlib

    events = []

    @contextlib.asynccontextmanager
    async def _lifespan(app):
        events.append("start")
        yield
        events.append("stop")

    inner = Starlette(
        routes=[Route("/", lambda r: JSONResponse({"ok": True}))],
        lifespan=_lifespan,
    )
    app = mcp_server._wrap_bearer_auth(inner)
    with TestClient(app) as client:
        assert events == ["start"]       # 内层 lifespan 已触发
        assert client.get("/").status_code == 200
    assert events == ["start", "stop"]   # 关闭时正常退出 lifespan


def test_save_research_key_no_cap(tmp_path, monkeypatch):
    """research 映射无 1000 条上限：SQLite 全量保留（旧 JSON 方案裁剪最旧）。"""
    mcp_server._research_keys.clear()
    for i in range(1005):
        mcp_server._save_research_key(f"rid-{i}", f"tvly-***{i}")
    assert len(mcp_server._research_keys) == 1005
    assert "rid-0" in mcp_server._research_keys      # 最旧保留（不再裁剪）
    assert "rid-1004" in mcp_server._research_keys   # 最新保留
    assert mcp_server.research_store.count_research_keys() == 1005
    mcp_server._research_keys.clear()


def test_key_strategy_default_round_robin(monkeypatch):
    monkeypatch.setattr(mcp_server, "get_settings", lambda: {})
    assert mcp_server._key_strategy() == "round-robin"


def test_key_strategy_reads_config(monkeypatch):
    monkeypatch.setattr(mcp_server, "get_settings", lambda: {"key_strategy": "least-used"})
    assert mcp_server._key_strategy() == "least-used"


class _FakeSearchClient:
    def search(self, **kwargs):
        return {"query": kwargs["query"], "results": [{"title": "t", "url": "u", "content": "c"}]}


def test_tavily_search_tool(monkeypatch):
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_FakeSearchClient(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_search("hello")))
    assert out["results"][0]["title"] == "t"


class _FakeResearchClient:
    """research 默认抛 stream-required，stream=True 时返回 SSE 帧。"""

    def research(self, **kwargs):
        if kwargs.get("stream"):
            return (
                b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n'
                b'data: {"choices":[{"delta":{"content":"World"}}]}\n\n'
                b'data: [DONE]\n\n'
            )
        raise Exception("research_stream_required (HTTP 400): please use stream=true")

    def get_research(self, request_id):
        return {"status": "completed", "content": "unused"}


def test_tavily_research_stream_fallback(monkeypatch):
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_FakeResearchClient(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research("q", model="mini", timeout=10)))
    assert out["status"] == "completed"
    assert out["content"] == "Hello World"


def test_research_stream_helper_parses_sse():
    client = _FakeResearchClient()
    result = mcp_server._research_stream(
        client, "q", "mini", "numbered", 10.0, {}
    )
    assert result["content"] == "Hello World"


# ── 新增：新参数 / 重试 / 异步 research ───────────────────────
def test_tavily_search_auto_parameters(monkeypatch):
    captured = {}

    class _C:
        def search(self, **kw):
            captured.update(kw)
            return {"query": kw["query"], "results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    asyncio.run(mcp_server.tavily_search("q", auto_parameters=True))
    assert captured.get("auto_parameters") is True


def test_tavily_search_safe_search(monkeypatch):
    """safe_search 参数透传（与代理 /search 对齐，双入口行为一致）。"""
    captured = {}

    class _C:
        def search(self, **kw):
            captured.update(kw)
            return {"query": kw["query"], "results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    asyncio.run(mcp_server.tavily_search("q", safe_search=True))
    assert captured.get("safe_search") is True
    asyncio.run(mcp_server.tavily_search("q", safe_search=False))
    assert captured.get("safe_search") is False


def test_extract_timeout_default(monkeypatch):
    """Extract 默认超时统一 30s（对齐官方 SDK），显式传参优先。"""
    captured = {}

    class _C:
        def extract(self, **kw):
            captured.update(kw)
            return {"results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    asyncio.run(mcp_server.tavily_extract(["https://a.com"], extract_depth="basic"))
    assert captured.get("timeout") == 30.0
    asyncio.run(mcp_server.tavily_extract(["https://a.com"], extract_depth="advanced"))
    assert captured.get("timeout") == 30.0
    asyncio.run(mcp_server.tavily_extract(["https://a.com"], extract_depth="advanced", timeout=45))
    assert captured.get("timeout") == 45.0


def test_run_with_retry_switches_key_on_quota(monkeypatch):
    state = {"calls": 0}

    class _Bad:
        def search(self, **kw):
            raise Exception("432 plan limit exceeded")

    class _Good:
        def search(self, **kw):
            return {"results": [{"title": "t", "url": "u", "content": "c"}]}

    def fake_get_client(*a, **k):
        state["calls"] += 1
        if state["calls"] == 1:
            return _Bad(), "tvly-bad***"
        return _Good(), "tvly-good***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 2
    assert out["results"][0]["title"] == "t"


def test_tavily_research_wait_false_returns_request_id(monkeypatch):
    class _C:
        def research(self, **kw):
            return {"request_id": "rid-1"}

        def get_research(self, request_id):
            return {"status": "completed", "content": "x"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research("q", wait=False)))
    assert out["request_id"] == "rid-1"
    assert out["status"] == "submitted"


def test_tavily_research_status_tool(monkeypatch):
    class _C:
        def __init__(self, key, **kwargs):
            pass

        def get_research(self, request_id):
            return {"status": "completed", "content": "done"}

    fake_key = ApiKey(
        key="tvly-raw", masked="tvly-***", is_active=True, is_exhausted=False,
        request_count=0, error_count=0, credits_used=0, credits_limit=0,
        last_used_at=0.0, added_at=0.0, last_error="",
    )
    mcp_server._save_research_key("rid-1", "tvly-***")
    monkeypatch.setattr(mcp_server.pool, "get_key", lambda masked: fake_key)
    monkeypatch.setattr(mcp_server.pool, "rate_limit_remaining", lambda masked: 0.0)
    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research_status("rid-1")))
    assert out["status"] == "completed"
    mcp_server._research_keys.clear()


def test_norm_flag_string_true():
    assert mcp_server._norm_flag("true") is True
    assert mcp_server._norm_flag("False") is False
    assert mcp_server._norm_flag("TRUE") is True
    assert mcp_server._norm_flag("basic") == "basic"
    assert mcp_server._norm_flag("advanced") == "advanced"
    assert mcp_server._norm_flag("markdown") == "markdown"
    assert mcp_server._norm_flag(True) is True
    assert mcp_server._norm_flag(False) is False


def test_norm_flag_enum_case_insensitive():
    """枚举字符串（basic/advanced/markdown/text）应忽略大小写统一转小写，避免 API 400。"""
    assert mcp_server._norm_flag("Basic") == "basic"
    assert mcp_server._norm_flag("ADVANCED") == "advanced"
    assert mcp_server._norm_flag("Markdown") == "markdown"
    assert mcp_server._norm_flag("Text") == "text"


def test_norm_chunks_clamps_and_normalizes():
    """chunks_per_source 归一化：转 int 并钳制到合法范围。"""
    # 正常值原样保留
    assert mcp_server._norm_chunks(3, 1, 5) == 3
    assert mcp_server._norm_chunks(1, 1, 3) == 1
    # float / 数字字符串归一化为 int
    assert mcp_server._norm_chunks(3.0, 1, 5) == 3
    assert mcp_server._norm_chunks("2", 1, 5) == 2
    # 越界钳制（截图场景：客户端传非法值 → 官方 400「must be an integer between 1 and 5」）
    assert mcp_server._norm_chunks(0, 1, 5) == 1
    assert mcp_server._norm_chunks(10, 1, 5) == 5
    assert mcp_server._norm_chunks(10, 1, 3) == 3  # search 上限 3
    # 无法转换回退默认 3
    assert mcp_server._norm_chunks("abc", 1, 5) == 3
    assert mcp_server._norm_chunks(None, 1, 5) == 3


def test_tavily_extract_clamps_chunks_per_source(monkeypatch):
    """extract 的 chunks_per_source 越界时钳制到 1-5，不再触发官方 400。"""
    captured = {}

    class _C:
        def extract(self, **kw):
            captured.clear()
            captured.update(kw)
            return {"results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    asyncio.run(mcp_server.tavily_extract(["https://a.com"], query="q", chunks_per_source=10))
    assert captured.get("chunks_per_source") == 5
    asyncio.run(mcp_server.tavily_extract(["https://a.com"], query="q", chunks_per_source=0))
    assert captured.get("chunks_per_source") == 1
    # 未传 query 时不携带 chunks_per_source
    asyncio.run(mcp_server.tavily_extract(["https://a.com"]))
    assert "chunks_per_source" not in captured


def test_tavily_search_clamps_chunks_per_source(monkeypatch):
    """search 的 chunks_per_source 钳制到 1-3（官方 search 上限 3）。"""
    captured = {}

    class _C:
        def search(self, **kw):
            captured.update(kw)
            return {"query": kw["query"], "results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    asyncio.run(mcp_server.tavily_search("q", chunks_per_source=8))
    assert captured.get("chunks_per_source") == 3
    asyncio.run(mcp_server.tavily_search("q", chunks_per_source=0))
    assert captured.get("chunks_per_source") == 1
    asyncio.run(mcp_server.tavily_search("q", chunks_per_source="2"))
    assert captured.get("chunks_per_source") == 2


def test_tavily_search_normalizes_include_answer(monkeypatch):
    captured = {}

    class _C:
        def search(self, **kw):
            captured.update(kw)
            return {"query": kw["query"], "results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    asyncio.run(mcp_server.tavily_search("q", include_answer="true", include_raw_content="false"))
    assert captured.get("include_answer") is True
    assert captured.get("include_raw_content") is False
    asyncio.run(mcp_server.tavily_search("q", include_answer="basic", include_raw_content="markdown"))
    assert captured.get("include_answer") == "basic"
    assert captured.get("include_raw_content") == "markdown"


def test_tavily_research_status_uses_same_key(monkeypatch):
    """status 查询必须复用提交 research 时的同一 key（任务按 key 隔离）。"""
    used = {}

    class _C:
        def __init__(self, key, **kwargs):
            self._key = key

        def research(self, **kw):
            return {"request_id": "rid-same"}

        def get_research(self, request_id):
            used["key"] = self._key
            return {"status": "completed", "content": "done"}

    fake_key = ApiKey(
        key="tvly-pinned-raw", masked="tvly-pinned***", is_active=True, is_exhausted=False,
        request_count=0, error_count=0, credits_used=0, credits_limit=0,
        last_used_at=0.0, added_at=0.0, last_error="",
    )
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C("tvly-fallback"), "tvly-fallback***"))
    monkeypatch.setattr(mcp_server.pool, "get_key", lambda masked: fake_key)
    monkeypatch.setattr(mcp_server, "TavilyClient", _C)  # 构造真实 client 时返回 fake
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    import tempfile
    from pathlib import Path
    monkeypatch.setattr(mcp_server, "_RESEARCH_KEYS_PATH", Path(tempfile.mkdtemp()) / "research_keys.json")

    mcp_server._research_keys.clear()
    asyncio.run(mcp_server.tavily_research("q", wait=False))
    out = json.loads(asyncio.run(mcp_server.tavily_research_status("rid-same")))
    assert out["status"] == "completed"
    assert used["key"] == "tvly-pinned-raw"  # 用了提交时的 key，而非轮询 key
    mcp_server._research_keys.clear()


def test_logging_rotation(tmp_path, monkeypatch):
    """日志文件超限自动轮转（RotatingFileHandler），长驻进程日志不再无限膨胀。"""
    import logging

    import logging_setup

    monkeypatch.setattr(logging_setup, "_root", None)
    monkeypatch.setattr("logging_setup.runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(logging_setup, "_rotation_config", lambda: (1024, 2))
    logger = logging_setup.setup("test-rotation", "rot.log", logging.INFO)
    for i in range(300):
        logger.info("padding line %d %s", i, "x" * 60)
    for h in logger.handlers:
        h.close()
    names = [p.name for p in tmp_path.iterdir()]
    assert "rot.log" in names
    assert any(n.startswith("rot.log.") for n in names)  # 已产生轮转备份
    # 主文件大小受控：不会把全部 ~24KB 写入单一文件（已轮转分流到备份）
    main_size = (tmp_path / "rot.log").stat().st_size
    assert main_size <= 1024 * 2


def test_research_key_persists_across_reload(monkeypatch, tmp_path):
    """request_id→masked 映射落 SQLite，模拟重启后 _load_research_keys 可恢复。"""
    mcp_server._save_research_key("rid-persist", "tvly-persist***", {"input": "q"})
    # 同步落库：保存后立即可从 store 读取
    entry = mcp_server.research_store.get_research_key("rid-persist")
    assert entry["masked"] == "tvly-persist***"
    assert entry["params"]["input"] == "q"

    # 模拟重启：清空内存后重新从 SQLite 加载
    mcp_server._research_keys.clear()
    mcp_server._load_research_keys()
    assert (mcp_server._research_keys.get("rid-persist") or {}).get("masked") == "tvly-persist***"

    mcp_server._research_keys.clear()


def test_research_key_save_writes_store_sync(monkeypatch, tmp_path):
    """_save_research_key 同步写 SQLite：无需冲刷即可从 store 读取（取代延迟合并写盘）。"""
    mcp_server._save_research_key("rid-1", "tvly-1***")
    mcp_server._save_research_key("rid-2", "tvly-2***")
    store = mcp_server.research_store
    assert store.get_research_key("rid-1")["masked"] == "tvly-1***"
    assert store.get_research_key("rid-2")["masked"] == "tvly-2***"
    assert store.count_research_keys() == 2
    mcp_server._research_keys.clear()


def test_apply_default_timeout_injects_session_timeout():
    """get_research 走 requests.Session.get() 且无显式 timeout，必须注入默认超时兜底。"""
    import requests

    calls = {}

    class _ProbeSession(requests.Session):
        def request(self, *args, **kwargs):
            calls["timeout"] = kwargs.get("timeout")
            return super().request(*args, **kwargs)

    client = mcp_server.TavilyClient(api_key="tvly-probe", session=_ProbeSession())
    mcp_server._apply_default_timeout(client)
    assert calls == {}

    # session.get()（get_research 路径）应带上默认超时
    with pytest.raises(Exception):
        client.get_research("rid-1")  # 连接必然失败，但会经过 request()
    assert calls.get("timeout") == mcp_server._REQUEST_TIMEOUT


def test_apply_default_timeout_keeps_explicit_timeout():
    """显式传 timeout 的调用（search 等）应覆盖默认值，不受注入影响。"""
    import requests

    calls = {}

    class _ProbeSession(requests.Session):
        def request(self, *args, **kwargs):
            calls["timeout"] = kwargs.get("timeout")
            raise requests.ConnectionError("probe")

    client = mcp_server.TavilyClient(api_key="tvly-probe", session=_ProbeSession())
    mcp_server._apply_default_timeout(client)

    # search 显式传 timeout=5，应覆盖注入的默认值
    with pytest.raises(Exception):
        client.search("q", max_results=1, timeout=5)
    assert calls.get("timeout") == 5


def test_norm_country_valid_cases():
    """两位 ISO 代码应保留并转小写；空值原样返回。"""
    assert mcp_server._norm_country("") == ""
    assert mcp_server._norm_country("us") == "us"
    assert mcp_server._norm_country("US") == "us"
    assert mcp_server._norm_country("  CN  ") == "cn"
    assert mcp_server._norm_country("jp") == "jp"


def test_norm_country_invalid_raises():
    """非两位字母代码（全名/中文/数字/三位）应抛 ValueError。"""
    for bad in ("China", "中国", "USA", "u1", "usx", "u", "US-"):
        with pytest.raises(ValueError):
            mcp_server._norm_country(bad)


def test_tavily_search_validates_country(monkeypatch):
    """非法 country 直接返回友好错误、不触达 API；合法值转小写透传。"""
    captured = {}

    class _C:
        def search(self, **kw):
            captured.update(kw)
            return {"query": kw["query"], "results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)

    # 非法 country：返回错误 JSON，且 client.search 不被调用
    out = json.loads(asyncio.run(mcp_server.tavily_search("q", country="China")))
    assert "error" in out
    assert "country" in out["error"].lower()
    assert captured == {}  # 未触达 client.search

    # 合法 country：大写转小写后透传
    asyncio.run(mcp_server.tavily_search("q", country="US"))
    assert captured.get("country") == "us"


# ── P0-1：Research 流式三段式超时 ──────────────────────────────
def test_default_research_timeout_by_model():
    """默认总时长按 model：mini/auto 300s、pro 900s。"""
    assert mcp_server._default_research_timeout("mini") == 300.0
    assert mcp_server._default_research_timeout("auto") == 300.0
    assert mcp_server._default_research_timeout("pro") == 900.0
    assert mcp_server._default_research_timeout("PRO") == 900.0


def test_research_stream_deadline_returns_timeout(monkeypatch):
    """整体 deadline：滴灌流超过总时长应返回 status=timeout 与部分内容，并显式关闭连接。"""
    class _Slow:
        def __init__(self):
            self.closed = False

        def research(self, **kwargs):
            return self

        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n'
            yield b'data: {"choices":[{"delta":{"content":"World"}}]}\n\n'

        def close(self):
            self.closed = True

    fake = {"now": 1000.0}

    def _t():
        fake["now"] += 1.0
        return fake["now"]

    monkeypatch.setattr(mcp_server.time, "time", _t)
    slow = _Slow()
    result = mcp_server._research_stream(slow, "q", "mini", "numbered", 1.0, {})
    assert result["status"] == "timeout"
    assert result["content"] == "Hello "  # 只拼到超时前的部分内容
    assert "deadline" in result["error"]
    assert slow.closed is True  # 超时后显式关闭连接


def test_research_stream_read_error_returns_partial():
    """流读取阶段异常：返回 status=error 与部分内容，不向上抛（避免回退重复提交）。"""
    class _Broken:
        def research(self, **kwargs):
            yield b'data: {"choices":[{"delta":{"content":"Part"}}]}\n\n'
            raise RuntimeError("connection reset by peer")

    result = mcp_server._research_stream(_Broken(), "q", "mini", "numbered", 10.0, {})
    assert result["status"] == "error"
    assert result["content"] == "Part"
    assert "connection reset" in result["error"]


def test_research_impl_stream_timeout_no_fallback(monkeypatch):
    """流已开始后整体超时：返回 timeout 结果，不回退「提交+轮询」（避免重复提交双倍消耗）。"""
    state = {"polled": False}

    class _Slow:
        def research(self, **kwargs):
            if kwargs.get("stream"):
                return iter([
                    b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n',
                    b'data: {"choices":[{"delta":{"content":"World"}}]}\n\n',
                ])
            return {"request_id": "rid-fallback"}

        def get_research(self, request_id):
            state["polled"] = True
            return {"status": "completed", "content": "fallback-report"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_Slow(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    # 固定默认超时为 1.0：避免下限保护把传入的 1.0 提升到 300，干扰超时场景模拟
    monkeypatch.setattr(mcp_server, "_default_research_timeout", lambda model: 1.0)
    fake = {"now": 1000.0}

    def _t():
        fake["now"] += 1.0
        return fake["now"]

    monkeypatch.setattr(mcp_server.time, "time", _t)
    out = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, True, 1.0, 2.0))
    assert out["status"] == "timeout"
    assert out["content"] == "Hello "
    assert state["polled"] is False  # 未回退提交+轮询


def test_research_impl_raises_small_timeout_to_model_default(monkeypatch):
    """下限保护：客户端显式传入的 timeout 低于模型默认值时自动提升，并在返回 JSON 注明。"""
    captured = {}

    class _C:
        def research(self, **kwargs):
            captured["stream_timeout"] = kwargs.get("timeout")
            return {"status": "completed", "content": "report"}

        def get_research(self, request_id):
            return {"status": "completed", "content": "x"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    # 显式传 120s（低于 mini 默认 300s）→ 应提升到 300，并在响应中注明
    out = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, True, 120, 2.0))
    assert out["status"] == "completed"
    assert out["timeout_raised"]["requested"] == 120.0
    assert out["timeout_raised"]["applied"] == 300.0
    # 流式 idle 读超时段应使用提升后的 300s（而非客户端传入的 120s）
    assert captured["stream_timeout"][1] == 300.0
    # 显式传 500s（高于默认）→ 不提升，无 timeout_raised 字段
    out2 = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, True, 500, 2.0))
    assert "timeout_raised" not in out2
    assert captured["stream_timeout"][1] == 300.0  # idle 段仍受 _STREAM_IDLE_TIMEOUT 300s 上限约束

    # 不传 timeout（None）→ 默认 300，无 timeout_raised
    out3 = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, True, None, 2.0))
    assert "timeout_raised" not in out3


# ── P0-2：尊重 429 retry-after ─────────────────────────────────
def test_patch_error_headers_attaches_retry_after():
    """wrap 后 429 异常携带 retry-after（SDK 原生异常不带 headers，无法直接读取）。"""
    from tavily.errors import UsageLimitExceededError

    class _Resp:
        status_code = 429
        headers = {"retry-after": "3"}

        def raise_for_status(self):
            raise RuntimeError("boom")

    class _Client:
        def _handle_error_response(self, response):
            raise UsageLimitExceededError("rate limited")

    c = _Client()
    mcp_server._patch_error_headers(c)
    with pytest.raises(Exception) as ei:
        c._handle_error_response(_Resp())
    assert getattr(ei.value, "retry_after", None) == 3.0


def test_patch_error_headers_idempotent():
    """重复 wrap 不重复包装（幂等）。"""
    class _Client:
        def _handle_error_response(self, response):
            raise Exception("boom")

    c = _Client()
    mcp_server._patch_error_headers(c)
    first = c._handle_error_response
    mcp_server._patch_error_headers(c)
    assert c._handle_error_response is first


def test_run_with_retry_short_retry_after_retries_same_key(monkeypatch):
    """429 带短 retry-after(<5s)：同 key 等待重试，不切换其他 key。"""
    state = {"calls": 0, "sleeps": []}

    class _C:
        def search(self, **kw):
            state["calls"] += 1
            if state["calls"] == 1:
                e = Exception("429 Too Many Requests")
                e.retry_after = 2.0
                raise e
            return {"results": [{"title": "t", "url": "u", "content": "c"}]}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda s: state["sleeps"].append(s))
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 2
    assert state["sleeps"] == [2.0]
    assert out["results"][0]["title"] == "t"


def test_run_with_retry_long_retry_after_switches_key(monkeypatch):
    """429 带长 retry-after(>=5s)：切换其他 key 重试。"""
    state = {"calls": 0}

    class _Bad:
        def search(self, **kw):
            e = Exception("429 Too Many Requests")
            e.retry_after = 10.0
            raise e

    class _Good:
        def search(self, **kw):
            return {"results": [{"title": "t", "url": "u", "content": "c"}]}

    def fake_get_client(*a, **k):
        state["calls"] += 1
        if state["calls"] == 1:
            return _Bad(), "tvly-bad***"
        return _Good(), "tvly-good***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 2
    assert out["results"][0]["title"] == "t"


def test_run_with_retry_error_includes_retry_after(monkeypatch):
    """429 长 retry-after 且换 key 仍限流：最终错误响应携带 retry_after 供代理映射头。"""
    state = {"calls": 0}

    class _Bad:
        def search(self, **kw):
            e = Exception("429 Too Many Requests")
            e.retry_after = 10.0
            raise e

    def fake_get_client(*a, **k):
        state["calls"] += 1
        return _Bad(), f"tvly-{state['calls']}***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    # 3 个 key 全部限流 → 返回错误 JSON，且含 retry_after 字段
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 3
    assert out.get("error")
    assert out.get("retry_after") == 10.0


def test_run_with_retry_dns_error_retries_same_key(monkeypatch):
    """DNS 解析失败（瞬时抖动）：不换 key，短暂退避后同 key 重试直至成功。"""
    state = {"calls": 0, "sleeps": []}
    client_calls = {"n": 0}

    class _C:
        def search(self, **kw):
            state["calls"] += 1
            if state["calls"] == 1:
                raise Exception("All connection attempts failed: getaddrinfo failed for api.tavily.com")
            return {"results": [{"title": "t", "url": "u", "content": "c"}]}

    def fake_get_client(*a, **k):
        client_calls["n"] += 1
        return _C(), "tvly-***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda s: state["sleeps"].append(s))
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 2
    assert state["sleeps"] == [1.0]
    assert client_calls["n"] == 1  # 不换 key（域名相同，换 key 无意义）
    assert out["results"][0]["title"] == "t"


def test_run_with_retry_dns_error_exhausts_retries(monkeypatch):
    """DNS 持续失败：同 key 退避重试 2 次后最终返回错误（合计尝试 3 次）。"""
    state = {"calls": 0, "sleeps": []}

    class _C:
        def search(self, **kw):
            state["calls"] += 1
            raise Exception("getaddrinfo failed")

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda s: state["sleeps"].append(s))
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 3
    assert state["sleeps"] == [1.0, 1.0]
    assert "getaddrinfo failed" in out.get("error", "")


# ── P0-5：mcp_human_id 接线 ────────────────────────────────────
def test_client_for_forwards_human_id(monkeypatch):
    """mcp_human_id 配置应通过 SDK 原生参数接线（此前配置存在但从未生效）。"""
    captured = {}

    class _C:
        def __init__(self, key, **kwargs):
            captured["key"] = key
            captured["human_id"] = kwargs.get("human_id")

    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_human_id": "human-123"})
    monkeypatch.setattr(mcp_server, "_apply_default_timeout", lambda c: None)
    monkeypatch.setattr(mcp_server, "_patch_error_headers", lambda c: None)
    mcp_server._client_for("tvly-raw")
    assert captured["key"] == "tvly-raw"
    assert captured["human_id"] == "human-123"


def test_client_for_human_id_empty_passes_none(monkeypatch):
    """mcp_human_id 为空时不传 human_id（避免发空 X-Human-Id 头）。"""
    captured = {}

    class _C:
        def __init__(self, key, **kwargs):
            captured["human_id"] = kwargs.get("human_id")

    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_human_id": ""})
    monkeypatch.setattr(mcp_server, "_apply_default_timeout", lambda c: None)
    monkeypatch.setattr(mcp_server, "_patch_error_headers", lambda c: None)
    mcp_server._client_for("tvly-raw")
    assert captured["human_id"] is None


# ── P1：Research 新能力（output_length / output_schema / max_sources）──
def test_tavily_research_output_length_passthrough(monkeypatch):
    """output_length 透传到 client.research（枚举转小写）。"""
    captured = {}

    class _C:
        def research(self, **kwargs):
            captured.update(kwargs)
            if kwargs.get("stream"):
                return b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
            return {"request_id": "rid"}

        def get_research(self, rid):
            return {"status": "completed", "content": "x"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research("q", output_length="LONG", timeout=5)))
    assert out["status"] == "completed"
    assert captured.get("output_length") == "long"


def test_tavily_research_invalid_output_length(monkeypatch):
    """非法 output_length 直接返回友好错误，不触达 API。"""
    captured = {}

    class _C:
        def research(self, **kwargs):
            captured["called"] = True
            return {"request_id": "rid"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research("q", output_length="huge", timeout=5)))
    assert "error" in out
    assert "output_length" in out["error"]
    assert captured == {}


def test_tavily_research_max_sources_validation(monkeypatch):
    """max_sources 越界返回友好错误；合法值透传。"""
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (object(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research("q", max_sources=20, timeout=5)))
    assert "error" in out
    assert "max_sources" in out["error"]

    captured = {}

    class _C:
        def research(self, **kwargs):
            captured.update(kwargs)
            if kwargs.get("stream"):
                return b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
            return {"request_id": "rid"}

        def get_research(self, rid):
            return {"status": "completed", "content": "x"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research("q", max_sources=5, max_subsources=3, timeout=5)))
    assert out["status"] == "completed"
    assert captured.get("max_sources") == 5
    assert captured.get("max_subsources") == 3


def test_tavily_research_output_schema_stream_structured(monkeypatch):
    """output_schema 结构化：delta.content 为对象时直接作为 content 返回。"""
    class _C:
        def research(self, **kwargs):
            if kwargs.get("stream"):
                return iter([
                    b'data: {"choices":[{"delta":{"content":{"summary":"done","n":3}}}]}\n\n',
                ])
            return {"request_id": "rid"}

        def get_research(self, rid):
            return {"status": "completed", "content": "x"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research(
        "q", output_schema={"properties": {"summary": {"type": "string"}}}, timeout=5)))
    assert out["status"] == "completed"
    assert out["content"] == {"summary": "done", "n": 3}


def test_tavily_research_output_schema_invalid(monkeypatch):
    """output_schema 非 dict 返回友好错误。"""
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (object(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research("q", output_schema="not-a-dict", timeout=5)))
    assert "error" in out
    assert "output_schema" in out["error"]


def test_client_for_forwards_project_id(monkeypatch):
    """mcp_project_id 配置通过 SDK 原生参数接线（X-Project-ID 头）。"""
    captured = {}

    class _C:
        def __init__(self, key, **kwargs):
            captured["key"] = key
            captured["project_id"] = kwargs.get("project_id")
            captured["human_id"] = kwargs.get("human_id")

    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "get_settings_fresh",
                        lambda: {"mcp_project_id": "proj-1", "mcp_human_id": "human-1"})
    monkeypatch.setattr(mcp_server, "_apply_default_timeout", lambda c: None)
    monkeypatch.setattr(mcp_server, "_patch_error_headers", lambda c: None)
    mcp_server._client_for("tvly-raw")
    assert captured["key"] == "tvly-raw"
    assert captured["project_id"] == "proj-1"
    assert captured["human_id"] == "human-1"


def test_client_for_forwards_session_id(monkeypatch):
    """X-Session-Id：进程启动时自动生成一次，进程内所有 key/请求复用同一会话 ID。"""
    captured = {}

    class _C:
        def __init__(self, key, **kwargs):
            captured["session_id"] = kwargs.get("session_id")

    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {})
    monkeypatch.setattr(mcp_server, "_apply_default_timeout", lambda c: None)
    monkeypatch.setattr(mcp_server, "_patch_error_headers", lambda c: None)
    mcp_server._client_for("tvly-raw")
    sid = captured["session_id"]
    assert sid  # 非空
    # 进程内稳定：不同 key 构造的 client 使用同一会话 ID
    mcp_server._client_for("tvly-raw2")
    assert captured["session_id"] == sid
    assert sid == mcp_server._SESSION_ID


# ── P2-3：Research 任务看板（缓存与查询上限） ────────────────
def test_list_research_tasks_cache_and_cap(tmp_path, monkeypatch):
    """看板：查询带 TTL 缓存（终态不重复查询）与查询上限（超限标 unknown 不触达 API）。"""
    # 隔离落盘路径：避免查询出的终态任务写入真实 data/research_tasks_cache.json
    monkeypatch.setattr(mcp_server, "_RESEARCH_TASKS_CACHE_PATH", tmp_path / "rtc.json")
    state = {"queries": 0}
    state_lock = threading.Lock()

    def fake_query(request_id, pinned="", timeout=None):
        with state_lock:
            state["queries"] += 1
        return {"status": "completed", "content": "done"}, pinned

    mcp_server._research_keys.clear()
    for i in range(30):
        mcp_server._research_keys[f"rid-{i}"] = f"tvly-{i}***"
    mcp_server._research_task_cache.clear()
    monkeypatch.setattr(mcp_server, "_query_research_status", fake_query)

    # 小范围：全部实际查询
    tasks = mcp_server.list_research_tasks(limit=5)
    assert state["queries"] == 5
    assert all(t["status"] == "completed" for t in tasks)

    # 二次调用：全部命中终态缓存，不再查询
    mcp_server.list_research_tasks(limit=5)
    assert state["queries"] == 5

    # 大范围：超过查询上限的标记 unknown，不触达 API
    state["queries"] = 0
    mcp_server._research_task_cache.clear()
    tasks = mcp_server.list_research_tasks(limit=30)
    assert 0 < state["queries"] <= mcp_server._RESEARCH_TASK_QUERY_CAP
    assert any(t["status"] == "unknown" for t in tasks)

    mcp_server._research_keys.clear()
    mcp_server._research_task_cache.clear()


def test_research_tasks_cache_persist(tmp_path, monkeypatch):
    """终态任务摘要落 SQLite：进行中任务不固化；落库后可加载恢复。"""
    mcp_server._research_task_cache.clear()
    mcp_server._research_task_cache["rid-done"] = (
        mcp_server.time.time(), {"status": "completed", "content": "报告摘要"}, None)
    mcp_server._research_task_cache["rid-running"] = (
        mcp_server.time.time(), {"status": "running", "content": "..."}, None)
    mcp_server._save_research_tasks_cache()
    data = mcp_server.research_store.load_tasks_cache()
    assert "rid-done" in data
    assert "rid-running" not in data          # 进行中任务不固化
    assert data["rid-done"]["content"] == "报告摘要"

    # 清空内存后从 SQLite 恢复
    mcp_server._research_task_cache.clear()
    mcp_server._load_research_tasks_cache()
    assert "rid-done" in mcp_server._research_task_cache
    entry = mcp_server._research_task_cache["rid-done"]
    assert entry[1]["status"] == "completed"
    assert entry[2] == mcp_server._RESEARCH_TASK_PERSIST_TTL
    mcp_server._research_task_cache.clear()


def test_research_tasks_cache_skips_stale_and_running(tmp_path, monkeypatch):
    """落库加载：过期终态与进行中任务均不加载。"""
    stale_ts = mcp_server.time.time() - mcp_server._RESEARCH_TASK_PERSIST_TTL - 10
    mcp_server.research_store.save_tasks_cache({
        "rid-stale": {"status": "completed", "content": "x", "error": "", "ts": stale_ts},
        "rid-running": {"status": "running", "content": "y", "error": "", "ts": mcp_server.time.time()},
    })
    mcp_server._research_task_cache.clear()
    mcp_server._load_research_tasks_cache()
    assert "rid-stale" not in mcp_server._research_task_cache   # 已过期
    assert "rid-running" not in mcp_server._research_task_cache  # 进行中不固化
    mcp_server._research_task_cache.clear()


def test_research_tasks_loaded_cache_hits_without_query(tmp_path, monkeypatch):
    """落库恢复的任务在看板中直接命中，不重新调官方 API。"""
    mcp_server.research_store.save_tasks_cache({
        "rid-done": {"status": "completed", "content": "report", "error": "", "ts": mcp_server.time.time()},
    })
    mcp_server._research_keys.clear()
    mcp_server._research_keys["rid-done"] = "tvly-1***"
    mcp_server._research_task_cache.clear()
    mcp_server._load_research_tasks_cache()

    def boom(*a, **k):
        raise AssertionError("不应重新查询官方 API")

    monkeypatch.setattr(mcp_server, "_query_research_status", boom)
    tasks = mcp_server.list_research_tasks(limit=10)
    assert len(tasks) == 1
    assert tasks[0]["request_id"] == "rid-done"
    assert tasks[0]["status"] == "completed"
    assert tasks[0]["cached"] is True
    mcp_server._research_keys.clear()
    mcp_server._research_task_cache.clear()


def test_save_research_key_saves_params(tmp_path, monkeypatch):
    """_save_research_key 保存 masked + 提交参数（供失败任务重试）。"""
    monkeypatch.setattr(mcp_server, "_RESEARCH_KEYS_PATH", tmp_path / "rk.json")
    mcp_server._research_keys.clear()
    mcp_server._save_research_key("rid-p", "tvly-***", params={"input": "调研AI", "model": "pro"})
    entry = mcp_server._research_keys.get("rid-p")
    assert entry["masked"] == "tvly-***"
    assert entry["params"]["model"] == "pro"
    assert entry["params"]["input"] == "调研AI"
    mcp_server._research_keys.clear()


# ── Research 任务重试（用原参数重新提交）─────────────────────
def test_retry_research_task_ok(monkeypatch):
    """用保存的参数重试成功，返回新 request_id（wait=false 提交）。"""
    captured: dict = {}

    def fake_impl(**kw):
        captured.update(kw)
        return json.dumps({"request_id": "new-rid-1", "status": "submitted"}, ensure_ascii=False)

    monkeypatch.setattr(mcp_server, "_research_impl", fake_impl)
    mcp_server._research_keys.clear()
    mcp_server._research_keys["old-rid"] = {
        "masked": "tvly-***",
        "params": {"input": "调研AI", "model": "mini", "citation_format": "apa"},
    }
    r = mcp_server.retry_research_task("old-rid")
    assert r["ok"] is True and r["request_id"] == "new-rid-1"
    assert captured.get("input") == "调研AI"
    assert captured.get("model") == "mini"
    assert captured.get("citation_format") == "apa"
    assert captured.get("wait") is False  # 重试不阻塞，客户端可轮询新任务
    mcp_server._research_keys.clear()


def test_retry_research_task_missing_params():
    """无提交参数的任务（旧格式/空 params）无法重试，返回清晰错误。"""
    mcp_server._research_keys.clear()
    mcp_server._research_keys["old-rid"] = {"masked": "tvly-***", "params": {}}
    r = mcp_server.retry_research_task("old-rid")
    assert r["ok"] is False
    assert "input" in r.get("error", "")
    mcp_server._research_keys.clear()


def test_retry_research_task_unknown():
    """未知任务 ID 返回错误。"""
    mcp_server._research_keys.clear()
    r = mcp_server.retry_research_task("nope")
    assert r["ok"] is False
    mcp_server._research_keys.clear()


def test_retry_research_task_impl_error(monkeypatch):
    """重试提交异常时返回 ok=False + 错误信息（不冒泡）。"""
    def fake_impl(**kw):
        raise RuntimeError("quota exhausted")

    monkeypatch.setattr(mcp_server, "_research_impl", fake_impl)
    mcp_server._research_keys.clear()
    mcp_server._research_keys["old-rid"] = {
        "masked": "tvly-***",
        "params": {"input": "调研AI"},
    }
    r = mcp_server.retry_research_task("old-rid")
    assert r["ok"] is False
    assert "quota" in r.get("error", "")
    mcp_server._research_keys.clear()


# ── P0：429 Retry-After 捕获链路（1.0）────────────────────────
def test_retry_after_full_chain_extracts_official_header():
    """_patch_error_headers → _retry_after 完整链路：mock 官方 429 带 Retry-After 头可提取。

    官方响应头为 `Retry-After`（大写）；requests 的 Response.headers 是
    CaseInsensitiveDict（大小写不敏感），`.get("retry-after")` 应能命中——
    测试 mock 须用同构结构，否则无法模拟真实链路。SDK 抛的异常不带 headers，
    必须经 patch 附着。
    """
    from requests.structures import CaseInsensitiveDict
    from tavily.errors import UsageLimitExceededError

    class _Resp:
        status_code = 429
        headers = CaseInsensitiveDict({"Retry-After": "7"})  # 官方大小写 + requests 同构

        def raise_for_status(self):
            raise RuntimeError("boom")

    class _Client:
        def _handle_error_response(self, response):
            raise UsageLimitExceededError("429 Too Many Requests")

    c = _Client()
    mcp_server._patch_error_headers(c)
    with pytest.raises(UsageLimitExceededError) as ei:
        c._handle_error_response(_Resp())
    assert mcp_server._retry_after(ei.value) == 7.0


def test_retry_after_invalid_value_returns_none():
    """retry-after 非法值（非数字）与缺失属性返回 None。"""
    e = Exception("429")
    e.retry_after = "abc"
    assert mcp_server._retry_after(e) is None
    assert mcp_server._retry_after(Exception("no attr")) is None


def test_run_with_retry_passes_retry_after_to_record(monkeypatch):
    """429 的 Retry-After 经 _record 透传给 record_request（供写入冷却列）。"""
    calls = []

    class _Bad:
        def search(self, **kw):
            e = Exception("429 Too Many Requests")
            e.retry_after = 3.0
            raise e

    class _Good:
        def search(self, **kw):
            return {"results": [{"title": "t", "url": "u", "content": "c"}]}

    state = {"calls": 0}

    def fake_get_client(*a, **k):
        state["calls"] += 1
        return (_Bad(), "tvly-bad***") if state["calls"] == 1 else (_Good(), "tvly-good***")

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {})
    monkeypatch.setattr(mcp_server.pool, "record_request",
                        lambda *a, **k: calls.append((a, k)) or None)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda s: None)
    mcp_server._run_with_retry("search", lambda c: c.search(query="q"))
    # retry_after 以位置参数透传（record_request 签名第 12 个位置参数）；
    # 失败分支的 _record 应携带 3.0（成功分支为 None）
    assert any(call[0][11] == 3.0 for call in calls)


# ── P0-2：全池限流向上传递限流信号（1.2）────────────────────
def test_run_with_retry_rate_limited_signal(monkeypatch):
    """全池限流（RateLimitedError）：不触达 API，返回 429 语义错误 JSON + retry_after。"""
    from key_pool import RateLimitedError

    called = {"n": 0}

    def fake_get_client(*a, **k):
        raise RateLimitedError(12.5)

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert called["n"] == 0  # 未触达任何请求/记录
    assert "error" in out
    assert out.get("retry_after") == 12.5


def test_research_impl_rate_limited_signal(monkeypatch):
    """research 提交路径同样捕获 RateLimitedError，返回 retry_after（不误报池空）。"""
    from key_pool import RateLimitedError

    def fake_get_client(*a, **k):
        raise RateLimitedError(8.0)

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, False, None, 2.0))
    assert out.get("retry_after") == 8.0


def test_research_impl_project_budget_rejected(monkeypatch):
    """research 提交受 per-project 本地预算拦截：拒绝时不取 key、不提交、不记账。"""
    state = {"get_client_calls": 0}

    def fake_get_client(*a, **k):
        state["get_client_calls"] += 1
        return object(), "tvly-x***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server.pool, "check_project_budget",
                        lambda pid: "项目 p 当日积分预算已用尽（500/500）")
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": "p"})
    out = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, False, None, 2.0))
    assert "预算已用尽" in out.get("error", "")
    assert state["get_client_calls"] == 0  # 拒绝路径不取 key


# ── P0-1 附带修：429 无 Retry-After 头也换 key（1.4）──────────
def test_run_with_retry_rate_without_header_switches_key(monkeypatch):
    """429 无 Retry-After 头：按保守默认冷却走换 key 流程，不再直接失败。"""
    state = {"calls": 0}

    class _Bad:
        def search(self, **kw):
            raise Exception("429 Too Many Requests")  # 无 retry_after 属性（无头）

    class _Good:
        def search(self, **kw):
            return {"results": [{"title": "t", "url": "u", "content": "c"}]}

    def fake_get_client(*a, **k):
        state["calls"] += 1
        if state["calls"] == 1:
            return _Bad(), "tvly-bad***"
        return _Good(), "tvly-good***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 2  # 换 key 重试成功
    assert out["results"][0]["title"] == "t"


def test_run_with_retry_rate_without_header_final_error_has_default_retry_after(monkeypatch):
    """429 无头且所有 key 均限流：最终错误携带默认冷却 retry_after（代理可映射头）。"""
    state = {"calls": 0}

    class _Bad:
        def search(self, **kw):
            raise Exception("429 Too Many Requests")

    def fake_get_client(*a, **k):
        state["calls"] += 1
        return _Bad(), f"tvly-{state['calls']}***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 3
    assert out.get("retry_after") == mcp_server.DEFAULT_RATE_COOLDOWN


# ── P0 复查：SDK 429 异常类型优先分类（审查项 7）──────────────
def test_run_with_retry_sdk_usage_limit_exceeded_is_rate(monkeypatch):
    """SDK 429（UsageLimitExceededError，detail 无 429 关键词）归 rate：换 key 而非误标 quota。"""
    from tavily.errors import UsageLimitExceededError

    state = {"calls": 0}

    class _Bad:
        def search(self, **kw):
            raise UsageLimitExceededError("usage limit exceeded")  # 文案无 429/rate limit 关键词

    class _Good:
        def search(self, **kw):
            return {"results": [{"title": "t", "url": "u", "content": "c"}]}

    def fake_get_client(*a, **k):
        state["calls"] += 1
        if state["calls"] == 1:
            return _Bad(), "tvly-bad***"
        return _Good(), "tvly-good***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    records = []
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: records.append((a, k)) or None)
    out = json.loads(mcp_server._run_with_retry("search", lambda c: c.search(query="q")))
    assert state["calls"] == 2  # rate 分类 → 换 key 重试成功（若误归 quota 也换 key，但会标记 exhausted）
    assert out["results"][0]["title"] == "t"
    # 失败记录：错误消息已归一（含 HTTP 429 标记），保证 record_request 字符串分类一致
    fail_msgs = [call[0][5] for call in records if call[0][3] is False]
    assert fail_msgs and "(HTTP 429)" in fail_msgs[0]


# ── P0 复查：research 提交长 429 换 key + 每次 429 记账（审查项 3/4）──
def test_research_impl_long_rate_switches_key(monkeypatch):
    """research 提交长 429（>=5s）：切换其他 key 重试成功（不再直接失败）。"""
    state = {"calls": 0}

    class _Bad:
        def research(self, **kw):
            e = Exception("429 Too Many Requests")
            e.retry_after = 10.0
            raise e

    class _Good:
        def research(self, **kw):
            return {"request_id": "rid-ok"}

        def get_research(self, request_id):
            return {"status": "completed", "content": "x"}

    def fake_get_client(*a, **k):
        state["calls"] += 1
        return (_Bad(), "tvly-bad***") if state["calls"] == 1 else (_Good(), "tvly-good***")

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, False, None, 2.0))
    assert state["calls"] == 2
    assert out["request_id"] == "rid-ok"


def test_research_impl_long_rate_then_rate_limited(monkeypatch):
    """换 key 后全池限流：返回 retry_after（RateLimitedError 捕获），不吞信号。"""
    from key_pool import RateLimitedError

    state = {"calls": 0}

    class _Bad:
        def research(self, **kw):
            e = Exception("429 Too Many Requests")
            e.retry_after = 10.0
            raise e

    def fake_get_client(*a, **k):
        state["calls"] += 1
        if state["calls"] == 1:
            return _Bad(), "tvly-bad***"
        raise RateLimitedError(25.0)

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, False, None, 2.0))
    assert state["calls"] == 2
    assert out.get("retry_after") == 25.0


def test_research_impl_each_rate_records(monkeypatch):
    """research 提交每次 429 都记账（含冷却写入）：短等待重试前 _record 已携带 retry_after。"""
    calls = []
    sleeps = []

    class _C:
        def __init__(self):
            self.n = 0

        def research(self, **kw):
            self.n += 1
            if self.n == 1:
                e = Exception("429 Too Many Requests")
                e.retry_after = 2.0
                raise e
            return {"request_id": "rid-ok"}

        def get_research(self, request_id):
            return {"status": "completed", "content": "x"}

    client = _C()
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (client, "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record",
                        lambda *a, **k: calls.append((a, k)) or None)
    monkeypatch.setattr(mcp_server.time, "sleep", lambda s: sleeps.append(s))
    out = json.loads(mcp_server._research_impl("q", "mini", "numbered", None, None, False, None, 2.0))
    assert out["request_id"] == "rid-ok"
    # 短等待同 key 重试：第一次 sleep 即 429 的 2s（后续可能有 research_keys
    # 写盘线程的 debounce sleep(1.0) 混入，只断言 2s 等待确实发生）
    assert sleeps and sleeps[0] == 2.0 and 2.0 in sleeps
    # 429 在等待前已记账：失败记录（第 1 条）携带 retry_after（关键词参数）；成功后也记账
    assert len(calls) == 2
    assert calls[0][0][3] is False  # 失败
    assert calls[0][1].get("retry_after") == 2.0  # retry_after 经关键词透传
    assert calls[1][0][3] is True  # 成功记录


# ── P1 复查：research 状态轮询限流信号（审查项 5）─────────────
def test_research_status_rate_limited_signal(monkeypatch):
    """tavily_research_status 全池限流（RateLimitedError）：返回 retry_after 而非通用错误。"""
    from key_pool import RateLimitedError

    def fake_query(rid, pinned="", timeout=None):
        raise RateLimitedError(20.0)

    monkeypatch.setattr(mcp_server, "_query_research_status", fake_query)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research_status("rid-1")))
    assert "error" in out
    assert out.get("retry_after") == 20.0


# ── P1 复查：pinned key 冷却检查（审查项 6）────────────────────
def test_research_status_pinned_key_cooldown(monkeypatch):
    """pinned key 处于 429 冷却：status 查询返回限流信号（携带剩余冷却），不发请求。"""
    fake_key = ApiKey(
        key="tvly-pinned-raw", masked="tvly-pinned***", is_active=True, is_exhausted=False,
        request_count=0, error_count=0, credits_used=0, credits_limit=0,
        last_used_at=0.0, added_at=0.0, last_error="",
    )
    monkeypatch.setattr(mcp_server.pool, "get_key", lambda masked: fake_key)
    monkeypatch.setattr(mcp_server.pool, "rate_limit_remaining", lambda masked: 15.0)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    mcp_server._research_keys.clear()
    mcp_server._research_keys["rid-cool"] = {"masked": "tvly-pinned***", "params": {}}
    out = json.loads(asyncio.run(mcp_server.tavily_research_status("rid-cool")))
    assert "error" in out
    assert out.get("retry_after") == 15.0
    mcp_server._research_keys.clear()


# ── P1-1：search 响应缓存（命中不记账）────────────────────────
def test_tavily_search_cache_hit_skips_api_record_and_bucket(monkeypatch):
    """命中缓存：不调官方 client、不写 request_log（不记账）、不取 key（不消费令牌桶）。"""
    calls = {"client": 0, "get_client": 0, "record": 0}

    class _C:
        def search(self, **kw):
            calls["client"] += 1
            return {"query": kw["query"], "results": [{"title": "t", "url": "u", "content": "c"}]}

    monkeypatch.setattr(
        mcp_server, "_get_client",
        lambda *a, **k: calls.__setitem__("get_client", calls["get_client"] + 1) or (_C(), "tvly-***"),
    )
    monkeypatch.setattr(
        mcp_server, "_record",
        lambda *a, **k: calls.__setitem__("record", calls["record"] + 1) or None,
    )

    first = json.loads(asyncio.run(mcp_server.tavily_search("cache-hit-probe")))
    assert calls["client"] == 1 and calls["record"] == 1
    second = json.loads(asyncio.run(mcp_server.tavily_search("cache-hit-probe")))
    assert second == first                     # 命中返回缓存值
    assert calls["client"] == 1                # 未再调官方 API
    assert calls["record"] == 1                # 未再记账（不写 request_log）
    assert calls["get_client"] == 1            # 未再取 key（不消费本地令牌桶）


def test_tavily_search_cache_parameters_do_not_share(monkeypatch):
    """参数不同不串缓存：不同 query/参数各自调官方；相同参数命中。"""
    calls = {"client": 0}

    class _C:
        def search(self, **kw):
            calls["client"] += 1
            return {"query": kw["query"], "results": [], "max_results": kw.get("max_results")}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    asyncio.run(mcp_server.tavily_search("cache-q-a"))
    asyncio.run(mcp_server.tavily_search("cache-q-a", max_results=10))
    asyncio.run(mcp_server.tavily_search("cache-q-b"))
    assert calls["client"] == 3
    asyncio.run(mcp_server.tavily_search("cache-q-a"))                  # 命中第 1 条
    asyncio.run(mcp_server.tavily_search("cache-q-a", max_results=10))  # 命中第 2 条
    assert calls["client"] == 3
    asyncio.run(mcp_server.tavily_search("cache-q-b", max_results=10))  # 新参数 → miss
    assert calls["client"] == 4
    asyncio.run(mcp_server.tavily_search("cache-q-b"))                  # 命中第 3 条
    assert calls["client"] == 4


def test_tavily_search_cache_ttl_policy():
    """TTL 策略：常规 60s；news/finance 或日期区间 10s（时效敏感短缓存）。"""
    assert mcp_server._search_cache_ttl({"query": "q", "topic": "general"}) == 60.0
    assert mcp_server._search_cache_ttl({"query": "q", "topic": "news"}) == 10.0
    assert mcp_server._search_cache_ttl({"query": "q", "topic": "finance"}) == 10.0
    assert mcp_server._search_cache_ttl({"query": "q", "topic": "News"}) == 10.0
    assert mcp_server._search_cache_ttl({"query": "q", "time_range": "day"}) == 10.0
    assert mcp_server._search_cache_ttl({"query": "q", "start_date": "2026-01-01"}) == 10.0
    assert mcp_server._search_cache_ttl({"query": "q", "end_date": "2026-01-02"}) == 10.0
    # 未带 topic/日期：常规 TTL
    assert mcp_server._search_cache_ttl({"query": "q"}) == 60.0


def test_tavily_search_cache_expires_and_refetches(monkeypatch):
    """TTL 过期后重新请求官方（常规 60s / 时效敏感 10s，过期前命中）。"""
    import cache as cache_mod

    fake = {"now": 1000.0}
    monkeypatch.setattr(cache_mod.time, "monotonic", lambda: fake["now"])
    calls = {"n": 0}

    class _C:
        def search(self, **kw):
            calls["n"] += 1
            return {"query": kw["query"], "results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    # 常规：60s TTL 内命中，过期后重新请求
    asyncio.run(mcp_server.tavily_search("cache-expire-probe"))
    assert calls["n"] == 1
    fake["now"] += 30.0
    asyncio.run(mcp_server.tavily_search("cache-expire-probe"))
    assert calls["n"] == 1          # 未过期 → 命中
    fake["now"] += 35.0             # 累计 65s > 60s TTL
    asyncio.run(mcp_server.tavily_search("cache-expire-probe"))
    assert calls["n"] == 2          # 过期 → 重新请求官方
    # 时效敏感：topic=news 10s TTL 内命中，过期后重新请求
    asyncio.run(mcp_server.tavily_search("cache-expire-news", topic="news"))
    assert calls["n"] == 3
    fake["now"] += 9.0
    asyncio.run(mcp_server.tavily_search("cache-expire-news", topic="news"))
    assert calls["n"] == 3          # 未过期 → 命中
    fake["now"] += 2.0              # 累计 11s > 10s TTL
    asyncio.run(mcp_server.tavily_search("cache-expire-news", topic="news"))
    assert calls["n"] == 4          # 过期 → 重新请求官方


def test_tavily_search_cache_news_hit_short_ttl(monkeypatch):
    """时效敏感场景（news）在 TTL 内同样命中缓存，不调官方。"""
    calls = {"client": 0}

    class _C:
        def search(self, **kw):
            calls["client"] += 1
            return {"query": kw["query"], "results": [], "topic": kw.get("topic")}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    asyncio.run(mcp_server.tavily_search("cache-news-probe", topic="news"))
    assert calls["client"] == 1
    out = json.loads(asyncio.run(mcp_server.tavily_search("cache-news-probe", topic="news")))
    assert out["topic"] == "news"
    assert calls["client"] == 1


def test_tavily_search_cache_error_response_not_stored(monkeypatch):
    """错误响应不写缓存：后续同参数请求仍会重试官方（不会返回过期错误）。"""
    state = {"mode": "error"}

    class _C:
        def search(self, **kw):
            if state["mode"] == "error":
                raise Exception("432 plan limit exceeded")
            return {"query": kw["query"], "results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out1 = json.loads(asyncio.run(mcp_server.tavily_search("cache-flaky")))
    assert "error" in out1
    state["mode"] = "ok"
    out2 = json.loads(asyncio.run(mcp_server.tavily_search("cache-flaky")))
    assert "error" not in out2      # 未命中错误缓存，重新请求成功


# ── P2-4.4：死路回退改明确报错（pinned key 不可用 / 无映射）──────
def test_query_research_status_pinned_key_unavailable_raises(monkeypatch):
    """pinned key 不可用（删除/停用/耗尽）：抛 ResearchKeyUnavailableError，不再池回退。"""
    monkeypatch.setattr(mcp_server.pool, "get_key", lambda masked: None)
    with pytest.raises(mcp_server.ResearchKeyUnavailableError):
        mcp_server._query_research_status("rid-x", "tvly-gone***")


def test_query_research_status_pinned_inactive_raises(monkeypatch):
    """pinned key 停用/耗尽：抛 ResearchKeyUnavailableError。"""
    dead = ApiKey(
        key="tvly-dead-raw", masked="tvly-dead***", is_active=False, is_exhausted=False,
        request_count=0, error_count=0, credits_used=0, credits_limit=0,
        last_used_at=0.0, added_at=0.0, last_error="",
    )
    monkeypatch.setattr(mcp_server.pool, "get_key", lambda masked: dead)
    with pytest.raises(mcp_server.ResearchKeyUnavailableError):
        mcp_server._query_research_status("rid-x", "tvly-dead***")


def test_query_research_status_no_mapping_raises(monkeypatch):
    """无映射（未知 request_id）：抛 ResearchTaskNotFoundError（无法确定查询用 key）。"""
    with pytest.raises(mcp_server.ResearchTaskNotFoundError):
        mcp_server._query_research_status("rid-unknown", "")


def test_tavily_research_status_pinned_unavailable_error(monkeypatch):
    """MCP status：pinned key 不可用 → 明确错误 JSON（含 request_id），非 500/回退。"""
    monkeypatch.setattr(mcp_server.pool, "get_key", lambda masked: None)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    mcp_server._research_keys.clear()
    mcp_server._research_keys["rid-gone"] = {"masked": "tvly-gone***", "params": {}}
    out = json.loads(asyncio.run(mcp_server.tavily_research_status("rid-gone")))
    assert "error" in out
    assert "已不可用" in out["error"]
    assert out["request_id"] == "rid-gone"
    mcp_server._research_keys.clear()


def test_tavily_research_status_no_mapping_error(monkeypatch):
    """MCP status：无映射 → 明确错误（未找到提交记录），不再回退池轮询。"""
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    mcp_server._research_keys.clear()
    out = json.loads(asyncio.run(mcp_server.tavily_research_status("rid-nomap")))
    assert "error" in out
    assert "未找到" in out["error"]
    assert out["request_id"] == "rid-nomap"
    mcp_server._research_keys.clear()


def test_tavily_research_status_pinned_cooldown_still_rate_limited(monkeypatch):
    """4.4 边界：pinned key 冷却中仍返回 RateLimitedError 信号（P0 行为保留）。"""
    fake_key = ApiKey(
        key="tvly-cool-raw", masked="tvly-cool***", is_active=True, is_exhausted=False,
        request_count=0, error_count=0, credits_used=0, credits_limit=0,
        last_used_at=0.0, added_at=0.0, last_error="",
    )
    monkeypatch.setattr(mcp_server.pool, "get_key", lambda masked: fake_key)
    monkeypatch.setattr(mcp_server.pool, "rate_limit_remaining", lambda masked: 9.0)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    mcp_server._research_keys.clear()
    mcp_server._research_keys["rid-cool2"] = {"masked": "tvly-cool***", "params": {}}
    out = json.loads(asyncio.run(mcp_server.tavily_research_status("rid-cool2")))
    assert "error" in out
    assert out.get("retry_after") == 9.0
    mcp_server._research_keys.clear()


# ── P2-4.3：流中断回收（wait=True 轮询中断不放弃、不重新提交）────
def test_research_wait_true_poll_interrupt_recovers(monkeypatch):
    """轮询中断（connection reset）：不重新提交（不重复调 research），退避后继续
    用同一 key 轮询回收结果，返回附 poll_interrupted 提示。"""
    state = {"submits": 0, "polls": 0}

    class _C:
        def __init__(self, key, **kwargs):
            self._key = key

        def research(self, **kw):
            if kw.get("stream"):
                raise ConnectionError("stream submit failed")  # 走回退「提交+轮询」
            state["submits"] += 1
            return {"request_id": "rid-poll"}

        def get_research(self, request_id):
            state["polls"] += 1
            if state["polls"] == 1:
                raise ConnectionError("connection reset by peer")
            if state["polls"] == 2:
                return {"status": "running"}
            return {"status": "completed", "content": "done"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C("tvly-raw"), "tvly-***"))
    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_classify_error", lambda err, exc=None: "other")
    monkeypatch.setattr(mcp_server, "_retry_after", lambda e: None)
    out = json.loads(asyncio.run(mcp_server.tavily_research(
        "q", wait=True, timeout=1, poll_interval=0)))
    assert out["status"] == "completed"
    assert out["content"] == "done"
    assert out.get("poll_interrupted") is True
    assert state["submits"] == 1            # 未重新提交（无双倍消耗）
    assert state["polls"] >= 3              # 中断后继续轮询回收
    # 提交映射已落库：可再用 tavily_research_status 查询
    entry = mcp_server.research_store.get_research_key("rid-poll")
    assert entry is not None and entry["masked"] == "tvly-***"


def test_research_wait_true_poll_rate_limited_continues(monkeypatch):
    """轮询遇 429（短 Retry-After）：退避后继续轮询回收，不放弃。"""
    state = {"polls": 0}

    class _C:
        def __init__(self, key, **kwargs):
            self._key = key

        def research(self, **kw):
            if kw.get("stream"):
                raise ConnectionError("stream submit failed")
            return {"request_id": "rid-rl-poll"}

        def get_research(self, request_id):
            state["polls"] += 1
            if state["polls"] == 1:
                exc = Exception("Your request has been blocked due to excessive requests.")
                exc.retry_after = 0.01
                raise exc
            return {"status": "completed", "content": "recovered"}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C("tvly-raw"), "tvly-***"))
    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_classify_error", lambda err, exc=None: "rate")
    out = json.loads(asyncio.run(mcp_server.tavily_research(
        "q", wait=True, timeout=1, poll_interval=0)))
    assert out["status"] == "completed"
    assert out["content"] == "recovered"
    assert state["polls"] == 2


def test_research_wait_true_poll_deterministic_failure_stops(monkeypatch):
    """轮询遇确定性失败（auth：key 失效）：立即停止轮询返回明确错误（request_id
    已落库可回收），不再空转。"""
    state = {"polls": 0}

    class _C:
        def __init__(self, key, **kwargs):
            self._key = key

        def research(self, **kw):
            if kw.get("stream"):
                raise ConnectionError("stream submit failed")
            return {"request_id": "rid-auth-poll"}

        def get_research(self, request_id):
            state["polls"] += 1
            raise Exception("Unauthorized: invalid api key")

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C("tvly-raw"), "tvly-***"))
    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "_classify_error", lambda err, exc=None: "auth")
    out = json.loads(asyncio.run(mcp_server.tavily_research(
        "q", wait=True, timeout=1, poll_interval=0)))
    assert "error" in out
    assert out["request_id"] == "rid-auth-poll"
    assert state["polls"] == 1            # 立即停止，不继续轮询


# ── P1-3：per-project 配额（MCP 调用点预算检查）────────────────
def test_tavily_search_project_budget_rejected(monkeypatch):
    """项目预算超限（daily_credits）：返回 {"error": reason}，不取 key、不发请求、不记账。"""
    calls = {"get_client": 0, "record": 0}
    monkeypatch.setattr(
        mcp_server.pool, "check_project_budget",
        lambda pid: f"项目 {pid} 当日积分预算已用尽（10/10，重置按本地自然日）",
    )
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": "proj-daily"})
    monkeypatch.setattr(
        mcp_server, "_get_client",
        lambda *a, **k: calls.__setitem__("get_client", calls["get_client"] + 1) or (object(), "tvly-***"),
    )
    monkeypatch.setattr(
        mcp_server, "_record",
        lambda *a, **k: calls.__setitem__("record", calls["record"] + 1) or None,
    )
    out = json.loads(asyncio.run(mcp_server.tavily_search("budget-probe")))
    assert "error" in out
    assert "积分预算已用尽" in out["error"]
    assert calls["get_client"] == 0   # 未取 key（不消费令牌桶）
    assert calls["record"] == 0       # 未记账（拒绝不写 request_log）


def test_tavily_search_project_budget_rpm_rejected(monkeypatch):
    """rpm 预算超限同样拒绝（近 60s 请求数 ≥ 预算）。"""
    monkeypatch.setattr(
        mcp_server.pool, "check_project_budget",
        lambda pid: f"项目 {pid} 请求速率超限（近60s 30 次 ≥ 预算 20 RPM）",
    )
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": "proj-rpm"})
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_FakeSearchClient(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_search("budget-rpm-probe")))
    assert "error" in out
    assert "RPM" in out["error"]


def test_tavily_search_project_budget_pass(monkeypatch):
    """预算未超限（None）：正常放行发请求。"""
    monkeypatch.setattr(mcp_server.pool, "check_project_budget", lambda pid: None)
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": "proj-ok"})
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_FakeSearchClient(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_search("budget-ok-probe")))
    assert out["results"][0]["title"] == "t"


def test_tavily_search_project_budget_skipped_when_no_project(monkeypatch):
    """project_id 为空（未配置 mcp_project_id）：跳过预算检查。"""
    calls = {"budget": 0}
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": ""})
    monkeypatch.setattr(
        mcp_server.pool, "check_project_budget",
        lambda pid: calls.__setitem__("budget", calls["budget"] + 1) or "不应被调用",
    )
    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_FakeSearchClient(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    out = json.loads(asyncio.run(mcp_server.tavily_search("budget-skip-probe")))
    assert "error" not in out
    assert calls["budget"] == 0  # 未检查预算


def test_tavily_search_cache_hit_ignores_project_budget(monkeypatch):
    """缓存命中不受预算拦截：命中未产生官方消耗（不记账），按「命中不记账」语义不应被拒。"""
    calls = {"client": 0, "budget": 0}

    class _C:
        def search(self, **kw):
            calls["client"] += 1
            return {"query": kw["query"], "results": []}

    monkeypatch.setattr(mcp_server, "_get_client", lambda *a, **k: (_C(), "tvly-***"))
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": "proj-1"})
    monkeypatch.setattr(
        mcp_server.pool, "check_project_budget",
        lambda pid: calls.__setitem__("budget", calls["budget"] + 1) or None,
    )
    first = json.loads(asyncio.run(mcp_server.tavily_search("budget-cache-probe")))
    assert "error" not in first
    assert calls["budget"] == 1
    # 预算此后超限：缓存命中仍返回结果（命中不消耗预算、不受拦截、不再检查）
    monkeypatch.setattr(
        mcp_server.pool, "check_project_budget",
        lambda pid: calls.__setitem__("budget", calls["budget"] + 1)
        or f"项目 {pid} 当日积分预算已用尽（10/10，重置按本地自然日）",
    )
    second = json.loads(asyncio.run(mcp_server.tavily_search("budget-cache-probe")))
    assert "error" not in second
    assert second == first
    assert calls["budget"] == 1   # 命中路径未再检查预算
    assert calls["client"] == 1   # 未再调官方


def test_run_with_retry_passes_project_id_to_get_client(monkeypatch):
    """project_id 透传：代理传 ""、MCP 归一化为配置值，都传给 _get_client。"""
    got = []

    def fake_get_client(endpoint="search", project_id=None):
        got.append(project_id)
        return _FakeSearchClient(), "tvly-***"

    monkeypatch.setattr(mcp_server, "_get_client", fake_get_client)
    monkeypatch.setattr(mcp_server, "_record", lambda *a, **k: None)
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": "proj-1"})
    monkeypatch.setattr(mcp_server.pool, "check_project_budget", lambda pid: None)
    mcp_server._run_with_retry("search", lambda c: c.search(query="q"), project_id="")
    mcp_server._run_with_retry("search", lambda c: c.search(query="q"))
    assert got == ["", "proj-1"]


def test_client_for_project_id_consistency(monkeypatch):
    """口径统一：MCP 路径注入配置 project_id；代理显式传 "" 不注入 X-Project-ID。"""
    captured = {}

    class _C:
        def __init__(self, key, **kwargs):
            captured["project_id"] = kwargs.get("project_id")

    monkeypatch.setattr(mcp_server, "TavilyClient", _C)
    monkeypatch.setattr(mcp_server, "get_settings_fresh", lambda: {"mcp_project_id": "proj-1"})
    monkeypatch.setattr(mcp_server, "_apply_default_timeout", lambda c: None)
    monkeypatch.setattr(mcp_server, "_patch_error_headers", lambda c: None)
    mcp_server._client_for("tvly-raw")            # MCP 路径：未显式传 → 注入配置
    assert captured["project_id"] == "proj-1"
    mcp_server._client_for("tvly-raw", "")        # 代理路径：显式空 → 不注入
    assert captured["project_id"] is None
    mcp_server._client_for("tvly-raw", "proj-x")  # 显式非空 → 按传入值注入
    assert captured["project_id"] == "proj-x"
