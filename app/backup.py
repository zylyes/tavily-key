"""data/ 目录备份与恢复。

运行时数据统一集中到 runtime_dir()/data（v0.3.0 起，见 app/paths.py），
备份 = 把关键文件打包为 zip。备份集：
  - config.json                  （配置）
  - tavily_keys.db / -wal        （Key 池与请求日志；WAL 模式下需连 wal 一起；
                                   research 任务映射与看板缓存已并入此库，见 research_store.py）
  - research_keys.json           （旧版 research 任务 → key 映射；0.15 起已迁 SQLite，条目仅兼容旧数据/旧备份）
  - research_tasks_cache.json    （旧版 research 任务看板终态缓存；同上已迁 SQLite）

注意：
  - .tavily-secret.key（Fernet 加密密钥）默认不打包：拿到备份即拿到全部明文 API Key，
    故从备份白名单排除；用户如需迁移密钥，请自行导出该文件。
  - 不备份 *-shm（sqlite WAL 的共享内存索引，可由 db+wal 重建，恢复时删除旧的）。
  - 不备份 *.log（可再生）。
  - 恢复前把现有同名文件改名为 <name>.pre-restore-<ts>，绝不静默覆盖丢数据。
  - 只解压备份集白名单内的条目，防路径穿越 / zip 炸弹。
"""
from __future__ import annotations

import time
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


def backup_to(target: str | Path | None = None) -> Path:
    """把 data/ 关键文件打包为 zip，返回生成的 zip 路径。

    - target 为空：写入系统临时目录（tavily-backup-<时间戳>.zip）。
    - target 以 .zip 结尾：直接写入该文件。
    - target 是目录：生成 <target>/tavily-backup-<时间戳>.zip。

    失败即抛异常、不产出 zip：
    - 必需文件（config.json / tavily_keys.db）缺失 → FileNotFoundError，
      避免生成无法恢复的残缺备份；
    - 生成后校验（zip 可正常打开、含全部必需条目且条目完整）失败 →
      ValueError，并删除残留 zip。

    异常与日志只含文件名/数量/路径，不包含任何文件内容（密钥等机密）。
    """
    data_dir = runtime_dir()
    # 写入前校验：必需文件缺失时直接失败，不生成残缺备份
    missing = _REQUIRED - {n for n in _REQUIRED if (data_dir / n).is_file()}
    if missing:
        raise FileNotFoundError(
            f"备份数据不完整，缺少必需文件: {', '.join(sorted(missing))}"
        )
    if target is None:
        import tempfile

        dest = Path(tempfile.gettempdir()) / time.strftime("tavily-backup-%Y%m%d-%H%M%S.zip")
    else:
        p = Path(target)
        if p.suffix.lower() == ".zip":
            dest = p
        else:
            p.mkdir(parents=True, exist_ok=True)
            dest = p / time.strftime("tavily-backup-%Y%m%d-%H%M%S.zip")
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in _BACKUP_FILES:
            src = data_dir / name
            if src.exists() and src.is_file():
                zf.write(src, arcname=name)
                written += 1
    if written == 0:
        _log.warning("备份为空：data/ 下无任何备份集文件（%s）", data_dir)
    # 生成后校验：zip 可正常打开、含全部必需条目且条目完整（CRC 校验），
    # 防止写入中断/磁盘问题留下坏备份；失败时删除残留 zip 并抛异常。
    try:
        with zipfile.ZipFile(dest) as zf:
            names = set(zf.namelist())
            missing = _REQUIRED - names
            if missing:
                raise ValueError(
                    f"备份文件生成后校验失败，缺少必需条目: {', '.join(sorted(missing))}"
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


def auto_backup(enabled: bool | None = None, interval_days: int | None = None,
                keep: int | None = None, backup_dir: Path | None = None) -> Path | None:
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
    interval_days = int(interval_days if interval_days is not None
                       else cfg.get("auto_backup_interval_days", 1))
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

    安全策略：
    - 校验 zip 含必需文件（config.json / tavily_keys.db），缺任一直接拒绝
      （避免半成品备份破坏现有数据）。
    - 只解压白名单条目，防路径穿越 / 恶意条目；.tavily-secret.key 不在白名单内，
      旧备份中的该条目也不会被解压写回（防密钥经恢复流程被覆写）。
    - 恢复前把现有同名文件改名为 <name>.pre-restore-<ts>，避免覆盖丢数据。
    - 删除旧的 -shm（WAL 共享索引可重建），避免与恢复的 db/wal 不一致。
    """
    zp = Path(zip_path)
    if not zp.exists():
        raise FileNotFoundError(f"备份文件不存在: {zp}")
    data_dir = runtime_dir()
    ts = time.strftime("%Y%m%d-%H%M%S")
    with zipfile.ZipFile(zp) as zf:
        names = {n for n in zf.namelist() if n in _BACKUP_FILES}
        missing = _REQUIRED - names
        if missing:
            raise ValueError(f"备份文件不完整，缺少必需文件: {', '.join(sorted(missing))}")
        # 先做校验（含 zip 完整性与条目可读性），再动手写盘
        payload = {}
        for name in sorted(names):
            try:
                payload[name] = zf.read(name)
            except zipfile.BadZipFile as e:  # noqa: BLE001
                raise ValueError(f"备份文件损坏: {name}: {e}") from e
        data_dir.mkdir(parents=True, exist_ok=True)
        # 删除 WAL 共享内存索引，避免与恢复的 db/wal 不一致
        for stale in ("tavily_keys.db-shm", "tavily_keys.db-wal"):
            sp = data_dir / stale
            if sp.exists() and stale not in payload:
                try:
                    sp.unlink()
                except OSError:  # noqa: BLE001
                    _log.warning("删除旧 %s 失败（可能被占用）", stale)
        restored = 0
        for name, content in payload.items():
            cur = data_dir / name
            if cur.exists():
                backup = cur.with_name(f"{name}.pre-restore-{ts}")
                try:
                    cur.rename(backup)
                except OSError as e:  # noqa: BLE001
                    raise OSError(
                        f"恢复前备份现有 {name} 失败（文件可能被占用，请先停止服务）: {e}"
                    ) from e
            (data_dir / name).write_bytes(content)
            restored += 1
    _log.info("恢复 %d 个文件，来源 %s", restored, zp)
    return restored
