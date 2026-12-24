"""KeyPool 单元测试：CRUD、负载均衡、健康检查防误伤、官方用量同步。"""
import builtins
import time

import key_pool
import pytest
from key_pool import KeyPool


@pytest.fixture()
def pool(tmp_path):
    """隔离的 KeyPool 实例（每次重置单例，使用临时 DB）。"""
    KeyPool._instance = None
    p = KeyPool(str(tmp_path / "test.db"))
    yield p
    p.close_all_connections()  # 释放 sqlite 连接，避免 ResourceWarning
    KeyPool._instance = None


KEY1 = "tvly-aaa111222333"
KEY2 = "tvly-bbb222333444"
KEY3 = "tvly-ccc333444555"
MASK1 = "tvly-aaa1112****2333"
MASK2 = "tvly-bbb2223****3444"


# ── CRUD ───────────────────────────────────────────────────────
def test_add_and_get_roundtrip(pool):
    k = pool.add_key(KEY1)
    assert k.masked == MASK1
    got = pool.get_key(MASK1)
    assert got is not None and got.key == KEY1  # 解密后与原值一致


def test_add_duplicate_raises(pool):
    pool.add_key(KEY1)
    with pytest.raises(ValueError):
        pool.add_key(KEY1)


def test_add_keys_batch_skips_duplicates(pool):
    n = pool.add_keys_batch([KEY1, KEY1, KEY2, ""])
    assert n == 2


def test_remove_by_masked(pool):
    pool.add_key(KEY1)
    pool.remove_key(MASK1)
    assert pool.get_key(MASK1) is None


def test_deactivate_activate(pool):
    pool.add_key(KEY1)
    pool.deactivate_key(MASK1, "test")
    assert not pool.get_key(MASK1).is_active
    pool.activate_key(MASK1)
    assert pool.get_key(MASK1).is_active


def test_stored_key_is_encrypted_or_migrated(pool):
    """写入的 key 不应以明文 `tvly-` 开头（加密后应带前缀；无后端时保持原样则跳过）。"""
    pool.add_key(KEY1)
    import security
    conn = pool._get_conn()
    row = conn.execute("SELECT key FROM api_keys WHERE masked=?", (MASK1,)).fetchone()
    stored = row["key"]
    if security.available():
        assert not stored.startswith("tvly-")
    # 读取仍能得到原明文
    assert pool.get_key(MASK1).key == KEY1


# ── 负载均衡 ───────────────────────────────────────────────────
def test_round_robin_rotates_through_all(pool):
    pool.add_keys_batch([KEY1, KEY2, KEY3])
    seen = {pool.next_key()[1] for _ in range(3)}
    assert len(seen) == 3


def test_next_key_none_when_empty(pool):
    assert pool.next_key() is None
    assert pool.next_key_least_used() is None


def test_least_used_prefers_higher_remaining_credit(pool):
    """least-used 优先剩余额度多的 key（免费池避免个别 key 提前耗尽 432）。"""
    pool.add_keys_batch([KEY1, KEY2])
    conn = pool._get_conn()
    conn.execute(
        "UPDATE api_keys SET credits_used=900, credits_limit=1000 WHERE masked=?",
        (MASK1,),
    )
    conn.execute(
        "UPDATE api_keys SET credits_used=100, credits_limit=1000 WHERE masked=?",
        (MASK2,),
    )
    conn.commit()
    # 剩余额度：KEY1=100、KEY2=900 → 应优先 KEY2
    _, masked = pool.next_key_least_used()
    assert masked == MASK2


def test_least_used_same_remaining_is_randomized(pool):
    """剩余额度相同的 key 组内随机打散：多次调用两者都应被选到。"""
    pool.add_keys_batch([KEY1, KEY2])
    conn = pool._get_conn()
    conn.execute(
        "UPDATE api_keys SET credits_used=0, credits_limit=1000 WHERE masked IN (?,?)",
        (MASK1, MASK2),
    )
    conn.commit()
    seen = set()
    for _ in range(100):
        _, masked = pool.next_key_least_used()
        seen.add(masked)
        if len(seen) == 2:
            break
    assert seen == {MASK1, MASK2}


def test_deactivated_keys_excluded(pool):
    pool.add_keys_batch([KEY1, KEY2])
    pool.deactivate_key(MASK1, "test")
    seen = {pool.next_key()[1] for _ in range(3)}
    assert seen == {MASK2}


# ── Key 别名 / 分组（P1-4）──────────────────────────────────────
def test_update_key_alias_group_roundtrip(pool):
    pool.add_key(KEY1)
    k = pool.update_key(MASK1, alias="生产", group_name="prod")
    assert k is not None
    assert k.alias == "生产" and k.group_name == "prod"
    got = pool.get_key(MASK1)
    assert got.alias == "生产" and got.group_name == "prod"


def test_update_key_partial_and_clear(pool):
    pool.add_key(KEY1)
    pool.update_key(MASK1, alias="备用")
    k = pool.update_key(MASK1, group_name="dev")
    assert k.alias == "备用" and k.group_name == "dev"   # 只改 group 不动 alias
    k = pool.update_key(MASK1, alias="", group_name="")
    assert k.alias == "" and k.group_name == ""          # 空串 = 清空
    k = pool.update_key(MASK1)                            # 无字段 = 原样返回
    assert k.alias == "" and k.group_name == ""


def test_update_key_missing_returns_none(pool):
    pool.add_key(KEY1)
    assert pool.update_key(MASK2, alias="x") is None


def test_update_key_trim_and_cap(pool):
    pool.add_key(KEY1)
    k = pool.update_key(MASK1, alias="  别名  ", group_name="x" * 200)
    assert k.alias == "别名"
    assert len(k.group_name) <= 100


# ── 日志清理 / 项目统计 ─────────────────────────────────────────
def test_clear_logs_by_condition(pool):
    pool.add_key(KEY1)
    now = key_pool.time.time()
    conn = pool._get_conn()
    for ep in ("search", "search", "extract"):
        conn.execute(
            "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, created_at) VALUES (?,?,?,?,?)",
            (MASK1, ep, 1, 1, now),
        )
    conn.commit()
    # 按 endpoint 清理：只删 search
    n = pool.clear_logs(endpoint="search")
    assert n == 2
    rows, total = pool.query_logs(limit=100)
    assert total == 1 and rows[0]["endpoint"] == "extract"
    # 清空全部
    n2 = pool.clear_logs()
    assert n2 == 1
    _, total2 = pool.query_logs(limit=100)
    assert total2 == 0


def test_project_stats_aggregates(pool):
    pool.add_key(KEY1)
    now = key_pool.time.time()
    conn = pool._get_conn()
    for pid, credits in (("p-a", 2), ("p-a", 5), ("p-b", 1)):
        conn.execute(
            "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, project_id, created_at) VALUES (?,?,?,?,?,?)",
            (MASK1, "search", credits, 1, pid, now),
        )
    # 失败请求不消耗积分：不进入 credits 统计（与用量趋势同口径）
    conn.execute(
        "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, project_id, created_at) VALUES (?,?,?,?,?,?)",
        (MASK1, "search", 0, 0, "p-a", now),
    )
    conn.commit()
    stats = pool.project_stats(1)
    assert stats == {"p-a": {"requests": 3, "credits": 7}, "p-b": {"requests": 1, "credits": 1}}


# ── 聚合口径（P1-2）：无限额 key 从分子分母同时排除 ────────────
def test_get_aggregate_excludes_unlimited_keys(pool):
    """无限额 key（credits_limit=0 且 plan_limit=0）不计入 usage_pct 分子分母。"""
    pool.add_keys_batch([KEY1, KEY2])
    conn = pool._get_conn()
    # KEY1 有额度：used 400 / limit 1000；KEY2 无限额：used 300 / limit 0 / plan_limit 0
    conn.execute("UPDATE api_keys SET credits_used=400, credits_limit=1000 WHERE masked=?", (MASK1,))
    conn.execute("UPDATE api_keys SET credits_used=300, credits_limit=0, plan_limit=0 WHERE masked=?", (MASK2,))
    conn.commit()
    agg = pool.get_aggregate()
    assert agg["total_limit"] == 1000            # 分母只含有限额 key
    assert agg["total_used"] == 400              # 分子只含有限额 key
    assert agg["remaining"] == 600
    assert agg["usage_pct"] == 40.0              # 400/1000，不被无限额 key 的 300 积分虚增
    assert agg["total_keys"] == 2                # 总数仍含无限额 key


def test_get_aggregate_all_unlimited_keys(pool):
    """全部 key 无限额时 usage_pct 为 0（无有效分母）。"""
    pool.add_keys_batch([KEY1, KEY2])
    conn = pool._get_conn()
    conn.execute("UPDATE api_keys SET credits_used=300, credits_limit=0, plan_limit=0 WHERE masked IN (?,?)", (MASK1, MASK2))
    conn.commit()
    agg = pool.get_aggregate()
    assert agg["total_limit"] == 0
    assert agg["total_used"] == 0
    assert agg["usage_pct"] == 0.0


# ── 预算告警（P1-2）：per-key 月度预算 warning / critical ─────
def _set_usage(pool, masked: str, used: int, limit: int):
    conn = pool._get_conn()
    conn.execute(
        "UPDATE api_keys SET credits_used=?, credits_limit=?, plan_limit=0 WHERE masked=?",
        (used, limit, masked),
    )
    conn.commit()


def test_detect_anomalies_budget_warning(pool, monkeypatch):
    """官方 usage_pct >= budget_warning_pct（默认 80）→ budget_warning。"""
    pool.add_key(KEY1)
    _set_usage(pool, MASK1, 850, 1000)  # 85% → warning（未到 critical）
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"anomaly_thresholds": {}})
    anomalies = pool.detect_anomalies()
    assert anomalies and "budget_warning" in anomalies[0]["flags"]
    assert "budget_critical" not in anomalies[0]["flags"]


def test_detect_anomalies_budget_critical(pool, monkeypatch):
    """官方 usage_pct >= budget_critical_pct（默认 95）→ budget_critical。"""
    pool.add_key(KEY1)
    _set_usage(pool, MASK1, 960, 1000)  # 96% → critical
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"anomaly_thresholds": {}})
    anomalies = pool.detect_anomalies()
    assert anomalies and "budget_critical" in anomalies[0]["flags"]
    assert "budget_warning" not in anomalies[0]["flags"]  # critical 优先，不叠加 warning


def test_detect_anomalies_budget_not_triggered(pool, monkeypatch):
    """usage_pct 低于 warning 阈值（默认 80）→ 不触发预算告警。"""
    pool.add_key(KEY1)
    _set_usage(pool, MASK1, 700, 1000)  # 70%
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"anomaly_thresholds": {}})
    anomalies = pool.detect_anomalies()
    assert not any(("budget_warning" in a["flags"] or "budget_critical" in a["flags"]) for a in anomalies)


def test_detect_anomalies_budget_custom_thresholds(pool, monkeypatch):
    """阈值走 config.anomaly_thresholds.budget_warning_pct / budget_critical_pct。"""
    pool.add_key(KEY1)
    _set_usage(pool, MASK1, 500, 1000)  # 50%：默认不触发，自定义 50/60 后触发 warning
    monkeypatch.setattr(key_pool, "get_settings", lambda: {
        "anomaly_thresholds": {"budget_warning_pct": 50, "budget_critical_pct": 60},
    })
    anomalies = pool.detect_anomalies()
    assert anomalies and "budget_warning" in anomalies[0]["flags"]


# ── 项目预算模型（P1-3）：check_project_budget / project_budgets_status ─
def _insert_project_log(pool, project_id: str, credits: int, success: int = 1, created_at: float | None = None):
    conn = pool._get_conn()
    conn.execute(
        "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, project_id, created_at) VALUES (?,?,?,?,?,?)",
        (MASK1, "search", credits, success, project_id, created_at if created_at is not None else key_pool.time.time()),
    )
    conn.commit()


def test_check_project_budget_unlimited_when_no_config(pool, monkeypatch):
    """未配置项目预算（含配置为空）→ 一律放行（None）。"""
    pool.add_key(KEY1)
    _insert_project_log(pool, "p-a", 50)
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {})
    assert pool.check_project_budget("p-a") is None
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {"project_budgets": {}})
    assert pool.check_project_budget("p-a") is None
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {"project_budgets": {"p-b": {"rpm": 1}}})
    assert pool.check_project_budget("p-a") is None  # 其他项目配置不影响


def test_check_project_budget_daily_credits_over(pool, monkeypatch):
    """当日成功请求积分 >= daily_credits 预算 → 返回拒绝原因。"""
    pool.add_key(KEY1)
    _insert_project_log(pool, "p-a", 90)  # 当日已消耗 90 积分
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {
        "project_budgets": {"p-a": {"daily_credits": 90}},
    })
    reason = pool.check_project_budget("p-a")
    assert reason is not None and "当日积分预算" in reason


def test_check_project_budget_daily_credits_under(pool, monkeypatch):
    """当日积分未达预算 → 放行。"""
    pool.add_key(KEY1)
    _insert_project_log(pool, "p-a", 89)
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {
        "project_budgets": {"p-a": {"daily_credits": 90}},
    })
    assert pool.check_project_budget("p-a") is None


def test_check_project_budget_rpm_over(pool, monkeypatch):
    """近 60s 请求数 >= rpm 预算 → 返回拒绝原因。"""
    pool.add_key(KEY1)
    for _ in range(5):
        _insert_project_log(pool, "p-a", 1)
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {
        "project_budgets": {"p-a": {"rpm": 5}},
    })
    reason = pool.check_project_budget("p-a")
    assert reason is not None and "请求速率超限" in reason


def test_check_project_budget_failed_requests_count_rpm(pool, monkeypatch):
    """RPM 按请求数计（含失败）；失败请求不消耗积分。"""
    pool.add_key(KEY1)
    _insert_project_log(pool, "p-a", 0, success=0)
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {
        "project_budgets": {"p-a": {"rpm": 1, "daily_credits": 100}},
    })
    assert pool.check_project_budget("p-a") is not None  # 1 次请求 ≥ 1 RPM → 拒绝


def test_check_project_budget_zero_budget_means_unlimited(pool, monkeypatch):
    """rpm/daily_credits 均 <= 0 → 视为未配置限制，放行。"""
    pool.add_key(KEY1)
    _insert_project_log(pool, "p-a", 100)
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {
        "project_budgets": {"p-a": {"rpm": 0, "daily_credits": 0}},
    })
    assert pool.check_project_budget("p-a") is None


def test_project_budgets_status(pool, monkeypatch):
    """状态列表：配置 + 当前用量 + over_limit；未配置项目不出现。"""
    pool.add_key(KEY1)
    _insert_project_log(pool, "p-a", 50)
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: {
        "project_budgets": {
            "p-a": {"rpm": 10, "daily_credits": 100},
            "p-b": {"rpm": 20, "daily_credits": 200},
        },
    })
    status = {s["project_id"]: s for s in pool.project_budgets_status()}
    assert set(status) == {"p-a", "p-b"}
    assert status["p-a"]["over_limit"] is False
    assert status["p-a"]["usage_daily_credits"] == 50
    assert status["p-a"]["rpm"] == 10 and status["p-a"]["daily_credits"] == 100


# ── 健康检查防误伤 ─────────────────────────────────────────────
class _FakeAuthErrorClient:
    def search(self, *a, **k):
        raise Exception("401 Unauthorized: invalid api key")


class _FakeTimeoutClient:
    def search(self, *a, **k):
        raise TimeoutError("request timed out")


class _FakeOkClient:
    def search(self, *a, **k):
        return {"results": [{"title": "t", "url": "u", "content": "c"}]}


def test_health_auth_error_deactivates_immediately(pool, monkeypatch):
    pool.add_key(KEY1)
    monkeypatch.setattr("tavily.TavilyClient", lambda key: _FakeAuthErrorClient())
    results = pool.check_health()
    assert results[0]["error_category"] == "auth"
    assert not pool.get_key(MASK1).is_active


def test_health_temporary_error_needs_two_failures(pool, monkeypatch):
    pool.add_key(KEY1)
    monkeypatch.setattr("tavily.TavilyClient", lambda key: _FakeTimeoutClient())
    # 第一次：临时错误，不停用，error_count=1
    r1 = pool.check_health()
    assert r1[0]["error_category"] == "other"
    assert pool.get_key(MASK1).is_active
    assert pool.get_key(MASK1).error_count == 1
    # 第二次：仍失败，达到阈值停用
    pool.check_health()
    assert not pool.get_key(MASK1).is_active


def test_health_ok_keeps_active(pool, monkeypatch):
    pool.add_key(KEY1)
    monkeypatch.setattr("tavily.TavilyClient", lambda key: _FakeOkClient())
    results = pool.check_health()
    assert results[0]["alive"] is True
    assert pool.get_key(MASK1).is_active


def test_health_tavily_missing_never_deactivates(pool, monkeypatch):
    """tavily 库缺失时不得误停用任何 key（历史踩坑回归测试）。"""
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name == "tavily":
            raise ImportError("No module named 'tavily'")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    pool.add_key(KEY1)
    results = pool.check_health()
    assert results and results[0]["error_category"] == "fatal"
    assert pool.get_key(MASK1).is_active


def test_health_inactive_skipped(pool, monkeypatch):
    pool.add_key(KEY1)
    pool.deactivate_key(MASK1, "manual")
    monkeypatch.setattr("tavily.TavilyClient", lambda key: _FakeOkClient())
    assert pool.check_health() == []  # 无 active key 直接跳过


# ── 官方用量同步 ───────────────────────────────────────────────
class _FakeUsageResp:
    status_code = 200

    def json(self):
        return {
            "key": {"usage": 42, "limit": 1000, "search_usage": 42, "crawl_usage": 0,
                    "extract_usage": 0, "map_usage": 0, "research_usage": 0},
            "account": {"current_plan": "Researcher", "plan_usage": 42, "plan_limit": 1000},
        }


def test_sync_usage_updates_credits(pool, monkeypatch):
    pool.add_key(KEY1)
    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _FakeUsageResp())
    results = pool.sync_usage()
    assert results[0]["ok"] is True
    assert results[0]["usage"] == 42
    k = pool.get_key(MASK1)
    assert k.credits_used == 42
    assert k.credits_limit == 1000


def test_sync_usage_unlimited_key_falls_back_to_plan_limit(pool, monkeypatch):
    """key.limit 为 null（无限额）时，回退账户套餐额度作为 credits_limit。"""
    pool.add_key(KEY1)

    class _UnlimitedResp:
        status_code = 200

        def json(self):
            return {
                "key": {"usage": 30, "limit": None, "search_usage": 30, "crawl_usage": 0,
                        "extract_usage": 0, "map_usage": 0, "research_usage": 0},
                "account": {"current_plan": "Bootstrap", "plan_usage": 30, "plan_limit": 1000},
            }

    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _UnlimitedResp())
    results = pool.sync_usage()
    assert results[0]["ok"] is True
    k = pool.get_key(MASK1)
    assert k.credits_limit == 1000  # 回退到 plan_limit
    assert k.plan_limit == 1000
    assert round(k.usage_pct, 1) == 3.0  # 30 / 1000


def test_usage_pct_falls_back_to_plan_limit(pool):
    """未同步（credits_limit=0）但已有 plan_limit 时，usage_pct 回退套餐额度计算。"""
    pool.add_key(KEY1)
    conn = pool._get_conn()
    conn.execute(
        "UPDATE api_keys SET credits_used=150, plan='Bootstrap', plan_usage=150, plan_limit=1000 WHERE masked=?",
        (MASK1,),
    )
    conn.commit()
    k = pool.get_key(MASK1)
    assert k.credits_limit == 0
    assert round(k.usage_pct, 1) == 15.0  # 150 / 1000（回退 plan_limit）
    agg = pool.get_aggregate()
    assert agg["total_limit"] == 1000
    assert agg["remaining"] == 850


def test_sync_usage_http_error_reported(pool, monkeypatch):
    pool.add_key(KEY1)

    class _ErrResp:
        status_code = 401

        def json(self):
            return {}

    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _ErrResp())
    results = pool.sync_usage()
    assert results[0]["ok"] is False
    assert "401" in results[0]["error"]


def test_sync_usage_masked_filters_and_only_updates_selected(pool, monkeypatch):
    """指定 masked 列表时只更新选中（且 active）的 Key。"""
    pool.add_keys_batch([KEY1, KEY2])
    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _FakeUsageResp())
    results = pool.sync_usage(masked=[MASK1])
    assert len(results) == 1
    assert results[0]["masked"] == MASK1
    assert results[0]["ok"] is True
    # 只更新了 KEY1，KEY2 保持原样
    assert pool.get_key(MASK1).credits_used == 42
    assert pool.get_key(MASK2).credits_used == 0


def test_sync_usage_masked_inactive_skipped(pool, monkeypatch):
    pool.add_key(KEY1)
    pool.deactivate_key(MASK1, "manual")
    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _FakeUsageResp())
    assert pool.sync_usage(masked=[MASK1]) == []  # inactive 不发起请求
    assert pool.sync_usage_one(MASK1) is None


def test_sync_usage_one_returns_result(pool, monkeypatch):
    pool.add_key(KEY1)
    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _FakeUsageResp())
    r = pool.sync_usage_one(MASK1)
    assert r is not None and r["ok"] is True and r["usage"] == 42


# ── 额度耗尽（is_exhausted）与错误分类 ────────────────────────
def test_classify_error_categories():
    from key_pool import _classify_error
    assert _classify_error("401 Unauthorized: invalid api key") == "auth"
    assert _classify_error("403 Forbidden") == "auth"
    assert _classify_error("432 This request exceeds your plan limit") == "quota"
    assert _classify_error("433 paygo limit exceeded") == "quota"
    assert _classify_error("429 too many requests") == "rate"
    assert _classify_error("request timed out") == "other"


def test_record_quota_marks_exhausted(pool):
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, False, 0, "432: plan limit exceeded")
    assert pool.get_key(MASK1).is_exhausted is True
    # 耗尽 key 移出轮询
    assert pool.next_key() is None


def test_exhausted_key_skipped_in_rotation(pool):
    pool.add_keys_batch([KEY1, KEY2])
    pool.mark_exhausted(MASK1, "quota")
    seen = {pool.next_key()[1] for _ in range(3)}
    assert seen == {MASK2}


def test_mark_recovered_clears_exhausted(pool):
    pool.add_key(KEY1)
    pool.mark_exhausted(MASK1, "quota")
    pool.mark_recovered(MASK1)
    assert pool.get_key(MASK1).is_exhausted is False
    assert pool.next_key() is not None


def test_activate_clears_exhausted(pool):
    pool.add_key(KEY1)
    pool.mark_exhausted(MASK1, "quota")
    pool.activate_key(MASK1)
    assert pool.get_key(MASK1).is_exhausted is False


def test_record_auth_deactivates(pool):
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, False, 0, "401 Unauthorized")
    assert not pool.get_key(MASK1).is_active


def test_record_rate_keeps_active(pool):
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, False, 0, "429 Too Many Requests")
    k = pool.get_key(MASK1)
    assert k.is_active and not k.is_exhausted
    assert k.error_count == 1


def test_record_request_id_logged(pool):
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, True, 1, request_id="req-123")
    logs = pool.get_recent_logs(5)
    assert logs[0]["request_id"] == "req-123"


# ── 积分来源标记（usage_source）──────────────────────────────
def test_record_usage_source_logged(pool):
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, True, 1, usage_source="response")
    pool.record_request(MASK1, "research", 20, True, 0, request_id="r-1", usage_source="unknown")
    pool.record_request(MASK1, "search", 30, False, 0, "boom", usage_source="none")
    logs = pool.get_recent_logs(10)
    by_ep = {log["endpoint"]: log for log in logs}
    assert by_ep["search"]["usage_source"] == "response"
    assert by_ep["research"]["usage_source"] == "unknown"
    assert by_ep["search"]["success"] == 1
    assert any(log["usage_source"] == "none" for log in logs)


def test_record_source_logged_and_filtered(pool):
    """source 标记写入并按来源筛选（mcp/proxy 区分）。"""
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, True, 1, source="proxy")
    pool.record_request(MASK1, "search", 10, True, 1, source="mcp")
    rows, _ = pool.query_logs(source="proxy")
    assert len(rows) == 1
    assert rows[0]["source"] == "proxy"
    rows, _ = pool.query_logs(source="")
    assert len(rows) == 2


def test_local_credits_excludes_unknown(pool):
    """Research（unknown）不参与本地对账：避免官方 usage 与本地差值误报 suspected_leak。"""
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, True, 1, usage_source="response")
    pool.record_request(MASK1, "extract", 10, True, 0, usage_source="response")  # 官方批量未达下限=真0
    pool.record_request(MASK1, "research", 10, True, 0, usage_source="unknown")
    assert pool._local_credits(MASK1) == 1.0  # 只统计 response 的成功积分


def test_usage_source_migration_adds_column(pool):
    """旧库迁移：缺少 usage_source 列时自动补充，历史记录 usage_source 为空。"""
    conn = pool._get_conn()
    conn.execute("ALTER TABLE request_log DROP COLUMN usage_source")
    conn.commit()
    pool._init_db()  # 幂等重建：触发 _ensure_columns 补列
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, True, 1)
    logs = pool.get_recent_logs(5)
    assert logs[0]["usage_source"] == ""


# ── 令牌桶限流 ───────────────────────────────────────────────
def test_token_bucket_limits_rate():
    from key_pool import _TokenBucket
    b = _TokenBucket(60)  # 60/min = 1/sec，容量 60
    assert all(b.try_acquire() == 0.0 for _ in range(60))
    assert b.try_acquire() > 0.0  # 第 61 次需要等待


def test_next_available_key_skips_limited(monkeypatch, pool):
    pool.add_keys_batch([KEY1, KEY2])
    monkeypatch.setattr(key_pool, "get_settings",
                        lambda: {"endpoint_rpm": {"search": 90}, "rate_limit_rpm": 90})
    for _ in range(90):
        pool._consume_bucket(MASK1, "search")  # 打满 KEY1 的 search 令牌桶
    _, masked = pool.next_available_key("search")
    assert masked == MASK2  # KEY1 受限被跳过


# ── 每 key × 每 endpoint 分组限流 ──────────────────────────
def test_endpoint_buckets_independent(monkeypatch, pool):
    """research 与 search 桶互不影响：打满 research 桶只影响 research 选 key。"""
    pool.add_keys_batch([KEY1, KEY2])
    monkeypatch.setattr(key_pool, "get_settings",
                        lambda: {"endpoint_rpm": {"research": 18}, "rate_limit_rpm": 90})
    for _ in range(18):
        pool._consume_bucket(MASK1, "research")  # 打满 KEY1 的 research 桶
    # research 受限 → 跳过 KEY1 取 KEY2
    _, masked = pool.next_available_key("research")
    assert masked == MASK2
    # search 桶未受影响 → 轮询仍可取 KEY1
    seen = {pool.next_available_key("search")[1] for _ in range(2)}
    assert MASK1 in seen


def test_endpoint_rpm_config_and_fallback(monkeypatch, pool):
    """endpoint_rpm 配置生效；未配置的 endpoint 回退 rate_limit_rpm。"""
    pool.add_key(KEY1)
    monkeypatch.setattr(key_pool, "get_settings",
                        lambda: {"endpoint_rpm": {"research": 18}, "rate_limit_rpm": 90})
    assert pool._bucket(MASK1, "research")._capacity == 18  # 配置生效
    assert pool._bucket(MASK1, "crawl")._capacity == 90     # 未配置 → 回退 90
    # research 桶打满不影响 crawl 桶
    for _ in range(18):
        pool._consume_bucket(MASK1, "research")
    assert pool._bucket(MASK1, "research").wait_time() > 0
    assert pool._bucket(MASK1, "crawl").wait_time() == 0


# ── /usage 缓存与月度恢复 ────────────────────────────────────
def test_sync_usage_cache_hits(monkeypatch, pool):
    pool.add_key(KEY1)
    calls = {"n": 0}

    class _Resp:
        status_code = 200

        def json(self):
            calls["n"] += 1
            return {"key": {"usage": 42, "limit": 1000}, "account": {"current_plan": "Researcher"}}

    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _Resp())
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"usage_cache_ttl": 60})
    assert pool.sync_usage()[0]["ok"] is True
    assert pool.sync_usage()[0]["ok"] is True
    assert calls["n"] == 1  # 第二次走缓存


def test_sync_usage_recovers_exhausted(monkeypatch, pool):
    pool.add_key(KEY1)
    pool.mark_exhausted(MASK1, "quota")

    class _Resp:
        status_code = 200

        def json(self):
            return {"key": {"usage": 0, "limit": 1000}, "account": {"current_plan": "Researcher"}}

    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _Resp())
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"usage_cache_ttl": 60})
    results = pool.sync_usage()
    assert results[0]["recovered"] is True
    assert not pool.get_key(MASK1).is_exhausted


def test_sync_usage_persists_research_usage(monkeypatch, pool):
    """官方 /usage 的 research_usage 落库，供 suspected_leak 对账时扣除。"""
    pool.add_key(KEY1)

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "key": {"usage": 120, "limit": 1000, "research_usage": 100,
                        "search_usage": 15, "extract_usage": 2, "crawl_usage": 1, "map_usage": 2},
                "account": {"current_plan": "Researcher", "plan_limit": 1000},
            }

    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _Resp())
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"usage_cache_ttl": 60})
    pool.sync_usage()
    k = pool.get_key(MASK1)
    assert k.credits_used == 120
    assert k.research_usage == 100  # 官方 research 单独落库


def test_suspected_leak_excludes_research(monkeypatch, pool):
    """官方 research 消耗（仅存在于 /usage，本地无对应日志积分）不应误报 suspected_leak。"""
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, True, 1, usage_source="response")
    pool.record_request(MASK1, "research", 10, True, 0, usage_source="unknown")

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "key": {"usage": 120, "limit": 1000, "research_usage": 100},
                "account": {"current_plan": "Researcher", "plan_limit": 1000},
            }

    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _Resp())
    monkeypatch.setattr(key_pool, "get_settings", lambda: {
        "usage_cache_ttl": 60,
        "anomaly_thresholds": {"leak_diff_credits": 50},
    })
    pool.sync_usage()
    # diff = 120 - 100(research) - 1(local) = 19 < 50 → 不误报
    assert not any("suspected_leak" in a["flags"] for a in pool.detect_anomalies())
    # 反向验证：真实泄露（官方用量远超 research+本地）仍能检出
    pool._usage_cache.clear()

    class _Resp2:
        status_code = 200

        def json(self):
            return {
                "key": {"usage": 300, "limit": 1000, "research_usage": 100},
                "account": {"current_plan": "Researcher", "plan_limit": 1000},
            }

    monkeypatch.setattr("httpx.get", lambda url, headers=None, timeout=None: _Resp2())
    pool.sync_usage()
    # diff = 300 - 100 - 1 = 199 >= 50 → 检出
    assert any("suspected_leak" in a["flags"] for a in pool.detect_anomalies())


def test_get_aggregate(pool):
    pool.add_keys_batch([KEY1, KEY2])
    conn = pool._get_conn()
    conn.execute("UPDATE api_keys SET credits_used=400, credits_limit=1000 WHERE masked=?", (MASK1,))
    conn.execute("UPDATE api_keys SET credits_used=100, credits_limit=1000 WHERE masked=?", (MASK2,))
    conn.commit()
    agg = pool.get_aggregate()
    assert agg["total_limit"] == 2000
    assert agg["total_used"] == 500
    assert agg["remaining"] == 1500


# ── 异常识别 ────────────────────────────────────────────────
def test_detect_anomalies_suspected_leak(pool, monkeypatch):
    pool.add_key(KEY1)
    conn = pool._get_conn()
    now = key_pool.time.time()
    for _ in range(10):
        conn.execute(
            "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, created_at) VALUES (?,?,?,?,?)",
            (MASK1, "search", 1, 1, now),
        )
    conn.execute("UPDATE api_keys SET credits_used=200, credits_limit=1000 WHERE masked=?", (MASK1,))
    conn.commit()
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"anomaly_thresholds": {"leak_diff_credits": 50}})
    anomalies = pool.detect_anomalies()
    assert anomalies and "suspected_leak" in anomalies[0]["flags"]


def test_detect_anomalies_high_error_rate(pool, monkeypatch):
    pool.add_key(KEY1)
    conn = pool._get_conn()
    now = key_pool.time.time()
    for _ in range(7):
        conn.execute(
            "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, error_msg, created_at) VALUES (?,?,?,?,?,?)",
            (MASK1, "search", 0, 0, "request timed out", now),
        )
    for _ in range(3):
        conn.execute(
            "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, created_at) VALUES (?,?,?,?,?)",
            (MASK1, "search", 1, 1, now),
        )
    conn.commit()
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"anomaly_thresholds": {"error_rate": 0.3}})
    anomalies = pool.detect_anomalies()
    assert anomalies and "high_error_rate" in anomalies[0]["flags"]


def test_detect_anomalies_ignores_client_errors(pool, monkeypatch):
    """客户端请求错误（is_client_error=1，如 HTTP 400）不应触发高错误率。"""
    pool.add_key(KEY1)
    # 7 次客户端错误 + 3 次成功：若计入错误率 70% 会误报
    for _ in range(7):
        pool.record_request(MASK1, "search", 10, False, 0,
                            "400 Bad Request: invalid search_depth", is_client_error=1)
    for _ in range(3):
        pool.record_request(MASK1, "search", 10, True, 1)
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"anomaly_thresholds": {"error_rate": 0.3}})
    anomalies = pool.detect_anomalies()
    assert not any("high_error_rate" in a["flags"] for a in anomalies)


def test_detect_anomalies_high_error_rate_mixed(pool, monkeypatch):
    """混合客户端/服务器错误：高错误率只按服务器错误计算（分子分母均排除客户端）。"""
    pool.add_key(KEY1)
    # 3 次客户端错误 + 4 次服务器错误（timeout）+ 3 次成功
    # 服务器错误率 = 4 / (10 - 3) ≈ 57% > 0.3 → 触发
    for _ in range(3):
        pool.record_request(MASK1, "search", 10, False, 0,
                            "400 Bad Request: invalid parameter", is_client_error=1)
    for _ in range(4):
        pool.record_request(MASK1, "search", 10, False, 0, "request timed out")
    for _ in range(3):
        pool.record_request(MASK1, "search", 10, True, 1)
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"anomaly_thresholds": {"error_rate": 0.3}})
    anomalies = pool.detect_anomalies()
    assert anomalies and "high_error_rate" in anomalies[0]["flags"]


def test_classify_error_bad_request():
    assert key_pool._classify_error("Client error '400 Bad Request' for url 'https://api.tavily.com/search'") == "bad_request"
    assert key_pool._classify_error("Request validation failed: search_depth") == "bad_request"
    assert key_pool._classify_error("boom") == "other"


# ── request_log 保留策略 ──────────────────────────────────────
def test_prune_request_log_removes_old(pool):
    """超期日志被清理，未超期日志保留。"""
    now = time.time()
    pool.record_request(MASK1, "search", 10, True, credits=1, usage_source="response")
    conn = pool._get_conn()
    conn.execute(
        "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, error_msg, latency_ms, request_id, usage_source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        ("tvly-old***", "search", 1, 1, "", 10, "", "response", now - 100 * 86400),
    )
    conn.commit()
    deleted = pool.prune_request_log(retention_days=90)
    assert deleted >= 1
    rows = conn.execute(
        "SELECT key_masked FROM request_log WHERE created_at > ?", (now - 86400,)
    ).fetchall()
    assert all(r["key_masked"] != "tvly-old***" for r in rows)
    assert any(r["key_masked"] == MASK1 for r in rows)


def test_prune_request_log_config_disabled(pool, monkeypatch):
    """配置 log_retention_days=0 表示不清理。"""
    monkeypatch.setattr(key_pool, "get_settings", lambda: {"log_retention_days": 0})
    conn = pool._get_conn()
    conn.execute(
        "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, error_msg, latency_ms, request_id, usage_source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        ("tvly-old***", "search", 1, 1, "", 10, "", "response", time.time() - 100 * 86400),
    )
    conn.commit()
    assert pool.prune_request_log() == 0


# ── 用量趋势与日志筛选 ────────────────────────────────────────
def test_get_usage_trend_aggregates(pool):
    """趋势按天聚合：请求数/成功/失败/积分，并补齐无请求的日期。"""
    now = time.time()
    conn = pool._get_conn()
    conn.execute(
        "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, error_msg, latency_ms, request_id, usage_source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (MASK1, "search", 1, 1, "", 10, "", "response", now),
    )
    conn.execute(
        "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, error_msg, latency_ms, request_id, usage_source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (MASK1, "research", 0, 0, "err", 20, "", "none", now),
    )
    conn.execute(
        "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, error_msg, latency_ms, request_id, usage_source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (MASK1, "extract", 2, 1, "", 15, "", "response", now - 86400),
    )
    conn.commit()
    t = pool.get_usage_trend(7)
    assert t["days"] == 7
    assert len(t["points"]) == 7
    last = t["points"][-1]  # 今天
    assert last["requests"] == 2
    assert last["success"] == 1
    assert last["failed"] == 1
    assert last["credits"] == 1
    assert last["endpoints"].get("search") == 1
    assert t["points"][-2]["requests"] == 1  # 昨天
    assert t["points"][-2]["credits"] == 2


def test_query_logs_filters(pool):
    """日志筛选：按接口/状态/时间过滤，返回总数与分页。"""
    now = time.time()
    conn = pool._get_conn()
    for ep, ok, dt in [("search", 1, now), ("search", 0, now), ("research", 1, now - 86400), ("extract", 1, now - 2 * 86400)]:
        conn.execute(
            "INSERT INTO request_log (key_masked, endpoint, credits_consumed, success, error_msg, latency_ms, request_id, usage_source, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (MASK1, ep, 1, ok, "" if ok else "err", 10, "", "response", dt),
        )
    conn.commit()
    rows, total = pool.query_logs(endpoint="search")
    assert total == 2
    assert len(rows) == 2
    rows, total = pool.query_logs(status="failed")
    assert total == 1
    rows, total = pool.query_logs(since=now - 3600)
    assert total == 2  # 近 1 小时内的两条
    rows, total = pool.query_logs(limit=2)
    assert total == 4
    assert len(rows) == 2
    rows, total = pool.query_logs(offset=2)
    assert len(rows) == 2


# ── 重计算缓存（detect_anomalies / get_usage_trend TTL 缓存） ─
def test_detect_anomalies_ttl_cache(pool, monkeypatch):
    """异常识别结果短 TTL 缓存：TTL 内重复调用不重算，失效后重算。"""
    calls = {"n": 0}

    def fake_impl():
        calls["n"] += 1
        return [{"masked": "k", "flags": []}]

    monkeypatch.setattr(pool, "_detect_anomalies_impl", fake_impl)
    pool.detect_anomalies()
    pool.detect_anomalies()
    assert calls["n"] == 1              # TTL 内命中缓存
    pool._anomalies_cache.clear()       # 失效
    pool.detect_anomalies()
    assert calls["n"] == 2


def test_get_usage_trend_ttl_cache(pool, monkeypatch):
    """用量趋势按天聚合缓存：按 days 分键，失效后重算。"""
    calls = {"n": 0}

    def fake_impl(days, source="", project=""):
        calls["n"] += 1
        return {"days": days, "points": []}

    monkeypatch.setattr(pool, "_get_usage_trend_impl", fake_impl)
    pool.get_usage_trend(7)
    pool.get_usage_trend(7)
    assert calls["n"] == 1              # 同 days 命中缓存
    pool.get_usage_trend(30)            # 不同 days → 不同缓存键
    assert calls["n"] == 2
    pool.get_usage_trend(7, source="proxy")  # 不同 source → 不同缓存键
    assert calls["n"] == 3
    pool.get_usage_trend(7, project="proj-a")  # 不同 project → 不同缓存键
    assert calls["n"] == 4
    pool._invalidate_caches()
    pool.get_usage_trend(7)
    assert calls["n"] == 5


def test_usage_trend_filters_project(pool):
    """用量趋势按项目（request_log.project_id）筛选，且不影响其他项目统计。"""
    pool.record_request(MASK1, "search", 10, True, 1, project_id="proj-a", usage_source="response")
    pool.record_request(MASK1, "search", 10, True, 2, project_id="proj-a", usage_source="response")
    pool.record_request(MASK1, "search", 10, True, 1, project_id="proj-b", usage_source="response")
    pool.record_request(MASK1, "search", 10, True, 1, project_id="", usage_source="response")
    all_trend = pool.get_usage_trend(1)
    a_trend = pool.get_usage_trend(1, project="proj-a")
    b_trend = pool.get_usage_trend(1, project="proj-b")
    all_day = all_trend["points"][-1]
    a_day = a_trend["points"][-1]
    b_day = b_trend["points"][-1]
    assert all_day["requests"] == 4
    assert a_day["requests"] == 2
    assert a_day["credits"] == 3
    assert b_day["requests"] == 1
    pool._invalidate_caches()


def test_reset_runtime_state_clears_inmemory(pool, monkeypatch):
    """备份恢复后：限流桶/用量缓存/重计算缓存清空并广播失效信号。"""
    from cache import signal_mtime

    pool.add_keys_batch([KEY1, KEY2])
    pool.next_available_key("search")
    assert pool._buckets
    pool._usage_cache[MASK1] = (time.time(), {})
    pool._anomalies_cache.set(("a",), {"x": 1}, 5.0)
    pool._trend_cache.set(("t", 7, ""), {"points": []}, 30.0)
    before = signal_mtime()
    pool.reset_runtime_state()
    assert not pool._buckets
    assert not pool._usage_cache
    assert not pool._anomalies_cache
    assert not pool._trend_cache
    assert signal_mtime() >= before


def test_bucket_rebuilt_when_rpm_config_changes(pool, monkeypatch):
    """endpoint_rpm 配置变化后令牌桶按新速率重建（热刷新生效）。"""
    pool.add_key(KEY1)
    monkeypatch.setattr(
        key_pool, "get_settings_fresh",
        lambda: {"endpoint_rpm": {"search": 90}, "rate_limit_rpm": 90},
    )
    assert pool._bucket(MASK1, "search").rate_per_min == 90
    monkeypatch.setattr(
        key_pool, "get_settings_fresh",
        lambda: {"endpoint_rpm": {"search": 30}, "rate_limit_rpm": 90},
    )
    assert pool._bucket(MASK1, "search").rate_per_min == 30


def test_write_ops_invalidate_anomalies_cache(pool, monkeypatch):
    """写操作（add/deactivate/sync）后异常识别缓存自动失效。"""
    calls = {"n": 0}

    def fake_impl():
        calls["n"] += 1
        return []

    monkeypatch.setattr(pool, "_detect_anomalies_impl", fake_impl)
    pool.detect_anomalies()
    assert calls["n"] == 1
    pool.add_key(KEY1)
    pool.detect_anomalies()
    assert calls["n"] == 2              # add 后失效
    pool.detect_anomalies()
    pool.deactivate_key(MASK1, "t")
    pool.detect_anomalies()
    assert calls["n"] == 3              # add、deactivate 各失效一次


def test_record_request_does_not_invalidate_every_call(pool, monkeypatch):
    """record_request 高频触发，不应每次清缓存（靠 TTL 自然过期）。"""
    calls = {"n": 0}

    def fake_impl():
        calls["n"] += 1
        return []

    monkeypatch.setattr(pool, "_detect_anomalies_impl", fake_impl)
    pool.add_key(KEY1)
    pool.detect_anomalies()             # 计算并缓存
    assert calls["n"] == 1
    pool.record_request(MASK1, "search", 10, True, 0, "", "response")
    pool.detect_anomalies()
    assert calls["n"] == 1              # 仍在 TTL 内，未因 record 被清除


# ── 跨进程失效同步（信号文件 mtime） ────────────────────────
def test_remote_invalidate_signal_clears_cache(pool, monkeypatch, tmp_path):
    """其他进程写操作广播信号后，本进程读取缓存前检测到并清空重计算缓存。"""
    import cache as cache_mod

    monkeypatch.setattr(cache_mod, "_signal_file", tmp_path / "sig")
    calls = {"n": 0}

    def fake_impl():
        calls["n"] += 1
        return []

    monkeypatch.setattr(pool, "_detect_anomalies_impl", fake_impl)
    pool.detect_anomalies()
    assert calls["n"] == 1              # 已缓存
    cache_mod.emit_invalidate()         # 模拟其他进程写操作广播
    pool.detect_anomalies()             # 检测到信号 → 清缓存重算
    assert calls["n"] == 2
    cache_mod.emit_invalidate()         # 再次广播
    pool.detect_anomalies()
    assert calls["n"] == 3              # 每次广播都触发重算（信号确实生效）


def test_local_invalidate_does_not_clear_twice(pool, monkeypatch, tmp_path):
    """本进程写操作：_invalidate_caches 清缓存并同步记录信号，避免下次误清。"""
    import cache as cache_mod

    monkeypatch.setattr(cache_mod, "_signal_file", tmp_path / "sig")
    calls = {"n": 0}

    def fake_impl():
        calls["n"] += 1
        return []

    monkeypatch.setattr(pool, "_detect_anomalies_impl", fake_impl)
    pool.add_key(KEY1)                  # 写操作：_invalidate_caches 内部已清缓存 + 记录信号
    pool.detect_anomalies()
    assert calls["n"] == 1
    pool.detect_anomalies()             # 本进程信号已记录 → 不再因自身广播误清
    assert calls["n"] == 1              # 命中缓存
    pool.deactivate_key(MASK1, "t")     # 又一次写操作广播
    pool.detect_anomalies()
    assert calls["n"] == 2


# ── P0-1：429 冷却（SQLite 冷却列，跨进程共享）─────────────────
def test_record_rate_writes_cooldown_with_retry_after(pool):
    """429 带 Retry-After：rate_limited_until = now + retry_after，rate_hit_count+1。"""
    pool.add_key(KEY1)
    before = key_pool.time.time()
    pool.record_request(MASK1, "search", 10, False, 0, "429 Too Many Requests", retry_after=5)
    conn = pool._get_conn()
    row = conn.execute(
        "SELECT rate_limited_until, rate_hit_count FROM api_keys WHERE masked=?", (MASK1,)
    ).fetchone()
    assert row["rate_hit_count"] == 1
    assert before + 4.5 <= row["rate_limited_until"] <= before + 5.5


def test_record_rate_default_cooldown_without_header(pool):
    """429 无 Retry-After 头：保守默认冷却 DEFAULT_RATE_COOLDOWN。"""
    pool.add_key(KEY1)
    before = key_pool.time.time()
    pool.record_request(MASK1, "search", 10, False, 0, "429 Too Many Requests")
    conn = pool._get_conn()
    row = conn.execute("SELECT rate_limited_until FROM api_keys WHERE masked=?", (MASK1,)).fetchone()
    assert row["rate_limited_until"] >= before + key_pool.DEFAULT_RATE_COOLDOWN - 0.5


def test_non_rate_error_does_not_write_cooldown(pool):
    """仅 429（rate 分类）写冷却；其他错误（超时/额度）不写。"""
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, False, 0, "request timed out")
    pool.record_request(MASK1, "search", 10, False, 0, "432 plan limit exceeded", retry_after=3)
    conn = pool._get_conn()
    row = conn.execute(
        "SELECT rate_limited_until, rate_hit_count FROM api_keys WHERE masked=?", (MASK1,)
    ).fetchone()
    assert row["rate_limited_until"] == 0
    assert row["rate_hit_count"] == 0


def test_next_key_skips_cooldown_and_recovers(pool):
    """冷却中的 key 被轮询跳过；到期（rate_limited_until 已过）自动恢复参与轮询。"""
    pool.add_keys_batch([KEY1, KEY2])
    conn = pool._get_conn()
    conn.execute(
        "UPDATE api_keys SET rate_limited_until=? WHERE masked=?",
        (key_pool.time.time() + 60, MASK1),
    )
    conn.commit()
    seen = {pool.next_key()[1] for _ in range(3)}
    assert seen == {MASK2}
    # 到期自动恢复（时间戳比较，无后台任务）
    conn.execute(
        "UPDATE api_keys SET rate_limited_until=? WHERE masked=?",
        (key_pool.time.time() - 1, MASK1),
    )
    conn.commit()
    seen2 = {pool.next_key()[1] for _ in range(3)}
    assert seen2 == {MASK1, MASK2}


def test_next_key_least_used_skips_cooldown(pool):
    """least-used 同样跳过冷却中的 key。"""
    pool.add_keys_batch([KEY1, KEY2])
    conn = pool._get_conn()
    conn.execute(
        "UPDATE api_keys SET rate_limited_until=? WHERE masked=?",
        (key_pool.time.time() + 60, MASK1),
    )
    conn.commit()
    seen = {pool.next_key_least_used()[1] for _ in range(3)}
    assert seen == {MASK2}


def test_next_available_key_skips_cooldown(monkeypatch, pool):
    """next_available_key 跳过冷却中的 key（冷却与令牌桶相互独立）。"""
    pool.add_keys_batch([KEY1, KEY2])
    monkeypatch.setattr(key_pool, "get_settings",
                        lambda: {"endpoint_rpm": {"search": 90}, "rate_limit_rpm": 90})
    monkeypatch.setattr(key_pool, "get_settings_fresh",
                        lambda: {"endpoint_rpm": {"search": 90}, "rate_limit_rpm": 90})
    conn = pool._get_conn()
    conn.execute(
        "UPDATE api_keys SET rate_limited_until=? WHERE masked=?",
        (key_pool.time.time() + 60, MASK1),
    )
    conn.commit()
    _, masked = pool.next_available_key("search")
    assert masked == MASK2


def test_cooldown_visible_across_pool_instances(tmp_path):
    """两个 KeyPool 实例共享同一 DB：一个实例写的冷却另一个实例可见（模拟多进程）。"""
    KeyPool._instance = None
    p1 = KeyPool(str(tmp_path / "shared.db"))
    KeyPool._instance = None
    p2 = KeyPool(str(tmp_path / "shared.db"))
    try:
        p1.add_key(KEY1)
        p1.record_request(MASK1, "search", 10, False, 0, "429 Too Many Requests", retry_after=30)
        # p2（独立连接，模拟另一进程）能看到冷却列，且选 key 路径跳过冷却 key
        conn2 = p2._get_conn()
        row = conn2.execute(
            "SELECT rate_limited_until FROM api_keys WHERE masked=?", (MASK1,)
        ).fetchone()
        assert row["rate_limited_until"] > key_pool.time.time()
        assert p2.next_key() is None
    finally:
        p1.close_all_connections()
        p2.close_all_connections()
        KeyPool._instance = None


# ── P0-2：全池受限退避而非强发 ────────────────────────────────
def test_next_available_key_raises_when_wait_exceeds_max(monkeypatch, pool):
    """等待超过 rate_limit_max_wait 仍无令牌：抛 RateLimitedError，不消费令牌强发。"""
    from key_pool import RateLimitedError

    pool.add_keys_batch([KEY1])
    monkeypatch.setattr(key_pool, "get_settings",
                        lambda: {"endpoint_rpm": {"search": 1}, "rate_limit_rpm": 1})
    monkeypatch.setattr(key_pool, "get_settings_fresh",
                        lambda: {"endpoint_rpm": {"search": 1}, "rate_limit_rpm": 1,
                                 "rate_limit_max_wait": 1.0})
    sleeps = []
    monkeypatch.setattr(key_pool.time, "sleep", lambda s: sleeps.append(s))
    pool._consume_bucket(MASK1, "search")  # 打满桶（容量 1，需 60s 补满）
    with pytest.raises(RateLimitedError) as ei:
        pool.next_available_key("search")
    assert ei.value.retry_after > 0
    # 等待到 max_wait 上限即被截断（不再强发）
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(1.0, abs=0.01)
    # 未消费令牌：桶仍为空（wait_time 依然 > 0，未被强发清空）
    assert pool._bucket(MASK1, "search").wait_time() > 0


def test_next_available_key_waits_within_max_then_returns(monkeypatch, pool):
    """等待未超 max_wait：sleep 至可用后返回 key（保持原等待语义）。"""
    pool.add_keys_batch([KEY1])
    monkeypatch.setattr(key_pool, "get_settings",
                        lambda: {"endpoint_rpm": {"search": 1}, "rate_limit_rpm": 1})
    monkeypatch.setattr(key_pool, "get_settings_fresh",
                        lambda: {"endpoint_rpm": {"search": 1}, "rate_limit_rpm": 1,
                                 "rate_limit_max_wait": 120.0})
    sleeps = []
    monkeypatch.setattr(key_pool.time, "sleep", lambda s: sleeps.append(s))
    pool._consume_bucket(MASK1, "search")  # 打满桶（容量 1）
    _, masked = pool.next_available_key("search")
    assert masked == MASK1
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(60.0, abs=0.5)  # 等待 60s（1 RPM 桶补 1 个令牌）


def test_next_available_key_all_cooldown_raises(monkeypatch, pool):
    """全部 key 处于 429 冷却：抛 RateLimitedError（带最早到期剩余时间），非池空。"""
    from key_pool import RateLimitedError

    pool.add_keys_batch([KEY1, KEY2])
    monkeypatch.setattr(key_pool, "get_settings",
                        lambda: {"endpoint_rpm": {"search": 90}, "rate_limit_rpm": 90})
    monkeypatch.setattr(key_pool, "get_settings_fresh",
                        lambda: {"endpoint_rpm": {"search": 90}, "rate_limit_rpm": 90})
    conn = pool._get_conn()
    conn.execute(
        "UPDATE api_keys SET rate_limited_until=? WHERE masked=?",
        (key_pool.time.time() + 40, MASK1),
    )
    conn.execute(
        "UPDATE api_keys SET rate_limited_until=? WHERE masked=?",
        (key_pool.time.time() + 10, MASK2),
    )
    conn.commit()
    with pytest.raises(RateLimitedError) as ei:
        pool.next_available_key("search")
    assert 5 <= ei.value.retry_after <= 15  # 最早到期（MASK2，+10s）的剩余时间


def test_next_available_key_empty_pool_returns_none(pool):
    """池空（无 active key）仍返回 None（池空语义不变，非限流信号）。"""
    assert pool.next_available_key() is None


# ── P0-1 附带修：rate_limit_max_wait 热刷新 ──────────────────
def test_max_wait_hot_reload(monkeypatch, pool):
    """rate_limit_max_wait 经 get_settings_fresh 热刷新：调小后立即按新上限退避。"""
    from key_pool import RateLimitedError

    pool.add_keys_batch([KEY1])
    monkeypatch.setattr(key_pool, "get_settings",
                        lambda: {"endpoint_rpm": {"search": 1}, "rate_limit_rpm": 1})
    cfg = {"endpoint_rpm": {"search": 1}, "rate_limit_rpm": 1, "rate_limit_max_wait": 120.0}
    monkeypatch.setattr(key_pool, "get_settings_fresh", lambda: cfg)
    sleeps = []
    monkeypatch.setattr(key_pool.time, "sleep", lambda s: sleeps.append(s))
    pool._consume_bucket(MASK1, "search")
    _, masked = pool.next_available_key("search")
    assert masked == MASK1
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(60.0, abs=0.5)
    # 热刷新：max_wait 调小（< 60s）→ 不再等待到令牌补满，直接限流信号
    cfg["rate_limit_max_wait"] = 1.0
    sleeps.clear()
    with pytest.raises(RateLimitedError):
        pool.next_available_key("search")
    assert len(sleeps) == 1 and sleeps[0] == pytest.approx(1.0, abs=0.01)  # 只等了新上限 1s 就被截断


# ── P0-1 附带修：重建桶按比例保留令牌 ─────────────────────────
def test_bucket_rebuild_keeps_tokens_proportional(monkeypatch, pool):
    """rpm 变化重建桶：剩余令牌按新旧 rpm 比例迁移（调低 rpm 不瞬间放行一整桶）。"""
    pool.add_key(KEY1)
    monkeypatch.setattr(key_pool, "get_settings_fresh",
                        lambda: {"endpoint_rpm": {"search": 90}, "rate_limit_rpm": 90})
    b = pool._bucket(MASK1, "search")
    assert b.rate_per_min == 90
    for _ in range(60):
        pool._consume_bucket(MASK1, "search")  # 消耗 60 → 剩 30
    # 调低 rpm：90 → 30，剩余令牌按比例 30 × 30/90 = 10
    monkeypatch.setattr(key_pool, "get_settings_fresh",
                        lambda: {"endpoint_rpm": {"search": 30}, "rate_limit_rpm": 90})
    b2 = pool._bucket(MASK1, "search")
    assert b2.rate_per_min == 30
    assert b2.tokens_remaining() == pytest.approx(10.0, abs=1.0)
    # 调高 rpm：30 → 90，剩余令牌按比例 10 × 90/30 = 30（上限新容量 90）
    monkeypatch.setattr(key_pool, "get_settings_fresh",
                        lambda: {"endpoint_rpm": {"search": 90}, "rate_limit_rpm": 90})
    b3 = pool._bucket(MASK1, "search")
    assert b3.rate_per_min == 90
    assert b3.tokens_remaining() == pytest.approx(30.0, abs=1.0)


# ── P0 复查：冷却单调延长（oracle 审查项 1）────────────────────
def test_record_rate_cooldown_monotonic(pool):
    """冷却单调延长：已有更长冷却不被短 Retry-After 覆盖（多进程并发写冷却防护）。"""
    pool.add_key(KEY1)
    before = key_pool.time.time()
    # 进程 A：官方 Retry-After 60s
    pool.record_request(MASK1, "search", 10, False, 0, "429 Too Many Requests", retry_after=60)
    # 进程 B（模拟）：随后写入更短冷却（如无头默认 10s）——不得缩短
    pool.record_request(MASK1, "search", 10, False, 0, "429 Too Many Requests", retry_after=5)
    conn = pool._get_conn()
    row = conn.execute(
        "SELECT rate_limited_until, rate_hit_count FROM api_keys WHERE masked=?", (MASK1,)
    ).fetchone()
    assert before + 59.5 <= row["rate_limited_until"] <= before + 60.5  # 保持 60s 未被覆盖
    assert row["rate_hit_count"] == 2  # 计数仍累计
    # 更长冷却仍可延长
    pool.record_request(MASK1, "search", 10, False, 0, "429 Too Many Requests", retry_after=120)
    row = conn.execute("SELECT rate_limited_until FROM api_keys WHERE masked=?", (MASK1,)).fetchone()
    assert row["rate_limited_until"] >= before + 119.5


# ── P0 复查：等待后复查冷却（oracle 审查项 2）──────────────────
def test_next_available_key_rechecks_cooldown_after_wait(monkeypatch, tmp_path):
    """等待期间另一进程给 best key 写入冷却：醒来后复查不放行，抛限流信号。"""
    from key_pool import RateLimitedError

    KeyPool._instance = None
    p1 = KeyPool(str(tmp_path / "shared-wait.db"))
    try:
        p1.add_key(KEY1)
        monkeypatch.setattr(key_pool, "get_settings",
                            lambda: {"endpoint_rpm": {"search": 1}, "rate_limit_rpm": 1})
        monkeypatch.setattr(key_pool, "get_settings_fresh",
                            lambda: {"endpoint_rpm": {"search": 1}, "rate_limit_rpm": 1,
                                     "rate_limit_max_wait": 120.0})
        sleeps = []
        injected = {"done": False}

        def fake_sleep(s):
            sleeps.append(s)
            if not injected["done"]:
                injected["done"] = True
                # 模拟另一进程在等待期间给该 key 写入 429 冷却（共享 DB）
                conn = p1._get_conn()
                conn.execute("UPDATE api_keys SET rate_limited_until=? WHERE masked=?",
                             (key_pool.time.time() + 999, MASK1))
                conn.commit()

        monkeypatch.setattr(key_pool.time, "sleep", fake_sleep)
        p1._consume_bucket(MASK1, "search")  # 打满桶（容量 1，需 60s 补满）
        with pytest.raises(RateLimitedError) as ei:
            p1.next_available_key("search")
        assert ei.value.retry_after > 0
        assert len(sleeps) == 1  # 只等了一轮：复查到冷却后重新选 key，不再放行
    finally:
        p1.close_all_connections()
        KeyPool._instance = None


# ── P0 复查：SDK 429 异常类型优先分类（oracle 审查项 7）────────
def test_classify_error_sdk_usage_limit_exceeded_is_rate():
    """SDK 429（UsageLimitExceededError）类型优先：detail 无 429 关键词也归 rate。"""
    from tavily.errors import UsageLimitExceededError

    exc = UsageLimitExceededError("usage limit exceeded")
    assert key_pool._classify_error("usage limit exceeded", exc) == "rate"
    # 字符串层（无异常对象）维持原行为：quota 关键词仍归 quota（与 432 文案区分）
    assert key_pool._classify_error("usage limit exceeded") == "quota"
    # 非 SDK 429 异常不受影响
    assert key_pool._classify_error("request timed out", TimeoutError("t")) == "other"


def test_record_request_normalized_sdk_message_classifies_rate(pool):
    """mcp_server 归一后的错误消息（含 HTTP 429 标记）在 record_request 字符串层归 rate。"""
    pool.add_key(KEY1)
    pool.record_request(MASK1, "search", 10, False, 0, "usage limit exceeded (HTTP 429)")
    k = pool.get_key(MASK1)
    assert k.is_exhausted is False  # 未被误标 quota → exhausted
    assert k.is_active is True
    conn = pool._get_conn()
    row = conn.execute("SELECT rate_hit_count FROM api_keys WHERE masked=?", (MASK1,)).fetchone()
    assert row["rate_hit_count"] == 1  # 归 rate → 写冷却


# ── 边界 8：并发语义（冷却传播，非严格全局 RPM）───────────────
def test_cooldown_propagation_concurrent(tmp_path):
    """并发语义：429 冷却跨实例传播（模拟多进程并发选 key），后续请求跨进程避让。

    冷却列保证 429 后跨进程避让，不保证选 key 瞬间的严格全局 RPM
    （令牌桶纯内存、选 key 与消费非跨进程原子，方案已拍板否决令牌桶落库）。
    """
    KeyPool._instance = None
    p1 = KeyPool(str(tmp_path / "conc.db"))
    KeyPool._instance = None
    p2 = KeyPool(str(tmp_path / "conc.db"))
    try:
        p1.add_keys_batch([KEY1, KEY2])
        # p1 与 p2 交替选 key（模拟多进程并发）：两 key 都可达
        picked = set()
        for _ in range(4):
            picked.add(p1.next_key()[1])
            picked.add(p2.next_key()[1])
        assert picked == {MASK1, MASK2}
        # p2（模拟 MCP 进程侧）收到 429 写冷却，p1（模拟代理进程侧）后续避让
        p2.record_request(MASK1, "search", 10, False, 0, "429 Too Many Requests", retry_after=60)
        seen = set()
        for _ in range(4):
            r = p1.next_key()
            if r is None:
                break
            seen.add(r[1])
        assert seen == {MASK2}
        assert MASK1 not in seen
    finally:
        p1.close_all_connections()
        p2.close_all_connections()
        KeyPool._instance = None


# ── 加密后端不可用时拒绝写入 ────────────────────────────────────
def test_add_key_fails_when_encryption_unavailable(pool, monkeypatch):
    """加密后端不可用时新增 Key 明确失败且数据库不写入明文。"""
    import security as sec_mod

    # 强制后端为 None（模拟非 Windows 且未安装 cryptography）
    monkeypatch.setattr(sec_mod, "_backend", None)
    monkeypatch.setattr(sec_mod, "_get_backend", lambda: None)
    monkeypatch.setattr(sec_mod, "available", lambda: False)
    with pytest.raises(RuntimeError, match="backend"):
        pool.add_key(KEY1)
    # 数据库未写入
    assert pool.get_key(MASK1) is None
    # 批量添加同样失败且不写半数
    with pytest.raises(RuntimeError):
        pool.add_keys_batch([KEY1, KEY2])
    assert pool.get_key(MASK1) is None
    assert pool.get_key(MASK2) is None


def test_add_key_old_plaintext_still_readable_when_backend_unavailable(pool, monkeypatch):
    """保留旧明文读取兼容性：无后端时已存明文仍可读取。"""
    import security as sec_mod

    # 先正常写入一条（后端可用时）
    pool.add_key(KEY1)
    conn = pool._get_conn()
    # 模拟旧版本明文：把加密后的值改回明文
    conn.execute("UPDATE api_keys SET key=? WHERE masked=?", (KEY1, MASK1))
    conn.commit()
    # 切换为无后端
    monkeypatch.setattr(sec_mod, "_backend", None)
    monkeypatch.setattr(sec_mod, "_get_backend", lambda: None)
    monkeypatch.setattr(sec_mod, "available", lambda: False)
    # 读取仍能得到明文
    k = pool.get_key(MASK1)
    assert k is not None and k.key == KEY1


# ── 完整明文 Key 删除（通过解密定位 masked）──────────────────────
def test_remove_by_full_key(pool):
    """remove_key 支持完整明文 Key，通过解密行定位 masked，返回实际删除数量。"""
    pool.add_key(KEY1)
    assert pool.get_key(MASK1) is not None
    n = pool.remove_key(KEY1)  # 传入完整明文
    assert n == 1
    assert pool.get_key(MASK1) is None
    # 未找到返回 0
    assert pool.remove_key(KEY1) == 0
    # masked 删除仍可用
    pool.add_key(KEY1)
    assert pool.remove_key(MASK1) == 1
    assert pool.get_key(MASK1) is None


def test_remove_by_full_key_batch(pool):
    """批量添加后，完整 Key 删除能逐个定位。"""
    pool.add_keys_batch([KEY1, KEY2])
    assert pool.remove_key(KEY2) == 1
    assert pool.get_key(MASK2) is None
    assert pool.get_key(MASK1) is not None
    assert pool.remove_key(KEY1) == 1
    assert pool.get_key(MASK1) is None


def test_remove_key_returns_zero_when_not_found(pool):
    """删除不存在的 Key 返回 0（供 CLI 判断非零失败）。"""
    pool.add_key(KEY1)
    assert pool.remove_key("tvly-notexist****0000") == 0
    assert pool.remove_key("tvly-notexist111222333") == 0


def test_add_keys_batch_rollback_on_error(pool, monkeypatch):
    """批量中途加密异常不留下未提交事务，下次 commit 正常。"""
    import key_pool as kp_mod
    orig_enc = kp_mod.encrypt_text
    def bad_enc(s):
        if "FAIL" in s:
            raise RuntimeError("encrypt fail")
        return orig_enc(s)
    monkeypatch.setattr(kp_mod, "encrypt_text", bad_enc)
    # 批次含失败项：应抛错且不留下半提交
    with pytest.raises(RuntimeError):
        pool.add_keys_batch([KEY1, "tvly-FAIL999888777"])
    # 事务已回滚，count 应为 0
    assert pool.get_key(MASK1) is None
    # 后续单独 add/commit 应正常
    pool.add_key(KEY1)
    assert pool.get_key(MASK1) is not None
    pool.add_key(KEY2)
    assert pool.get_key(MASK2) is not None


def test_remove_key_with_stars_in_plaintext(pool):
    """完整 Key 即使包含 `****` 也能删除（先 masked 精确，再明文扫描）。"""
    key_with_stars = "tvly-****badkey12345"
    pool.add_key(key_with_stars)
    masked = pool.list_keys()[0].masked
    # 用完整明文删除（包含 ****）
    assert pool.remove_key(key_with_stars) == 1
    assert pool.get_key(masked) is None
    # 再加一次，用 masked 删除仍可用
    pool.add_key(key_with_stars)
    masked2 = pool.list_keys()[0].masked
    assert pool.remove_key(masked2) == 1
    assert pool.get_key(masked2) is None
