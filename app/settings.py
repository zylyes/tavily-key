"""
App settings — config.json persistence.

提供部署模式(server/local)、绑定域名、监听地址、端口与访问鉴权令牌的
读取/保存能力。配置文件位于 data/config.json（见 paths.runtime_dir），
首次访问时自动生成。
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path

from paths import runtime_dir

CONFIG_PATH = runtime_dir() / "config.json"


def _is_posix() -> bool:
    return os.name != "nt"

# mode: "server" = Linux 服务器通过域名对外提供服务
#       "local"  = Windows 本地/局域网提供服务
# host: 127.0.0.1 = 仅本机可访问；0.0.0.0 = 局域网内所有设备可访问
DEFAULTS: dict = {
    "mode": "local",          # 部署模式: server | local
    "domain": "",             # 绑定域名（仅界面展示用途）
    "host": "0.0.0.0",        # 监听地址: 127.0.0.1(仅本机) / 0.0.0.0(局域网)
    "port": 8000,             # 监听端口
    "auth_token": "",         # 访问鉴权令牌（留空则不鉴权）
    # ── 通用（Windows 桌面应用）─────────────────────────────
    "autostart": False,         # 开机自启（注册表 Run 键）
    "start_to_tray": False,     # 启动后直接隐藏到系统托盘
    "close_to_tray": False,     # 点击关闭时最小化到系统托盘（不退出）
    "minimize_to_tray": False,  # 点击最小化时隐藏到系统托盘
    "theme_mode": "system",     # 界面颜色模式: system | light | dark（WebView 开屏背景据此调整）
    # ── MCP 服务（供 AI Agent 调用）──────────────────────────
    "mcp_auto_start": False,  # 软件启动时是否自动启动 MCP 服务
    "mcp_transport": "streamable-http",  # 传输方式: stdio | sse | streamable-http（默认 streamable-http；sse 官方已 Deprecated，仍兼容）
    "mcp_host": "0.0.0.0",    # MCP 监听地址（0.0.0.0 = 局域网可用）
    "mcp_port": 8001,         # MCP 监听端口
    "mcp_token": "",          # MCP 服务访问令牌（非空时要求 Authorization: Bearer <token>，留空不鉴权）
    "key_strategy": "round-robin",  # Key 池负载均衡策略: round-robin | least-used
    # ── 限流与用量同步 ────────────────────────────────────────
    "rate_limit_rpm": 90,        # 每 key 令牌桶速率兜底（endpoint_rpm 未覆盖的端点用）
    "rate_limit_max_wait": 1.0,  # 全部 key 受限时最多等待秒数
    "usage_cache_ttl": 60,       # /usage 同步结果缓存 TTL（秒）
    # 定时自动同步官方用量（小时；0=关闭）：免费套餐额度每月重置，exhausted key
    # 在 /usage 归零后自动恢复。此前恢复依赖手动「更新用量」/托盘菜单同步，月初
    # 不手动同步 exhausted key 不会自动恢复——本周期自动同步补齐该缺口。
    "usage_auto_sync_hours": 6,
    # 按 endpoint 分组的每 key 限流（RPM）。官方限流按 key 独立（池内 key 均来自
    # 不同账号）：research「创建任务」独立 20 RPM、crawl 独立 100 RPM、默认 dev
    # 100 RPM。默认值按官方上限留 10% 余量；未列出的 endpoint 回退 rate_limit_rpm。
    "endpoint_rpm": {"search": 90, "extract": 90, "crawl": 90, "map": 90, "research": 18},
    # ── 缓存 TTL（秒，0 = 关闭对应缓存）─────────────────────
    "cache_ttls": {
        "anomalies": 5,       # 异常识别结果缓存（近24h聚合，秒级变化无意义）
        "trend": 30,          # 用量趋势（按天聚合）缓存
        "logs": 1,            # 请求日志查询缓存
        "service_status": 1,  # MCP / 搜索代理服务状态缓存
    },
    # ── 异常识别阈值 ──────────────────────────────────────────
    "anomaly_thresholds": {},    # error_rate / leak_diff_credits / stale_days / slow_ratio / budget_warning_pct / budget_critical_pct
    # ── per-project 本地预算（project_id → {"rpm": int, "daily_credits": int}，空 = 不限制）──
    "project_budgets": {},
    "log_retention_days": 90,    # request_log 保留天数（0 = 不清理，防无界增长）
    # ── 日志治理（长驻进程日志轮转，防无限膨胀）──────────────
    "log_max_bytes": 5242880,    # 单个日志文件大小上限（字节，5MB；0 = 不轮转）
    "log_backup_count": 3,       # 日志轮转保留的备份文件数
    # ── 异常通知 ──────────────────────────────────────────────
    "notify_webhook": "",          # 异常 Webhook URL（钉钉/企业微信/Server酱等，留空不推送）
    "notify_tray": True,           # 异常时是否显示 Windows 托盘气泡
    "notify_interval_minutes": 5,  # 异常检测后台周期（分钟）
    # ── MCP 默认参数与会话归属 ────────────────────────────────
    "mcp_default_parameters": {},  # 对 search 类请求注入的默认参数（对齐官方 DEFAULT_PARAMETERS）
    "mcp_human_id": "",          # 可选：转发 X-Human-Id 头，便于 Tavily 侧会话分析
    "mcp_project_id": "",        # 可选：转发 X-Project-ID 头，按项目归类用量
    # ── 网络搜索代理（Tavily 兼容 REST 服务，供 Cherry Studio 等客户端对接）──
    "proxy_auto_start": False,     # 软件启动时是否自动启动搜索代理服务
    "proxy_host": "0.0.0.0",       # 代理监听地址（0.0.0.0 = 局域网可用）
    "proxy_port": 8002,            # 代理监听端口
    "proxy_token": "",             # 代理 API 密钥（客户端 Bearer 鉴权；留空则不鉴权=开放）
    # ── 定时自动备份（默认关闭；备份到 data/backups/，保留 auto_backup_keep 份）──
    "auto_backup_enabled": False,   # 是否开启定时自动备份
    "auto_backup_interval_days": 1, # 备份间隔（天）
    "auto_backup_keep": 7,          # 保留的备份份数（超出删除最旧）
    # ── GitHub 更新检查 ─────────────────────────────────────────
    "update_check_enabled": True,      # 是否自动检查更新（后台按间隔检查；关闭后仅手动）
    "update_repo": "zylyes/tavily-key",  # GitHub 仓库（owner/repo）；留空 = 禁用更新检查
    "update_check_interval_hours": 24,   # 自动检查间隔（小时）；0 = 关闭自动检查（仅手动）
    "update_check_interval_unit": "hour",  # 面板展示单位：hour | day | week | month（仅 UI 展示，生效值以 hours 为准）
}

MODE_DEFAULTS: dict = {
    "server": {"host": "0.0.0.0", "port": 8000},
    "local": {"host": "0.0.0.0", "port": 8000},
}

_lock = threading.Lock()
_cache: dict | None = None
_cache_fp: tuple | None = None
_cache_lock = threading.Lock()
_STALE_LOCK_THRESHOLD = 10.0  # 秒：锁超过此时长且 owner PID 已不存在视为僵死，可回收
_initialized_paths: set[str] = set()  # 已成功加载/创建过的 CONFIG_PATH（区分首次初始化与运行中删除）
_acquired_nonces: dict[str, str] = {}
_acquired_nonces_lock = threading.Lock()


def _config_lock_path() -> Path:
    return Path(CONFIG_PATH).with_name(Path(CONFIG_PATH).name + ".lock")


def _pid_alive(pid: int) -> bool:
    """检查 PID 是否存活（跨平台，Windows 上兼容无效 PID 的 WinError 87）。"""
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


def _is_stale_lock(lock_path: Path) -> bool:
    """判断锁是否僵死：超过阈值且 owner PID 已不存在。"""
    try:
        st = lock_path.stat()
        age = time.time() - st.st_mtime
        if age < _STALE_LOCK_THRESHOLD:
            return False
        try:
            content = lock_path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        except OSError:
            return False
        if not content:
            return age > _STALE_LOCK_THRESHOLD * 2
        pid_str = content[0].strip()
        try:
            pid = int(pid_str)
        except ValueError:
            pid = None
        ts = None
        if len(content) >= 2:
            try:
                ts = float(content[1].strip())
            except ValueError:
                ts = None
        if ts is not None and (time.time() - ts) < _STALE_LOCK_THRESHOLD:
            return False
        if pid is not None:
            return not _pid_alive(pid)
        return age > _STALE_LOCK_THRESHOLD * 2
    except OSError:
        return False
    except Exception:
        return False


def _stat_fingerprint(p: Path) -> tuple | None:
    """文件指纹：(mtime_ns, size, inode)。不存在或不可读返回 None。"""
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
    except OSError:
        return None


def _quarantine_stale_lock(lock_path: Path) -> None:
    """原子隔离僵死锁：rename 到唯一 quarantine 路径后清理，避免 TOCTOU 误删活动锁。"""
    quarantine = lock_path.with_name(f"{lock_path.name}.quarantine.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        lock_path.rename(quarantine)
        try:
            quarantine.unlink(missing_ok=True)
        except OSError:
            pass
    except OSError:
        pass


def _acquire_config_lock(timeout: float = 5.0):
    lock_path = _config_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    while True:
        nonce = uuid.uuid4().hex
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            try:
                os.write(fd, f"{os.getpid()}\n{time.time()}\n{nonce}\n".encode())
            except OSError:
                pass
            with _acquired_nonces_lock:
                _acquired_nonces[str(lock_path)] = nonce
            try:
                fh = os.fdopen(fd, "w")
            except Exception:
                os.close(fd)
                with _acquired_nonces_lock:
                    _acquired_nonces.pop(str(lock_path), None)
                raise
            try:
                fh._lock_nonce = nonce  # type: ignore[attr-defined]
                fh._lock_path = lock_path  # type: ignore[attr-defined]
            except Exception:
                pass
            return fh
        except FileExistsError:
            if _is_stale_lock(lock_path):
                _quarantine_stale_lock(lock_path)
                continue
            if time.monotonic() - start >= timeout:
                raise TimeoutError(f"Timeout acquiring config lock {lock_path}") from None
            time.sleep(0.02)
            continue
        except OSError:
            if lock_path.exists() and _is_stale_lock(lock_path):
                _quarantine_stale_lock(lock_path)
                continue
            if time.monotonic() - start >= timeout:
                raise TimeoutError(f"Timeout acquiring config lock {lock_path}") from None
            time.sleep(0.02)
            continue


def _release_config_lock(lf) -> None:
    if lf is None:
        return
    lock_path = _config_lock_path()
    expected_nonce = None
    try:
        expected_nonce = getattr(lf, "_lock_nonce", None)  # type: ignore[no-redef]
    except Exception:
        expected_nonce = None
    if expected_nonce is None:
        with _acquired_nonces_lock:
            expected_nonce = _acquired_nonces.pop(str(lock_path), None)
    else:
        with _acquired_nonces_lock:
            _acquired_nonces.pop(str(lock_path), None)
    try:
        try:
            lf.close()
        except Exception:
            pass
    finally:
        try:
            if lock_path.exists():
                try:
                    content = lock_path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
                    nonce_in_file = content[2].strip() if len(content) >= 3 else None
                    if expected_nonce is not None and nonce_in_file is not None:
                        if nonce_in_file == expected_nonce:
                            lock_path.unlink(missing_ok=True)
                    elif expected_nonce is None:
                        # 无 owner nonce 不得按 PID 误删（防 TOCTOU）
                        pass
                    else:
                        # 期望 nonce 存在但文件无 nonce（旧格式）→ 不删除
                        pass
                except OSError:
                    pass
        except OSError:
            pass


def _atomic_write_config(cfg: dict) -> None:
    """原子写入 config.json：临时文件 + flush/fsync + 强制 0600 + 校验 + 原子替换 + 目录 fsync。"""
    tmp = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    text = json.dumps(cfg, ensure_ascii=False, indent=2)
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        if _is_posix():
            try:
                os.chmod(tmp, 0o600)
            except OSError as e:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise RuntimeError(f"failed to set config file permissions: {e}") from e
            try:
                mode = tmp.stat().st_mode & 0o777
                if mode & 0o077 != 0:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise RuntimeError(f"config file permissions not restrictive enough: {oct(mode)} expected 0o600")
            except OSError as e:
                if isinstance(e, RuntimeError):
                    raise
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise RuntimeError(f"failed to verify config file permissions: {e}") from e
        else:
            try:
                os.chmod(tmp, 0o600)
            except OSError as e:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise RuntimeError(f"failed to set config file permissions: {e}") from e
        try:
            tmp.replace(CONFIG_PATH)
        except OSError as e:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise RuntimeError(f"failed to atomically replace config file: {e}") from e
        try:
            if _is_posix():
                dir_fd = os.open(str(CONFIG_PATH.parent), os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def validate_config_payload(raw: dict) -> None:
    """严格校验 config.json 的 schema（可复用，供 backup 恢复校验）。

    - 允许缺省字段（由 DEFAULTS 补齐）
    - 未知字段忽略
    - 已存在字段必须类型正确，枚举值合法
    - mode 若存在必须为非空字符串且∈{server,local}，否则视为损坏
    - auth_token/host/domain 等安全字符串字段若存在必须为 str
    非法抛 ValueError。
    """
    if not isinstance(raw, dict):
        raise ValueError("config must be a JSON object")
    for k, v in raw.items():
        if k not in DEFAULTS:
            continue
        if k == "mode":
            if not isinstance(v, str):
                raise ValueError("mode must be a string")
            nv = v.strip()
            if nv not in ("server", "local"):
                raise ValueError("mode must be server or local")
            if not nv:
                raise ValueError("mode must be server or local")
        elif k in _STR_FIELDS:
            if not isinstance(v, str):
                raise ValueError(f"{k} must be a string")
            # 枚举校验（字符串字段中的枚举）
            if k == "mcp_transport" and v not in ("stdio", "sse", "streamable-http"):
                raise ValueError("mcp_transport must be stdio, sse or streamable-http")
            if k == "theme_mode" and v not in ("system", "light", "dark"):
                raise ValueError("theme_mode must be system, light or dark")
            if k == "update_check_interval_unit" and v not in ("hour", "day", "week", "month"):
                raise ValueError("update_check_interval_unit must be hour, day, week or month")
        elif k in _INT_FIELDS:
            if isinstance(v, bool):
                raise ValueError(f"{k} must be an integer")
            if not isinstance(v, int):
                raise ValueError(f"{k} must be an integer")
            if not (0 <= v <= 65535):
                raise ValueError(f"{k} must be in range 0-65535")
            if k == "update_check_interval_hours" and not (0 <= v <= 8760):
                raise ValueError("update_check_interval_hours must be in range 0-8760")
        elif k in _LARGE_INT_FIELDS:
            if isinstance(v, bool):
                raise ValueError(f"{k} must be an integer")
            if not isinstance(v, int):
                raise ValueError(f"{k} must be an integer")
            if not (0 <= v <= 512 * 1024 * 1024):
                raise ValueError(f"{k} must be in range 0-536870912")
        elif k in _BOOL_FIELDS:
            if not isinstance(v, bool):
                raise ValueError(f"{k} must be a boolean")
        elif k in _DICT_FIELDS:
            if not isinstance(v, dict):
                raise ValueError(f"{k} must be a JSON object")
        elif k in _FLOAT_FIELDS:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{k} must be a number")
        else:
            # 残余字段（如 key_strategy）按 DEFAULTS 类型校验
            expected = DEFAULTS[k]
            if isinstance(expected, str):
                if not isinstance(v, str):
                    raise ValueError(f"{k} must be a string")
                if k == "key_strategy" and v not in ("round-robin", "least-used"):
                    # 允许任意字符串？严格校验枚举
                    raise ValueError("key_strategy must be round-robin or least-used")
            elif isinstance(expected, bool):
                if not isinstance(v, bool):
                    raise ValueError(f"{k} must be a boolean")
            elif isinstance(expected, int):
                if isinstance(v, bool) or not isinstance(v, int):
                    raise ValueError(f"{k} must be an integer")
            elif isinstance(expected, float):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError(f"{k} must be a number")
            elif isinstance(expected, dict):
                if not isinstance(v, dict):
                    raise ValueError(f"{k} must be a JSON object")


def _load_inner() -> dict:
    """内部加载（不加跨进程锁，供 save 持锁时调用）。"""
    cfg = dict(DEFAULTS)
    key = str(CONFIG_PATH)
    if not CONFIG_PATH.exists():
        if key in _initialized_paths or _cache is not None:
            raise RuntimeError("config.json missing: fail-closed (file deleted while running)")
        try:
            _atomic_write_config(cfg)
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"failed to create default config.json: {e}") from e
        if not CONFIG_PATH.exists():
            raise RuntimeError("config.json missing after creation attempt: fail-closed")
        if _is_posix():
            try:
                mode = CONFIG_PATH.stat().st_mode & 0o777
                if mode & 0o077 != 0:
                    raise RuntimeError(f"config.json permissions not restrictive after creation: {oct(mode)}")
            except OSError as e:
                if isinstance(e, RuntimeError):
                    raise
                raise RuntimeError(f"failed to verify config.json permissions after creation: {e}") from e
        _initialized_paths.add(key)
        return cfg
    # 文件存在：POSIX 权限校验（group/other 不得有读写）
    if _is_posix():
        try:
            mode = CONFIG_PATH.stat().st_mode & 0o777
            if mode & 0o077 != 0:
                raise RuntimeError(f"config.json permissions too open: {oct(mode)}; expected 0o600")
        except OSError as e:
            if isinstance(e, RuntimeError):
                raise
            raise RuntimeError(f"config.json unreadable or permission check failed: {e}") from e
    try:
        # utf-8-sig：兼容带 BOM 的 UTF-8
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("config.json must be a JSON object")
        # 严格校验：合法 JSON 但非法 schema 视为损坏 fail-closed
        validate_config_payload(data)
        for k in DEFAULTS:
            if k in data:
                cfg[k] = data[k]
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError) as e:
        raise RuntimeError(f"config.json corrupted or unreadable: {e}") from e
    _initialized_paths.add(str(CONFIG_PATH))
    return cfg


def load() -> dict:
    """从 config.json 读取设置，缺失项使用默认值；首次运行自动生成默认配置。

    区分「文件不存在」与「损坏/不可读」：
    - 不存在：生成默认配置并原子写入，返回默认值；
    - 损坏/不可读（JSON 非法、非对象、权限错误等）：抛出 RuntimeError
      fail-closed，不回退为 auth_token 为空的默认值，避免服务器空鉴权暴露。
    只有明确的首次初始化且默认配置成功落盘后才可返回默认；运行中删除/创建失败 抛 RuntimeError。
    """
    return _load_inner()


def get_settings() -> dict:
    """返回缓存的设置（进程内），每次检查文件指纹，变更后严格 reload。

    指纹含 mtime_ns/size/inode，外部截断/替换立即 fail-closed。
    避免不必要全局锁，仅用细粒度 _cache_lock。
    """
    global _cache, _cache_fp
    with _cache_lock:
        fp = _stat_fingerprint(CONFIG_PATH)
        if fp is None and _cache is not None:
            raise RuntimeError("config.json missing: fail-closed (file deleted)")
        if _cache is None or fp != _cache_fp:
            # 指纹变化或首次加载：严格 reload
            # 若文件在检查期间被截断/损坏，_load_inner 会抛 RuntimeError
            new_cache = _load_inner()
            # _load_inner 在文件不存在时已创建默认文件，需重算指纹
            new_fp = _stat_fingerprint(CONFIG_PATH)
            if new_fp is None:
                raise RuntimeError("config.json missing after reload: fail-closed")
            _cache = new_cache
            _cache_fp = new_fp if new_fp is not None else fp
            _initialized_paths.add(str(CONFIG_PATH))
            # 同步刷新热刷新指纹，避免 get_settings_fresh 重复 reload
            global _fresh_fp, _fresh_ts
            _fresh_fp = _cache_fp
            _fresh_ts = time.monotonic()
        return dict(_cache)


def reload() -> dict:
    """重新从磁盘加载设置。损坏配置抛出 RuntimeError。"""
    global _cache, _cache_fp, _fresh_fp, _fresh_ts
    with _cache_lock:
        _cache = _load_inner()
        _cache_fp = _stat_fingerprint(CONFIG_PATH)
        if _cache_fp is None:
            raise RuntimeError("config.json missing after reload: fail-closed")
        _fresh_fp = _cache_fp
        _fresh_ts = time.monotonic()
        _initialized_paths.add(str(CONFIG_PATH))
        return dict(_cache)


# 面向长驻子进程（MCP / 搜索代理）的热刷新状态：TTL 内 stat 一次 config.json，
# 仅当文件 mtime/size 指纹变化时才 reload（避免每个请求都读盘）。
_fresh_lock = threading.Lock()
_fresh_ts = 0.0
_fresh_fp: tuple | None = None


def get_settings_fresh(ttl: float = 1.0) -> dict:
    """返回较新的设置：TTL 内复用进程缓存；超时后 stat config.json，文件
    变化才 reload（比无条件 reload 更省，适合每个请求调用的热刷新路径）。

    settings.get_settings() 是进程内缓存，长驻子进程（MCP / 搜索代理）启动后
    不会感知 config.json 的外部修改（如面板设置/生成密钥）。本函数用文件
    mtime+size+inode 作指纹，只有文件确实变化才重读磁盘，TTL 兜底避免频繁 stat。
    """
    global _fresh_ts, _fresh_fp
    with _fresh_lock:
        now = time.monotonic()
        if now - _fresh_ts >= ttl:
            _fresh_ts = now
            try:
                fp = _stat_fingerprint(CONFIG_PATH) if CONFIG_PATH.exists() else None
            except OSError:
                fp = None
            if fp != _fresh_fp:
                _fresh_fp = fp
                # 触发 get_settings 的指纹检查（会严格 reload）
                # 直接调用 reload 以保持原语义（ttl 外才检查）
                try:
                    reload()
                except RuntimeError:
                    raise
    return get_settings()


def save(patch: dict) -> dict:
    """合并保存设置项，返回更新后的完整设置。

    采用跨进程锁、临时文件、flush/fsync、强制 0600、原子替换和失败清理，
    避免并发进程覆盖与半写文件。

    若现有配置损坏（load 抛 RuntimeError），拒绝保存并保留原损坏文件
    （不能以 DEFAULTS 重置为 local+空 token 静默修复）；仅当文件不存在
    时允许以 DEFAULTS 为基线创建。
    """
    global _cache
    with _lock:
        lf = None
        try:
            lf = _acquire_config_lock(timeout=5.0)
            # 读取现有配置：损坏时拒绝保存，保留原文件
            if not CONFIG_PATH.exists():
                cfg = dict(DEFAULTS)
            else:
                try:
                    cfg = load()
                except RuntimeError as e:
                    raise RuntimeError(f"config.json corrupted, refusing to overwrite: {e}") from e
            for k, v in patch.items():
                if k in DEFAULTS:
                    cfg[k] = v
            _atomic_write_config(cfg)
            with _cache_lock:
                _cache = cfg
                _cache_fp = _stat_fingerprint(CONFIG_PATH)
                if _cache_fp is None:
                    raise RuntimeError("config.json missing after save: fail-closed")
            # 同步刷新热刷新指纹
            global _fresh_fp, _fresh_ts
            _fresh_fp = _cache_fp
            _fresh_ts = time.monotonic()
            _initialized_paths.add(str(CONFIG_PATH))
            return dict(cfg)
        finally:
            _release_config_lock(lf)


_INT_FIELDS = ("port", "mcp_port", "rate_limit_rpm", "usage_cache_ttl", "log_retention_days", "notify_interval_minutes", "proxy_port", "log_backup_count", "auto_backup_interval_days", "auto_backup_keep", "update_check_interval_hours", "usage_auto_sync_hours")
# 大整数字段：0 ~ 512MB（日志文件大小上限，_INT_FIELDS 的 0-65535 范围不够）
_LARGE_INT_FIELDS = ("log_max_bytes",)
_BOOL_FIELDS = (
    "autostart", "start_to_tray", "close_to_tray", "minimize_to_tray",
    "mcp_auto_start", "notify_tray", "proxy_auto_start", "auto_backup_enabled",
    "update_check_enabled",
)
_STR_FIELDS = (
    "mode", "domain", "host", "auth_token", "theme_mode",
    "mcp_transport", "mcp_host", "mcp_token", "mcp_human_id", "mcp_project_id",
    "notify_webhook", "proxy_host", "proxy_token", "update_repo", "update_check_interval_unit",
    "key_strategy",
)
# 以 JSON 对象存储的字段：接受 dict 或 JSON 字符串
_DICT_FIELDS = ("anomaly_thresholds", "mcp_default_parameters", "cache_ttls", "endpoint_rpm", "project_budgets")
_FLOAT_FIELDS = ("rate_limit_max_wait",)


def validate_patch(patch: dict) -> dict:
    """规范化并校验设置补丁（白名单：只处理 DEFAULTS 中的字段）。

    非法值抛 ValueError；返回规范化后的字段字典，供 save() 使用。
    """
    out: dict = {}
    for k, v in patch.items():
        if k not in DEFAULTS:
            continue
        if k in _LARGE_INT_FIELDS:
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be an integer") from None
            if not (0 <= n <= 512 * 1024 * 1024):
                raise ValueError(f"{k} must be in range 0-536870912")
            out[k] = n
        elif k in _INT_FIELDS:
            if isinstance(v, float) and not v.is_integer():
                raise ValueError(f"{k} must be an integer")   # 拒绝 24.5 静默截断为 24
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be an integer") from None
            if not (0 <= n <= 65535):
                raise ValueError(f"{k} must be in range 0-65535")
            out[k] = n
        elif k in _FLOAT_FIELDS:
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be a number") from None
        elif k in _BOOL_FIELDS:
            # 显式真值判定：字符串仅接受 true/1/yes/on/y（避免 bool("false")==True 陷阱）
            if isinstance(v, str):
                out[k] = v.strip().lower() in ("true", "1", "yes", "on", "y")
            else:
                out[k] = bool(v)
        elif k in _STR_FIELDS:
            out[k] = str(v or "").strip()
        elif k in _DICT_FIELDS:
            if isinstance(v, dict):
                out[k] = v
            else:
                import json
                try:
                    parsed = json.loads(str(v))
                except Exception as exc:
                    raise ValueError(f"{k} must be a JSON object") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(f"{k} must be a JSON object")
                out[k] = parsed
        else:
            out[k] = v
    # 更新检查间隔专项边界：与前端一致（1 小时 ~ 1 年 = 8760 小时）；
    # 0 仅兼容旧配置（语义=关闭自动检查），由 update_check_enabled 统一控制。
    if "update_check_interval_hours" in out and not (0 <= out["update_check_interval_hours"] <= 8760):
        raise ValueError("update_check_interval_hours must be in range 0-8760")
    # 枚举/交叉校验
    if "mode" in out and out["mode"] not in ("server", "local"):
        raise ValueError("mode must be server or local")
    if "mcp_transport" in out and out["mcp_transport"] not in ("stdio", "sse", "streamable-http"):
        raise ValueError("mcp_transport must be stdio, sse or streamable-http")
    if "theme_mode" in out and out["theme_mode"] not in ("system", "light", "dark"):
        raise ValueError("theme_mode must be system, light or dark")
    if "update_check_interval_unit" in out and out["update_check_interval_unit"] not in ("hour", "day", "week", "month"):
        raise ValueError("update_check_interval_unit must be hour, day, week or month")
    return out


def lan_ip() -> str:
    """获取本机局域网 IP；失败时回退 127.0.0.1。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(1)
        # connect 不会实际发包，仅用于让系统选择路由出口
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def lan_hostname() -> str:
    """获取本机主机名（用于 .local / NetBIOS 局域网地址，切换网络不变）。"""
    try:
        hn = socket.gethostname().strip()
        if hn and hn.lower() not in ("localhost", "localhost.localdomain"):
            return hn
    except Exception:
        pass
    return ""


def mcp_urls(cfg: dict | None = None) -> dict:
    """返回 MCP 服务可用的访问地址集合（仅网络模式）。

    返回 dict（stdio 返回空 dict）：
      - ip             : 局域网 IP 地址（随网络变化）
      - hostname       : 裸主机名（Windows 局域网 NetBIOS 解析）
      - hostname_local : 主机名 .local（mDNS，macOS/Linux 可解析）
      - local          : 127.0.0.1（仅本机，不依赖网络）
    """
    cfg = cfg or get_settings()
    transport = (cfg.get("mcp_transport") or "streamable-http").strip().lower()
    if transport == "stdio":
        return {}
    port = int(cfg.get("mcp_port", 8001))
    path = "/mcp" if transport == "streamable-http" else "/sse"
    host = (cfg.get("mcp_host") or "0.0.0.0").strip()
    urls: dict = {"local": f"http://127.0.0.1:{port}{path}"}
    if host in ("0.0.0.0", "::"):
        urls["ip"] = f"http://{lan_ip()}:{port}{path}"
        hn = lan_hostname()
        if hn:
            urls["hostname"] = f"http://{hn}:{port}{path}"
            urls["hostname_local"] = f"http://{hn}.local:{port}{path}"
    elif host not in ("127.0.0.1", "localhost"):
        urls["ip"] = f"http://{host}:{port}{path}"
    return urls


def _display_host(host: str) -> str:
    """把 0.0.0.0 / :: 转换为可供他人访问的地址（域名优先交给调用方处理）。"""
    if host in ("0.0.0.0", "::"):
        return lan_ip()
    return host or "127.0.0.1"


def public_url(cfg: dict | None = None) -> str:
    """根据配置推导对外访问地址（域名优先，否则显示局域网可访问地址）。"""
    cfg = cfg or get_settings()
    domain = (cfg.get("domain") or "").strip()
    if domain:
        return f"http://{domain}"
    host = _display_host(cfg.get("host", "127.0.0.1"))
    return f"http://{host}:{cfg.get('port', 8000)}"


def mcp_url(cfg: dict | None = None) -> str:
    """根据配置推导 MCP 服务对外地址（sse/streamable-http 网络模式下可用）。"""
    cfg = cfg or get_settings()
    transport = (cfg.get("mcp_transport") or "streamable-http").strip().lower()
    if transport == "stdio":
        return ""
    host = _display_host(cfg.get("mcp_host", "0.0.0.0"))
    port = int(cfg.get("mcp_port", 8001))
    path = "/mcp" if transport == "streamable-http" else "/sse"
    return f"http://{host}:{port}{path}"


def mcp_is_network(cfg: dict | None = None) -> bool:
    """MCP 是否为网络服务（可被面板启停、局域网访问）；stdio 为客户端直连模式。"""
    cfg = cfg or get_settings()
    return (cfg.get("mcp_transport") or "streamable-http").strip().lower() != "stdio"


# 各缓存 TTL 默认值（秒）；配置 cache_ttls 可覆盖，0 = 关闭对应缓存
_CACHE_TTL_DEFAULTS = {
    "anomalies": 5.0,       # 异常识别结果缓存
    "trend": 30.0,          # 用量趋势（按天聚合）缓存
    "logs": 1.0,            # 请求日志查询缓存
    "service_status": 1.0,  # MCP / 搜索代理服务状态缓存
}


def cache_ttls() -> dict:
    """读取缓存 TTL 配置（秒，合并默认值，非法值回退默认）。"""
    cfg = get_settings()
    out = dict(_CACHE_TTL_DEFAULTS)
    for k, v in (cfg.get("cache_ttls") or {}).items():
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        out[k] = fv if fv >= 0 else 0.0
    return out


def proxy_urls(cfg: dict | None = None) -> dict:
    """返回搜索代理（Tavily 兼容 REST）可用的访问地址集合。

    返回 dict（始终可用，搜索代理恒为网络服务）：
      - ip             : 局域网 IP 地址（随网络变化）
      - hostname       : 裸主机名（Windows 局域网 NetBIOS 解析）
      - hostname_local : 主机名 .local（mDNS，macOS/Linux 可解析）
      - local          : 127.0.0.1（仅本机，不依赖网络）
    客户端把该地址填入「API 地址」即直接作为 Tavily base URL 使用（无路径后缀）。
    """
    cfg = cfg or get_settings()
    port = int(cfg.get("proxy_port", 8002))
    host = (cfg.get("proxy_host") or "0.0.0.0").strip()
    urls: dict = {"local": f"http://127.0.0.1:{port}"}
    if host in ("0.0.0.0", "::"):
        urls["ip"] = f"http://{lan_ip()}:{port}"
        hn = lan_hostname()
        if hn:
            urls["hostname"] = f"http://{hn}:{port}"
            urls["hostname_local"] = f"http://{hn}.local:{port}"
    elif host not in ("127.0.0.1", "localhost"):
        urls["ip"] = f"http://{host}:{port}"
    return urls


def proxy_url(cfg: dict | None = None) -> str:
    """根据配置推导搜索代理对外地址（默认返回局域网可访问地址）。"""
    cfg = cfg or get_settings()
    host = _display_host(cfg.get("proxy_host", "0.0.0.0"))
    return f"http://{host}:{int(cfg.get('proxy_port', 8002))}"
