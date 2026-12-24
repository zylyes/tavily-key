"""settings.validate_patch 配置校验单元测试。"""
import pytest
from settings import mcp_urls, proxy_url, proxy_urls, validate_patch


def test_valid_port_normalized():
    assert validate_patch({"port": "8080"})["port"] == 8080
    assert validate_patch({"mcp_port": 9000})["mcp_port"] == 9000


def test_port_out_of_range_rejected():
    with pytest.raises(ValueError):
        validate_patch({"port": 70000})
    with pytest.raises(ValueError):
        validate_patch({"mcp_port": -1})


def test_port_non_integer_rejected():
    with pytest.raises(ValueError):
        validate_patch({"port": "abc"})


def test_unknown_fields_ignored():
    assert validate_patch({"nonsense": 1}) == {}


def test_mode_enum():
    assert validate_patch({"mode": "server"})["mode"] == "server"
    with pytest.raises(ValueError):
        validate_patch({"mode": "cloud"})


def test_transport_enum():
    for t in ("stdio", "sse", "streamable-http"):
        assert validate_patch({"mcp_transport": t})["mcp_transport"] == t
    with pytest.raises(ValueError):
        validate_patch({"mcp_transport": "ws"})


def test_get_settings_fresh_reloads_on_file_change(tmp_path, monkeypatch):
    """config.json 被外部（其他进程）修改后 get_settings_fresh 感知并 reload。"""
    import json

    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_initialized_paths", set())
    settings_mod._fresh_ts = 0.0
    settings_mod._fresh_fp = None
    settings_mod.get_settings_fresh(ttl=0.01)   # 初始化指纹 + 缓存
    assert settings_mod.get_settings()["auth_token"] == ""

    # 模拟子进程外其他进程改写 config.json（绕过进程内缓存）
    (tmp_path / "config.json").write_text(
        json.dumps({"auth_token": "external-token", "port": 8123}), encoding="utf-8"
    )
    settings_mod._fresh_ts = 0.0                 # 过期 TTL 窗口
    settings_mod._fresh_fp = None
    settings_mod.get_settings_fresh(ttl=0.01)
    assert settings_mod.get_settings()["auth_token"] == "external-token"
    assert settings_mod.get_settings()["port"] == 8123


def test_get_settings_fresh_ttl_reuses_cache(tmp_path, monkeypatch):
    """TTL 内不重新 stat：长 TTL 下重复调用复用进程缓存。"""
    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_initialized_paths", set())
    settings_mod._fresh_ts = 0.0
    settings_mod._fresh_fp = None
    settings_mod.get_settings_fresh(ttl=60.0)
    settings_mod.get_settings_fresh(ttl=60.0)   # TTL 内复用，不触发 reload
    assert settings_mod.get_settings()["auth_token"] == ""


def test_tokens_stripped():
    assert validate_patch({"auth_token": "  abc  "})["auth_token"] == "abc"
    assert validate_patch({"mcp_token": " t "})["mcp_token"] == "t"


def test_booleans_coerced():
    assert validate_patch({"autostart": 1})["autostart"] is True
    assert validate_patch({"start_to_tray": 0})["start_to_tray"] is False
    assert validate_patch({"mcp_auto_start": "yes"})["mcp_auto_start"] is True
    # 字符串布尔显式判定：'no'/'false' 为 False（此前 bool('no')==True 陷阱）
    assert validate_patch({"autostart": "no"})["autostart"] is False
    assert validate_patch({"autostart": "false"})["autostart"] is False
    assert validate_patch({"autostart": "true"})["autostart"] is True


def test_key_strategy_passthrough():
    assert validate_patch({"key_strategy": "least-used"})["key_strategy"] == "least-used"


def test_mcp_project_id_accepted():
    assert validate_patch({"mcp_project_id": " proj-9 "})["mcp_project_id"] == "proj-9"
    assert validate_patch({"mcp_human_id": "human-1"})["mcp_human_id"] == "human-1"


# ── 搜索代理字段 ───────────────────────────────────────────────
def test_proxy_port_normalized():
    assert validate_patch({"proxy_port": 8002})["proxy_port"] == 8002
    assert validate_patch({"proxy_port": "9000"})["proxy_port"] == 9000
    with pytest.raises(ValueError):
        validate_patch({"proxy_port": 70000})


def test_proxy_token_stripped():
    assert validate_patch({"proxy_token": "  abc  "})["proxy_token"] == "abc"


def test_proxy_host_accepted():
    assert validate_patch({"proxy_host": "127.0.0.1"})["proxy_host"] == "127.0.0.1"


def test_proxy_auto_start_boolean():
    assert validate_patch({"proxy_auto_start": "yes"})["proxy_auto_start"] is True
    assert validate_patch({"proxy_auto_start": 0})["proxy_auto_start"] is False


def test_proxy_urls_shapes():
    # 仅本机监听：只返回 local
    urls = proxy_urls({"proxy_host": "127.0.0.1", "proxy_port": 8002})
    assert urls == {"local": "http://127.0.0.1:8002"}
    # 局域网监听：ip 是 http 地址且端口正确（lan_ip 在无网络时回退 127.0.0.1）
    urls = proxy_urls({"proxy_host": "0.0.0.0", "proxy_port": 8002})
    assert urls["local"] == "http://127.0.0.1:8002"
    assert urls["ip"].startswith("http://") and urls["ip"].endswith(":8002")
    # 单地址推导
    assert proxy_url({"proxy_host": "127.0.0.1", "proxy_port": 8002}) == "http://127.0.0.1:8002"


def test_mcp_urls_stdio_empty():
    assert mcp_urls({"mcp_transport": "stdio"}) == {}


def test_mcp_urls_lan(monkeypatch):
    monkeypatch.setattr("settings.lan_ip", lambda: "192.168.1.5")
    monkeypatch.setattr("settings.lan_hostname", lambda: "DESKTOP-ABC123")
    cfg = {"mcp_transport": "sse", "mcp_host": "0.0.0.0", "mcp_port": 8001}
    u = mcp_urls(cfg)
    assert u["ip"] == "http://192.168.1.5:8001/sse"
    assert u["hostname"] == "http://DESKTOP-ABC123:8001/sse"
    assert u["hostname_local"] == "http://DESKTOP-ABC123.local:8001/sse"
    assert u["local"] == "http://127.0.0.1:8001/sse"


def test_mcp_urls_streamable_http(monkeypatch):
    monkeypatch.setattr("settings.lan_ip", lambda: "10.0.0.8")
    monkeypatch.setattr("settings.lan_hostname", lambda: "PC")
    cfg = {"mcp_transport": "streamable-http", "mcp_host": "0.0.0.0", "mcp_port": 9001}
    u = mcp_urls(cfg)
    assert u["ip"].endswith(":9001/mcp")
    assert u["hostname_local"] == "http://PC.local:9001/mcp"
    assert u["local"] == "http://127.0.0.1:9001/mcp"


def test_mcp_urls_localhost_only():
    cfg = {"mcp_transport": "sse", "mcp_host": "127.0.0.1", "mcp_port": 8001}
    u = mcp_urls(cfg)
    assert set(u) == {"local"}
    assert u["local"] == "http://127.0.0.1:8001/sse"


def test_mcp_urls_custom_host():
    cfg = {"mcp_transport": "sse", "mcp_host": "192.168.1.10", "mcp_port": 8001}
    u = mcp_urls(cfg)
    assert u["ip"] == "http://192.168.1.10:8001/sse"
    assert "hostname_local" not in u


def test_log_rotation_fields():
    """日志轮转字段：log_max_bytes（大整数范围）/ log_backup_count 校验。"""
    assert validate_patch({"log_max_bytes": 10 * 1024 * 1024})["log_max_bytes"] == 10 * 1024 * 1024
    assert validate_patch({"log_backup_count": 5})["log_backup_count"] == 5
    assert validate_patch({"log_backup_count": 0})["log_backup_count"] == 0
    with pytest.raises(ValueError):
        validate_patch({"log_max_bytes": 600 * 1024 * 1024})  # 超 512MB 上限
    with pytest.raises(ValueError):
        validate_patch({"log_max_bytes": "abc"})
    with pytest.raises(ValueError):
        validate_patch({"log_backup_count": -1})


def test_auto_backup_fields():
    """定时自动备份字段：开关/间隔/保留份数校验。"""
    assert validate_patch({"auto_backup_enabled": 1})["auto_backup_enabled"] is True
    assert validate_patch({"auto_backup_enabled": "yes"})["auto_backup_enabled"] is True
    assert validate_patch({"auto_backup_interval_days": "3"})["auto_backup_interval_days"] == 3
    assert validate_patch({"auto_backup_keep": 10})["auto_backup_keep"] == 10
    with pytest.raises(ValueError):
        validate_patch({"auto_backup_interval_days": -1})
    with pytest.raises(ValueError):
        validate_patch({"auto_backup_keep": "abc"})


def test_update_check_fields():
    """GitHub 更新检查字段：开关/间隔小时/单位枚举校验。"""
    assert validate_patch({"update_check_enabled": 1})["update_check_enabled"] is True
    assert validate_patch({"update_check_enabled": 0})["update_check_enabled"] is False
    assert validate_patch({"update_check_interval_hours": "24"})["update_check_interval_hours"] == 24
    assert validate_patch({"update_check_interval_hours": 0})["update_check_interval_hours"] == 0
    for u in ("hour", "day", "week", "month"):
        assert validate_patch({"update_check_interval_unit": u})["update_check_interval_unit"] == u
    with pytest.raises(ValueError):
        validate_patch({"update_check_interval_unit": "minute"})
    with pytest.raises(ValueError):
        validate_patch({"update_check_interval_hours": -1})
    with pytest.raises(ValueError):
        validate_patch({"update_check_interval_hours": "abc"})
    with pytest.raises(ValueError):
        validate_patch({"update_check_interval_hours": 24.5})   # 拒绝 float 静默截断为 24
    # 上限与前端一致：最多 1 年（8760 小时），0 仅兼容旧配置
    assert validate_patch({"update_check_interval_hours": 8760})["update_check_interval_hours"] == 8760
    with pytest.raises(ValueError):
        validate_patch({"update_check_interval_hours": 8761})
    # 自动更新已移除：auto_update_enabled 不再被接受
    assert validate_patch({"auto_update_enabled": True}) == {}


# ── 配置文件存在/损坏区分与 fail-closed ──────────────────────────
def test_load_missing_creates_default(tmp_path, monkeypatch):
    """config.json 不存在时返回默认值并原子创建文件。"""
    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_initialized_paths", set())
    # 确保文件不存在
    assert not (tmp_path / "config.json").exists()
    cfg = settings_mod.load()
    assert cfg["mode"] == "local"
    assert cfg["auth_token"] == ""
    # 文件已被原子创建
    assert (tmp_path / "config.json").exists()
    # 无残留临时文件
    assert not list(tmp_path.glob("config.json.tmp.*"))


def test_load_corrupted_raises_not_fallback(tmp_path, monkeypatch):
    """损坏的 config.json 不能回退为空 auth_token 默认值，必须抛出异常 fail-closed。"""
    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    (tmp_path / "config.json").write_text("{ invalid json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="corrupted"):
        settings_mod.load()
    # get_settings 同样不回退
    monkeypatch.setattr(settings_mod, "_cache", None)
    with pytest.raises(RuntimeError):
        settings_mod.get_settings()
    # 确保不是空 token 默认值（fail-closed 避免服务器空鉴权暴露）
    try:
        settings_mod.get_settings()
    except RuntimeError as e:
        assert "corrupted" in str(e).lower()
        assert "auth_token" not in str(e) or "sekret" not in str(e)


def test_load_corrupted_not_dict_raises(tmp_path, monkeypatch):
    """config.json 为合法 JSON 但非对象（如列表）同样视为损坏。"""
    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    (tmp_path / "config.json").write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="corrupted"):
        settings_mod.load()


def test_save_atomic_and_permission_preserve(tmp_path, monkeypatch):
    """save 使用临时文件 + flush/fsync + 权限保持 + 原子替换，无残留临时文件。"""
    import json

    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    # 先创建带特定权限的旧文件（Unix 上验证权限保持）
    (tmp_path / "config.json").write_text(json.dumps({"mode": "local", "auth_token": ""}), encoding="utf-8")
    try:
        import os

        os.chmod(tmp_path / "config.json", 0o600)
        before_mode = (tmp_path / "config.json").stat().st_mode & 0o777
    except OSError:
        before_mode = None
    # 保存新配置
    out = settings_mod.save({"auth_token": "s3kret", "mode": "server"})
    assert out["auth_token"] == "s3kret"
    assert out["mode"] == "server"
    # 文件内容正确且为合法 JSON
    data = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert data["auth_token"] == "s3kret"
    # 无残留临时文件
    assert not list(tmp_path.glob("config.json.tmp.*"))
    assert not (tmp_path / "config.json.tmp").exists()
    # 权限保持（Unix）
    if before_mode is not None:
        after_mode = (tmp_path / "config.json").stat().st_mode & 0o777
        assert after_mode == before_mode
    # 缓存已更新
    assert settings_mod.get_settings()["auth_token"] == "s3kret"


def test_save_cleans_temp_on_failure(tmp_path, monkeypatch):
    """save 失败时临时文件被清理，不留下半写文件。"""
    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    # 让 json.dumps 失败以触发写入异常
    monkeypatch.setattr(settings_mod.json, "dumps", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    try:
        with pytest.raises(ValueError):
            settings_mod.save({"port": 8000})
    finally:
        monkeypatch.undo()
    # 无残留临时文件，原文件仍存在且未被截断
    assert not list(tmp_path.glob("config.json.tmp.*"))
    assert (tmp_path / "config.json").exists()
    assert (tmp_path / "config.json").read_text(encoding="utf-8") == "{}"


def test_save_can_fix_corrupted(tmp_path, monkeypatch):
    """损坏配置不可静默修复：save 必须拒绝并保留原损坏文件。"""
    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    # 写入损坏内容并记录原始字节
    (tmp_path / "config.json").write_text("{ broken", encoding="utf-8")
    before = (tmp_path / "config.json").read_bytes()
    with pytest.raises(RuntimeError, match="corrupted"):
        settings_mod.save({"auth_token": "fixed", "mode": "server"})
    # 原文件字节不变，未被 DEFAULTS 重置
    assert (tmp_path / "config.json").read_bytes() == before
    # 后续 load 仍抛错（未被修复）
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    with pytest.raises(RuntimeError):
        settings_mod.load()


def test_fernet_key_concurrent_creation(tmp_path, monkeypatch):
    """Fernet 首次密钥创建跨进程安全：并发竞争不覆盖且读取同一最终密钥，无半写文件。"""
    from concurrent.futures import ThreadPoolExecutor

    import security as sec_mod

    # 隔离 runtime_dir 到 tmp_path
    monkeypatch.setattr(sec_mod, "runtime_dir", lambda: tmp_path)
    # 也需让 paths.runtime_dir 返回 tmp_path，避免其他模块影响
    import paths as paths_mod

    monkeypatch.setattr(paths_mod, "runtime_dir", lambda: tmp_path)
    # 清理可能存在的旧密钥与锁
    for f in tmp_path.glob(".tavily-secret.key*"):
        try:
            f.unlink()
        except OSError:
            pass
    # 重置后端缓存，强制重新初始化
    monkeypatch.setattr(sec_mod, "_backend", None)
    # 并发创建
    def _create():
        # 每个线程独立初始化 FernetCipher（模拟多进程首次创建）
        c = sec_mod._FernetCipher()
        p = tmp_path / ".tavily-secret.key"
        data = p.read_bytes() if p.exists() else b""
        # 验证加解密可用
        enc = c.encrypt(b"hello")
        assert c.decrypt(enc) == b"hello"
        return data

    # 使用线程池模拟并发（跨进程锁基于文件，线程同样竞争）
    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = [ex.submit(_create) for _ in range(5)]
        file_contents = [f.result() for f in futures]
    # 所有线程读取的文件内容应相同且非空
    assert all(c == file_contents[0] and c for c in file_contents)
    # 文件存在且无残留临时文件
    assert (tmp_path / ".tavily-secret.key").exists()
    assert not list(tmp_path.glob(".tavily-secret.key.tmp.*"))
    assert not list(tmp_path.glob(".tavily-secret.key.lock"))
    # 解密/加密应正常（同一密钥）
    # 重置后端后再次创建应读取同一密钥
    monkeypatch.setattr(sec_mod, "_backend", None)
    sec_mod._FernetCipher()
    assert (tmp_path / ".tavily-secret.key").read_bytes() == file_contents[0]
    # 清理后端缓存
    monkeypatch.setattr(sec_mod, "_backend", None)


# ── 新增：严格校验未知 mode/非法类型 ─────────────────────────────
def test_load_unknown_mode_rejected(tmp_path, monkeypatch):
    import json

    import settings as settings_mod
    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    (tmp_path / "config.json").write_text(json.dumps({"mode": "cloud"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="mode"):
        settings_mod.load()
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    with pytest.raises(RuntimeError):
        settings_mod.get_settings()
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    settings_mod._fresh_fp = None
    settings_mod._fresh_ts = 0
    with pytest.raises(RuntimeError):
        settings_mod.get_settings_fresh(ttl=0)


def test_load_empty_mode_rejected(tmp_path, monkeypatch):
    import json

    import settings as settings_mod
    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    (tmp_path / "config.json").write_text(json.dumps({"mode": ""}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        settings_mod.load()


def test_load_illegal_type_rejected(tmp_path, monkeypatch):
    import json

    import settings as settings_mod
    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    # auth_token 非字符串
    (tmp_path / "config.json").write_text(json.dumps({"auth_token": 123}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        settings_mod.load()
    # host 非字符串
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    (tmp_path / "config.json").write_text(json.dumps({"host": 123}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        settings_mod.load()
    # domain 非字符串
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    (tmp_path / "config.json").write_text(json.dumps({"domain": 0}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        settings_mod.load()
    # port 非法类型（字符串而非 int 应在严格模式视为非法，但 validate_config_payload 对 port 要求 int，字符串会抛）
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    (tmp_path / "config.json").write_text(json.dumps({"port": "not-a-number"}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        settings_mod.load()


def test_get_settings_detects_external_corruption(tmp_path, monkeypatch):
    """先加载，再外部写坏，get_settings 立即抛错（fail-closed）。"""
    import json

    import settings as settings_mod
    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    monkeypatch.setattr(settings_mod, "_fresh_fp", None)
    monkeypatch.setattr(settings_mod, "_fresh_ts", 0.0)
    # 首次正常加载
    (tmp_path / "config.json").write_text(json.dumps({"mode": "local", "auth_token": "sekret"}), encoding="utf-8")
    cfg = settings_mod.get_settings()
    assert cfg["mode"] == "local"
    # 外部写坏（截断/非法 JSON）
    (tmp_path / "config.json").write_text("{ broken", encoding="utf-8")
    with pytest.raises(RuntimeError):
        settings_mod.get_settings()
    # 外部写非法 schema（合法 JSON 但非法 mode）
    (tmp_path / "config.json").write_text(json.dumps({"mode": "evil"}), encoding="utf-8")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    # 先让缓存失效（等待 mtime 变化）
    import time
    time.sleep(0.01)
    (tmp_path / "config.json").write_text(json.dumps({"mode": "evil"}), encoding="utf-8")
    with pytest.raises(RuntimeError):
        settings_mod.get_settings()


def test_config_lock_stale_reclaimed(tmp_path, monkeypatch):
    """崩溃遗留的僵死锁（旧 PID + 超阈值）应被安全回收；活跃锁不得误删。"""
    import os
    import time

    import settings as settings_mod
    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmpdir_config := tmp_path / "config.json")
    tmpdir_config.write_text("{}", encoding="utf-8")
    lock_path = settings_mod._config_lock_path()
    # 确保无旧锁
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass
    # 僵死锁：dead pid + 旧时间
    dead_pid = 999999
    lock_path.write_text(f"{dead_pid}\n{time.time() - 20}\n", encoding="utf-8")
    old = time.time() - 20
    os.utime(lock_path, (old, old))
    assert settings_mod._is_stale_lock(lock_path) is True
    lf = settings_mod._acquire_config_lock(timeout=2.0)
    assert lf is not None
    settings_mod._release_config_lock(lf)
    assert not lock_path.exists()
    # 活跃锁：当前 pid + 近期时间，不应被视为僵死
    lock_path.write_text(f"{os.getpid()}\n{time.time()}\n", encoding="utf-8")
    assert settings_mod._is_stale_lock(lock_path) is False
    lock_path.unlink(missing_ok=True)
    # 释放只能删除自己创建的锁
    lf2 = settings_mod._acquire_config_lock(timeout=2.0)
    assert lock_path.exists()
    # 在持有期间伪造其他 pid
    lock_path.write_text("999999\n999999\n", encoding="utf-8")
    settings_mod._release_config_lock(lf2)
    # 因被篡改为其他 pid，不应删除
    assert lock_path.exists()
    lock_path.unlink(missing_ok=True)


def test_fernet_invalid_key_raises(tmp_path, monkeypatch):
    """已有/非空但无效、截断、不可读的 .tavily-secret.key 必须 RuntimeError，不覆盖。"""
    import paths as paths_mod
    import security as sec_mod
    monkeypatch.setattr(sec_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(paths_mod, "runtime_dir", lambda: tmp_path)
    for f in tmp_path.glob(".tavily-secret.key*"):
        try:
            f.unlink()
        except OSError:
            pass
    monkeypatch.setattr(sec_mod, "_backend", None)
    # 先创建合法 key
    sec_mod._FernetCipher()
    key_path = tmp_path / ".tavily-secret.key"
    assert key_path.exists()
    valid = key_path.read_bytes()
    # 无效内容
    key_path.write_bytes(b"bad-invalid")
    monkeypatch.setattr(sec_mod, "_backend", None)
    with pytest.raises(RuntimeError):
        sec_mod._FernetCipher()
    assert key_path.read_bytes() == b"bad-invalid"
    # 截断空
    key_path.write_bytes(b"")
    monkeypatch.setattr(sec_mod, "_backend", None)
    with pytest.raises(RuntimeError):
        sec_mod._FernetCipher()
    assert key_path.read_bytes() == b""
    # 恢复合法后应可读
    key_path.write_bytes(valid)
    monkeypatch.setattr(sec_mod, "_backend", None)
    c2 = sec_mod._FernetCipher()
    assert c2.decrypt(c2.encrypt(b"hello")) == b"hello"
    monkeypatch.setattr(sec_mod, "_backend", None)


# ── 新增：fail-closed 删除/创建失败 ───────────────────────────────────────
def test_load_deleted_after_cache_raises(tmp_path, monkeypatch):
    """运行中 config.json 被删除：load/get_settings/get_settings_fresh 均 fail-closed 抛 RuntimeError，不回退默认。"""

    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    monkeypatch.setattr(settings_mod, "_initialized_paths", set())
    settings_mod._fresh_ts = 0.0
    settings_mod._fresh_fp = None
    # 首次正常创建
    cfg = settings_mod.load()
    assert cfg["mode"] == "local"
    assert (tmp_path / "config.json").exists()
    # 首次后缓存已建立，删除文件
    (tmp_path / "config.json").unlink()
    with pytest.raises(RuntimeError, match="missing|fail-closed"):
        settings_mod.load()
    with pytest.raises(RuntimeError):
        settings_mod.get_settings()
    settings_mod._fresh_ts = 0.0
    settings_mod._fresh_fp = None
    with pytest.raises(RuntimeError):
        settings_mod.get_settings_fresh(ttl=0)
    # 缓存不应回退为默认空 token
    try:
        settings_mod.get_settings()
    except RuntimeError as e:
        assert "missing" in str(e).lower() or "fail-closed" in str(e).lower()


def test_load_creation_failure_raises(tmp_path, monkeypatch):
    """首次默认 config 原子写失败（目录不可写/磁盘满模拟）必须 fail-closed 抛 RuntimeError。"""
    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    monkeypatch.setattr(settings_mod, "_initialized_paths", set())
    settings_mod._fresh_ts = 0.0
    settings_mod._fresh_fp = None

    def _boom(*_a, **_k):
        raise OSError("no space left on device")

    monkeypatch.setattr(settings_mod, "_atomic_write_config", _boom)
    with pytest.raises(RuntimeError):
        settings_mod.load()
    with pytest.raises(RuntimeError):
        settings_mod.get_settings()
    # 确保未返回默认的空 token
    assert not (tmp_path / "config.json").exists()


# ── 新增：配置权限真实校验 ───────────────────────────────────────────────
def test_config_permission_rejected_on_read(tmp_path, monkeypatch):
    """Unix 下 group/other 有权限的 config.json 必须拒绝，要求 0600。"""
    import json
    import os
    from pathlib import Path

    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    monkeypatch.setattr(settings_mod, "_initialized_paths", set())
    settings_mod._fresh_ts = 0.0
    settings_mod._fresh_fp = None
    (tmp_path / "config.json").write_text(json.dumps({"mode": "local", "auth_token": "sekret"}), encoding="utf-8")
    # 模拟 POSIX 权限不安全：即使在 Windows 上也通过 mock os.name 与 stat
    monkeypatch.setattr(settings_mod, "_is_posix", lambda: True)
    monkeypatch.setattr(settings_mod, "_initialized_paths", set())
    # 将文件权限设为 0o644（group 可读）
    try:
        os.chmod(tmp_path / "config.json", 0o644)
    except OSError:
        pass

    # 强制让 stat 返回 0o644
    orig_stat = Path.stat

    def fake_stat(self, *a, **k):
        st = orig_stat(self, *a, **k)
        # 伪造 mode：仅在 CONFIG_PATH 上生效
        if self == tmp_path / "config.json":
            class FakeStat:
                st_mode = (st.st_mode & ~0o777) | 0o644
                st_mtime_ns = st.st_mtime_ns
                st_size = st.st_size
                st_ino = getattr(st, "st_ino", 0)

            return FakeStat()
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)
    with pytest.raises(RuntimeError, match="permissions too open"):
        settings_mod.load()
    # get_settings 同样拒绝
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    with pytest.raises(RuntimeError):
        settings_mod.get_settings()


def test_atomic_write_permission_enforced(tmp_path, monkeypatch):
    """_atomic_write_config 必须强制 0600，chmod/验证失败抛错并保留原文件。"""
    import json
    import os
    from pathlib import Path

    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(settings_mod, "_cache", None)
    monkeypatch.setattr(settings_mod, "_cache_fp", None)
    monkeypatch.setattr(settings_mod, "_initialized_paths", set())
    settings_mod._fresh_ts = 0.0
    settings_mod._fresh_fp = None
    # 先创建合法文件 0600
    (tmp_path / "config.json").write_text(json.dumps({"mode": "local"}), encoding="utf-8")
    try:
        os.chmod(tmp_path / "config.json", 0o600)
    except OSError:
        pass
    before = (tmp_path / "config.json").read_bytes()
    # mock chmod 失败 — 用 POSIX 分支校验；同时让已存在文件在 POSIX 检查下视为安全 0600
    monkeypatch.setattr(settings_mod, "_is_posix", lambda: True)
    orig_stat_secure = Path.stat

    def fake_stat_secure(self, *a, **k):
        st = orig_stat_secure(self, *a, **k)
        if self == tmp_path / "config.json":
            class FakeStat:
                st_mode = (st.st_mode & ~0o777) | 0o600
                st_mtime_ns = st.st_mtime_ns
                st_size = st.st_size
                st_ino = getattr(st, "st_ino", 0)

            return FakeStat()
        return st

    monkeypatch.setattr(Path, "stat", fake_stat_secure)

    def boom_chmod(_p, _m):
        raise OSError("chmod failed")

    monkeypatch.setattr(settings_mod.os, "chmod", boom_chmod)
    with pytest.raises(RuntimeError, match="failed to set.*permissions"):
        settings_mod.save({"auth_token": "x"})
    # 原文件保留，未被截断或替换
    assert (tmp_path / "config.json").read_bytes() == before
    # mock 验证失败：chmod 成功但 mode 仍不安全 — 保持原文件安全，仅让 tmp 失败
    monkeypatch.setattr(settings_mod.os, "chmod", lambda _p, _m: None)
    # 恢复原始的 orig_stat_secure 的底层
    orig_stat_real = orig_stat_secure
    orig_os_stat = os.stat

    def fake_os_stat(p, *a, **k):
        s = orig_os_stat(p, *a, **k)
        if ".tmp." in str(p):
            # 伪造 tmp 权限不安全
            class S:
                st_mode = (s.st_mode & ~0o777) | 0o644
                st_mtime = s.st_mtime
                st_mtime_ns = s.st_mtime_ns
                st_size = s.st_size
                st_ino = getattr(s, "st_ino", 0)

            return S()
        return s

    # 由于 _atomic_write_config 中用 tmp.stat()，我们 mock Path.stat
    # 保留对原文件的安全伪装，同时让 tmp 返回不安全
    def fake_stat_combined(self, *a, **k):
        if self == tmp_path / "config.json":
            st = orig_stat_real(self, *a, **k)
            class FakeStat:
                st_mode = (st.st_mode & ~0o777) | 0o600
                st_mtime_ns = st.st_mtime_ns
                st_size = st.st_size
                st_ino = getattr(st, "st_ino", 0)

            return FakeStat()
        if ".tmp." in str(self):
            return fake_os_stat(str(self), *a, **k)
        return orig_stat_real(self, *a, **k)

    monkeypatch.setattr(Path, "stat", fake_stat_combined)
    with pytest.raises(RuntimeError, match="not restrictive"):
        settings_mod.save({"auth_token": "y"})
    assert (tmp_path / "config.json").read_bytes() == before


# ── 新增：stale lock TOCTOU 与 nonce 校验 ─────────────────────────────────
def test_config_lock_stale_quarantine_not_delete_active(tmp_path, monkeypatch):
    """stale 检查后直接 unlink 的 TOCTOU 必须修复：活跃锁通过 quarantine 原子隔离，不被误删。"""
    import os
    import time
    import uuid

    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    lock_path = settings_mod._config_lock_path()
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass
    # 创建一个活跃锁（当前 PID，近期时间，带 nonce）
    nonce_active = uuid.uuid4().hex
    lock_path.write_text(f"{os.getpid()}\n{time.time()}\n{nonce_active}\n", encoding="utf-8")
    assert not settings_mod._is_stale_lock(lock_path)
    # 模拟另一个进程认为锁是 stale 并尝试获取：不应直接 unlink 活跃锁
    # 让 _is_stale_lock 返回 True 的伪造：把文件时间改旧且 PID 设为 dead
    dead_pid = 999999
    lock_path.write_text(f"{dead_pid}\n{time.time() - 20}\n", encoding="utf-8")
    old = time.time() - 20
    os.utime(lock_path, (old, old))
    assert settings_mod._is_stale_lock(lock_path) is True
    # 此时若有活跃锁被重建（模拟并发），quarantine 逻辑应只 rename 僵死锁，不误删新锁
    # 构造并发：先让一个线程持有活跃锁，另一线程尝试 stale 回收
    lock_path.write_text(f"{os.getpid()}\n{time.time()}\n{nonce_active}\n", encoding="utf-8")
    # _acquire 应等待而非直接 unlink 活跃锁
    # 由于锁活跃，_acquire with short timeout 应超时而非成功
    try:
        settings_mod._acquire_config_lock(timeout=0.1)
        assert False, "should have timed out on active lock"
    except TimeoutError:
        pass
    assert lock_path.exists()
    # 内容仍为活跃锁的 nonce，未被误删
    content = lock_path.read_text(encoding="utf-8").strip().splitlines()
    assert content[2].strip() == nonce_active
    lock_path.unlink(missing_ok=True)
    # 僵死锁应能通过 quarantine 被回收并成功获取
    lock_path.write_text(f"{dead_pid}\n{time.time() - 20}\n", encoding="utf-8")
    os.utime(lock_path, (old, old))
    lf = settings_mod._acquire_config_lock(timeout=2.0)
    assert lf is not None
    settings_mod._release_config_lock(lf)
    assert not lock_path.exists()


def test_config_lock_release_requires_nonce(tmp_path, monkeypatch):
    """释放必须以 owner nonce 匹配，不能仅 PID。"""
    import os
    import time
    import uuid

    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    lock_path = settings_mod._config_lock_path()
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass
    lf = settings_mod._acquire_config_lock(timeout=2.0)
    assert lock_path.exists()
    # 篡改文件 nonce 为其他值（模拟新持有者）
    other_nonce = uuid.uuid4().hex
    lock_path.write_text(f"{os.getpid()}\n{time.time()}\n{other_nonce}\n", encoding="utf-8")
    settings_mod._release_config_lock(lf)
    # 因 nonce 不匹配，不应删除新持有者的锁
    assert lock_path.exists()
    content = lock_path.read_text(encoding="utf-8").strip().splitlines()
    assert content[2].strip() == other_nonce
    lock_path.unlink(missing_ok=True)
    # 正常释放：nonce 匹配时应删除
    lf2 = settings_mod._acquire_config_lock(timeout=2.0)
    assert lock_path.exists()
    settings_mod._release_config_lock(lf2)
    assert not lock_path.exists()


def test_config_lock_concurrent_acquire(tmp_path, monkeypatch):
    """并发获取锁：多线程竞争不应产生半写或误删，且只有 holder 能释放。"""
    from concurrent.futures import ThreadPoolExecutor

    import settings as settings_mod

    monkeypatch.setattr(settings_mod, "CONFIG_PATH", tmp_path / "config.json")
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    lock_path = settings_mod._config_lock_path()
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass

    acquired = []

    def try_acquire():
        import time

        try:
            lf = settings_mod._acquire_config_lock(timeout=1.0)
            acquired.append(lf)
            time.sleep(0.05)
            settings_mod._release_config_lock(lf)
            return True
        except TimeoutError:
            return False

    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(lambda _: try_acquire(), range(5)))
    # 至少有一个成功，锁最终被清理
    assert any(results)
    assert not lock_path.exists()
    # 无残留 quarantine
    assert not list(tmp_path.glob("config.json.lock.quarantine.*"))


def test_fernet_permission_rejected(tmp_path, monkeypatch):
    """Fernet 已有密钥文件权限不为 0600 时拒绝读取。"""
    import os
    from pathlib import Path

    import paths as paths_mod
    import security as sec_mod

    monkeypatch.setattr(sec_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(paths_mod, "runtime_dir", lambda: tmp_path)
    for f in tmp_path.glob(".tavily-secret.key*"):
        try:
            f.unlink()
        except OSError:
            pass
    monkeypatch.setattr(sec_mod, "_backend", None)
    sec_mod._FernetCipher()
    key_path = tmp_path / ".tavily-secret.key"
    assert key_path.exists()
    # 伪造 POSIX 不安全权限 — 用 _is_posix 模拟 Unix 分支
    monkeypatch.setattr(sec_mod, "_is_posix", lambda: True)
    orig_stat = Path.stat

    def fake_stat(self, *a, **k):
        st = orig_stat(self, *a, **k)
        if self == key_path:
            class FakeStat:
                st_mode = (st.st_mode & ~0o777) | 0o644
                st_mtime_ns = st.st_mtime_ns
                st_size = st.st_size
                st_ino = getattr(st, "st_ino", 0)

            return FakeStat()
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(sec_mod, "_backend", None)
    with pytest.raises(RuntimeError, match="permissions too open"):
        sec_mod._FernetCipher()
    # 恢复安全权限后可读 — 回到 Windows 行为（不校验）
    monkeypatch.setattr(Path, "stat", orig_stat)
    monkeypatch.setattr(sec_mod, "_is_posix", lambda: False)
    monkeypatch.setattr(sec_mod, "_backend", None)
    # 需要确保文件实际权限为 0600（在 Windows 上可能无效，但 fake 已移除）
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    c = sec_mod._FernetCipher()
    assert c.decrypt(c.encrypt(b"hello")) == b"hello"
    monkeypatch.setattr(sec_mod, "_backend", None)


def test_fernet_tmp_chmod_failure_cleanup(tmp_path, monkeypatch):
    """Fernet 创建临时文件 chmod/验证失败则清理并抛 RuntimeError，保留原文件不存在或不覆盖。"""
    import os

    import paths as paths_mod
    import security as sec_mod

    monkeypatch.setattr(sec_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(paths_mod, "runtime_dir", lambda: tmp_path)
    for f in tmp_path.glob(".tavily-secret.key*"):
        try:
            f.unlink()
        except OSError:
            pass
    monkeypatch.setattr(sec_mod, "_backend", None)
    # 先让 chmod 失败 — 用 POSIX 分支
    monkeypatch.setattr(sec_mod, "_is_posix", lambda: True)
    orig_chmod = os.chmod

    def boom_chmod(_p, _m):
        raise OSError("chmod failed")

    monkeypatch.setattr(sec_mod.os, "chmod", boom_chmod)
    with pytest.raises(RuntimeError, match="failed to set.*permissions"):
        sec_mod._FernetCipher()
    assert not (tmp_path / ".tavily-secret.key").exists()
    assert not list(tmp_path.glob(".tavily-secret.key.tmp.*"))
    # 恢复后应可创建 — 回到 Windows 行为，chmod 成功即不校验 0o666
    monkeypatch.setattr(sec_mod.os, "chmod", orig_chmod)
    monkeypatch.setattr(sec_mod, "_is_posix", lambda: False)
    monkeypatch.setattr(sec_mod, "_backend", None)
    c = sec_mod._FernetCipher()
    assert c.decrypt(c.encrypt(b"hello")) == b"hello"
    monkeypatch.setattr(sec_mod, "_backend", None)


def test_fernet_lock_nonce_and_quarantine(tmp_path, monkeypatch):
    """Fernet 锁的 nonce 校验与 quarantine：活跃锁不被误删，僵死锁可回收。"""
    import os
    import time
    import uuid

    import paths as paths_mod
    import security as sec_mod

    monkeypatch.setattr(sec_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(paths_mod, "runtime_dir", lambda: tmp_path)
    for f in tmp_path.glob(".tavily-secret.key*"):
        try:
            f.unlink()
        except OSError:
            pass
    monkeypatch.setattr(sec_mod, "_backend", None)
    p = tmp_path / ".tavily-secret.key"
    lock_path = sec_mod._lock_path_for_key(p)
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass
    # 活跃锁不应被 stale 回收
    nonce_active = uuid.uuid4().hex
    lock_path.write_text(f"{os.getpid()}\n{time.time()}\n{nonce_active}\n", encoding="utf-8")
    assert not sec_mod._is_stale_lock(lock_path)
    try:
        sec_mod._acquire_cross_process_lock(lock_path, timeout=0.1)
        assert False
    except TimeoutError:
        pass
    content = lock_path.read_text(encoding="utf-8").strip().splitlines()
    assert content[2].strip() == nonce_active
    lock_path.unlink(missing_ok=True)
    # 僵死锁可回收
    dead_pid = 999999
    lock_path.write_text(f"{dead_pid}\n{time.time() - 20}\n", encoding="utf-8")
    old = time.time() - 20
    os.utime(lock_path, (old, old))
    lf = sec_mod._acquire_cross_process_lock(lock_path, timeout=2.0)
    assert lf is not None
    # 篡改 nonce 后释放不应删除
    other = uuid.uuid4().hex
    lock_path.write_text(f"{os.getpid()}\n{time.time()}\n{other}\n", encoding="utf-8")
    sec_mod._release_cross_process_lock(lf, lock_path)
    assert lock_path.exists()
    lock_path.unlink(missing_ok=True)


def test_fernet_concurrent_creation_still_safe(tmp_path, monkeypatch):
    """Fernet 并发创建：多线程竞争创建密钥，权限校验与锁共同保证安全，无半写。"""
    from concurrent.futures import ThreadPoolExecutor

    import paths as paths_mod
    import security as sec_mod

    monkeypatch.setattr(sec_mod, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(paths_mod, "runtime_dir", lambda: tmp_path)
    for f in tmp_path.glob(".tavily-secret.key*"):
        try:
            f.unlink()
        except OSError:
            pass
    monkeypatch.setattr(sec_mod, "_backend", None)

    def _create():
        c = sec_mod._FernetCipher()
        p = tmp_path / ".tavily-secret.key"
        data = p.read_bytes() if p.exists() else b""
        assert c.decrypt(c.encrypt(b"hello")) == b"hello"
        return data

    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = [ex.submit(_create) for _ in range(5)]
        contents = [f.result() for f in futures]
    assert all(c == contents[0] and c for c in contents)
    assert (tmp_path / ".tavily-secret.key").exists()
    assert not list(tmp_path.glob(".tavily-secret.key.tmp.*"))
    assert not list(tmp_path.glob(".tavily-secret.key.lock.quarantine.*"))
    monkeypatch.setattr(sec_mod, "_backend", None)
