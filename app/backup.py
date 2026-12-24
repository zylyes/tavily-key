"""data/ 目录备份与恢复。

运行时数据统一集中到 runtime_dir()/data（v0.3.0 起，见 app/paths.py），
备份 = 把关键文件打包为 zip。备份集：
  - config.json                  （配置）
  - tavily_keys.db               （Key 池与请求日志；WAL 模式下通过 SQLite Online Backup API
                                    生成一致性快照，不再单独打包 -wal；research 任务映射与看板缓存
                                    已并入此库，见 research_store.py）
  - research_keys.json           （旧版 research 任务 → key 映射；0.15 起已迁 SQLite，条目仅兼容旧数据/旧备份）
  - research_tasks_cache.json    （旧版 research 任务看板终态缓存；同上已迁 SQLite）

注意：
  - .tavily-secret.key（Fernet 加密密钥）默认不打包：拿到备份即拿到全部明文 API Key，
    故从备份白名单排除；用户如需迁移密钥，请自行导出该文件。
  - 不备份 *-shm（sqlite WAL 的共享内存索引，可由 db 快照重建，恢复时删除旧的）。
  - 不备份 tavily_keys.db-wal（快照已包含完整数据，不再单独打包；旧备份含 -wal 时恢复仍兼容）。
  - 不备份 *.log（可再生）。
  - 恢复前把现有同名文件改名为 <name>.pre-restore-<ts>，绝不静默覆盖丢数据。
  - 恢复采用 staging 隔离：先把 payload 写入 data/.restore-staging-*，校验 zip 条目、
    配置 JSON 与 SQLite PRAGMA integrity_check + 项目 schema，再原子发布；发布失败自动回滚。
  - 只解压备份集白名单内的条目，防路径穿越 / zip 炸弹。
  - 恢复提供持久化 manifest/journal：发布前记录 staging、原文件备份和待发布文件；
    进程崩溃后下次调用可检测并自动回滚或完成。
  - 跨进程保护：backup_to/restore_from 通过原子文件锁互斥；恢复期间写入跨进程 maintenance marker，
    其他进程/线程的 writer 通过 is_cross_process_maintenance / check_not_in_maintenance 检测并拒绝。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from logging_setup import get_logger
from paths import runtime_dir

_log = get_logger("backup")

# 备份集（zip 内条目名 = data/ 下文件名）。
# 注意：.tavily-secret.key（Fernet 加密密钥）刻意不在白名单内——备份含密钥即等于
# 泄露全部明文 API Key，故默认排除；用户如需迁移密钥请自行导出该文件。
_BACKUP_FILES = (
    "config.json",
    "tavily_keys.db",
    "tavily_keys.db-wal",
    # 0.15 起 research 任务映射/看板缓存已并入 tavily_keys.db（research_store.py），
    # 以下两条仅兼容旧数据/旧备份，文件不存在时自动跳过。
    "research_keys.json",
    "research_tasks_cache.json",
)
# 恢复时必需的文件（缺任一视为备份不完整，直接拒绝）。
_REQUIRED = {"config.json", "tavily_keys.db"}

# 持久化 manifest 文件名（data/ 下，绝不备份/恢复，不含密钥内容）
_MANIFEST_NAME = ".restore-manifest.json"
# 跨进程锁与维护标记（绝不含密钥内容，仅 owner token/pid/ts）
_RESTORE_LOCK_NAME = ".restore-lock"
_RESTORE_MAINTENANCE_NAME = ".restore-maintenance.json"
_RESTORE_LOCK_STALE_THRESHOLD = 300.0
_RESTORE_MAINTENANCE_STALE_THRESHOLD = 600.0

# ZIP 安全约束（沿用并加强）
_MAX_ENTRY_SIZE = 200 * 1024 * 1024
_MAX_TOTAL_UNCOMPRESSED_SIZE = 256 * 1024 * 1024
_MAX_ZIP_ENTRIES = 100
_MAX_RESEARCH_JSON_SIZE = 5 * 1024 * 1024

# 项目 schema 校验：至少要求以下表及关键列（基于 app/key_pool.py 与 research_store.py）
_REQUIRED_SCHEMA: dict[str, set[str]] = {
    "api_keys": {
        "key",
        "masked",
        "is_active",
        "is_exhausted",
        "request_count",
        "error_count",
        "credits_used",
        "credits_limit",
        "last_used_at",
        "added_at",
        "last_error",
        "plan",
        "plan_usage",
        "plan_limit",
        "research_usage",
        "usage_synced_at",
        "rate_limited_until",
        "rate_hit_count",
        "alias",
        "group_name",
    },
    "request_log": {
        "id",
        "key_masked",
        "endpoint",
        "credits_consumed",
        "success",
        "error_msg",
        "latency_ms",
        "request_id",
        "usage_source",
        "is_client_error",
        "source",
        "project_id",
        "created_at",
    },
    "research_keys": {
        "request_id",
        "masked",
        "params",
        "created_at",
    },
    "research_tasks_cache": {
        "request_id",
        "status",
        "content",
        "error",
        "ts",
    },
}


def _snapshot_sqlite(src: Path, dst: Path) -> None:
    """使用 SQLite Online Backup API 把 src 快照到 dst（一致性快照）。

    src 以只读 URI 打开，避免阻塞写入者；dst 使用 DELETE 日志模式，产出
    自包含文件（不依赖 -wal/-shm）。失败抛 sqlite3.Error。
    """
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5.0)
        src_conn.execute("PRAGMA busy_timeout=5000")
        dst_conn = sqlite3.connect(str(dst), timeout=5.0)
        try:
            dst_conn.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.Error:
            pass
        dst_conn.execute("PRAGMA busy_timeout=5000")
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass


# ── 跨进程锁 / 维护标记 helpers ──────────────────────────────────────

def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil  # type: ignore

        return psutil.pid_exists(pid)  # type: ignore[no-redef]
    except ImportError:
        pass
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            err = ctypes.windll.kernel32.GetLastError()
            if err == 5:  # ACCESS_DENIED -> 进程存在但无权限
                return True
            if err == 87:  # ERROR_INVALID_PARAMETER -> 无效 PID
                return False
            return False
        except Exception:
            pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as e:
        if getattr(e, "winerror", None) == 87:
            return False
        return getattr(e, "errno", None) != 22
    else:
        return True


def _restore_lock_path(data_dir: Path | None = None) -> Path:
    d = data_dir or runtime_dir()
    return d / _RESTORE_LOCK_NAME


def _maintenance_marker_path(data_dir: Path | None = None) -> Path:
    d = data_dir or runtime_dir()
    return d / _RESTORE_MAINTENANCE_NAME


def _read_lock_info(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8")
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except Exception:
        return None
    return None


def _is_stale_marker(path: Path, threshold: float = 300.0) -> bool:
    try:
        st = path.stat()
        age = time.time() - st.st_mtime
        if age < threshold:
            return False
        info = _read_lock_info(path)
        if info is None:
            return age > threshold * 2
        pid = info.get("pid")
        ts = info.get("ts")
        if ts is not None:
            try:
                if (time.time() - float(ts)) < threshold:
                    return False
            except Exception:
                pass
        if pid is not None:
            try:
                return not _is_pid_alive(int(pid))
            except Exception:
                return age > threshold * 2
        return age > threshold * 2
    except OSError:
        return False
    except Exception:
        return False


def acquire_restore_lock(data_dir: Path | None = None, timeout: float = 0.0, owner_token: str | None = None) -> str:
    """原子获取跨进程 restore/backup 互斥锁（O_EXCL），返回 owner token。

    仅含 token/pid/ts，不含密钥内容。超时返回 RuntimeError。
    """
    d = data_dir or runtime_dir()
    lock_path = _restore_lock_path(d)
    d.mkdir(parents=True, exist_ok=True)
    token = owner_token or uuid.uuid4().hex
    info = {"owner": token, "pid": os.getpid(), "ts": time.time()}
    start = time.monotonic()
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, json.dumps(info, ensure_ascii=False).encode("utf-8"))
                try:
                    os.fsync(fd)
                except OSError:
                    # fsync 失败视为硬失败：删除已创建的锁并抛出
                    try:
                        os.close(fd)
                    except Exception:
                        pass
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
            finally:
                try:
                    os.close(fd)
                except Exception:
                    pass
            try:
                if os.name != "nt":
                    dir_fd = os.open(str(d), os.O_DIRECTORY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
            except OSError:
                # 目录 fsync 失败也视为硬失败
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return token
        except FileExistsError:
            if _is_stale_marker(lock_path, _RESTORE_LOCK_STALE_THRESHOLD):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.monotonic() - start >= timeout:
                raise RuntimeError("another backup/restore is already in progress") from None
            time.sleep(0.05)
            continue
        except OSError as e:
            # 包括 fsync 失败的重抛
            if "already in progress" in str(e):
                raise
            if _is_stale_marker(lock_path, _RESTORE_LOCK_STALE_THRESHOLD):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.monotonic() - start >= timeout:
                raise RuntimeError(f"failed to acquire restore lock: {e}") from e
            time.sleep(0.05)
            continue


def release_restore_lock(owner_token: str, data_dir: Path | None = None) -> None:
    d = data_dir or runtime_dir()
    lock_path = _restore_lock_path(d)
    try:
        if not lock_path.exists():
            return
        info = _read_lock_info(lock_path)
        if info is not None:
            owner = info.get("owner")
            if owner is not None and owner != owner_token:
                if not _is_stale_marker(lock_path, _RESTORE_LOCK_STALE_THRESHOLD):
                    return
        lock_path.unlink(missing_ok=True)
        try:
            if os.name != "nt":
                dir_fd = os.open(str(d), os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        except OSError:
            pass
    except OSError:
        pass


def is_restore_locked(data_dir: Path | None = None) -> bool:
    p = _restore_lock_path(data_dir or runtime_dir())
    if not p.exists():
        return False
    if _is_stale_marker(p, _RESTORE_LOCK_STALE_THRESHOLD):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def enter_cross_process_maintenance(data_dir: Path | None = None, owner_token: str | None = None) -> str:
    d = data_dir or runtime_dir()
    marker = _maintenance_marker_path(d)
    d.mkdir(parents=True, exist_ok=True)
    token = owner_token or uuid.uuid4().hex
    info = {"owner": token, "pid": os.getpid(), "ts": time.time()}
    start = time.monotonic()
    timeout = 0.0
    while True:
        try:
            fd = os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, json.dumps(info, ensure_ascii=False).encode("utf-8"))
                try:
                    os.fsync(fd)
                except OSError:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
                    try:
                        marker.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
            finally:
                try:
                    os.close(fd)
                except Exception:
                    pass
            try:
                if os.name != "nt":
                    dir_fd = os.open(str(d), os.O_DIRECTORY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
            except OSError:
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return token
        except FileExistsError:
            if _is_stale_marker(marker, _RESTORE_MAINTENANCE_STALE_THRESHOLD):
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.monotonic() - start >= timeout:
                raise RuntimeError("maintenance already in progress") from None
            time.sleep(0.05)
            continue
        except OSError as e:
            if "already in progress" in str(e):
                raise
            if _is_stale_marker(marker, _RESTORE_MAINTENANCE_STALE_THRESHOLD):
                try:
                    marker.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            if time.monotonic() - start >= timeout:
                raise RuntimeError(f"failed to enter maintenance: {e}") from e
            time.sleep(0.05)
            continue


def exit_cross_process_maintenance(owner_token: str, data_dir: Path | None = None) -> None:
    d = data_dir or runtime_dir()
    marker = _maintenance_marker_path(d)
    try:
        if not marker.exists():
            return
        info = _read_lock_info(marker)
        if info is not None:
            owner = info.get("owner")
            if owner is not None and owner != owner_token:
                if not _is_stale_marker(marker, _RESTORE_MAINTENANCE_STALE_THRESHOLD):
                    return
        marker.unlink(missing_ok=True)
        try:
            if os.name != "nt":
                dir_fd = os.open(str(d), os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        except OSError:
            pass
    except OSError:
        pass


def is_cross_process_maintenance(data_dir: Path | None = None) -> bool:
    p = _maintenance_marker_path(data_dir or runtime_dir())
    if not p.exists():
        return False
    if _is_stale_marker(p, _RESTORE_MAINTENANCE_STALE_THRESHOLD):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    return True


def is_restore_in_progress(data_dir: Path | None = None) -> bool:
    return is_restore_locked(data_dir) or is_cross_process_maintenance(data_dir)


def check_not_in_maintenance(data_dir: Path | None = None) -> None:
    if is_cross_process_maintenance(data_dir):
        raise RuntimeError("service unavailable: maintenance in progress")
    if is_restore_locked(data_dir):
        raise RuntimeError("service unavailable: restore in progress")


def _manifest_path(data_dir: Path | None = None) -> Path:
    d = data_dir or runtime_dir()
    return d / _MANIFEST_NAME


def _write_manifest(data_dir: Path, manifest: dict) -> None:
    """原子写入 manifest（绝不含密钥内容，仅文件名/时间戳）。fsync 失败视为硬失败。"""
    path = _manifest_path(data_dir)
    safe = {
        k: v
        for k, v in manifest.items()
        if k in ("version", "ts", "staging", "to_publish", "files", "backed_up", "stale_backups", "published")
    }
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{int(time.time()*1000)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(safe, ensure_ascii=False, indent=2), encoding="utf-8")
    # 文件 fsync（硬失败）
    with open(tmp, "r+b") as f:
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    if os.name != "nt":
        dir_fd = os.open(str(path.parent), os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _read_manifest(data_dir: Path) -> dict | None:
    path = _manifest_path(data_dir)
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig")
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return None
        return obj
    except Exception as e:  # noqa: BLE001
        _log.warning("manifest 读取失败: %s", e)
        return None


def _clear_manifest(data_dir: Path) -> None:
    path = _manifest_path(data_dir)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    # 清理遗留 tmp
    try:
        for p in data_dir.glob(f"{_MANIFEST_NAME}.tmp.*"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception:
        pass


def _ensure_research_schema(db_path: Path) -> None:
    """为旧版备份缺失 research 表/列时做 staging schema migration，保留 research 数据。"""
    try:
        from research_store import ensure_research_schema

        ensure_research_schema(db_path)
        return
    except Exception:
        pass
    # 回退：直接建表+补列（避免循环依赖时失败）
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.execute("PRAGMA busy_timeout=3000")
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cur.fetchall()}
        if "research_keys" not in tables:
            conn.execute(
                """
                CREATE TABLE research_keys (
                    request_id TEXT PRIMARY KEY,
                    masked TEXT NOT NULL,
                    params TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                )
                """
            )
        else:
            cur = conn.execute("PRAGMA table_info(research_keys)")
            cols = {row[1] for row in cur.fetchall()}
            missing = _REQUIRED_SCHEMA["research_keys"] - cols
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
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cur.fetchall()}
        if "research_tasks_cache" not in tables:
            conn.execute(
                """
                CREATE TABLE research_tasks_cache (
                    request_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    ts REAL NOT NULL
                )
                """
            )
        else:
            cur = conn.execute("PRAGMA table_info(research_tasks_cache)")
            cols = {row[1] for row in cur.fetchall()}
            missing = _REQUIRED_SCHEMA["research_tasks_cache"] - cols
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
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _validate_schema(db_path: Path) -> None:
    """校验项目 schema：必需表及关键列。

    失败抛 ValueError，消息含缺失表/列，避免其他应用 DB 或空库覆盖生产库。
    """
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=3000")
        # 检查必需表
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cur.fetchall()}
        for tbl in _REQUIRED_SCHEMA:
            if tbl not in tables:
                raise ValueError(f"schema 校验失败: 缺少必需表 {tbl}")
        # 检查关键列
        for tbl, required_cols in _REQUIRED_SCHEMA.items():
            cur = conn.execute(f"PRAGMA table_info({tbl})")
            cols = {row[1] for row in cur.fetchall()}
            missing = required_cols - cols
            if missing:
                raise ValueError(f"schema 校验失败: 表 {tbl} 缺少列 {', '.join(sorted(missing))}")
    except sqlite3.DatabaseError as e:
        raise ValueError(f"schema 校验失败: {e}") from e
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _handle_old_wal(staging_dir: Path, payload: dict[str, bytes]) -> None:
    """处理旧备份中的 tavily_keys.db-wal：与主库一起做 Online Backup 转为规范化快照。

    - 将 DB+WAL 在 staging 中作为一个数据库打开，通过 Online Backup 生成独立快照
    - 最终只发布规范化的 tavily_keys.db，不发布原始 WAL
    - 若 WAL 损坏/不匹配，明确拒绝（ValueError 含 WAL 关键字）
    - 成功后从 payload 移除 wal 条目，staging 中的 wal/shm 被清理
    """
    wal_name = "tavily_keys.db-wal"
    if wal_name not in payload:
        return
    db_path = staging_dir / "tavily_keys.db"
    wal_path = staging_dir / wal_name
    if not wal_path.exists():
        payload.pop(wal_name, None)
        return
    # 若 DB 文件不存在（理论不会，_REQUIRED 保证），直接移除 wal
    if not db_path.exists():
        try:
            wal_path.unlink(missing_ok=True)
        except OSError:
            pass
        payload.pop(wal_name, None)
        return
    # WAL 头校验：空 WAL 可忽略，否则必须具备有效 WAL 魔数
    try:
        sz = wal_path.stat().st_size
        if sz == 0:
            try:
                wal_path.unlink(missing_ok=True)
            except OSError:
                pass
            payload.pop(wal_name, None)
            return
        if sz < 32:
            raise ValueError(f"WAL 文件过小（{sz} 字节），疑似损坏")
        hdr = wal_path.read_bytes()[:32]
        magic = int.from_bytes(hdr[0:4], "big")
        if magic not in (0x377F0682, 0x377F0683):
            raise ValueError(f"WAL 头魔数无效: {hdr[0:4].hex()}")
    except OSError as e:
        raise ValueError(f"WAL 读取失败: {e}") from e
    except ValueError:
        raise
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"WAL 校验失败: {e}") from e

    # 预检：尝试以 WAL 方式打开并做 integrity_check，提前暴露 WAL 与 DB 不匹配
    pre_conn: sqlite3.Connection | None = None
    try:
        pre_conn = sqlite3.connect(str(db_path), timeout=5.0)
        pre_conn.execute("PRAGMA busy_timeout=3000")
        cur = pre_conn.execute("PRAGMA integrity_check")
        row = cur.fetchone()
        if row is None or row[0] != "ok":
            detail = row[0] if row and row[0] else "unknown"
            raise ValueError(f"WAL 与主库联合校验失败: {detail}")
    except sqlite3.DatabaseError as e:
        raise ValueError(f"旧备份 WAL 损坏或与数据库不匹配: {e}") from e
    finally:
        if pre_conn is not None:
            try:
                pre_conn.close()
            except Exception:
                pass

    tmp_path = staging_dir / ".wal-normalized.tmp.db"
    # 清理旧 tmp
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        _snapshot_sqlite(db_path, tmp_path)
        # 校验快照 header 与 integrity
        if tmp_path.stat().st_size < 16:
            raise ValueError("WAL 合并后文件过小")
        header = tmp_path.read_bytes()[:16]
        if not header.startswith(b"SQLite format 3"):
            raise ValueError("WAL 合并后文件不是有效 SQLite")
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(tmp_path), timeout=5.0)
            conn.execute("PRAGMA busy_timeout=3000")
            cur = conn.execute("PRAGMA integrity_check")
            row = cur.fetchone()
            if row is None or row[0] != "ok":
                detail = row[0] if row and row[0] else "unknown"
                raise ValueError(f"WAL 合并后完整性校验失败: {detail}")
        except sqlite3.DatabaseError as e:
            raise ValueError(f"WAL 合并后完整性校验失败: {e}") from e
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        # schema 校验（包含 research 表，旧 WAL 合并后也需通过）
        # 先迁移 research 缺失表再校验，避免旧备份因缺少 research 表被误判
        try:
            _ensure_research_schema(tmp_path)
        except Exception:
            pass
        _validate_schema(tmp_path)
        # 替换原 db
        try:
            tmp_path.replace(db_path)
        except OSError:
            shutil.copy2(tmp_path, db_path)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        # 清理 wal/shm
        try:
            wal_path.unlink(missing_ok=True)
        except OSError:
            pass
        shm_path = staging_dir / "tavily_keys.db-shm"
        if shm_path.exists():
            try:
                shm_path.unlink(missing_ok=True)
            except OSError:
                pass
        payload.pop(wal_name, None)
        _log.info("旧备份 WAL 已合并为规范化快照")
    except Exception as e:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(e, ValueError):
            msg = str(e)
            if "WAL" in msg or "wal" in msg.lower():
                raise
            raise ValueError(f"旧备份 WAL 损坏或与数据库不匹配: {e}") from e
        raise ValueError(f"旧备份 WAL 损坏或与数据库不匹配: {e}") from e


def recover_pending_restore(data_dir: Path | None = None) -> bool:
    """检测并恢复未完成的 restore（进程崩溃后下次调用）。

    发布前已持久化 manifest：staging、原文件备份和待发布文件。
    本函数在启动时或下次 restore 前调用，可自动回滚或完成。
    manifest 本身不含密钥内容。

    返回 True 表示执行过恢复（manifest 存在），False 表示无待恢复。
    manifest 损坏时不静默删除，进入维护状态并保留文件，抛 RuntimeError。
    """
    d = data_dir or runtime_dir()
    mpath = _manifest_path(d)
    if not mpath.exists():
        return False
    manifest = _read_manifest(d)
    if manifest is None:
        # manifest 损坏：不静默删除，进入维护状态
        _log.error("manifest 损坏，已进入维护状态，需人工介入: %s", mpath)
        try:
            enter_cross_process_maintenance(d)
        except Exception:
            pass
        raise RuntimeError("restore manifest corrupted, maintenance required")
    ts = str(manifest.get("ts") or "")
    staging_name = str(manifest.get("staging") or "")
    to_publish = manifest.get("to_publish") or manifest.get("files") or []
    backed_up = manifest.get("backed_up") or []
    stale_backups = manifest.get("stale_backups") or []
    published = manifest.get("published") or []
    if not isinstance(to_publish, list):
        to_publish = []
    if not isinstance(published, list):
        published = []
    if not isinstance(backed_up, list):
        backed_up = []
    if not isinstance(stale_backups, list):
        stale_backups = []
    staging_dir = d / staging_name if staging_name else None

    # 判断是否已完成：published 集合等于 to_publish 且所有目标文件存在
    all_done = (
        bool(to_publish)
        and set(published) == set(to_publish)
        and len(published) == len(to_publish)
        and all((d / str(n)).exists() for n in to_publish)
    )
    if all_done:
        if staging_dir and staging_dir.exists():
            try:
                shutil.rmtree(staging_dir, ignore_errors=True)
            except Exception:
                pass
        # 清理其他遗留 staging
        try:
            for p in d.glob(".restore-staging-*"):
                if p.is_dir():
                    try:
                        shutil.rmtree(p, ignore_errors=True)
                    except Exception:
                        pass
        except Exception:
            pass
        _clear_manifest(d)
        # 成功完成，清理维护标记（若存在）
        try:
            mp = _maintenance_marker_path(d)
            if mp.exists():
                # 仅当我们能判定为本次恢复的维护标记时清理；否则保留
                # 此处尝试无条件清理（若标记为本次恢复遗留）
                info = _read_lock_info(mp)
                # 若标记的 ts 与 manifest ts 相近，认为是同次恢复的维护
                # 简化：直接尝试清理，若 owner 匹配则删，否则若 stale 亦删
                if info is None:
                    mp.unlink(missing_ok=True)
                else:
                    # 若维护标记存在且非 stale，说明可能为当前恢复的标记，清理
                    # 保守：仅当标记时间与 manifest 的 ts 相关时清理；否则保留人工维护状态
                    # 此处为简化， recover 完成态直接清理维护标记
                    try:
                        mp.unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception:
            pass
        _log.info("检测到已完成的恢复 manifest，已清理: %s", ts)
        return True

    _log.warning("检测到未完成的恢复 %s，执行回滚 (published %d/%d)", ts, len(published), len(to_publish))
    # 构建 backup 映射
    backup_map: dict[str, str] = {}
    for item in backed_up:
        try:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                cur, bak = str(item[0]), str(item[1])
                backup_map[cur] = bak
        except Exception:
            continue
    rollback_ok = True
    # 回滚已发布（逆序）
    for name in reversed(published):
        cur_path = d / str(name)
        bak_name = backup_map.get(str(name))
        bak_path = d / bak_name if bak_name else None
        try:
            if cur_path.exists():
                if bak_path and bak_path.exists():
                    cur_path.unlink(missing_ok=True)
                else:
                    cur_path.unlink(missing_ok=True)
                    continue
        except OSError:
            rollback_ok = False
        if bak_path and bak_path.exists():
            try:
                try:
                    bak_path.replace(cur_path)
                except OSError:
                    shutil.copy2(bak_path, cur_path)
                    try:
                        bak_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            except OSError as e:  # noqa: BLE001
                _log.warning("回滚 %s 失败: %s", name, e)
                rollback_ok = False

    # 回滚已备份但未发布的（原文件已被移走但新文件未发布）
    for item in backed_up:
        try:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            cur_name, bak_name = str(item[0]), str(item[1])
            if cur_name in published:
                continue
            cur_path = d / cur_name
            bak_path = d / bak_name
            if not cur_path.exists() and bak_path.exists():
                try:
                    try:
                        bak_path.replace(cur_path)
                    except OSError:
                        shutil.copy2(bak_path, cur_path)
                        bak_path.unlink(missing_ok=True)
                except OSError as e:  # noqa: BLE001
                    _log.warning("回滚(未发布) %s 失败: %s", cur_name, e)
                    rollback_ok = False
        except Exception:
            continue

    # 回滚 stale（旧 WAL/SHM）
    for item in stale_backups:
        try:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            cur_name, bak_name = str(item[0]), str(item[1])
            cur_path = d / cur_name
            bak_path = d / bak_name
            if not cur_path.exists() and bak_path.exists():
                try:
                    try:
                        bak_path.replace(cur_path)
                    except OSError:
                        shutil.copy2(bak_path, cur_path)
                        bak_path.unlink(missing_ok=True)
                except OSError as e:  # noqa: BLE001
                    _log.warning("回滚 stale %s 失败: %s", cur_name, e)
                    rollback_ok = False
        except Exception:
            continue

    if not rollback_ok:
        _log.error("回滚未完全成功，保留 manifest 和 staging 以供下次重试: %s", ts)
        try:
            enter_cross_process_maintenance(d)
        except Exception:
            pass
        return True

    if staging_dir and staging_dir.exists():
        try:
            shutil.rmtree(staging_dir, ignore_errors=True)
        except Exception:
            pass
    try:
        for p in d.glob(".restore-staging-*"):
            if p.is_dir():
                try:
                    shutil.rmtree(p, ignore_errors=True)
                except Exception:
                    pass
    except Exception:
        pass
    _clear_manifest(d)
    # 回滚成功，清理维护标记
    try:
        mp = _maintenance_marker_path(d)
        if mp.exists():
            # 若维护标记为本次恢复创建，则清理
            mp.unlink(missing_ok=True)
    except Exception:
        pass
    _log.info("未完成的恢复已回滚: %s", ts)
    return True


def backup_to(target: str | Path | None = None) -> Path:
    """把 data/ 关键文件打包为 zip，返回生成的 zip 路径。

    - target 为空：写入系统临时目录（tavily-backup-<时间戳>.zip）。
    - target 以 .zip 结尾：直接写入该文件。
    - target 是目录：生成 <target>/tavily-backup-<时间戳>.zip。

    一致性：tavily_keys.db 使用 SQLite Online Backup API 生成一致性快照，
    不再直接拷贝活动 db 与 -wal（避免 DB/WAL 混合的半成品快照）。

    失败即抛异常、不产出 zip：
    - 必需文件（config.json / tavily_keys.db）缺失 → FileNotFoundError，
      避免生成无法恢复的残缺备份；
    - 生成后校验（zip 可正常打开、含全部必需条目且条目完整）失败 →
      ValueError，并删除残留 zip。

    异常与日志只含文件名/数量/路径，不包含任何文件内容（密钥等机密）。
    跨进程互斥：与 restore_from 互斥，恢复维护期间拒绝备份。
    """
    data_dir = runtime_dir()
    lock_token = acquire_restore_lock(data_dir, timeout=0.0)
    try:
        if is_cross_process_maintenance(data_dir):
            raise RuntimeError("service unavailable: maintenance in progress")
        # 写入前校验：必需文件缺失时直接失败，不生成残缺备份
        missing = _REQUIRED - {n for n in _REQUIRED if (data_dir / n).is_file()}
        if missing:
            raise FileNotFoundError(
                f"备份数据不完整，缺少必需文件: {', '.join(sorted(missing))}"
            )
        if target is None:
            import tempfile as _tf

            dest = Path(_tf.gettempdir()) / time.strftime("tavily-backup-%Y%m%d-%H%M%S.zip")
        else:
            p = Path(target)
            if p.suffix.lower() == ".zip":
                dest = p
            else:
                p.mkdir(parents=True, exist_ok=True)
                dest = p / time.strftime("tavily-backup-%Y%m%d-%H%M%S.zip")
        dest.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
                for name in _BACKUP_FILES:
                    if name in ("tavily_keys.db-wal", "tavily_keys.db-shm"):
                        # WAL/SHM 不再单独打包，快照已自包含
                        continue
                    if name == "tavily_keys.db":
                        src = data_dir / name
                        tmp_fd, tmp_name = tempfile.mkstemp(suffix=".db")
                        os.close(tmp_fd)
                        tmp_path = Path(tmp_name)
                        try:
                            _snapshot_sqlite(src, tmp_path)
                            zf.write(tmp_path, arcname=name)
                            written += 1
                        finally:
                            try:
                                tmp_path.unlink(missing_ok=True)
                            except OSError:
                                pass
                            for ext in ("-wal", "-shm"):
                                pp = Path(str(tmp_path) + ext)
                                try:
                                    if pp.exists():
                                        pp.unlink(missing_ok=True)
                                except OSError:
                                    pass
                    else:
                        src = data_dir / name
                        if src.exists() and src.is_file():
                            # 限制旧 JSON 大小，避免打包过大文件
                            try:
                                if src.stat().st_size > _MAX_RESEARCH_JSON_SIZE:
                                    _log.warning("跳过过大文件 %s", name)
                                    continue
                            except OSError:
                                pass
                            zf.write(src, arcname=name)
                            written += 1
        except Exception:
            try:
                if dest.exists():
                    dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        if written == 0:
            _log.warning("备份为空：data/ 下无任何备份集文件（%s）", data_dir)
        # 生成后校验：zip 可正常打开、含全部必需条目且条目完整（CRC 校验），
        # 防止写入中断/磁盘问题留下坏备份；失败时删除残留 zip 并抛异常。
        try:
            with zipfile.ZipFile(dest) as zf:
                names = set(zf.namelist())
                missing2 = _REQUIRED - names
                if missing2:
                    raise ValueError(
                        f"备份文件生成后校验失败，缺少必需条目: {', '.join(sorted(missing2))}"
                    )
                bad = zf.testzip()
                if bad is not None:
                    raise ValueError(f"备份文件生成后校验失败，条目损坏: {bad}")
        except ValueError:
            try:
                dest.unlink()
            except OSError:
                pass
            raise
        except Exception as e:  # noqa: BLE001 —— zip 打不开 / 读取异常
            try:
                dest.unlink()
            except OSError:
                pass
            raise ValueError(f"备份文件生成后校验失败: {e}") from e
        _log.info("备份完成: %s（%d 个文件）", dest, written)
        return dest
    finally:
        try:
            release_restore_lock(lock_token, data_dir)
        except Exception:
            pass


def last_backup_time(backup_dir: Path | None = None) -> float:
    """data/backups/ 下最新备份 zip 的 mtime；目录不存在或无备份返回 0。"""
    d = backup_dir or (runtime_dir() / "backups")
    if not d.is_dir():
        return 0.0
    zips = [p for p in d.iterdir() if p.suffix.lower() == ".zip"]
    if not zips:
        return 0.0
    return max(p.stat().st_mtime for p in zips)


def prune_backups(keep: int, backup_dir: Path | None = None) -> int:
    """删除超出保留份数的旧备份，返回删除数量。keep <= 0 表示不清理。"""
    d = backup_dir or (runtime_dir() / "backups")
    if keep <= 0 or not d.is_dir():
        return 0
    zips = sorted(
        (p for p in d.iterdir() if p.suffix.lower() == ".zip"),
        key=lambda p: p.stat().st_mtime,
    )
    removed = 0
    for p in zips[:-keep]:
        try:
            p.unlink()
            removed += 1
        except OSError:  # noqa: BLE001
            pass
    if removed:
        _log.info("自动备份清理旧备份 %d 份（保留 %d 份）", removed, keep)
    return removed


def auto_backup(
    enabled: bool | None = None,
    interval_days: int | None = None,
    keep: int | None = None,
    backup_dir: Path | None = None,
) -> Path | None:
    """定时自动备份：开启且距上次备份 >= interval_days 时备份到 data/backups/
    并清理旧备份，返回新 zip 路径；未开启/未到间隔返回 None。

    - enabled/interval_days/keep 缺省读 config.json（auto_backup_enabled /
      auto_backup_interval_days / auto_backup_keep）。
    - 失败（备份不完整/磁盘错误）抛异常，由调用方记录日志，不影响服务运行。
    """
    from settings import get_settings

    cfg = get_settings()
    if enabled is None:
        enabled = bool(cfg.get("auto_backup_enabled", False))
    if not enabled:
        return None
    interval_days = int(interval_days if interval_days is not None else cfg.get("auto_backup_interval_days", 1))
    keep = int(keep if keep is not None else cfg.get("auto_backup_keep", 7))
    d = backup_dir or (runtime_dir() / "backups")
    if time.time() - last_backup_time(d) < max(interval_days, 1) * 86400:
        return None
    d.mkdir(parents=True, exist_ok=True)
    dest = backup_to(d)
    prune_backups(keep, d)
    return dest


def restore_from(zip_path: str | Path) -> int:
    """从备份 zip 恢复 data/ 文件，返回恢复的文件数。

    安全与一致性：
    - 校验 zip 含必需文件（config.json / tavily_keys.db），缺任一直接拒绝
      （避免半成品备份破坏现有数据）。
    - 只解压白名单条目，防路径穿越 / 恶意条目；.tavily-secret.key 不在白名单内，
      旧备份中的该条目也不会被解压写回（防密钥经恢复流程被覆写）。
    - 先把 payload 写入 data/.restore-staging-* 隔离目录，校验 zip 条目 CRC、
      配置 JSON 合法性与 SQLite PRAGMA integrity_check + schema，再原子发布。
    - 旧备份若含 tavily_keys.db-wal：在 staging 中将 DB+WAL 作为一个数据库打开
      并通过 Online Backup 转为独立快照，最终只发布规范化的 tavily_keys.db；
      若 WAL 损坏/不匹配则明确拒绝，不发布原始 WAL。
    - 发布前把现有同名文件改名为 <name>.pre-restore-<ts>，保留恢复前副本；
      旧的 -shm/-wal 先备份再清理，发布失败自动回滚到原数据。
    - 持久化 manifest：发布前记录 staging、原文件备份和待发布文件；进程崩溃后
      下次调用 recover_pending_restore() 可检测并自动回滚或完成。manifest 写入
      为硬前置，失败立即中止发布；回滚未完全成功时保留 manifest 和 staging。
    - 清理旧 WAL/SHM 纳入回滚；任意 zip 路径不得写出白名单。
    - 跨进程互斥与维护：获取跨进程锁，发布前进入跨进程维护标记，writer 通过
      is_cross_process_maintenance 拒绝。
    """
    zp = Path(zip_path)
    if not zp.exists():
        raise FileNotFoundError(f"备份文件不存在: {zp}")
    data_dir = runtime_dir()
    # 跨进程互斥锁
    lock_token = acquire_restore_lock(data_dir, timeout=0.0)
    maint_token: str | None = None
    staging_dir: Path | None = None
    # 先处理上次崩溃遗留的 manifest（若存在）
    try:
        recover_pending_restore(data_dir)
    except RuntimeError as e:
        # manifest 损坏等硬错误：中止本次恢复，保留维护状态
        try:
            release_restore_lock(lock_token, data_dir)
        except Exception:
            pass
        raise
    except Exception as e:  # noqa: BLE001
        _log.warning("recover_pending_restore 失败: %s", e)
    ts = time.strftime("%Y%m%d-%H%M%S")
    staging_dir = data_dir / f".restore-staging-{ts}-{os.getpid()}"
    counter = 0
    base_stage = staging_dir
    while staging_dir.exists():
        counter += 1
        staging_dir = Path(str(base_stage) + f"-{counter}")

    # 读取 payload（仅白名单），校验 zip 完整性，并限制总大小/条目数防 zip 炸弹
    payload: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(zp) as zf:
            all_names = zf.namelist()
            if len(all_names) > _MAX_ZIP_ENTRIES:
                raise ValueError(f"备份条目过多: {len(all_names)}")
            names = {n for n in all_names if n in _BACKUP_FILES}
            missing = _REQUIRED - names
            if missing:
                raise ValueError(f"备份文件不完整，缺少必需文件: {', '.join(sorted(missing))}")
            for n in names:
                if "/" in n or "\\" in n or ".." in n:
                    raise ValueError(f"非法备份条目: {n}")
            bad = zf.testzip()
            if bad is not None:
                raise ValueError(f"备份文件损坏，条目校验失败: {bad}")
            total_uncompressed = 0
            for name in sorted(names):
                info = zf.getinfo(name)
                # 限制 entry 数量和总大小（防 zip 炸弹）
                if info.file_size > _MAX_ENTRY_SIZE:
                    raise ValueError(f"备份条目过大: {name}")
                total_uncompressed += info.file_size
                if total_uncompressed > _MAX_TOTAL_UNCOMPRESSED_SIZE:
                    raise ValueError("备份总大小超过限制")
                try:
                    data = zf.read(name)
                except zipfile.BadZipFile as e:
                    raise ValueError(f"备份文件损坏: {name}: {e}") from e
                except RuntimeError as e:
                    raise ValueError(f"备份文件损坏: {name}: {e}") from e
                if len(data) > _MAX_ENTRY_SIZE:
                    raise ValueError(f"备份条目过大: {name}")
                payload[name] = data
            if len(payload) > _MAX_ZIP_ENTRIES:
                raise ValueError(f"备份条目过多: {len(payload)}")
            if sum(len(v) for v in payload.values()) > _MAX_TOTAL_UNCOMPRESSED_SIZE:
                raise ValueError("备份总大小超过限制")
    except Exception:
        try:
            release_restore_lock(lock_token, data_dir)
        except Exception:
            pass
        raise

    backed_up: list[tuple[Path, Path]] = []
    stale_backups: list[tuple[Path, Path]] = []
    published: list[Path] = []
    restored = 0
    manifest: dict = {}
    restore_succeeded = False
    rollback_ok = True
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        for name, content in payload.items():
            staging_file = staging_dir / name
            # 白名单均为 basename，需确保不穿越
            try:
                staging_file.resolve().relative_to(staging_dir.resolve())
            except ValueError as e:
                raise ValueError(f"非法条目路径: {name}") from e
            staging_file.write_bytes(content)

        # 旧 WAL 处理：若 payload 含 wal，在 staging 中合并为快照，只发布规范化 db
        _handle_old_wal(staging_dir, payload)

        if "config.json" in payload:
            cfg_path = staging_dir / "config.json"
            try:
                text = cfg_path.read_text(encoding="utf-8-sig")
                obj = json.loads(text)
                if not isinstance(obj, dict):
                    raise ValueError("config.json 必须为 JSON 对象")
            except json.JSONDecodeError as e:
                raise ValueError(f"配置校验失败，config.json 非法 JSON: {e}") from e
            except ValueError:
                raise
            except Exception as e:
                raise ValueError(f"配置校验失败: {e}") from e
            # 严格复用 settings 校验（mode 枚举、类型等），缺省字段允许
            try:
                from settings import validate_config_payload

                validate_config_payload(obj)
            except ValueError as e:
                raise ValueError(f"配置校验失败，config.json 非法: {e}") from e

        if "tavily_keys.db" in payload:
            db_path = staging_dir / "tavily_keys.db"
            try:
                if db_path.stat().st_size < 16:
                    raise ValueError("SQLite 文件过小")
                header = db_path.read_bytes()[:16]
                if not header.startswith(b"SQLite format 3"):
                    raise ValueError("文件不是有效的 SQLite 数据库")
            except OSError as e:
                raise ValueError(f"SQLite 校验读取失败: {e}") from e
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(str(db_path), timeout=5.0)
                conn.execute("PRAGMA busy_timeout=3000")
                cur = conn.execute("PRAGMA integrity_check")
                row = cur.fetchone()
                if row is None or row[0] != "ok":
                    detail = row[0] if row and row[0] else "unknown"
                    raise ValueError(f"SQLite 完整性校验失败: {detail}")
            except sqlite3.DatabaseError as e:
                raise ValueError(f"SQLite 完整性校验失败: {e}") from e
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            # 旧版备份缺失 research 表时，明确做 staging schema migration 后再校验
            try:
                _ensure_research_schema(db_path)
            except Exception as e:
                _log.warning("research schema 迁移失败: %s", e)
            # 项目 schema 校验（包含 research 表）
            _validate_schema(db_path)

        data_dir.mkdir(parents=True, exist_ok=True)

        # 持久化 manifest（发布前硬前置，失败必须停止发布）
        manifest = {
            "version": 1,
            "ts": ts,
            "staging": staging_dir.name,
            "to_publish": sorted(payload.keys()),
            "backed_up": [],
            "stale_backups": [],
            "published": [],
        }
        _write_manifest(data_dir, manifest)

        # 进入跨进程维护标记（硬前置）
        maint_token = enter_cross_process_maintenance(data_dir)

        for stale in ("tavily_keys.db-shm", "tavily_keys.db-wal"):
            if stale in payload:
                continue
            sp = data_dir / stale
            if sp.exists():
                backup_path = sp.with_name(f"{stale}.pre-restore-{ts}")
                idx = 0
                bp = backup_path
                while bp.exists():
                    idx += 1
                    bp = sp.with_name(f"{stale}.pre-restore-{ts}-{idx}")
                backup_path = bp
                try:
                    sp.rename(backup_path)
                except OSError as e:
                    raise OSError(f"清理旧 {stale} 失败: {e}") from e
                stale_backups.append((sp, backup_path))
                # 更新 manifest（硬前置）
                manifest["stale_backups"] = [[str(a.name), str(b.name)] for a, b in stale_backups]
                _write_manifest(data_dir, manifest)

        for name in sorted(payload.keys()):
            cur = data_dir / name
            staging_file = staging_dir / name
            if cur.exists():
                backup_path = cur.with_name(f"{name}.pre-restore-{ts}")
                idx = 0
                bp = backup_path
                while bp.exists():
                    idx += 1
                    bp = cur.with_name(f"{name}.pre-restore-{ts}-{idx}")
                backup_path = bp
                try:
                    cur.rename(backup_path)
                except OSError as e:
                    raise OSError(
                        f"恢复前备份现有 {name} 失败（文件可能被占用，请先停止服务）: {e}"
                    ) from e
                backed_up.append((cur, backup_path))
                manifest["backed_up"] = [[str(a.name), str(b.name)] for a, b in backed_up]
                _write_manifest(data_dir, manifest)
            try:
                staging_file.replace(cur)
            except OSError as e:
                try:
                    shutil.copy2(staging_file, cur)
                    try:
                        staging_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                except Exception as ce:
                    raise OSError(f"发布 {name} 失败: {e} / {ce}") from e
            published.append(cur)
            manifest["published"] = [str(p.name) for p in published]
            _write_manifest(data_dir, manifest)
            restored += 1

        _log.info("恢复 %d 个文件，来源 %s", restored, zp)
        # 成功后清理 manifest 与维护标记
        _clear_manifest(data_dir)
        if maint_token is not None:
            try:
                exit_cross_process_maintenance(maint_token, data_dir)
            except Exception:
                pass
            maint_token = None
        restore_succeeded = True
        return restored
    except Exception:
        # 回滚已发布（记录是否完全成功）
        rollback_ok = True
        for cur in reversed(published):
            backup = None
            for c, b in backed_up:
                if c == cur:
                    backup = b
                    break
            try:
                if cur.exists():
                    cur.unlink(missing_ok=True)
            except OSError:
                rollback_ok = False
            if backup is not None and backup.exists():
                try:
                    shutil.copy2(backup, cur)
                except OSError:
                    try:
                        backup.rename(cur)
                    except OSError:
                        rollback_ok = False
        for cur, backup in backed_up:
            if cur not in published and not cur.exists() and backup.exists():
                try:
                    shutil.copy2(backup, cur)
                except OSError:
                    try:
                        backup.rename(cur)
                    except OSError:
                        rollback_ok = False
        for sp, backup in reversed(stale_backups):
            try:
                if sp.exists():
                    sp.unlink(missing_ok=True)
            except OSError:
                rollback_ok = False
            if backup.exists():
                try:
                    shutil.copy2(backup, sp)
                except OSError:
                    try:
                        backup.rename(sp)
                    except OSError:
                        rollback_ok = False
        if not rollback_ok:
            _log.error("回滚未完全成功，保留 manifest 和 staging 以供下次重试")
            # 保留 manifest 和 staging，不清除；保持维护标记
            if maint_token is None:
                try:
                    # 确保维护标记存在以阻止写入
                    enter_cross_process_maintenance(data_dir)
                except Exception:
                    pass
            else:
                # 已有 maint_token，保留它（不退出）
                maint_token = None  # 防止 finally 中清理
        else:
            # 回滚成功，清理 manifest（但保留 .pre-restore 副本）
            try:
                _clear_manifest(data_dir)
            except Exception:
                pass
            # 成功回滚后清理维护标记
            if maint_token is not None:
                try:
                    exit_cross_process_maintenance(maint_token, data_dir)
                except Exception:
                    pass
                maint_token = None
        raise
    finally:
        # 清理 staging：仅当恢复成功或回滚完全成功时清理
        try:
            if staging_dir is not None and staging_dir.exists():
                if restore_succeeded or rollback_ok:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                else:
                    _log.warning("保留 staging 供下次重试: %s", staging_dir)
        except Exception:
            pass
        # 释放跨进程锁
        try:
            release_restore_lock(lock_token, data_dir)
        except Exception:
            pass
        # 若仍持有维护标记且恢复成功/回滚成功，则已在上层清理；否则若 maint_token 仍有值且未成功，尝试清理仅当 rollback_ok
        if maint_token is not None:
            if restore_succeeded or rollback_ok:
                try:
                    exit_cross_process_maintenance(maint_token, data_dir)
                except Exception:
                    pass
