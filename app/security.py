"""
API Key 加密存储 — 对称加密，支持 Windows DPAPI 与跨平台 Fernet。

存储格式带前缀标记，便于识别与迁移：
  - d1:<base64>  Windows DPAPI 密文（CryptProtectData，当前用户作用域）
  - f1:<base64>  跨平台 Fernet 密文（密钥文件 .tavily-secret.key，0600）
  - （无前缀）    旧版本明文，读取时触发就地迁移

若当前平台无可用后端（非 Windows 且未安装 cryptography），encrypt_text
抛出异常拒绝新 Key 写入（不能静默明文降级）；旧明文读取仍兼容原样返回，
可通过 available() 查询后端可用性。
"""
from __future__ import annotations

import base64
import ctypes
import os
import threading
import time
import uuid
from pathlib import Path

from paths import runtime_dir

PREFIX_DPAPI = "d1:"
PREFIX_FERNET = "f1:"


def _is_posix() -> bool:
    return os.name != "nt"


class _DPAPI:
    """Windows 系统级加密（CryptProtectData，当前用户作用域，无需额外密钥）。"""

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("DPAPI only available on Windows")
        self._crypt32 = ctypes.windll.crypt32
        self._kernel32 = ctypes.windll.kernel32
        # 64 位下必须显式声明 argtypes/restype，否则指针参数按 32 位截断
        # （与 tray.py 中 Win32 调用的踩坑一致）
        self._crypt32.CryptProtectData.argtypes = [
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
        ]
        self._crypt32.CryptProtectData.restype = ctypes.c_int
        self._crypt32.CryptUnprotectData.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p), ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
        ]
        self._crypt32.CryptUnprotectData.restype = ctypes.c_int
        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p

    def _blob(self, data: bytes) -> _DATA_BLOB:
        buf = ctypes.create_string_buffer(data, len(data))
        blob = self._DATA_BLOB()
        blob.cbData = len(data)
        blob.pbData = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
        return blob

    def encrypt(self, data: bytes) -> bytes:
        blob_in = self._blob(data)
        blob_out = self._DATA_BLOB()
        if not self._crypt32.CryptProtectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
        ):
            raise OSError("CryptProtectData failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            if blob_out.pbData:
                self._kernel32.LocalFree(blob_out.pbData)

    def decrypt(self, data: bytes) -> bytes:
        blob_in = self._blob(data)
        blob_out = self._DATA_BLOB()
        if not self._crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
        ):
            raise OSError("CryptUnprotectData failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            if blob_out.pbData:
                self._kernel32.LocalFree(blob_out.pbData)


_STALE_LOCK_THRESHOLD = 10.0
_FERNET_LOCK_NONCES: dict[str, str] = {}
_FERNET_LOCK_NONCES_LOCK = threading.Lock()


def _pid_alive(pid: int) -> bool:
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
            if err == 5:
                return True
            if err == 87:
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


def _quarantine_stale_lock(lock_path: Path) -> None:
    quarantine = lock_path.with_name(f"{lock_path.name}.quarantine.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    try:
        lock_path.rename(quarantine)
        try:
            quarantine.unlink(missing_ok=True)
        except OSError:
            pass
    except OSError:
        pass


def _lock_path_for_key(p: Path) -> Path:
    """Fernet 密钥文件的跨进程锁路径。"""
    return p.with_name(p.name + ".lock")


def _acquire_cross_process_lock(lock_path: Path, timeout: float = 5.0):
    """跨进程互斥锁（基于 O_EXCL 原子创建，阻塞至 timeout，安全处理僵死锁）。"""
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
            with _FERNET_LOCK_NONCES_LOCK:
                _FERNET_LOCK_NONCES[str(lock_path)] = nonce
            try:
                fh = os.fdopen(fd, "w")
            except Exception:
                os.close(fd)
                with _FERNET_LOCK_NONCES_LOCK:
                    _FERNET_LOCK_NONCES.pop(str(lock_path), None)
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
                raise TimeoutError(f"Timeout acquiring lock {lock_path}") from None
            time.sleep(0.02)
            continue
        except OSError:
            if lock_path.exists() and _is_stale_lock(lock_path):
                _quarantine_stale_lock(lock_path)
                continue
            if time.monotonic() - start >= timeout:
                raise TimeoutError(f"Timeout acquiring lock {lock_path}") from None
            time.sleep(0.02)
            continue


def _release_cross_process_lock(lf, lock_path: Path | None = None) -> None:
    """释放 _acquire_cross_process_lock 获取的锁（仅删除自己创建的锁，需 nonce 匹配）。"""
    if lf is None:
        return
    # 尝试从句柄获取路径与 nonce
    actual_path = lock_path
    if actual_path is None:
        try:
            name = getattr(lf, "_lock_path", None)  # type: ignore[no-redef]
            if name is not None:
                actual_path = Path(name)
            else:
                name2 = getattr(lf, "name", None)
                if name2:
                    actual_path = Path(name2)
        except Exception:
            actual_path = None
    if actual_path is None and lock_path is None:
        try:
            lf.close()
        except Exception:
            pass
        return
    expected_nonce = None
    try:
        expected_nonce = getattr(lf, "_lock_nonce", None)  # type: ignore[no-redef]
    except Exception:
        expected_nonce = None
    if expected_nonce is None and actual_path is not None:
        with _FERNET_LOCK_NONCES_LOCK:
            expected_nonce = _FERNET_LOCK_NONCES.pop(str(actual_path), None)
    elif actual_path is not None:
        with _FERNET_LOCK_NONCES_LOCK:
            _FERNET_LOCK_NONCES.pop(str(actual_path), None)
    try:
        try:
            lf.close()
        except Exception:
            pass
    finally:
        if actual_path is not None:
            try:
                if actual_path.exists():
                    try:
                        content = actual_path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
                        nonce_in_file = content[2].strip() if len(content) >= 3 else None
                        if expected_nonce is not None and nonce_in_file is not None:
                            if nonce_in_file == expected_nonce:
                                actual_path.unlink(missing_ok=True)
                        elif expected_nonce is None:
                            pass
                        else:
                            pass
                    except OSError:
                        pass
            except OSError:
                pass


class _FernetCipher:
    """跨平台加密（cryptography.fernet），密钥文件持久化在本机。"""

    def __init__(self):
        from cryptography.fernet import Fernet  # 惰性导入

        self._fernet = Fernet(self._load_or_create_key())

    def _key_path(self) -> Path:
        return runtime_dir() / ".tavily-secret.key"

    def _load_or_create_key(self) -> bytes:
        from cryptography.fernet import Fernet  # 惰性导入（与 __init__ 一致）

        p = self._key_path()
        lock_path = _lock_path_for_key(p)
        # 已存在路径：严格校验后返回，绝不能静默覆盖；先校验 POSIX 权限
        if p.exists():
            if _is_posix():
                try:
                    mode = p.stat().st_mode & 0o777
                    if mode & 0o077 != 0:
                        raise RuntimeError(f".tavily-secret.key permissions too open: {oct(mode)}; expected 0600")
                except OSError as e:
                    if isinstance(e, RuntimeError):
                        raise
                    raise RuntimeError(f".tavily-secret.key stat failed: {e}") from e
            try:
                data = p.read_bytes()
            except OSError as e:
                raise RuntimeError(f".tavily-secret.key unreadable: {e}") from e
            if not data or not data.strip():
                raise RuntimeError(".tavily-secret.key is empty or truncated")
            stripped = data.strip()
            try:
                Fernet(stripped)
            except Exception as e:
                raise RuntimeError(f".tavily-secret.key invalid Fernet key: {e}") from e
            return stripped
        lf = None
        try:
            lf = _acquire_cross_process_lock(lock_path, timeout=5.0)
            # 加锁后二次检查：竞争进程可能已创建
            if p.exists():
                if _is_posix():
                    try:
                        mode = p.stat().st_mode & 0o777
                        if mode & 0o077 != 0:
                            raise RuntimeError(f".tavily-secret.key permissions too open: {oct(mode)}; expected 0600")
                    except OSError as e:
                        if isinstance(e, RuntimeError):
                            raise
                        raise RuntimeError(f".tavily-secret.key stat failed: {e}") from e
                try:
                    data = p.read_bytes()
                except OSError as e:
                    raise RuntimeError(f".tavily-secret.key unreadable: {e}") from e
                if not data or not data.strip():
                    raise RuntimeError(".tavily-secret.key is empty or truncated")
                stripped = data.strip()
                try:
                    Fernet(stripped)
                except Exception as e:
                    raise RuntimeError(f".tavily-secret.key invalid Fernet key: {e}") from e
                return stripped
            key = Fernet.generate_key()
            tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
            # 原子写入：临时文件 + flush/fsync + 权限保持 + 原子替换
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                with open(tmp, "wb") as f:
                    f.write(key)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                try:
                    os.chmod(tmp, 0o600)
                except OSError as e:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise RuntimeError(f"failed to set key file permissions: {e}") from e
                if _is_posix():
                    try:
                        mode = tmp.stat().st_mode & 0o777
                        if mode & 0o077 != 0:
                            try:
                                tmp.unlink(missing_ok=True)
                            except OSError:
                                pass
                            raise RuntimeError(f"key file permissions not restrictive enough: {oct(mode)}")
                    except OSError as e:
                        # 已在上面处理权限不足的清理，stat 失败也视为失败
                        if isinstance(e, RuntimeError):
                            raise
                        try:
                            tmp.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise RuntimeError(f"failed to verify key file permissions: {e}") from e
                # 原子替换（Windows 上 replace 会覆盖目标）
                tmp.replace(p)
                # 目录 fsync（Unix）保证 rename 落盘
                try:
                    if _is_posix():
                        dir_fd = os.open(str(p.parent), os.O_DIRECTORY)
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
            return key
        finally:
            _release_cross_process_lock(lf, lock_path)

    def encrypt(self, data: bytes) -> bytes:
        return self._fernet.encrypt(data)

    def decrypt(self, data: bytes) -> bytes:
        return self._fernet.decrypt(data)


_backend = None
_backend_lock = threading.Lock()


def _get_backend():
    """惰性初始化加密后端：Windows 优先 DPAPI，其次 Fernet；均不可用时为 None。"""
    global _backend
    if _backend is None:
        with _backend_lock:
            if _backend is None:
                if os.name == "nt":
                    try:
                        _backend = _DPAPI()
                    except Exception:  # noqa: BLE001
                        _backend = None
                if _backend is None:
                    try:
                        _backend = _FernetCipher()
                    except Exception:  # noqa: BLE001
                        _backend = None
    return _backend


def available() -> bool:
    """当前平台是否存在可用的加密后端。"""
    return _get_backend() is not None


def encrypt_text(plain: str) -> str:
    """加密字符串；无可用后端时抛出异常拒绝写入（不能静默明文降级）。

    保留旧明文读取兼容性：decrypt_text 在无后端时仍原样返回。
    """
    if not plain:
        return plain
    backend = _get_backend()
    if backend is None:
        raise RuntimeError("Encryption backend unavailable; refusing to store plaintext")
    payload = backend.encrypt(plain.encode("utf-8"))
    b64 = base64.b64encode(payload).decode("ascii")
    if isinstance(backend, _DPAPI):
        return PREFIX_DPAPI + b64
    return PREFIX_FERNET + b64


def decrypt_text(stored: str) -> str:
    """解密存储值；无前缀（旧明文）或后端不匹配时原样返回。"""
    if not stored:
        return stored
    backend = _get_backend()
    if backend is None:
        return stored
    if stored.startswith(PREFIX_DPAPI) and isinstance(backend, _DPAPI):
        raw = base64.b64decode(stored[len(PREFIX_DPAPI):])
        return backend.decrypt(raw).decode("utf-8")
    if stored.startswith(PREFIX_FERNET) and isinstance(backend, _FernetCipher):
        raw = base64.b64decode(stored[len(PREFIX_FERNET):])
        return backend.decrypt(raw).decode("utf-8")
    return stored


def is_ciphertext(stored: str) -> bool:
    """是否为已加密存储值（带前缀）。"""
    return stored.startswith((PREFIX_DPAPI, PREFIX_FERNET))
