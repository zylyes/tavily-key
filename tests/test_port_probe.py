"""端口监听探测测试：socket 存活检测 + psutil 进程内 PID 定位（不 spawn netstat）。"""

from types import SimpleNamespace

import port_probe


class _FakePsutil:
    CONN_LISTEN = "LISTEN"

    def __init__(self, conns=None, error=None):
        self._conns = conns or []
        self._error = error
        self.calls = []

    def net_connections(self, kind="inet"):
        self.calls.append(kind)
        if self._error is not None:
            raise self._error
        return self._conns


def _conn(port, pid, status="LISTEN"):
    return SimpleNamespace(status=status, pid=pid, laddr=("0.0.0.0", port), raddr=())


def test_find_pid_on_port_matches_listening_socket(monkeypatch):
    fake = _FakePsutil(
        [
            _conn(8000, 111, status="ESTABLISHED"),
            _conn(8001, 222),
            _conn(9000, None),  # 外部进程/Linux 非 root 无 PID 权限
            _conn(8002, 333),
        ]
    )
    monkeypatch.setattr(port_probe, "psutil", fake)
    assert port_probe.find_pid_on_port(8002) == 333
    assert fake.calls == ["tcp"]


def test_find_pid_on_port_returns_none_when_missing_or_error(monkeypatch):
    monkeypatch.setattr(port_probe, "psutil", _FakePsutil([_conn(8001, 222)]))
    assert port_probe.find_pid_on_port(9999) is None

    monkeypatch.setattr(port_probe, "psutil", _FakePsutil(error=OSError("boom")))
    assert port_probe.find_pid_on_port(8001) is None

    monkeypatch.setattr(port_probe, "psutil", None)
    assert port_probe.find_pid_on_port(8001) is None


def test_managers_use_in_process_probe_without_subprocess(monkeypatch):
    import mcp_manager
    import proxy_manager

    fake = _FakePsutil([_conn(18001, 4321)])
    monkeypatch.setattr(port_probe, "psutil", fake)

    def _no_subprocess(*_args, **_kwargs):
        raise AssertionError("端口自检不应 spawn 外部进程")

    monkeypatch.setattr("subprocess.run", _no_subprocess)
    assert mcp_manager._find_pid_on_port(18001, force=True) == 4321
    assert proxy_manager._find_pid_on_port(18001) == 4321
    assert fake.calls == ["tcp", "tcp"]


def test_is_port_open_real_socket():
    import os
    import socket

    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        assert port_probe.is_port_open("127.0.0.1", port) is True
        if port_probe.psutil is not None:
            # 真实 psutil：应能定位到本测试进程 PID
            assert port_probe.find_pid_on_port(port) == os.getpid()
    assert port_probe.is_port_open("127.0.0.1", port) is False
