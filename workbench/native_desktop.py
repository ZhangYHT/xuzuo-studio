"""Run the native desktop while the launcher owns the workspace service."""

import os
from pathlib import Path
import subprocess
import threading
import time

from workbench import update_installer
from workbench.runtime import DataDirectoryError, grant_foreground_access


def native_executable(path):
    path = Path(path)
    if not path.is_absolute() or not path.is_file() or (os.name == "nt" and path.suffix.lower() != ".exe"):
        raise DataDirectoryError("native_desktop_missing", "找不到指定的序作原生桌面程序。请核对完整的程序路径。")
    return path.resolve(strict=True)


def verify_native_runtime(executable):
    """Load the packaged desktop without opening a window or a workspace."""
    try:
        subprocess.run([str(executable), "--check-packaged-runtime"], cwd=executable.parent, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0, timeout=25)
    except (OSError, subprocess.SubprocessError):
        raise DataDirectoryError("native_runtime_unavailable",
                                 "原生桌面组件无法启动，工作区尚未升级。请修复安装后重试。") from None


def run_native_desktop(executable, url, lease, stopped, server_thread, on_ready):
    """Supervise the window; return the verified installer it asked to run, if any."""
    # No workspace credentials cross process arguments or the control pipe.
    with subprocess.Popen(
        [str(executable), "--connect", url, "--supervised"],
        env={**os.environ, "XUZUO_INSTANCE_ID": lease.instance_id},
        cwd=executable.parent, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as child:
        ready = threading.Event()
        unavailable = threading.Event()
        pending = []
        send_lock = threading.Lock()

        def send(command):
            try:
                with send_lock:
                    child.stdin.write(command + "\n")
                    child.stdin.flush()
            except (OSError, ValueError):
                pass

        def read_child():
            try:
                for line in child.stdout:
                    message = line.strip()
                    if message == "ready":
                        ready.set()
                    elif message == "unavailable":
                        unavailable.set()
                    elif message == update_installer.UPDATE_INSTALL_CANCEL:
                        pending.clear()
                    elif message.startswith(update_installer.UPDATE_REQUEST_PREFIX):
                        installer, requested = update_installer.accept_request(message)
                        if not requested:
                            continue
                        if installer is None:
                            send(update_installer.UPDATE_INSTALL_REJECTED)
                        else:
                            pending[:] = [installer]
                            send(update_installer.UPDATE_INSTALL_ACCEPTED)
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=read_child, name="native-desktop-output", daemon=True)
        reader.start()

        def active():
            return not stopped.is_set() and not lease.stop_requested() and server_thread.is_alive()

        try:
            deadline = time.monotonic() + 25
            while active() and child.poll() is None:
                if ready.wait(0.15):
                    break
                if unavailable.is_set():
                    raise DataDirectoryError("native_desktop_unavailable", "原生窗口已打开，但无法连接本机工作区。")
                if time.monotonic() >= deadline:
                    raise DataDirectoryError("native_desktop_timeout", "原生桌面未能在启动时间内连接本机工作区。")
            if not active():
                return None
            if not ready.is_set() or child.poll() is not None:
                raise DataDirectoryError("native_desktop_failed", "原生桌面启动失败，未能打开工作台。")
            on_ready()
            while active() and child.poll() is None:
                if lease.consume_activation():
                    grant_foreground_access(child.pid)
                    send("activate")
                stopped.wait(0.15)
            if active() and child.poll() not in (None, 0):
                raise DataDirectoryError("native_desktop_failed", "原生桌面意外关闭，请查看本机启动日志。")
        finally:
            if child.poll() is None:
                send("stop")
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # This handle belongs to the child this launcher started.
                    child.terminate()
                    child.wait(timeout=5)
            reader.join(timeout=5)
    return pending[-1] if pending else None
