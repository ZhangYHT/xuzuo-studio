"""Desktop entry point; headless mode never opens a browser or native window."""

import argparse
import errno
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sys
import threading
import traceback

from workbench import update_installer
from workbench.errors import DomainError
from workbench.runtime import (
    DataDirectoryError, InstallationGuard, InstanceLease, default_data_directory, request_activation, request_stop,
    wait_for_instance, _configured_data_directory, is_native_candidate, locate_workspace, remove_workspace_token,
    remember_workspace, write_workspace_token,
)
from workbench.version import VERSION


def create_server(directory, port, factory=None, *, start_workers=True, native_handoff=False, native_host=False):
    if factory is None:
        from functools import partial
        from server import WorkbenchServer
        factory = partial(WorkbenchServer, start_workers=start_workers, native_handoff=native_handoff,
                          native_host=native_host)
    try:
        return factory(("127.0.0.1", port), directory)
    except OSError as exc:
        if port and (exc.errno in {errno.EADDRINUSE, errno.EACCES} or
                     getattr(exc, "winerror", None) in {10048, 10013}):
            return factory(("127.0.0.1", 0), directory)
        raise


def configure_logging(directory):
    target = directory / "logs"
    target.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(target / "launcher.log", maxBytes=1_000_000,
                                  backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger = logging.getLogger("xuzuo.launcher")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    return logger, handler


def emit(event, **values):
    if sys.stdout is not None:
        print(json.dumps({"event": event, **values}, ensure_ascii=False), flush=True)


def run_headless(lease, stopped, thread):
    def watch_input():
        try:
            if sys.stdin is not None:
                for line in sys.stdin:
                    if line.strip().lower() in {"exit", "quit", "stop"}:
                        stopped.set()
                        return
        except (OSError, ValueError):
            pass

    threading.Thread(target=watch_input, name="launcher-input", daemon=True).start()
    while thread.is_alive() and not stopped.wait(0.2):
        if lease.stop_requested():
            return


def confirm_desktop_switch():
    """The GUI may replace an explicitly started headless owner only on request."""
    if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        raise DataDirectoryError("workspace_headless", "此工作区正在无界面运行。请从原诊断窗口输入 stop，或用原启动器的 --headless --stop 选项正常结束，再打开桌面工作台。")
    from ctypes import windll
    return windll.user32.MessageBoxW(None,
        "此工作区正在无界面运行。现在结束该服务并打开桌面工作台吗？\n\n如有正在执行的投稿，请先等它完成。选择“否”可继续无界面运行。",
        "序作 · 打开桌面工作台", 0x124) == 6


def run_application(args, server_factory=None):
    candidate = is_native_candidate()
    native_release = getattr(sys, "_xuzuo_native_release", False)
    if candidate or (native_release and args.headless):
        args.no_workers = True
    packaged_native = Path(sys.executable).parent / "native" / "Xuzuo.Desktop.exe"
    native_path = args.native_desktop
    if (candidate or native_release) and native_path is None and not (
            args.headless or args.stop or args.rollback_report or args.restore_previous_to):
        native_path = packaged_native
    if native_path is not None:
        from workbench.native_desktop import native_executable
        native = native_executable(native_path)
    else:
        native = None
    implicit = args.data_dir is None
    if args.data_dir is None:
        args.data_dir = default_data_directory()
    directory = args.data_dir.resolve()
    configured = directory
    manage_location = implicit or args.saved_workspace or args.recover_workspace is not None
    if args.stop:
        if manage_location:
            directory = locate_workspace(directory, required=True)
        stopped = request_stop(directory)
        emit("stopped" if stopped else "not_running")
        return 0
    if args.rollback_report or args.restore_previous_to:
        from workbench.workspace import checked_path, rollback_report, restore_previous
        if manage_location:
            directory = locate_workspace(directory, required=True)
        if args.restore_previous_to:
            lease = InstanceLease(directory)
            if not (directory / "workbench.sqlite3").is_file() or not lease.acquire():
                raise DataDirectoryError("workspace_busy", "请先关闭这个工作区，再生成回退副本。")
            try:
                emit("rollback_copy", **restore_previous(directory, args.restore_previous_to))
            finally:
                lease.close()
        else:
            from workbench.runtime import _write_json
            report = rollback_report(directory)
            # The packaged Windows GUI executable may have no attached console.
            report_path = checked_path(directory / "logs" / "rollback-report.json", directory)
            _write_json(report_path, report)
            emit("rollback_report", report_path=str(report_path), **report)
        return 0
    # Existing 0.4 shortcuts also carry --data-dir. An explicit unrelated test
    # workspace remains independent of an unavailable Windows preference.
    try:
        registered = _configured_data_directory()
    except DataDirectoryError:
        if implicit:
            raise
        registered = None
    matches_registry = registered is not None and registered.resolve() == directory
    manage_location |= matches_registry
    if manage_location:
        directory = locate_workspace(directory, required=bool(matches_registry or args.saved_workspace),
                                     recover=args.recover_workspace)
    if native_release:
        from workbench.workspace import SCHEMA, inspect_workspace
        existing = inspect_workspace(directory)
        if existing is not None and existing["version"] < SCHEMA:
            from workbench.native_desktop import native_executable, verify_native_runtime
            verify_native_runtime(native or native_executable(packaged_native))
    lease = InstanceLease(directory)
    if not lease.acquire():
        reuse_logger, reuse_handler = configure_logging(directory)
        try:
            existing = wait_for_instance(directory)
            if existing is None:
                raise DataDirectoryError("workspace_owner_unverified", "无法核实此工作区的运行实例。若旧版本仍在运行，请先从原窗口或原启动器退出。")
            if not args.headless and existing["mode"] == "headless":
                if not confirm_desktop_switch():
                    return 0
                previous = existing["instance_id"]
                if not request_stop(directory, expected_instance=previous) or not lease.acquire_after_stop(previous):
                    raise DataDirectoryError("workspace_owner_changed", "工作区实例已变更，请重新打开工作台。")
            else:
                if not args.headless and not request_activation(directory, existing["pid"], existing["instance_id"]):
                    raise DataDirectoryError("workspace_owner_changed", "工作区实例已变更，请重新打开工作台。")
                emit("reused", **{k: existing[k] for k in ("pid", "url", "version")})
                return 0
        finally:
            reuse_logger.removeHandler(reuse_handler)
            reuse_handler.close()

    server = None
    thread = None
    pending_update = None
    workspace_token = None
    guard = InstallationGuard()
    logger = handler = None
    stopped = threading.Event()
    previous_signals = {}
    try:
        logger, handler = configure_logging(directory)
        guard.acquire()
        native_handoff = native is not None and not args.no_workers
        prepare_upgrade = native_handoff or native_release
        try:
            server = create_server(directory, args.port, server_factory, start_workers=native is None and not args.no_workers,
                                   native_handoff=prepare_upgrade, native_host=bool(native or native_release or candidate))
        except DomainError as exc:
            if prepare_upgrade and exc.code == "workspace_busy":
                raise DataDirectoryError(exc.code, str(exc)) from None
            raise
        if args.no_workers:
            server.dispatch_mode = "isolated"
        elif native is not None:
            server.dispatch_mode = "starting"
        if native_handoff:
            try:
                disarmed = server.store.prepare_native_handoff()
            except DomainError as exc:
                raise DataDirectoryError(exc.code, str(exc)) from None
            logger.info("原生桌面交接已核对，已撤回 %d 项旧计划的执行许可", disarmed)
        if manage_location and hasattr(server, "store"):
            remember_workspace(directory, configured, server.store.workspace_id)
        candidate_token = getattr(server, "workspace_token", None)
        if isinstance(candidate_token, str) and candidate_token:
            workspace_token = candidate_token
            write_workspace_token(directory, workspace_token)

        def serve():
            try:
                server.serve_forever(poll_interval=0.2)
            except Exception:
                logger.exception("本机服务异常停止")
            finally:
                stopped.set()

        server.instance_id = lease.instance_id
        thread = threading.Thread(target=serve, name="xuzuo-http", daemon=True)
        thread.start()
        info = lease.publish(server.server_address[1], headless=args.headless)
        logger.info("工作台启动，版本 %s，本机端口 %s", VERSION, server.server_address[1])
        emit("ready", **{k: info[k] for k in ("pid", "url", "version")})
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_signals[signum] = signal.signal(signum, lambda number, frame: stopped.set())
        if native is not None:
            from workbench.native_desktop import run_native_desktop
            def desktop_ready():
                if not args.no_workers:
                    server.start_background_workers()
                    server.dispatch_mode = "ready"
                emit("desktop_ready")
            previous_token = os.environ.get("XUZUO_WORKSPACE_TOKEN")
            if workspace_token:
                os.environ["XUZUO_WORKSPACE_TOKEN"] = workspace_token
            try:
                pending_update = run_native_desktop(native, info["url"], lease, stopped, thread, desktop_ready)
            finally:
                if previous_token is None:
                    os.environ.pop("XUZUO_WORKSPACE_TOKEN", None)
                else:
                    os.environ["XUZUO_WORKSPACE_TOKEN"] = previous_token
        elif args.headless:
            run_headless(lease, stopped, thread)
        else:
            raise DataDirectoryError(
                "desktop_required",
                "当前版本只提供原生桌面窗口。请用 --native-desktop 指定 Xuzuo.Desktop.exe，"
                "或使用 --headless 只运行本机服务。")
    finally:
        stopped.set()
        if server is not None:
            if thread is not None and thread.is_alive():
                server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=10)
        if workspace_token:
            remove_workspace_token(directory, workspace_token)
        for signum, previous in previous_signals.items():
            signal.signal(signum, previous)
        lease.close()
        guard.close()
        if logger is not None:
            logger.info("工作台已关闭")
            logger.removeHandler(handler)
            handler.close()
        emit("closed")
    # The window exits before the installer can replace the running program files.
    # The detached helper waits for this process, installs, then reopens the workspace.
    if pending_update is not None:
        try:
            emit("update_scheduled", **update_installer.schedule_update(pending_update))
        except Exception:
            emit("update_schedule_error", message="无法启动更新安装程序。")
    return 0


def arguments(argv=None):
    parser = argparse.ArgumentParser(description="序作桌面启动器")
    interface = parser.add_mutually_exclusive_group()
    interface.add_argument("--headless", action="store_true", help="无界面运行，供诊断或自动验收")
    interface.add_argument("--native-desktop", type=Path, metavar="程序", help="通过指定的原生桌面程序打开工作区")
    parser.add_argument("--no-workers", action="store_true", help="启动本机服务时暂停后台任务，供隔离验收")
    parser.add_argument("--no-browser", action="store_true", help="保留旧诊断命令兼容性")
    parser.add_argument("--stop", action="store_true", help="正常停止同一数据目录的工作台")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--saved-workspace", action="store_true", help="打开安装时已配置的原工作区")
    parser.add_argument("--recover-workspace", type=Path, metavar="目录", help="按已登记的身份找回移动后的原工作区")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--rollback-report", action="store_true", help="核对升级后新增的投稿、回执和采集事件")
    modes.add_argument("--restore-previous-to", type=Path, metavar="新目录", help="在全新目录中生成已暂停执行的旧版副本")
    parser.add_argument("--port", type=int, default=4173, help="首选本机端口，占用时选择空闲端口")
    parser.add_argument("--version", action="version", version=VERSION)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("端口须在 0 至 65535 之间")
    if args.native_desktop and (args.stop or args.rollback_report or args.restore_previous_to):
        parser.error("原生桌面打开模式不能与退出或回退命令同时使用")
    if args.no_workers and not (args.headless or args.native_desktop):
        parser.error("暂停后台任务仅用于无界面或原生桌面验收")
    return args


def main(argv=None):
    args = None
    try:
        args = arguments(argv)
        return run_application(args)
    except Exception as exc:
        if isinstance(exc, DataDirectoryError):
            message = str(exc)
            logging.getLogger("xuzuo.launcher").error("工作台启动或退出失败，错误代码 %s", exc.code)
            emit("error", message=message, code=exc.code)
        else:
            try:
                if args is not None and args.data_dir is not None:
                    logger, handler = configure_logging(args.data_dir.resolve())
                    frames = traceback.extract_tb(exc.__traceback__)
                    location = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}" for frame in frames)
                    logger.error("启动或退出失败，类型 %s，位置 %s", type(exc).__name__, location)
                    logger.removeHandler(handler)
                    handler.close()
            except Exception:
                pass
            message = "工作台未能启动或退出，请查看本机启动日志。"
            emit("error", message=message)
        if not (args and args.headless) and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
            try:
                import ctypes
                if (isinstance(exc, DataDirectoryError) and exc.code in {"workspace_missing", "workspace_identity_mismatch"}
                        and args and args.recover_workspace is None and args.native_desktop is None):
                    from workbench.runtime import saved_workspace
                    if saved_workspace():
                        ctypes.windll.user32.MessageBoxW(None,
                            message + "\n\n如果工作区目录被移动过，请用 --recover-workspace <目录> 重新启动。",
                            "序作 · 找回工作区", 0x40)
                        return 1
                ctypes.windll.user32.MessageBoxW(None, message, "序作启动失败", 0x10)
            except Exception:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
