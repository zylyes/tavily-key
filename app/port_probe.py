"""端口监听探测 — socket 存活检测 + psutil 定位监听进程 PID。

替代反复 spawn `netstat -ano` 外部命令：psutil 在 Windows 走
GetExtendedTcpTable、Linux 走 /proc，均为进程内调用，无子进程开销。
"""

from __future__ import annotations

import socket

try:
    import psutil
except ImportError:  # pragma: no cover - requirements 已声明，缺失时降级为仅 socket 探测
    psutil = None


def is_port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """检查端口是否已被监听（socket 连接探测）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_pid_on_port(port: int) -> int | None:
    """查找监听指定 TCP 端口的进程 PID。

    每次实时查询 psutil.net_connections（进程内枚举，开销远低于 spawn
    netstat），不做短 TTL 缓存，避免与前端 5 秒轮询错配导致缓存失效或
    返回过期 PID。psutil 不可用 / 无权限 / 查询异常时返回 None。
    """
    if psutil is None:
        return None
    try:
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.pid and conn.laddr and conn.laddr[1] == port:
                return int(conn.pid)
    except Exception:  # noqa: BLE001 - 权限不足/平台差异等降级为未知 PID
        return None
    return None
