"""Research 任务持久化存储（SQLite）。

把 research 运行时数据从 JSON 文件迁入 SQLite，统一到 key_pool 的同一个
tavily_keys.db（统一备份，backup.py 备份集无需新增文件条目）：

- ``research_keys`` 表：request_id → 提交 research 时使用的 masked key 与提交
  参数。Tavily research 任务按 key 隔离，状态查询必须用提交时的同一 key；
  无 1000 条上限（旧 JSON 方案超限会裁剪最旧映射，导致超龄任务无法查询）。
- ``research_tasks_cache`` 表：终态任务摘要（看板跨重启恢复，避免重启后
  重新调官方 API 拉取已完成任务状态）。

兼容迁移：模块初始化时若旧 JSON（data/research_keys.json、
data/research_tasks_cache.json）存在，自动导入 SQLite（幂等 upsert），随后把
旧文件改名 ``<name>.migrated-<ts>`` 备份（不删除，可人工核验后自行清理）。

连接管理仿照 key_pool.KeyPool：线程本地连接 + 全局登记（check_same_thread=
False），并提供 close_all_connections() 供备份恢复流程在恢复 data/ 前释放
文件句柄（Windows 下占用会导致 rename 失败）。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from key_pool import DB_PATH
from logging_setup import get_logger
from paths import runtime_dir

_log = get_logger("research_store")

# 旧 JSON 文件路径（兼容迁移来源；data/ 下，与旧 mcp_server 常量一致）
_LEGACY_KEYS_PATH = runtime_dir() / "research_keys.json"
_LEGACY_TASKS_PATH = runtime_dir() / "research_tasks_cache.json"

# Research 表必需列（供备份恢复严格校验与旧版迁移复用）
_REQUIRED_RESEARCH_SCHEMA: dict[str, set[str]] = {
    "research_keys": {"request_id", "masked", "params", "created_at"},
    "research_tasks_cache": {"request_id", "status", "content", "error", "ts"},
}


def _ensure_research_columns(conn: sqlite3.Connection) -> None:
    """补齐 research 表缺失列（旧版 DB 迁移，幂等）。"""
    try:
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cur.fetchall()}
        if "research_keys" in tables:
            cur = conn.execute("PRAGMA table_info(research_keys)")
            cols = {row[1] for row in cur.fetchall()}
            missing = _REQUIRED_RESEARCH_SCHEMA["research_keys"] - cols
            col_defs = {
                "request_id": "TEXT",
                "masked": "TEXT NOT NULL",
                "params": "TEXT NOT NULL DEFAULT '{}'",
                "created_at": "REAL NOT NULL",
            }
            for col in missing:
                try:
                    conn.execute(f"ALTER TABLE research_keys ADD COLUMN {col} {col_defs.get(col, 'TEXT')}")
                except sqlite3.OperationalError:
                    pass
        if "research_tasks_cache" in tables:
            cur = conn.execute("PRAGMA table_info(research_tasks_cache)")
            cols = {row[1] for row in cur.fetchall()}
            missing = _REQUIRED_RESEARCH_SCHEMA["research_tasks_cache"] - cols
            col_defs2 = {
                "request_id": "TEXT",
                "status": "TEXT NOT NULL",
                "content": "TEXT NOT NULL DEFAULT ''",
                "error": "TEXT NOT NULL DEFAULT ''",
                "ts": "REAL NOT NULL",
            }
            for col in missing:
                try:
                    conn.execute(f"ALTER TABLE research_tasks_cache ADD COLUMN {col} {col_defs2.get(col, 'TEXT')}")
                except sqlite3.OperationalError:
                    pass
        conn.commit()
    except Exception:
        pass


def ensure_research_schema(db_path: str | Path) -> None:
    """供 backup.restore_from 在 staging 上对旧版备份做显式迁移（保留 research 数据）。"""
    p = Path(db_path)
    conn = sqlite3.connect(str(p))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_keys (
                request_id TEXT PRIMARY KEY,
                masked TEXT NOT NULL,
                params TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS research_tasks_cache (
                request_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                ts REAL NOT NULL
            )
            """
        )
        conn.commit()
        _ensure_research_columns(conn)
    finally:
        conn.close()

# 终态状态（与 mcp_server 看板语义一致；迁移/落库只保留终态任务）
_TERMINAL_STATUSES = ("completed", "failed", "error", "cancelled")


class ResearchStore:
    """request_id → 提交 key 映射与终态任务摘要的 SQLite 存储。"""

    def __init__(self, db_path: str | None = None, migrate: bool = True):
        """db_path：SQLite 文件路径；缺省复用 key_pool 的 tavily_keys.db。

        migrate：初始化时是否执行旧 JSON → SQLite 兼容迁移（测试隔离实例
        传 False，避免把真实 data/ 的旧文件导入临时库）。
        """
        self._db = db_path or str(DB_PATH)
        self._local = threading.local()
        self._conns: set[sqlite3.Connection] = set()
        self._conns_lock = threading.Lock()
        self._write_lock = threading.Lock()  # 写操作串行化（多线程提交并发）
        self._init_db()
        if migrate:
            self._migrate_legacy_json()

    # ── DB helpers（仿 key_pool.KeyPool）────────────────────────
    def _get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            with self._conns_lock:
                if conn not in self._conns:
                    # 连接已被 close_all_connections 关闭（可能在其他线程，
                    # 如恢复备份的 API 工作线程）：丢弃旧引用重建。
                    self._local.conn = None
                    conn = None
        if conn is None:
            conn = sqlite3.connect(self._db, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=3000")
            with self._conns_lock:
                self._conns.add(conn)
            self._local.conn = conn
        return self._local.conn

    def close_all_connections(self) -> None:
        """关闭全部 sqlite 连接并清空线程本地缓存（恢复 data/ 前调用）。"""
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        self._local.conn = None

    def _init_db(self) -> None:
        conn = sqlite3.connect(self._db)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS research_keys (
                    request_id TEXT PRIMARY KEY,
                    masked TEXT NOT NULL,
                    params TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS research_tasks_cache (
                    request_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    ts REAL NOT NULL
                )
                """
            )
            conn.commit()
            # 旧版备份可能缺列，补齐关键列（幂等）
            _ensure_research_columns(conn)
        finally:
            conn.close()

    # ── research_keys：request_id → 提交 key 映射 ──────────────
    def save_research_key(self, request_id: str, masked: str,
                          params: dict | None = None) -> None:
        """记录 request_id→提交信息（幂等 upsert，无条数上限）。"""
        with self._write_lock:
            conn = self._get_conn()
            conn.execute(
                "INSERT INTO research_keys (request_id, masked, params, created_at)"
                " VALUES (?,?,?,?)"
                " ON CONFLICT(request_id) DO UPDATE SET"
                " masked=excluded.masked, params=excluded.params",
                (str(request_id), masked,
                 json.dumps(params or {}, ensure_ascii=False), time.time()),
            )
            conn.commit()

    def get_research_key(self, request_id: str) -> dict | None:
        """返回 {"masked", "params"}；无映射返回 None。"""
        row = self._get_conn().execute(
            "SELECT masked, params FROM research_keys WHERE request_id=?",
            (str(request_id),),
        ).fetchone()
        if row is None:
            return None
        return {"masked": row["masked"], "params": _loads_params(row["params"])}

    def all_research_keys(self, limit: int | None = None) -> list[tuple[str, dict]]:
        """按提交顺序（旧→新）返回全部映射 [(request_id, {masked, params})]。

        limit：只取最新 N 条（看板取最新 limit 个任务），返回顺序仍为旧→新。
        """
        if limit is not None:
            # 取最新 N 条（desc 后限行再反转，保持旧→新顺序）
            sql = ("SELECT request_id, masked, params FROM research_keys"
                   " ORDER BY created_at DESC, rowid DESC LIMIT ?")
            rows = self._get_conn().execute(sql, (max(0, int(limit)),)).fetchall()
            rows.reverse()
        else:
            sql = ("SELECT request_id, masked, params FROM research_keys"
                   " ORDER BY created_at, rowid")
            rows = self._get_conn().execute(sql).fetchall()
        return [(row["request_id"],
                 {"masked": row["masked"], "params": _loads_params(row["params"])})
                for row in rows]

    def count_research_keys(self) -> int:
        row = self._get_conn().execute(
            "SELECT COUNT(*) AS n FROM research_keys").fetchone()
        return int(row["n"])

    def clear_research_keys(self) -> None:
        """清空映射（测试隔离用；生产无删除场景）。"""
        with self._write_lock:
            conn = self._get_conn()
            conn.execute("DELETE FROM research_keys")
            conn.commit()

    # ── research_tasks_cache：终态任务摘要 ─────────────────────
    def save_tasks_cache(self, items: dict[str, dict]) -> None:
        """落盘终态任务摘要：{request_id: {"status","content","error","ts"}}。

        调用方已过滤（仅终态且未过持久化 TTL 的任务）；幂等 upsert。
        """
        if not items:
            return
        with self._write_lock:
            conn = self._get_conn()
            conn.executemany(
                "INSERT INTO research_tasks_cache"
                " (request_id, status, content, error, ts) VALUES (?,?,?,?,?)"
                " ON CONFLICT(request_id) DO UPDATE SET"
                " status=excluded.status, content=excluded.content,"
                " error=excluded.error, ts=excluded.ts",
                [(rid, str(item.get("status") or ""),
                  str(item.get("content") or ""), str(item.get("error") or ""),
                  float(item.get("ts") or 0))
                 for rid, item in items.items()],
            )
            conn.commit()

    def load_tasks_cache(self) -> dict[str, dict]:
        """读取全部落盘终态摘要：{request_id: {"status","content","error","ts"}}。"""
        rows = self._get_conn().execute(
            "SELECT request_id, status, content, error, ts"
            " FROM research_tasks_cache").fetchall()
        out: dict[str, dict] = {}
        for row in rows:
            out[row["request_id"]] = {
                "status": row["status"],
                "content": row["content"],
                "error": row["error"],
                "ts": row["ts"],
            }
        return out

    def clear_tasks_cache(self) -> None:
        with self._write_lock:
            conn = self._get_conn()
            conn.execute("DELETE FROM research_tasks_cache")
            conn.commit()

    # ── 旧 JSON 兼容迁移 ────────────────────────────────────────
    def _migrate_legacy_json(self) -> None:
        """把旧 research_keys.json / research_tasks_cache.json 导入 SQLite。

        幂等：导入用 upsert，重复执行不产生重复数据。导入后旧文件改名
        ``<name>.migrated-<ts>`` 保留备份（不删除）。文件损坏/格式异常时
        跳过并记日志，不阻断启动。
        """
        ts = time.strftime("%Y%m%d-%H%M%S")
        try:
            if _LEGACY_KEYS_PATH.exists():
                data = json.loads(_LEGACY_KEYS_PATH.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    n = 0
                    for rid, v in data.items():
                        if isinstance(v, dict) and "masked" in v:
                            self.save_research_key(str(rid), str(v["masked"]),
                                                   v.get("params") or {})
                        else:
                            # 旧格式：request_id → masked 纯字符串
                            self.save_research_key(str(rid), str(v))
                        n += 1
                    if n:
                        _log.info("research_keys.json 导入 SQLite %d 条", n)
                _LEGACY_KEYS_PATH.rename(
                    _LEGACY_KEYS_PATH.with_name(
                        f"research_keys.json.migrated-{ts}"))
        except Exception as e:  # noqa: BLE001
            _log.warning("research_keys.json 迁移失败（跳过）: %s", str(e)[:200])
        try:
            if _LEGACY_TASKS_PATH.exists():
                data = json.loads(_LEGACY_TASKS_PATH.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    items: dict[str, dict] = {}
                    for rid, item in data.items():
                        if not isinstance(item, dict):
                            continue
                        # 只导入终态任务（旧落盘本就只含终态；防御非终态残留）
                        if str(item.get("status") or "") not in _TERMINAL_STATUSES:
                            continue
                        items[str(rid)] = {
                            "status": str(item.get("status") or ""),
                            "content": item.get("content"),
                            "error": item.get("error") or "",
                            "ts": float(item.get("ts") or 0),
                        }
                    if items:
                        self.save_tasks_cache(items)
                        _log.info("research_tasks_cache.json 导入 SQLite %d 条", len(items))
                _LEGACY_TASKS_PATH.rename(
                    _LEGACY_TASKS_PATH.with_name(
                        f"research_tasks_cache.json.migrated-{ts}"))
        except Exception as e:  # noqa: BLE001
            _log.warning("research_tasks_cache.json 迁移失败（跳过）: %s", str(e)[:200])


def _loads_params(raw: str | None) -> dict:
    """解析 research_keys.params 列（JSON 串 → dict，损坏回退空 dict）。"""
    try:
        p = json.loads(raw or "{}")
    except Exception:  # noqa: BLE001
        return {}
    return p if isinstance(p, dict) else {}
