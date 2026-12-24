"""API 路由：部署设置 / 开机自启 / 数据备份与恢复。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Body, Request
from fastapi.responses import FileResponse, JSONResponse

router = APIRouter()

MAX_RESTORE_SIZE = 256 * 1024 * 1024


@router.get("/api/settings")
def api_settings_get():
    import autostart
    from dashboard import get_settings
    from settings import mcp_url, public_url

    s = get_settings()
    s["autostart"] = autostart.is_enabled()  # 以注册表实际状态为准
    return {"ok": True, "settings": s, "public_url": public_url(s), "mcp_url": mcp_url(s)}


@router.post("/api/settings")
def api_settings_set(payload: dict = Body(...)):
    import autostart
    from dashboard import _api_cache
    from settings import mcp_url, public_url, validate_patch
    from settings import save as save_settings

    try:
        allowed = validate_patch(payload)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(e)})
    if "autostart" in allowed:
        autostart.set_enabled(allowed["autostart"])  # 同步写入注册表
    s = save_settings(allowed)
    # 配置可能影响服务地址/端口/令牌：清空全部 API 缓存
    _api_cache.clear()
    return {"ok": True, "settings": s, "public_url": public_url(s), "mcp_url": mcp_url(s)}


@router.get("/api/autostart")
def api_autostart_get():
    import autostart

    return {"ok": True, "enabled": autostart.is_enabled(), "command": autostart.command()}


@router.post("/api/autostart")
def api_autostart_set(payload: dict = Body(...)):
    import autostart

    enabled = bool(payload.get("enabled"))
    autostart.set_enabled(enabled)
    return {"ok": True, "enabled": autostart.is_enabled()}


@router.post("/api/backup")
def api_backup():
    """打包 data/ 关键文件为 zip 下载（配置/Key/密钥/缓存）。"""
    from backup import backup_to

    try:
        dest = backup_to()
        return FileResponse(str(dest), media_type="application/zip", filename=dest.name)
    except RuntimeError as e:
        msg = str(e).lower()
        if "already in progress" in msg or "maintenance" in msg:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=503)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@router.post("/api/restore")
async def api_restore(request: Request):
    """从上传的备份 zip 恢复 data/。

    - 限制上传体积 256 MiB（先检查 Content-Length，再分块流式写入临时文件，超限立即拒绝并清理）
    - 使用 UUID 临时文件，finally 清理
    - 维护闸门：恢复前设置 maintenance，停止后台循环与子进程，关闭连接；
      完成/失败都清除 maintenance，防止并发 restore
    - 跨进程保护由 backup.restore_from 内部的跨进程锁/维护标记保证
    """
    import tempfile
    import uuid

    from backup import restore_from
    from dashboard import (
        _api_cache,
        _restore_lock,
        enter_maintenance,
        exit_maintenance,
        mcp_manager,
        pool,
        proxy_manager,
    )
    from settings import reload as reload_settings

    # 并发恢复防护：非阻塞获取锁，失败返回 409
    if not _restore_lock.acquire(blocking=False):
        return JSONResponse(status_code=409, content={"ok": False, "error": "restore already in progress"})
    enter_maintenance()
    tmp: Path | None = None
    try:
        # Content-Length 预检（避免超大请求直接读）
        clen = request.headers.get("content-length")
        if clen is not None:
            try:
                if int(clen) > MAX_RESTORE_SIZE:
                    return JSONResponse({"ok": False, "error": "backup too large"}, status_code=413)
            except (ValueError, TypeError):
                pass

        # 分块流式写入临时文件，超限立即拒绝并清理（不使用 await request.body()）
        tmp = Path(tempfile.gettempdir()) / f"tavily-restore-{uuid.uuid4().hex}.zip"
        total = 0
        try:
            with open(tmp, "wb") as f:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_RESTORE_SIZE:
                        break
                    f.write(chunk)
        except Exception as e:  # noqa: BLE001
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                tmp = None
            return JSONResponse({"ok": False, "error": f"上传失败: {e}"}, status_code=400)

        if total > MAX_RESTORE_SIZE:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                tmp = None
            return JSONResponse({"ok": False, "error": "backup too large"}, status_code=413)

        if total == 0 or tmp is None or not tmp.exists() or tmp.stat().st_size == 0:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                tmp = None
            return JSONResponse({"ok": False, "error": "请选择备份文件"}, status_code=400)

        mcp_manager.stop()
        proxy_manager.stop()
        pool.close_all_connections()
        # research 存储与 KeyPool 共用同一 SQLite 文件，同样需先释放句柄
        try:
            from mcp_server import research_store
            research_store.close_all_connections()
        except Exception:
            pass
        try:
            n = restore_from(tmp)
        except RuntimeError as e:
            msg = str(e).lower()
            if "already in progress" in msg:
                return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
            if "maintenance" in msg or "corrupted" in msg:
                return JSONResponse({"ok": False, "error": str(e)}, status_code=503)
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
        reload_settings()
        # 恢复后重置进程内运行时状态：限流桶/用量缓存/重计算缓存（数据库可能
        # 换了 key 集合与用量），并广播失效信号让子进程同步清缓存
        pool.reset_runtime_state()
        _api_cache.clear()
        return {"ok": True, "restored": n}
    except Exception as e:  # noqa: BLE001
        msg = str(e).lower()
        if "already in progress" in msg:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
        if "maintenance" in msg or "corrupted" in msg:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=503)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        exit_maintenance()
        try:
            _restore_lock.release()
        except Exception:
            pass
