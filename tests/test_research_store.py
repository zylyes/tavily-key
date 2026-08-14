"""app/research_store.py 单元测试：SQLite 表、读写、无上限、兼容迁移。"""
import json
import sqlite3

import research_store as rs


def _mk_store(tmp_path: str, migrate: bool = False) -> rs.ResearchStore:
    return rs.ResearchStore(db_path=str(tmp_path / "research_test.db"), migrate=migrate)


def test_tables_created(tmp_path):
    store = _mk_store(tmp_path)
    conn = sqlite3.connect(store._db)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "research_keys" in tables
    assert "research_tasks_cache" in tables


def test_save_and_get_research_key(tmp_path):
    store = _mk_store(tmp_path)
    assert store.get_research_key("rid-1") is None
    store.save_research_key("rid-1", "tvly-1***", {"input": "q", "model": "pro"})
    entry = store.get_research_key("rid-1")
    assert entry["masked"] == "tvly-1***"
    assert entry["params"]["model"] == "pro"
    assert store.count_research_keys() == 1


def test_no_cap_keeps_all(tmp_path):
    """无 1000 条上限：超上限的映射全部保留（旧 JSON 方案会裁剪最旧）。"""
    store = _mk_store(tmp_path)
    for i in range(1005):
        store.save_research_key(f"rid-{i}", f"tvly-***{i}")
    assert store.count_research_keys() == 1005
    assert store.get_research_key("rid-0") is not None      # 最旧保留
    assert store.get_research_key("rid-1004") is not None   # 最新保留


def test_upsert_overwrites(tmp_path):
    store = _mk_store(tmp_path)
    store.save_research_key("rid-1", "tvly-a***", {"input": "q"})
    store.save_research_key("rid-1", "tvly-b***", {"input": "q2"})
    assert store.count_research_keys() == 1
    entry = store.get_research_key("rid-1")
    assert entry["masked"] == "tvly-b***"
    assert entry["params"]["input"] == "q2"


def test_all_research_keys_ordered_and_limit(tmp_path):
    store = _mk_store(tmp_path)
    for i in range(10):
        store.save_research_key(f"rid-{i}", f"tvly-{i}***")
    items = store.all_research_keys()
    assert [rid for rid, _ in items] == [f"rid-{i}" for i in range(10)]
    last3 = store.all_research_keys(limit=3)
    assert [rid for rid, _ in last3] == ["rid-7", "rid-8", "rid-9"]


def test_params_corrupt_falls_back_to_empty(tmp_path):
    """params 列 JSON 损坏时回退空 dict，不抛异常（防御旧数据）。"""
    store = _mk_store(tmp_path)
    store.save_research_key("rid-1", "tvly-1***", {"input": "q"})
    conn = sqlite3.connect(store._db)
    conn.execute("UPDATE research_keys SET params='{broken' WHERE request_id='rid-1'")
    conn.commit()
    conn.close()
    entry = store.get_research_key("rid-1")
    assert entry["masked"] == "tvly-1***"
    assert entry["params"] == {}


def test_tasks_cache_roundtrip(tmp_path):
    store = _mk_store(tmp_path)
    store.save_tasks_cache({
        "rid-done": {"status": "completed", "content": "报告", "error": "", "ts": 123.0},
        "rid-fail": {"status": "error", "content": "", "error": "boom", "ts": 456.0},
    })
    data = store.load_tasks_cache()
    assert data["rid-done"]["status"] == "completed"
    assert data["rid-done"]["content"] == "报告"
    assert data["rid-fail"]["error"] == "boom"
    # upsert 覆盖
    store.save_tasks_cache(
        {"rid-done": {"status": "completed", "content": "新报告", "error": "", "ts": 789.0}})
    assert store.load_tasks_cache()["rid-done"]["content"] == "新报告"


def test_save_tasks_cache_empty_noop(tmp_path):
    store = _mk_store(tmp_path)
    store.save_tasks_cache({})
    assert store.load_tasks_cache() == {}


def test_migrate_legacy_json(tmp_path, monkeypatch):
    """旧 research_keys.json / research_tasks_cache.json 自动导入并改名备份。

    旧 JSON 值含两种格式：{"masked","params"} 对象与纯 masked 字符串（旧格式）。
    """
    keys_path = tmp_path / "research_keys.json"
    keys_path.write_text(json.dumps({
        "rid-a": {"masked": "tvly-a***", "params": {"input": "q1"}},
        "rid-b": "tvly-b***",
    }), encoding="utf-8")
    tasks_path = tmp_path / "research_tasks_cache.json"
    tasks_path.write_text(json.dumps({
        "rid-done": {"status": "completed", "content": "x", "ts": 100.0},
        "rid-run": {"status": "running", "content": "y", "ts": 100.0},
    }), encoding="utf-8")
    monkeypatch.setattr(rs, "_LEGACY_KEYS_PATH", keys_path)
    monkeypatch.setattr(rs, "_LEGACY_TASKS_PATH", tasks_path)

    store = rs.ResearchStore(db_path=str(tmp_path / "mig.db"), migrate=True)
    assert store.count_research_keys() == 2
    assert store.get_research_key("rid-a")["masked"] == "tvly-a***"
    assert store.get_research_key("rid-a")["params"]["input"] == "q1"
    assert store.get_research_key("rid-b")["masked"] == "tvly-b***"  # 旧格式归一
    assert store.get_research_key("rid-b")["params"] == {}
    data = store.load_tasks_cache()
    assert "rid-done" in data
    assert "rid-run" not in data
    # 旧文件已改名备份（不删除）
    assert not keys_path.exists()
    assert not tasks_path.exists()
    migrated = [p for p in tmp_path.iterdir()
                if p.name.startswith("research_keys.json.migrated-")]
    assert len(migrated) == 1


def test_migrate_idempotent(tmp_path, monkeypatch):
    """迁移幂等：重复执行不产生重复数据（upsert）。"""
    keys_path = tmp_path / "research_keys.json"
    keys_path.write_text(json.dumps({"rid-a": "tvly-a***"}), encoding="utf-8")
    monkeypatch.setattr(rs, "_LEGACY_KEYS_PATH", keys_path)
    store = rs.ResearchStore(db_path=str(tmp_path / "mig2.db"), migrate=True)
    assert store.count_research_keys() == 1
    store.save_research_key("rid-a", "tvly-a2***")
    assert store.count_research_keys() == 1
    assert store.get_research_key("rid-a")["masked"] == "tvly-a2***"


def test_migrate_skips_when_no_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "_LEGACY_KEYS_PATH", tmp_path / "no-such-keys.json")
    monkeypatch.setattr(rs, "_LEGACY_TASKS_PATH", tmp_path / "no-such-tasks.json")
    store = rs.ResearchStore(db_path=str(tmp_path / "empty.db"), migrate=True)
    assert store.count_research_keys() == 0
    assert store.load_tasks_cache() == {}


def test_corrupt_legacy_skipped(tmp_path, monkeypatch):
    """旧 JSON 损坏：跳过迁移不阻断启动，旧文件保留。"""
    keys_path = tmp_path / "research_keys.json"
    keys_path.write_text("{broken json", encoding="utf-8")
    monkeypatch.setattr(rs, "_LEGACY_KEYS_PATH", keys_path)
    monkeypatch.setattr(rs, "_LEGACY_TASKS_PATH", tmp_path / "no-such-tasks.json")
    store = rs.ResearchStore(db_path=str(tmp_path / "corrupt.db"), migrate=True)
    assert store.count_research_keys() == 0
    assert keys_path.exists()  # 失败不改名


def test_uses_key_pool_db_path_by_default(tmp_path, monkeypatch):
    """默认复用 key_pool 的 tavily_keys.db（统一备份，backup.py 无需新增条目）。"""
    monkeypatch.setattr(rs, "DB_PATH", tmp_path / "tavily_keys.db")
    store = rs.ResearchStore(db_path=None, migrate=False)
    assert store._db == str(tmp_path / "tavily_keys.db")


def test_close_and_reconnect(tmp_path):
    """close_all_connections 后连接可重建（备份恢复流程的释放/重连语义）。"""
    store = _mk_store(tmp_path)
    store.save_research_key("rid-1", "tvly-1***")
    store.close_all_connections()
    assert store.get_research_key("rid-1")["masked"] == "tvly-1***"
    store.close_all_connections()
