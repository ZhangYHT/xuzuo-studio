import os
import ctypes
import math
import shutil
import subprocess
import threading
import time
import json
import re
import stat
from http.client import HTTPConnection, HTTPException
from pathlib import Path, PureWindowsPath
from urllib.parse import quote, urlsplit

from workbench.errors import DomainError


CREATOR_HOME_URL = "https://creator.douyin.com/creator-micro/home"
CREATOR_UPLOAD_URL = "https://creator.douyin.com/creator-micro/content/upload"
CHROME_MISSING_MESSAGE = "未找到 Google Chrome，请安装或恢复 Chrome 后重试。"


class ChromeMissing(ValueError):
    """The browser required for a new Chrome session could not be found."""


class BrowserManager:
    def __init__(self, directory):
        self.workspace = Path(directory).resolve()
        self.directory = self.workspace / "profiles"
        self.processes = {}
        self.lock = threading.RLock()

    def _profile(self, account_id):
        if not isinstance(account_id, str) or not re.fullmatch(r"[a-f0-9]{32}", account_id):
            raise ValueError("账号浏览器标识无效")
        root = self.directory.resolve()
        target = self.directory / account_id
        if (root.parent != self.workspace or self.directory.is_symlink() or self.directory.is_junction() or
                target.is_symlink() or target.is_junction() or target.resolve().parent != root):
            raise ValueError("登录数据位置异常，请保留现场核对")
        return target

    def _installed_executable(self, channel):
        relative = {"msedge": "Microsoft/Edge/Application/msedge.exe",
                    "chrome": "Google/Chrome/Application/chrome.exe"}[channel]
        roots = [os.environ.get("PROGRAMFILES", "C:/Program Files"),
                 os.environ.get("PROGRAMFILES(X86)", "C:/Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", "")]
        for root in roots:
            if root:
                candidate = Path(root) / relative
                if candidate.is_file():
                    return str(candidate)
        if os.name != "nt":
            names = ("microsoft-edge",) if channel == "msedge" else ("google-chrome",)
            for name in names:
                candidate = shutil.which(name)
                if candidate:
                    return candidate
        return None

    def executable(self, channel="chrome"):
        if channel not in {"msedge", "chrome"}:
            raise ValueError("浏览器须为 Edge 或 Chrome")
        return self._installed_executable(channel)

    def launch_spec(self, account_id, requested_channel="chrome"):
        if requested_channel not in {"msedge", "chrome"}:
            raise ValueError("浏览器须为 Edge 或 Chrome")
        marker = self._profile(account_id) / "Last Browser"
        previous_channel = None
        try:
            metadata = marker.lstat()
        except FileNotFoundError:
            metadata = None
        except OSError:
            raise ValueError("无法读取该账号的浏览器记录，请保留登录环境并核对") from None
        if metadata is not None:
            if (marker.is_symlink() or marker.is_junction() or not stat.S_ISREG(metadata.st_mode)
                    or not 0 < metadata.st_size <= 4096):
                raise ValueError("该账号的浏览器记录格式异常，请保留登录环境并核对")
            try:
                with marker.open("rb") as stream:
                    raw = stream.read(4097)
                if len(raw) > 4096:
                    raise ValueError("oversized marker")
                if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                    recorded = raw.decode("utf-16")
                elif b"\x00" in raw:
                    recorded = raw.decode("utf-16-le")
                else:
                    recorded = raw.decode("utf-8-sig")
                basename = PureWindowsPath(recorded.strip("\ufeff\x00 \t\r\n")).name.casefold()
                previous_channel = {"chrome.exe": "chrome", "msedge.exe": "msedge"}.get(basename)
                if previous_channel is None:
                    raise ValueError("unknown browser")
            except (OSError, UnicodeError, ValueError):
                raise ValueError("无法识别该账号原用的浏览器，请保留登录环境并核对") from None
        if previous_channel == "msedge":
            raise ValueError("该账号原使用 Edge 登录，请先人工核对原登录环境，当前工作台统一使用 Chrome")
        executable = self.executable()
        if executable:
            return {"channel": "chrome", "executable_path": executable}
        raise ChromeMissing(CHROME_MISSING_MESSAGE)

    def open(self, account_id, channel="chrome", *, validate=None):
        with self.lock:
            profile = self._profile(account_id)
            if validate is not None:
                validate()
            endpoint = self.execution_endpoint(account_id)
            if endpoint:
                try:
                    from workbench.browser_driver import sync_playwright
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.connect_over_cdp(endpoint, timeout=3000)
                        if len(browser.contexts) != 1:
                            raise DomainError("无法唯一识别该账号的专用浏览器，请核对原窗口后重试。", "browser_ambiguous", 409)
                        if validate is not None:
                            validate()
                        context = browser.contexts[0]
                        for page in context.pages:
                            if urlsplit(page.url).hostname == "creator.douyin.com":
                                self._show_page(context, page)
                                return "该账号的专用浏览器已打开，请在浏览器中继续操作"
                        self._open_tab(context, CREATOR_UPLOAD_URL)
                    return "已在该账号的专用 Chrome 新标签页打开投稿页面，请继续登录或核对账号身份"
                except DomainError:
                    raise
                except Exception:
                    raise DomainError("专用浏览器页面暂未打开，请核对原浏览器连接后重试。", "browser_unavailable", 409) from None
            process = self.processes.get(account_id)
            if process is not None and process.poll() is None or self._profile_has_owner(profile):
                raise DomainError("该账号的原 Chrome 正在启动或连接暂不可用，请核对原窗口后重试。", "browser_busy", 409)
            executable = self.launch_spec(account_id, channel)["executable_path"]
            profile.mkdir(parents=True, exist_ok=True)
            self._launch(account_id, profile, executable, CREATOR_UPLOAD_URL, new_window=True)
            return "已打开专用浏览器，请扫码登录并核对账号身份"

    def _show_page(self, context, page):
        session = context.new_cdp_session(page)
        try:
            window = session.send("Browser.getWindowForTarget")
            if window["bounds"]["windowState"] == "minimized":
                session.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"windowState": "normal"}})
            page.bring_to_front()
        finally:
            session.detach()

    def _open_tab(self, context, destination, *, timeout=15000):
        opened = context.new_page()
        try:
            opened.goto(destination, wait_until="domcontentloaded", timeout=timeout)
            self._show_page(context, opened)
            return opened
        except Exception:
            try:
                opened.close()
            except Exception:
                pass
            raise

    def _launch(self, account_id, profile, executable, destination, *, new_window=False, background=False):
        arguments = []
        options = {}
        if background:
            arguments = ["--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
                         "--disable-renderer-backgrounding"]
            if os.name == "nt":
                startup = subprocess.STARTUPINFO()
                startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startup.wShowWindow = 7  # SW_SHOWMINNOACTIVE preserves the user's foreground window.
                options["startupinfo"] = startup
        # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
        # Match Playwright's screenshot surface so minimized Chrome can capture frames.
        process = subprocess.Popen([
            executable, "--disable-features=AutofillAiWalletPrivatePasses", "--enable-features=CDPScreenshotNewSurface",
            f"--user-data-dir={profile.resolve()}", "--no-first-run",
            "--no-default-browser-check", "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
            *arguments,
            "--new-window" if new_window else "--new-tab", destination,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
        self.processes[account_id] = process

    def _profile_has_owner(self, profile):
        if os.name != "nt":
            return False
        from ctypes import wintypes

        # Chromium identifies a running profile by this exact named message
        # window. Query only that public profile path without reading processes.
        # https://chromium.googlesource.com/chromium/src/+/refs/heads/main/base/win/message_window.cc
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            find_window = user32.FindWindowExW
            find_window.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
            find_window.restype = wintypes.HWND
            return bool(find_window(wintypes.HWND(-3), None, "Chrome_MessageWindow", str(profile.resolve())))
        except (OSError, AttributeError):
            raise DomainError("无法核对该账号原 Chrome 窗口，请保留原档案并稍后重试。", "browser_unavailable", 409) from None

    def ensure_execution_browser(self, account_id, *, validate=None, before_launch=None, should_cancel=lambda: False, timeout=10.0):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("浏览器连接等待时限须为有限正数")
        if not callable(should_cancel) or any(callback is not None and not callable(callback) for callback in (validate, before_launch)):
            raise ValueError("浏览器状态检查需要为可调用函数")

        def check():
            if should_cancel():
                raise DomainError("已停止等待该账号的原 Chrome 连接，请稍后重试。", "browser_cancelled", 409)
            if validate is not None:
                validate()

        deadline = time.monotonic() + timeout
        while True:
            check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DomainError("本机另一个 Chrome 操作尚未完成，请稍后重试。", "browser_operation_busy", 409)
            if self.lock.acquire(timeout=min(0.1, remaining)):
                break
        try:
            profile = self._profile(account_id)
            check()
            if not profile.is_dir():
                raise DomainError("该账号的原登录档案不存在，请先通过原登录入口恢复并核验。", "account_profile_missing", 409)
            try:
                endpoint = self.execution_endpoint(account_id)
            except ValueError as exc:
                raise DomainError(str(exc), "browser_unavailable", 409) from None
            if endpoint:
                check()
                return endpoint
            process = self.processes.get(account_id)
            if not (process is not None and process.poll() is None or self._profile_has_owner(profile)):
                if before_launch is not None:
                    before_launch()
                try:
                    executable = self.launch_spec(account_id, "chrome")["executable_path"]
                except ValueError as exc:
                    raise DomainError(str(exc), "browser_unavailable", 409) from None
                check()
                try:
                    self._launch(account_id, profile, executable, "about:blank", background=True)
                except OSError:
                    raise DomainError("未能启动该账号的原 Chrome，请核对浏览器程序后重试。", "browser_unavailable", 409) from None
                process = self.processes[account_id]
            while True:
                check()
                try:
                    endpoint = self.execution_endpoint(account_id)
                except ValueError as exc:
                    raise DomainError(str(exc), "browser_unavailable", 409) from None
                if endpoint:
                    check()
                    return endpoint
                exit_code = process.poll() if process is not None else None
                owner = self._profile_has_owner(profile)
                if exit_code not in {None, 0} and not owner:
                    raise DomainError(f"该账号的原 Chrome 启动失败（退出码 {exit_code}），请核对原登录环境后重试。", "browser_unavailable", 409)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if owner or process is not None and exit_code is None:
                        raise DomainError("该账号的原 Chrome 仍在运行，但连接暂不可用，请核对原窗口后重试。", "browser_busy", 409)
                    raise DomainError("该账号的原 Chrome 未能建立连接，请核对原窗口和登录环境后重试。", "browser_unavailable", 409)
                time.sleep(min(0.1, remaining))
        finally:
            self.lock.release()

    def open_homepage(self, account_id, identity, *, validate=None, before_launch=None):
        sec_uid = identity.get("sec_uid") if isinstance(identity, dict) else None
        verified = isinstance(identity, dict) and (identity.get("source") == "browser_login" or identity.get("central_account_id"))
        if verified and isinstance(sec_uid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,256}", sec_uid):
            public_id = sec_uid
        else:
            uid = identity.get("uid") if isinstance(identity, dict) and identity.get("source") == "browser_login" else None
            public_id = str(uid) if isinstance(uid, (str, int)) and not isinstance(uid, bool) else ""
            if not re.fullmatch(r"[1-9][0-9]{0,29}", public_id):
                raise DomainError("该账号尚无已核验的主页标识，请先通过原登录入口重新核验此账号。",
                                  "account_public_identity_missing", 409)
        return self._open_destination(account_id, "https://www.douyin.com/user/" + quote(public_id, safe=""),
                                      "抖音主页", validate=validate, before_launch=before_launch)

    def open_creator(self, account_id, *, validate=None, before_launch=None):
        return self._open_destination(account_id, CREATOR_HOME_URL, "创作者中心",
                                      validate=validate, before_launch=before_launch)

    def open_rejected(self, account_id, identity, *, validate=None, before_launch=None):
        from workbench.creator_moderation import CREATOR_MANAGE_URL, show_rejected
        from workbench.evidence_queue import publisher_identity

        if not publisher_identity(identity):
            raise DomainError("该账号缺少可核验的抖音身份，请先恢复登录。", "account_public_identity_missing", 409)
        endpoint = self.ensure_execution_browser(account_id, validate=validate, before_launch=before_launch, timeout=5)
        # Browser startup is serialized by ensure_execution_browser. The
        # review tab uses its own CDP session so a slow page cannot hold up
        # the publication worker's connection to an existing Chrome.
        try:
            current_endpoint = self.execution_endpoint(account_id)
        except ValueError as exc:
            raise DomainError(str(exc), "browser_unavailable", 409) from None
        if current_endpoint != endpoint:
            raise DomainError("专用 Chrome 连接已变化，请重试。", "browser_busy", 409)
        try:
            from workbench.browser_driver import sync_playwright
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(endpoint, timeout=3000)
                if len(browser.contexts) != 1:
                    raise DomainError("无法唯一识别该账号的专用浏览器，请核对原窗口后重试。", "browser_ambiguous", 409)
                if validate is not None:
                    validate()
                # An in-flight publication can redirect its own editor to
                # this same URL. Always keep that document untouched.
                page = self._open_tab(browser.contexts[0], CREATOR_MANAGE_URL, timeout=4000)
                show_rejected(page, identity)
                if validate is not None:
                    validate()
        except DomainError:
            raise
        except Exception:
            raise DomainError("无法完成审核筛选，请在该账号的创作者中心核对或重试。", "audit_filter_unavailable", 409) from None
        return "已在该账号的创作者中心筛选“未通过”。"

    def _open_destination(self, account_id, destination, label, *, validate=None, before_launch=None):
        with self.lock:
            profile = self._profile(account_id)
            if validate is not None:
                validate()
            if not profile.is_dir():
                raise DomainError("该账号的原登录档案不存在，请先通过原登录入口恢复并核验。", "account_profile_missing", 409)
            endpoint = self.execution_endpoint(account_id)
            if endpoint:
                try:
                    from workbench.browser_driver import sync_playwright
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.connect_over_cdp(endpoint, timeout=3000)
                        if len(browser.contexts) != 1:
                            raise DomainError("无法唯一识别该账号的专用浏览器，请核对原窗口后重试。", "browser_ambiguous", 409)
                        if validate is not None:
                            validate()
                        context = browser.contexts[0]
                        for page in context.pages:
                            if page.url == destination:
                                self._show_page(context, page)
                                return f"已在该账号的专用 Chrome 中打开{label}"
                        self._open_tab(context, destination)
                    return f"已在该账号的专用 Chrome 新标签页打开{label}"
                except DomainError:
                    raise
                except Exception:
                    raise DomainError("专用浏览器页面暂未打开，请核对原浏览器连接后重试。", "browser_unavailable", 409) from None
            process = self.processes.get(account_id)
            if process is not None and process.poll() is None or self._profile_has_owner(profile):
                raise DomainError("该账号的专用 Chrome 正在启动或连接暂不可用，请稍后重试。", "browser_busy", 409)
            if before_launch is not None:
                before_launch()
            executable = self.launch_spec(account_id, "chrome")["executable_path"]
            try:
                self._launch(account_id, profile, executable, destination)
            except OSError:
                raise DomainError("未能打开该账号的原 Chrome，请核对浏览器程序后重试。", "browser_unavailable", 409) from None
            return f"已使用该账号的原 Chrome 档案打开{label}"

    def is_running(self, account_id):
        process = self.processes.get(account_id)
        return bool(process is not None and process.poll() is None or self.endpoint(account_id)
                    or self._profile_has_owner(self._profile(account_id)))

    def has_exited(self, account_id):
        """Report exit only for a process launched and retained by this manager."""
        process = self.processes.get(account_id)
        return process is not None and process.poll() is not None

    def execution_browser_closed(self, account_id):
        """Confirm the previously connected profile owner has ended.

        An attached editor necessarily followed Chromium's singleton creation.
        Its absence is authoritative on Windows even after an app restart.
        Other platforms require this manager's original process exit as well.
        """
        with self.lock:
            if self.is_running(account_id):
                return False
            return os.name == "nt" or self.has_exited(account_id)

    def close(self, account_id):
        """Close only the browser identified by this owned profile's CDP marker."""
        with self.lock:
            self._profile(account_id)
            endpoint = self.endpoint(account_id)
            if endpoint:
                from workbench.browser_driver import sync_playwright
                with sync_playwright() as playwright:
                    browser = playwright.chromium.connect_over_cdp(endpoint, timeout=3000)
                    browser.new_browser_cdp_session().send("Browser.close")
            process = self.processes.get(account_id)
            if process is not None and process.poll() is None:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=3)
            if self.endpoint(account_id) or self._profile_has_owner(self._profile(account_id)):
                raise ValueError("请先关闭该账号的专用浏览器")
            self.processes.pop(account_id, None)
            return True

    def discard_profile(self, account_id):
        with self.lock:
            target = self._profile(account_id)
            if self.is_running(account_id):
                raise ValueError("请先关闭该账号的专用浏览器")
            if target.exists():
                shutil.rmtree(target)

    def status(self, account_id):
        return bool(self.endpoint(account_id))

    def execution_endpoint(self, account_id):
        endpoint = self.endpoint(account_id)
        if endpoint is None:
            return None
        connection = HTTPConnection("127.0.0.1", urlsplit(endpoint).port, timeout=1)
        try:
            connection.request("GET", "/json/version")
            response = connection.getresponse()
            raw = response.read(16385)
            if response.status != 200 or len(raw) > 16384:
                raise ValueError("invalid browser metadata")
            metadata = json.loads(raw)
            if not isinstance(metadata, dict):
                raise ValueError("invalid browser metadata")
        except (OSError, ValueError, HTTPException):
            raise ValueError("账号浏览器连接暂时中断，无法确认原窗口，请核对后重试") from None
        finally:
            connection.close()
        browser, user_agent = metadata.get("Browser"), metadata.get("User-Agent")
        if not isinstance(browser, str) or not isinstance(user_agent, str):
            raise ValueError("无法确认该账号已打开的浏览器为 Chrome，请先核对原窗口")
        if re.search(r"\b(?:Edg(?:A|iOS)?|Edge)(?:/|\s|$)", browser + " " + user_agent, re.IGNORECASE):
            raise ValueError("该账号当前打开的是 Edge，请先关闭原窗口并人工核对登录环境，工作台统一使用 Chrome")
        if (not re.fullmatch(r"(?:Headless)?Chrome/\d+(?:\.\d+)*", browser)
                or not re.search(r"\b(?:Headless)?Chrome/\d", user_agent)):
            raise ValueError("无法确认该账号已打开的浏览器为 Chrome，请先核对原窗口")
        return endpoint

    def endpoint(self, account_id):
        # Chrome owns this file in the application's dedicated profile. Only
        # the numeric loopback port is read; session data never leaves Chrome.
        try:
            marker = self._profile(account_id) / "DevToolsActivePort"
            if marker.is_symlink():
                return None
            with marker.open(encoding="utf-8") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                return None
            lines = raw.splitlines()
            port = int(lines[0])
            browser_path = lines[1]
            if not browser_path.startswith("/devtools/browser/"):
                return None
            if not 1 <= port <= 65535:
                return None
            address = f"http://127.0.0.1:{port}"
            connection = HTTPConnection("127.0.0.1", port, timeout=0.25)
            try:
                connection.request("GET", "/json/version")
                response = connection.getresponse()
                if response.status != 200:
                    return None
                value = json.loads(response.read(16384))
            finally:
                connection.close()
            if not isinstance(value, dict) or not isinstance(value.get("Browser"), str) or not value["Browser"]:
                return None
            websocket = urlsplit(value.get("webSocketDebuggerUrl", ""))
            if websocket.scheme != "ws" or websocket.hostname not in {"127.0.0.1", "localhost", "::1"} or websocket.port != port or websocket.path != browser_path or websocket.query or websocket.fragment or websocket.username or websocket.password:
                return None
            return address
        except (OSError, ValueError, IndexError, HTTPException):
            return None
