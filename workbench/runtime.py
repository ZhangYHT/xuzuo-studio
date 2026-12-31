"""Own local process discovery without persisting browser or HTTP credentials.

The lock belongs to the selected data directory, so isolated smoke runs cannot
take over a user's workspace. Discovery and stop requests contain public process
metadata only; the operating system releases the exclusive lock after a crash.
"""

import errno
from http.client import HTTPConnection, HTTPException
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4

from workbench.version import APP_ID, NATIVE_CANDIDATE_ID, VERSION


class DataDirectoryError(RuntimeError):
    """Report an unreadable saved location without exposing registry contents."""

    def __init__(self, code, message=None):
        self.code = code
        super().__init__(message or "无法读取已保存数据位置。请检查目录配置或读取权限，或使用 --data-dir 指定原数据目录后重试。")


def is_native_candidate():
    return getattr(sys, "frozen", False) and (resource_directory() / "workbench" / "native-candidate.marker").is_file()


def installation_id():
    return NATIVE_CANDIDATE_ID if is_native_candidate() else APP_ID


def workspace_preference_path():
    local = os.environ.get("LOCALAPPDATA")
    root = Path(local) if local else Path.home() / "AppData" / "Local"
    return root / (installation_id() + "-location") / "workspace.json"


def saved_workspace():
    path = workspace_preference_path()
    if not path.exists():
        return None
    value = _read_json(path)
    if not value or not all(isinstance(value.get(k), str) and value[k] for k in ("id", "path", "configured_path")):
        raise DataDirectoryError("workspace_preference_invalid", f"工作区位置记录无法读取：{path}。请检查或还原位置记录。")
    return value


def locate_workspace(directory, *, required=False, recover=None):
    from workbench.workspace import failure, inspect_workspace
    pin = saved_workspace()
    configured = directory.resolve()
    if recover:
        if not pin:
            raise failure("workspace_identity_unknown", configured, "尚未登记原工作区身份，无法核对找回目录。")
        selected = recover.resolve()
    elif pin and Path(pin["configured_path"]) == configured:
        selected = Path(pin["path"])
    else:
        selected = configured
    info = inspect_workspace(selected)
    if not info and (required or pin):
        raise failure("workspace_missing", selected, "原工作区缺失，请确认数据盘已连接。")
    if pin and (not info or info["id"] != pin["id"]):
        raise failure("workspace_identity_mismatch", selected, f"此处的数据身份与原工作区 {pin['path']} 不一致。")
    return selected


def remember_workspace(directory, configured, workspace_id):
    data = {"path": str(directory), "configured_path": str(configured.resolve()), "id": workspace_id}
    if saved_workspace() != data:
        _write_json(workspace_preference_path(), data)


def default_data_directory():
    configured = _configured_data_directory()
    if configured is not None:
        return configured
    local = os.environ.get("LOCALAPPDATA")
    root = Path(local) if local else Path.home() / "AppData" / "Local"
    return root / installation_id()


def _configured_data_directory():
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        raise DataDirectoryError("registry_unavailable") from None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\" + installation_id()) as key:
            value, kind = winreg.QueryValueEx(key, "DataDirectory")
    except FileNotFoundError:
        return None
    except OSError:
        raise DataDirectoryError("data_directory_unreadable") from None
    try:
        if kind not in {winreg.REG_SZ, winreg.REG_EXPAND_SZ} or not isinstance(value, str):
            raise DataDirectoryError("data_directory_invalid")
        if kind == winreg.REG_EXPAND_SZ:
            value = winreg.ExpandEnvironmentStrings(value)
        if not isinstance(value, str) or not value.strip():
            raise DataDirectoryError("data_directory_invalid")
        target = Path(value)
        invalid_part = any(part.endswith((" ", ".")) or any(character in '<>:"|?*' or ord(character) < 32 for character in part)
                           for part in target.parts[1:])
        if "\0" in value or not target.is_absolute() or target.is_reserved() or invalid_part:
            raise DataDirectoryError("data_directory_invalid")
        return target
    except OSError:
        raise DataDirectoryError("data_directory_unreadable") from None
    except (TypeError, ValueError):
        raise DataDirectoryError("data_directory_invalid") from None


def resource_directory():
    # PyInstaller preserves __file__ relative to its read-only resource bundle.
    return Path(__file__).resolve().parent.parent


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix="instance-", suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            json.dump(value, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and temporary.exists():
            temporary.unlink()


def _read_json(path):
    try:
        if path.stat().st_size > 4096:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def workspace_token_path(directory):
    return Path(directory) / ".runtime" / "workspace-token"


def write_workspace_token(directory, token):
    """Publish the per-process loopback credential only in the workspace runtime dir."""
    if not isinstance(token, str) or not token:
        raise ValueError("workspace token must be non-empty text")
    path = workspace_token_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".workspace-token-{uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(token)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def read_workspace_token(directory):
    try:
        value = workspace_token_path(directory).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def remove_workspace_token(directory, token=None):
    path = workspace_token_path(directory)
    try:
        current = path.read_text(encoding="utf-8").strip()
        if token is not None and current != token:
            return
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _loopback_url(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or
                parsed.username is not None or parsed.password is not None or
                parsed.path not in {"", "/"} or parsed.query or parsed.fragment or
                not parsed.port):
            return None
        return f"http://127.0.0.1:{parsed.port}"
    except ValueError:
        return None


def service_responds(url, instance_id, timeout=0.7):
    url = _loopback_url(url)
    if not url:
        return False
    connection = HTTPConnection("127.0.0.1", urlsplit(url).port, timeout=timeout)
    try:
        # Discovery is strictly loopback HTTP; no proxy, redirects or unrelated
        # HTTPS certificate setup is needed to contact this process.
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        if response.status != 200:
            return False
        value = json.loads(response.read(4096).decode("utf-8"))
        return isinstance(value, dict) and value.get("service") == APP_ID and value.get("instance_id") == instance_id
    except (OSError, ValueError, UnicodeError, HTTPException) as exc:
        logging.getLogger("xuzuo.launcher").info("本机健康检查未通过，类型 %s", type(exc).__name__)
        return False
    finally:
        connection.close()


def running_instance(directory, check=service_responds):
    value = _read_json(Path(directory) / ".runtime" / "instance.json")
    if not value:
        return None
    pid, url = value.get("pid"), _loopback_url(value.get("url"))
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not url:
        return None
    instance_id = value.get("instance_id")
    mode = value.get("mode")
    if (not isinstance(instance_id, str) or len(instance_id) != 32
            or any(c not in "0123456789abcdef" for c in instance_id)
            or mode not in ("desktop", "headless") or not check(url, instance_id)):
        return None
    return {"pid": pid, "url": url, "version": str(value.get("version", "")), "mode": mode, "instance_id": instance_id}


def wait_for_instance(directory, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = running_instance(directory)
        if value:
            return value
        time.sleep(0.1)
    return None


def request_stop(directory, timeout=10.0, *, expected_instance=None):
    directory = Path(directory)
    value = running_instance(directory)
    if value is None or expected_instance is not None and value["instance_id"] != expected_instance:
        return False
    _write_json(directory / ".runtime" / "stop.json", {"pid": value["pid"], "instance_id": value["instance_id"]})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = _read_json(directory / ".runtime" / "instance.json")
        if current is None or current.get("instance_id") != value["instance_id"]:
            return True
        time.sleep(0.1)
    raise RuntimeError("退出请求已提交，工作台尚未完成关闭，请稍后重试")


def grant_foreground_access(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        user.AllowSetForegroundWindow.restype = wintypes.BOOL
        user.AllowSetForegroundWindow(pid)


def request_activation(directory, pid, instance_id=None):
    """Ask the verified existing owner to raise its native window."""
    instance = running_instance(directory)
    if (instance is None or instance["pid"] != pid or instance["mode"] == "headless"
            or instance_id is not None and instance["instance_id"] != instance_id):
        return False
    # Windows can decline the foreground permission. The owner can still alert.
    grant_foreground_access(pid)
    _write_json(Path(directory) / ".runtime" / "activate.json", {"pid": pid, "instance_id": instance["instance_id"]})
    return True


class InstanceLease:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.runtime = self.directory / ".runtime"
        self.stream = None
        self.pid = os.getpid()
        self.instance_id = uuid4().hex

    def acquire(self):
        if self.stream is not None:
            return True
        self.runtime.mkdir(parents=True, exist_ok=True)
        stream = (self.runtime / "instance.lock").open("a+b")
        if stream.seek(0, os.SEEK_END) == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            stream.close()
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return False
            raise
        self.stream = stream
        # A stop request left by an earlier process must never stop this owner.
        for name in ("stop.json", "activate.json"):
            (self.runtime / name).unlink(missing_ok=True)
        return True

    def acquire_after_stop(self, previous_instance, timeout=3.0):
        deadline = time.monotonic() + timeout
        while not self.acquire():
            current = _read_json(self.runtime / "instance.json")
            if (current and current.get("instance_id") != previous_instance) or time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    def publish(self, port, *, headless=False):
        if self.stream is None:
            raise RuntimeError("尚未取得工作空间运行锁")
        value = {"pid": self.pid, "url": f"http://127.0.0.1:{port}", "version": VERSION,
                 "instance_id": self.instance_id, "mode": "headless" if headless else "desktop"}
        _write_json(self.runtime / "instance.json", value)
        return value

    def stop_requested(self):
        value = _read_json(self.runtime / "stop.json")
        return bool(value and value.get("pid") == self.pid and value.get("instance_id") == self.instance_id)

    def consume_activation(self):
        path = self.runtime / "activate.json"
        value = _read_json(path)
        if not value or value.get("pid") != self.pid or value.get("instance_id") != self.instance_id:
            return False
        path.unlink(missing_ok=True)
        return True

    def _remove_owned_metadata(self, path):
        deadline = time.monotonic() + 0.5
        while True:
            try:
                if path.stat().st_size > 4096:
                    return
                try:
                    value = json.loads(path.read_text(encoding="utf-8"))
                except (ValueError, UnicodeError):
                    return
                if not isinstance(value, dict) or value.get("pid") != self.pid:
                    return
                path.unlink(missing_ok=True)
                return
            except FileNotFoundError:
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                # Windows readers briefly prevent unlink. Recheck ownership on
                # every retry, while this process still owns the workspace lock.
                time.sleep(0.01)

    def close(self):
        if self.stream is None:
            return
        try:
            for name in ("instance.json", "stop.json", "activate.json"):
                self._remove_owned_metadata(self.runtime / name)
        finally:
            if os.name == "nt":
                import msvcrt
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
            self.stream.close()
            self.stream = None


class InstallationGuard:
    """Let Inno Setup detect this user's running launcher during replacement."""

    def __init__(self):
        self.handle = None
        self.kernel = None

    def acquire(self):
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        self.kernel.CreateMutexW.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.handle = self.kernel.CreateMutexW(None, False, "Local\\" + installation_id())
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None
