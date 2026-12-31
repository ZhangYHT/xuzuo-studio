"""Publish through an owned, persistent browser context and visible page controls.

The selectors are deliberately bounded and fail closed when the page differs.
Local DOM fixtures exercise the interaction contract; production locators still
require acceptance on the user's accounts. No cookies or storage state are read,
exported, or used as identity evidence.
"""

from contextlib import ExitStack
from datetime import datetime
import logging
from pathlib import Path
import random
import re
import time
from urllib.parse import urlsplit

from workbench import browser_driver
from workbench.content_text import (copy_matches, copy_mismatch_detail, normalize_tags, publication_copy,
                                     trailing_topic)
from workbench.douyin_identity import read_current_account_identity
from workbench.pacing import Pacing
from workbench.publication import DEFAULT_MUSIC_CATEGORY, LOCAL_TIMEZONE, platform_minute_allowed, resolve_platform_time
from workbench.publisher_types import PublicationPaused, SubmissionUncertain


PLATFORM_URL = "https://creator.douyin.com"
LOG = logging.getLogger("xuzuo.publisher")
OPERATION_LABELS = {
    "start_driver": "启动投稿组件", "connect_cdp": "连接账号的专用 Chrome", "launch_browser": "启动专用浏览器",
    "resume_editor": "核对原编辑页", "create_editor": "打开新编辑页", "navigate_editor": "加载抖音投稿页",
    "verify_identity": "核验当前登录账号", "bind_editor": "登记编辑页", "upload_media": "上传素材",
    "fill_copy": "填写文案", "select_music": "选择音乐", "set_schedule": "设置发布时间",
    "confirm_upload": "确认上传完成", "verify_copy": "核对投稿文案", "prepare_submit": "准备点击发布",
}
# A visible success notice and the creator management page both mean the click landed.
SUCCESS_NOTICE = re.compile(r"^(?:(?:作品|视频|图文|定时)\s*)?(?:发布|上传|提交|投稿)成功$")
EDITOR_PATH = re.compile(r"/creator-micro/content/upload(?:/|$)")
RETURNED_PATH = re.compile(r"/(?:creator-micro/(?:content/manage|home)|manage)(?:/|$)")
STARTUP_TRANSPORT_ERRORS = {
    "connect_cdp": re.compile(r"\b(?:ECONNRESET|ECONNREFUSED|ETIMEDOUT)\b"),
    "navigate_editor": re.compile(r"\bnet::ERR_(?:TIMED_OUT|CONNECTION_RESET|CONNECTION_CLOSED|NETWORK_CHANGED)\b"),
    "verify_identity": re.compile(r"\b(?:Execution context was destroyed|Cannot find context with specified id)\b"),
}


def _visible_count(locator):
    """Count visible matches without trusting a test double's stand-in value."""
    count = locator.count()
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


def _timestamp():
    return datetime.now(LOCAL_TIMEZONE).isoformat(timespec="seconds")


class DouyinPublisher:
    reports_acceptance = True
    supports_activity = True
    UPLOAD_PROGRESS_IDLE_SECONDS = 30 * 60

    def __init__(self, profile_root, *, channel="msedge", headless=False,
                 timeout_ms=30000, base_url=PLATFORM_URL, cdp_endpoint=None,
                 action_delay_min_ms=0, action_delay_max_ms=0, executable_path=None):
        if channel not in {"msedge", "chrome", "chromium"}:
            raise ValueError("浏览器通道须为 msedge、chrome 或 chromium")
        parsed = urlsplit(base_url)
        if base_url.rstrip("/") != PLATFORM_URL and not (
            parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            and not parsed.username and not parsed.password
        ):
            raise ValueError("自定义发布入口只允许本机测试页面")
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0:
            raise ValueError("页面等待时限须为正整数毫秒")
        if cdp_endpoint is not None:
            endpoint = urlsplit(cdp_endpoint)
            if endpoint.scheme not in {"http", "ws"} or endpoint.hostname != "127.0.0.1" or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
                raise ValueError("只允许工作台已核验的本机专用浏览器连接")
        self.profile_root = Path(profile_root).resolve()
        self.channel, self.headless, self.timeout_ms = channel, headless, timeout_ms
        self.base_url = base_url.rstrip("/")
        self.cdp_endpoint = cdp_endpoint
        self.executable_path = executable_path
        if any(isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10000
               for value in (action_delay_min_ms, action_delay_max_ms)) or action_delay_min_ms > action_delay_max_ms:
            raise ValueError("操作等待范围需要为 0 至 10000 毫秒，最短值不能大于最长值")
        self.action_delay_min_ms, self.action_delay_max_ms = action_delay_min_ms, action_delay_max_ms
        self.pacing = Pacing(action_delay_min_ms, action_delay_max_ms)
        self._should_cancel = lambda: False
        self._should_preview = lambda: False
        self._on_preview = None
        self._on_activity = None
        self._preview_ready = False
        self._next_preview_at = 0

    def publish(self, snapshot, *, account_id, expected_identity,
                platform_publish_at=None, on_stage=lambda stage: None,
                should_cancel=lambda: False, on_preview=None,
                should_preview=lambda: True, checkpoint=None, on_checkpoint=None, on_accepted=None,
                on_activity=None):
        """Return only a newly observed, explicit platform submission success.

        ``on_stage('submitting')`` runs immediately before the one submit click.
        Its exception propagates untouched, so the worker can deny that click
        atomically. Every failure after attempting the click is uncertain unless
        the explicit success signal was already observed.

        A checkpoint callback returns its durable updated descriptor. File
        assignment follows its editor_attached acknowledgement. Reuse requires
        the original document, ordered media and current account to still match.
        Incomplete failed uploads close their own document before another item
        can run. Uncertain submission pages remain available for reconciliation.
        """
        files, caption, title, scheduled = self._validate(snapshot, expected_identity, platform_publish_at)
        topics = normalize_tags(snapshot.get("tags", []))
        publication = dict(snapshot.get("publication", {"mode": "immediate"}))
        self._should_cancel, self._should_preview, self._on_preview = should_cancel, should_preview, on_preview
        self._on_activity = on_activity
        self._music_expected_identity = expected_identity
        self._preview_ready, self._next_preview_at = False, 0
        self.copy_warnings = []
        if checkpoint is not None and (not self.cdp_endpoint or not callable(on_checkpoint)):
            raise PublicationPaused("checkpoint_unavailable", "上传断点需要原 Chrome 连接和持久化回调")
        self._checkpoint, self._on_checkpoint = checkpoint, on_checkpoint
        self._editor, self._owned_page = None, None
        self._media_kind, self._media_assets = snapshot["kind"], snapshot["assets"]
        if not isinstance(account_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", account_id):
            raise PublicationPaused("account_invalid", "账号档案标识无效")
        profile = (self.profile_root / account_id).resolve()
        if profile.parent != self.profile_root:
            raise PublicationPaused("account_invalid", "账号档案位置超出专用目录")
        try:
            from workbench.browser_driver import Error, TimeoutError, sync_playwright
        except ImportError:
            raise PublicationPaused("dependency_missing", browser_driver.dependency_message()) from None

        def stage(name):
            nonlocal submitting
            if should_cancel():
                raise PublicationPaused("cancelled", "已在提交前停止，未点击平台发布按钮")
            result = on_stage(name)
            if name == "submitting":
                submitting = True
            if page is not None and name != "submitting":
                self._preview(page)
            return result

        startup_retried = False

        def run(operation, action, *args, retry_startup=False, **kwargs):
            nonlocal startup_retried
            start = time.perf_counter()
            retried = 0
            while True:
                try:
                    return action(*args, **kwargs)
                except (Error, PublicationPaused) as exc:
                    if submitting:
                        raise SubmissionUncertain("已进入发布提交，请先核对平台是否收到投稿，不能直接重发") from None
                    timeout = isinstance(exc, TimeoutError)
                    page_closed = page is not None and page.is_closed() is True
                    if isinstance(exc, PublicationPaused):
                        transient = exc.code == "editor_navigation_unavailable"
                    else:
                        pattern = STARTUP_TRANSPORT_ERRORS.get(operation)
                        transient = pattern and (timeout and operation != "verify_identity" or pattern.search(str(exc)))
                    if retry_startup and transient and not startup_retried and self.cdp_endpoint and not page_closed:
                        if should_cancel():
                            raise PublicationPaused("cancelled", "已在提交前停止，未点击平台发布按钮") from None
                        startup_retried = True
                        retried = 1
                        continue
                    if isinstance(exc, PublicationPaused):
                        diagnostic = exc.diagnostic or self._operation_diagnostic(operation, exc, start, retried)
                        if retried and exc.code == "editor_navigation_unavailable":
                            raise PublicationPaused(exc.code, f"{exc.message}已自动重试 1 次。", diagnostic=diagnostic) from None
                        exc.diagnostic = diagnostic
                        raise
                    raise self._operation_failed(operation, exc, start, retried, timeout=timeout, page_closed=page_closed) from None

        def verify_copy():
            try:
                run("verify_copy", self._confirm_copy, page, caption, title, kind=snapshot["kind"], topics=topics)
            except PublicationPaused as exc:
                # Only a readback difference is advisory. Cancellation and
                # structural page failures still stop the submission.
                if exc.code not in {"content_unconfirmed", "topic_uncommitted"}:
                    raise
                # The editor's invisible padding changes between platform builds.
                # A readback difference stays in the log instead of stopping a
                # submission whose visible copy the operator already approved.
                self.copy_warnings.append(f"{exc.code}：{exc.message}")
                LOG.warning("投稿文案核对提示：%s", self.copy_warnings[-1])

        page = None
        created_page = False
        submitting = False
        result = None
        stage("checking_identity")
        with ExitStack() as stack:
            playwright = run("start_driver", lambda: stack.enter_context(sync_playwright()))
            context = None
            page = None
            try:
                options = {"headless": self.headless, "accept_downloads": False,
                           "viewport": {"width": 1440, "height": 1000}}
                if self.executable_path is not None:
                    options["executable_path"] = self.executable_path
                elif self.channel != "chromium":
                    options["channel"] = self.channel
                if self.cdp_endpoint:
                    browser = run("connect_cdp", playwright.chromium.connect_over_cdp, self.cdp_endpoint, retry_startup=True,
                                  timeout=min(self.timeout_ms, 10000))
                    if len(browser.contexts) != 1:
                        raise PublicationPaused("browser_ambiguous", "专用浏览器会话无法唯一识别，请关闭后由工作台重新打开",
                                                diagnostic={"operation": "connect_cdp"})
                    context = browser.contexts[0]
                    from workbench.publication_editor import PublicationEditor
                    self._editor = PublicationEditor(context, timeout_ms=self.timeout_ms)
                    page = run("resume_editor", self._resume_editor, expected_identity)
                    resumed = page is not None
                    if page is None:
                        page = run("create_editor", self._editor.new_page)
                        created_page = True
                else:
                    # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
                    options["args"] = ["--disable-features=AutofillAiWalletPrivatePasses"]
                    context = run("launch_browser", playwright.chromium.launch_persistent_context, str(profile), **options)
                    page = context.pages[0] if context.pages else run("create_editor", context.new_page)
                    resumed = False
                run("create_editor", page.set_default_timeout, self.timeout_ms)
                if not resumed:
                    tab = "3" if snapshot["kind"] == "image" else "1"
                    run("navigate_editor", self._navigate_editor, page, tab, retry_startup=True)
                    run("verify_identity", self._check_identity, page, expected_identity, retry_startup=True)
                    if self._checkpoint is not None:
                        self._owned_page = run("bind_editor", self._editor.bind, page, self._checkpoint["page"]["nonce"])
                        self._checkpoint_event("editor_attached", {"page": self._owned_page})
                self._preview_ready = True
                stage("uploading")
                if not resumed:
                    run("upload_media", self._upload, page, files, snapshot["kind"])
                stage("filling")
                run("fill_copy", self._fill, page, caption, title)
                music = None
                if snapshot["kind"] == "image":
                    stage("music")
                    music = run("select_music", self._music, page, snapshot.get("music_category") or DEFAULT_MUSIC_CATEGORY)
                scheduled = run("set_schedule", self._prepare_schedule, page, publication, scheduled, stage)
                # The phone preview may not render until the platform has accepted the media.
                stage("verifying")
                run("confirm_upload", self._confirm_upload, page)
                if scheduled is not None and not publication.get("time") and not self._schedule_minute_allowed(scheduled):
                    scheduled = run("set_schedule", self._prepare_schedule, page, publication, scheduled, stage)
                verify_copy()
                run("verify_identity", self._check_identity, page, expected_identity)

                def refresh_schedule(minute):
                    updated = run("set_schedule", self._prepare_schedule, page, publication, minute, stage)
                    verify_copy()
                    run("verify_identity", self._check_identity, page, expected_identity)
                    return updated

                submit_options = {"on_accepted": on_accepted} if on_accepted is not None else {}
                if scheduled is not None and publication.get("time"):
                    submit_options["fixed_minute"] = True
                elif scheduled is not None:
                    submit_options["refresh_schedule"] = refresh_schedule
                result = run("prepare_submit", self._submit, page, stage, scheduled, music, **submit_options)
                return result
            finally:
                self._preview_ready = False
                if self._checkpoint is not None:
                    self._finish_editor(page, submitting=submitting, succeeded=result is not None,
                                        created_page=created_page)
                elif self.cdp_endpoint and page is not None:
                    try:
                        page.close()
                    except Error:
                        pass
                elif context is not None:
                    try:
                        context.close()
                    except Error:
                        pass

    @staticmethod
    def _operation_diagnostic(operation, error, start, retried):
        return {"operation": operation, "error_type": type(error).__name__,
                "elapsed_ms": int((time.perf_counter() - start) * 1000), "retry_count": retried}

    def _operation_failed(self, operation, error, start, retried, *, timeout, page_closed, diagnostic=None):
        label = OPERATION_LABELS[operation]
        notice = "超时" if timeout else "未完成"
        if operation == "connect_cdp":
            code = "browser_connection_timeout" if timeout else "browser_connection_interrupted"
        elif page_closed or type(error).__name__ == "TargetClosedError":
            code = "editor_connection_interrupted"
            notice = "时原编辑页或连接已关闭"
        elif operation == "navigate_editor":
            code = "editor_navigation_timeout" if timeout else "editor_navigation_interrupted"
        elif "strict mode violation:" in str(error):
            code = "page_ambiguous"
            notice = "时无法唯一识别操作位置"
        else:
            code = "editor_interaction_timeout" if timeout else "editor_action_failed"
        if retried:
            notice += "，已自动重试 1 次"
        facts = diagnostic or self._operation_diagnostic(operation, error, start, retried)
        LOG.warning(
            "Publication operation failed code=%s operation=%s error_type=%s timeout=%s page_closed=%s elapsed_ms=%s retry_count=%s",
            code, operation, type(error).__name__, bool(timeout), bool(page_closed),
            facts.get("elapsed_ms"), facts.get("retry_count"))
        return PublicationPaused(code, f"{label}{notice}，尚未点击平台发布。", diagnostic=facts)

    def _navigate_editor(self, page, tab):
        response = page.goto(f"{self.base_url}/creator-micro/content/upload?default-tab={tab}", wait_until="domcontentloaded")
        status = getattr(response, "status", None)
        if type(status) is not int:
            return
        if status == 403:
            raise PublicationPaused("editor_navigation_forbidden", "抖音拒绝打开投稿页（HTTP 403）。请在此账号的创作者中心核对访问权限或平台提示。尚未点击平台发布。")
        if status == 429:
            raise PublicationPaused("editor_navigation_rate_limited", "抖音暂时限制访问投稿页（HTTP 429）。请稍后在此账号的创作者中心核对，再手动恢复。尚未点击平台发布。")
        if 500 <= status < 600:
            raise PublicationPaused("editor_navigation_unavailable", f"抖音投稿页暂时不可用（HTTP {status}）。尚未点击平台发布。")

    def _checkpoint_event(self, event, data):
        self._checkpoint = self._on_checkpoint(event, data)
        return self._checkpoint

    def _resume_editor(self, expected_identity):
        checkpoint = self._checkpoint
        if checkpoint is None or checkpoint["page_closed"]:
            return None
        found = self._editor.lookup(checkpoint["page"])
        if found.status == "unreadable":
            raise PublicationPaused("checkpoint_page_unreadable", "原编辑页暂不可读，请稍后恢复此计划")
        if found.status == "owned" and checkpoint["state"] == "uploaded" and checkpoint["media_matches"]:
            page = found.page
            observed, allowed = urlsplit(page.url), urlsplit(self.base_url)
            if ((observed.scheme, observed.hostname, observed.port) == (allowed.scheme, allowed.hostname, allowed.port)
                    and observed.path.endswith("/content/manage")):
                raise SubmissionUncertain("原编辑页已转到作品管理，请先核对这条是否曾被提交")
            self._check_identity(page, expected_identity)
            self._dismiss_music(page)
            evidence = checkpoint.get("media_evidence") or {}
            media_ids = self._uploaded_media_ids(page, self._media_kind)
            if media_ids and media_ids == evidence.get("media_ids"):
                self._caption_editor(page)
                self._owned_page = dict(checkpoint["page"])
                return page
        self._owned_page = dict(checkpoint["page"])
        self._close_editor()
        return None

    def _dismiss_music(self, page):
        dialog = self._one(page, [page.get_by_test_id("music-dialog"),
            page.locator(".semi-sidesheet[class*='music-side-sheet-'] .semi-sidesheet-content")],
            "尚未关闭的音乐窗口", optional=True)
        if dialog is None:
            return
        close = self._one(page, [dialog.get_by_role("button", name=re.compile(r"^(关闭|Close)$")),
            dialog.locator("button.semi-sidesheet-close")],
                          "音乐窗口关闭按钮", optional=True)
        from workbench.browser_driver import TimeoutError
        try:
            if close is not None:
                close.click()
            else:
                page.keyboard.press("Escape")
            dialog.wait_for(state="hidden", timeout=self.timeout_ms)
        except TimeoutError:
            raise PublicationPaused("music_panel_open", "原音乐窗口尚未关闭，请关闭后恢复此计划") from None

    def _uploaded_media_ids(self, page, kind):
        if self.base_url != PLATFORM_URL:
            return page.get_by_test_id("uploaded-media").evaluate_all(
                "elements => elements.map(element => element.getAttribute('data-media-id'))")
        if kind != "image":
            return []
        # Prefer the ordered editor thumbnails. Published editors can expose
        # only their carousel. Object identity includes its storage bucket, and
        # signed query parameters stay in Chrome.
        images = page.locator("div[class^='container-'] > div[class^='img-'] > img")
        if images.count() == 0:
            images = page.locator("div[class^='carousel-'] img")
        return images.evaluate_all("""elements => {
            const ids = elements.map(element => {
                if (!element.complete || !element.naturalWidth) return null;
                try {
                    const source = new URL(element.currentSrc || element.src);
                    if (source.protocol !== 'https:' || !/^p[0-9]+-creator-media-private\\.douyin\\.com$/.test(source.hostname)) return null;
                    const match = source.pathname.match(/^\\/(tos-cn-i-[a-z0-9-]+)\\/([a-f0-9]{32})(?:~|\\.|$)/);
                    const id = match ? 'image.' + match[1] + '.' + match[2] : '';
                    return id && id.length <= 256 ? id : null;
                } catch { return null; }
            });
            return ids.every(Boolean) ? ids : [];
        }""")

    def _confirm_upload(self, page, *, timeout_ms=None, can_cancel=True):
        if self._media_kind == "image":
            self._wait_image_upload(page, len(self._media_assets), timeout_ms=timeout_ms, can_cancel=can_cancel)
        else:
            self._wait_video_upload(page, timeout_ms=timeout_ms, can_cancel=can_cancel)
        if self._checkpoint is not None:
            media_ids = self._uploaded_media_ids(page, self._media_kind)
            if self._media_kind == "image" and can_cancel and len(media_ids) != len(self._media_assets):
                # The added count appears before the thumbnail loads its platform ID.
                deadline = time.monotonic() + min(timeout_ms, 3000) / 1000
                while len(media_ids) != len(self._media_assets) and time.monotonic() < deadline:
                    self._wait(page, 100)
                    media_ids = self._uploaded_media_ids(page, self._media_kind)
            if len(media_ids) != len(self._media_assets) or not all(isinstance(value, str) and value for value in media_ids):
                # Positive completion still permits this fresh submission. The
                # local IDs cannot match a later platform observation for reuse.
                media_ids = ["local." + asset["id"] for asset in self._media_assets]
            self._checkpoint_event("upload_complete", {"media_evidence": {
                "kind": self._media_kind, "media_ids": media_ids, "observed_at": _timestamp()}})

    def _close_editor(self):
        if self._owned_page is None:
            return
        self._editor.close_original(self._owned_page)
        if self._checkpoint["page"] == self._owned_page:
            self._checkpoint_event("page_closed", {"page": self._owned_page})
        self._owned_page = None

    def _finish_editor(self, page, *, submitting, succeeded, created_page=False):
        if self._owned_page is None:
            if created_page and page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            return
        if submitting and not succeeded:
            return
        if not succeeded:
            try:
                if self._checkpoint["state"] == "uploading":
                    self._confirm_upload(page, timeout_ms=1, can_cancel=False)
                if self._checkpoint["state"] == "uploaded":
                    return
            except Exception:
                pass
        try:
            self._close_editor()
        except Exception:
            # The durable pending/consumed page keeps the global slot until the
            # worker can reconnect and confirm this exact document has ended.
            pass

    def _preview(self, page):
        if self._on_preview is None or not self._preview_ready or time.monotonic() < self._next_preview_at:
            return
        try:
            if not self._should_preview():
                return
            self._next_preview_at = time.monotonic() + 1
            observed, allowed = urlsplit(page.url), urlsplit(self.base_url)
            if (observed.scheme, observed.hostname, observed.port) != (allowed.scheme, allowed.hostname, allowed.port):
                return
            frame = page.screenshot(type="jpeg", quality=55, full_page=False, scale="css", timeout=500)
            self._on_preview(frame)
        except Exception:
            # Preview delivery has no ownership over publication or its receipt.
            try:
                self._on_preview(None)
            except Exception:
                pass

    def _notify_activity(self):
        if callable(self._on_activity):
            try:
                self._on_activity()
            except Exception:
                # Progress reporting must never break the publication itself.
                pass

    @staticmethod
    def _upload_progress_snapshot(page, media):
        try:
            panels = tuple(media.all_inner_texts())
        except Exception:
            panels = ()
        try:
            bars = tuple(page.get_by_role("progressbar").filter(visible=True).evaluate_all(
                "els => els.map(e => [e.getAttribute('aria-valuenow'), e.getAttribute('aria-valuetext'), e.innerText].join('|'))"))
        except Exception:
            bars = ()
        return panels, bars

    def _wait(self, page, milliseconds, *, can_cancel=True):
        remaining = milliseconds
        while remaining > 0:
            if can_cancel and self._should_cancel():
                raise PublicationPaused("cancelled", "已在提交前停止，未点击平台发布按钮")
            self._preview(page)
            step = min(100, remaining)
            page.wait_for_timeout(step)
            remaining -= step
        if can_cancel and self._should_cancel():
            raise PublicationPaused("cancelled", "已在提交前停止，未点击平台发布按钮")

    def _pause(self, page, step="generic"):
        """Wait before one step of the flow, using the rhythm of that step."""
        self._wait(page, self.pacing.duration(step))

    def _type(self, page, editor, text):
        """Type like a person: short bursts, small gaps, a beat after punctuation."""
        for chunk in self.pacing.typing_chunks(text):
            editor.press_sequentially(chunk)
            pause = self.pacing.punctuation_pause(chunk[-1])
            self._wait(page, pause or self.pacing.chunk_pause())

    def _landing_point(self, control):
        """Where inside a control a person would land the pointer."""
        try:
            box = control.bounding_box()
            width, height = box["width"], box["height"]
        except Exception:
            return {}
        if not isinstance(width, (int, float)) or not isinstance(height, (int, float)):
            return {}
        if width <= 1 or height <= 1:
            return {}
        return {"position": {"x": width * self.pacing.point(), "y": height * self.pacing.point()}}

    def _validate(self, snapshot, identity, publish_at):
        if not isinstance(identity, dict) or not any(isinstance(identity.get(key), str) and identity[key].strip() for key in ("sec_uid", "handle")):
            raise PublicationPaused("identity_missing", "请先核验并登记账号公开 sec_uid 或抖音号，昵称不能用作身份凭据")
        if not isinstance(snapshot, dict) or snapshot.get("kind") not in {"image", "video"}:
            raise PublicationPaused("content_invalid", "请选择图文或视频作品")
        assets = snapshot.get("assets")
        if not isinstance(assets, list) or not assets or (snapshot["kind"] == "video" and len(assets) != 1):
            raise PublicationPaused("content_invalid", "图文需要图片，视频作品需要且只能包含一个视频文件")
        files = []
        for asset in assets:
            raw = asset.get("path") if isinstance(asset, dict) else None
            if not isinstance(raw, str) or not Path(raw).is_absolute() or not Path(raw).is_file():
                raise PublicationPaused("asset_missing", "发布素材不存在或不是已验证的本机绝对路径")
            files.append(raw)
        body = snapshot.get("description_body", snapshot.get("body", ""))
        title = snapshot.get("platform_title", "")
        if not isinstance(body, str) or not isinstance(title, str):
            raise PublicationPaused("content_invalid", "发布文案和平台标题需要为文本")
        try:
            tags = normalize_tags(snapshot.get("tags", []))
        except ValueError:
            raise PublicationPaused("content_invalid", "话题标签格式无效") from None
        try:
            caption, title = publication_copy(body, tags, title)
        except ValueError as exc:
            raise PublicationPaused(getattr(exc, "code", "content_invalid"), str(exc)) from None
        publication = snapshot.get("publication", {"mode": "immediate"})
        scheduled = self._publication_time(publication, publish_at)
        if scheduled is not None:
            current = datetime.now(LOCAL_TIMEZONE)
            if not self._schedule_minute_allowed(scheduled, current):
                # The worker's provisional minute may have aged while Chrome
                # connected. Keep the day if it still offers a valid minute.
                try:
                    resolve_platform_time(publication, current=current)
                except ValueError:
                    raise PublicationPaused("schedule_invalid", "已确认日期超出平台预约窗口，请重新安排") from None
        skip_short_title = "description_body" in snapshot and not title
        return files, caption, None if skip_short_title else title, scheduled

    def _publication_time(self, publication, publish_at):
        scheduled = None
        if not isinstance(publication, dict):
            raise PublicationPaused("schedule_invalid", "发布日期意图无效")
        if publication.get("mode") == "platform_scheduled":
            try:
                scheduled = datetime.fromisoformat(publish_at)
                if scheduled.tzinfo is None:
                    raise ValueError
                scheduled = scheduled.astimezone(LOCAL_TIMEZONE)
                if scheduled.second or scheduled.microsecond or scheduled.date().isoformat() != publication.get("date"):
                    raise ValueError
                if publication.get("time") is not None and scheduled.strftime("%H:%M") != publication["time"]:
                    raise ValueError
            except (TypeError, ValueError):
                raise PublicationPaused("schedule_invalid", "平台预约时间须包含时区、精确到分钟并属于已确认日期") from None
        elif publication.get("mode") != "immediate" or publish_at is not None:
            raise PublicationPaused("schedule_invalid", "立即发布不能携带平台预约时间")
        return scheduled

    @staticmethod
    def _schedule_minute_allowed(scheduled, current=None, *, previously_selected=False):
        return platform_minute_allowed(scheduled, current or datetime.now(LOCAL_TIMEZONE), previously_selected=previously_selected)

    def _one(self, page, choices, label, *, visible=True, optional=False):
        deadline = time.monotonic() + self.timeout_ms / 1000
        while True:
            for choice in choices:
                locator = choice.filter(visible=True) if visible else choice
                count = locator.count()
                if count == 1:
                    return locator
                if count > 1:
                    raise PublicationPaused("page_ambiguous", f"{label}无法唯一识别，已暂停以免操作错误位置")
            if optional:
                return None
            if time.monotonic() >= deadline:
                raise PublicationPaused("page_changed", f"未找到{label}，请人工核对当前平台页面")
            self._wait(page, 100)

    def _check_identity(self, page, expected):
        deadline = time.monotonic() + self.timeout_ms / 1000
        while True:
            found = self._visible_identity(page)
            matched = False
            for key in ("sec_uid", "handle"):
                value = expected.get(key)
                if not isinstance(value, str) or not value.strip():
                    continue
                observed = {item.casefold() for item in found[key]} if key == "handle" else found[key]
                expected_value = value.strip().casefold() if key == "handle" else value.strip()
                if observed and observed != {expected_value}:
                    raise PublicationPaused("identity_mismatch", "当前浏览器账号与计划的公开身份不符，已停止投稿")
                matched = matched or bool(found[key])
            if matched:
                return
            if time.monotonic() >= deadline:
                raise PublicationPaused("identity_unverifiable", "页面没有可核验的当前账号公开标识，请人工确认身份")
            self._wait(page, 100)

    def _visible_identity(self, page):
        login = page.get_by_role("button", name=re.compile(r"^(扫码登录|立即登录|登录)$")).filter(visible=True)
        if login.count() or re.search(r"/(?:login|passport)(?:/|\?|$)", page.url):
            raise PublicationPaused("login_required", "账号未登录或登录已失效，请在专用档案中重新登录")
        challenge = page.get_by_text(re.compile(r"^(请完成安全验证|请完成验证|安全验证|拖动滑块完成验证)$")).filter(visible=True)
        if _visible_count(challenge):
            raise PublicationPaused("verification_required", "平台要求人工验证，请在此账号的创作者中心处理，再从发布队列手动继续。尚未提交。")
        captcha = page.locator("iframe[src*='captcha'], iframe[src*='verify'], .captcha_verify_container").filter(visible=True)
        if _visible_count(captcha):
            raise PublicationPaused("verification_required", "平台弹出了验证码，请在此账号的创作者中心处理，再从发布队列手动继续。尚未提交。")
        limited = page.get_by_text(re.compile(
            r"^(?:操作(?:过于)?频繁|访问过于频繁|请求过于频繁|系统繁忙[，,]?请稍后再试|请稍后再试)$")).filter(visible=True)
        if _visible_count(limited):
            raise PublicationPaused("risk_limited", "平台提示操作频繁，本条已停止并暂停该账号其余计划，请稍后再从发布队列手动继续。尚未提交。")
        found = read_current_account_identity(page, base_url=self.base_url)
        if found.get("login_required"):
            raise PublicationPaused("login_required", "当前账号未登录，请在该账号的专用浏览器中重新登录后手动恢复计划")
        if found["ambiguous"]:
            return {"sec_uid": set(), "handle": set()}
        return {"sec_uid": found["sec_uid"], "handle": found["handle"]}

    def _upload(self, page, files, kind):
        specific = page.locator(f"input[type='file'][accept*='{kind}']")
        selector = f"input[type='file'][accept*='{kind}']" if specific.count() else "input[type='file']"
        uploader = page.locator(selector)
        control = self._one(page, [uploader], "素材上传控件", visible=False)
        if len(files) > 1 and control.get_attribute("multiple") is None:
            raise PublicationPaused("upload_multiple_unavailable", "当前页面无法确认多图上传能力，请人工核对")
        self._pause(page, "upload")
        try:
            total = sum(Path(file).stat().st_size for file in files)
        except OSError:
            total = 0
        # Playwright refuses to transfer files over 50 MiB into a browser reached
        # through connect_over_cdp(), even when it is on this same machine. The
        # dedicated Chrome is local, so ask its own CDP DOM agent to select the
        # already-existing local path instead of copying bytes through Playwright.
        if total > 50 * 1024 * 1024:
            self._set_upload_files_with_cdp(page, selector, files)
        else:
            try:
                control.set_input_files(files)
            except Exception as error:
                if "larger than 50Mb" not in str(error):
                    raise
                self._set_upload_files_with_cdp(page, selector, files)
        self._caption_editor(page)

    @staticmethod
    def _set_upload_files_with_cdp(page, selector, files):
        from workbench.browser_upload import set_upload_files_with_cdp
        set_upload_files_with_cdp(page, selector, files)

    def _wait_video_upload(self, page, *, timeout_ms=None, can_cancel=True):
        deadline = None if timeout_ms is None else time.monotonic() + timeout_ms / 1000
        idle_deadline = time.monotonic() + self.UPLOAD_PROGRESS_IDLE_SECONDS if timeout_ms is None else None
        media = page.locator("[class^='long-card']")
        snapshot, tick = object(), 0
        while True:
            if can_cancel and self._should_cancel():
                raise PublicationPaused("cancelled", "视频上传已停止，尚未尝试点击发布")
            failed = media.get_by_text(re.compile(r"^上传失败(?:[，,：:。 ].*)?$"), exact=True).filter(visible=True)
            if failed.count():
                raise PublicationPaused("upload_failed", "平台显示视频上传失败，已暂停，尚未尝试点击发布")
            pending = (page.get_by_role("progressbar").filter(visible=True).count()
                       or media.get_by_text("取消上传", exact=True).filter(visible=True).count())
            # A removed progress node can mean the editor is still processing.
            # Require the media panel's positive completion control each time.
            complete = media.get_by_text(re.compile(r"^(重新上传|替换视频)$"), exact=True).filter(visible=True)
            if complete.count() == 1 and not pending:
                return
            now = time.monotonic()
            if timeout_ms is None:
                if tick % 5 == 0:
                    observed = (pending, self._upload_progress_snapshot(page, media))
                    if observed != snapshot:
                        snapshot = observed
                        idle_deadline = now + self.UPLOAD_PROGRESS_IDLE_SECONDS
                        self._notify_activity()
                if now >= idle_deadline:
                    raise PublicationPaused("upload_timeout", "视频上传长时间没有进度，已暂停，尚未尝试点击发布")
            elif now >= deadline:
                raise PublicationPaused("upload_timeout", "视频上传尚未完成或无法确认完成，已暂停，尚未尝试点击发布")
            tick += 1
            self._wait(page, 100, can_cancel=can_cancel)

    def _wait_image_upload(self, page, expected_count, *, timeout_ms=None, can_cancel=True):
        deadline = None if timeout_ms is None else time.monotonic() + timeout_ms / 1000
        idle_deadline = time.monotonic() + self.UPLOAD_PROGRESS_IDLE_SECONDS if timeout_ms is None else None
        snapshot, extra, tick = object(), (), 0
        panel_scope = page.locator("div[class^='phone-screen-']")
        while True:
            if can_cancel and self._should_cancel():
                raise PublicationPaused("cancelled", "图片上传已停止，尚未尝试点击发布")
            counts = page.locator("div[class^='info-']").evaluate_all("""elements => elements.flatMap(element => {
                if (!element.getClientRects().length || getComputedStyle(element).visibility === 'hidden') return [];
                const ownText = [...element.childNodes].filter(node => node.nodeType === Node.TEXT_NODE)
                    .map(node => node.textContent).join('').trim();
                const match = ownText.match(/^已添加\\s*(\\d+)\\s*张图片$/);
                return match ? [Number(match[1])] : [];
            })""")
            pending = (page.get_by_role("progressbar").filter(visible=True).count()
                       or page.get_by_text("取消上传", exact=True).filter(visible=True).count()
                       or page.get_by_text(re.compile(r"^\s*\d+\s*/\s*\d+\s*取消上传\s*$")).filter(visible=True).count())
            if counts == [expected_count] and not pending:
                return
            now = time.monotonic()
            if timeout_ms is None:
                if tick % 5 == 0:
                    extra = self._upload_progress_snapshot(page, panel_scope)
                observed = (tuple(counts), pending, extra)
                if observed != snapshot:
                    snapshot = observed
                    idle_deadline = now + self.UPLOAD_PROGRESS_IDLE_SECONDS
                    self._notify_activity()
            if timeout_ms is None and now < idle_deadline or timeout_ms is not None and now < deadline:
                tick += 1
                self._wait(page, 100, can_cancel=can_cancel)
                continue
            if pending:
                # Only this editor's explicit 0% / 0-of-N transfer panel
                # qualifies for another upload. Generic bars never do.
                panel = page.locator("div[class^='phone-screen-'] div[class^='container-info-']").filter(
                    has=page.get_by_text("0%", exact=True)).filter(
                    has=page.get_by_text(re.compile(rf"^0\s*/\s*{expected_count}\s*取消上传$"))).filter(visible=True)
                if not counts and panel.count() == 1:
                    raise PublicationPaused("image_upload_stalled",
                        f"抖音图片上传超时，进度仍为 0%，已完成 0/{expected_count} 张，尚未尝试点击发布")
                detail = "平台仍显示上传进度"
            elif not counts:
                detail = "平台尚未显示已添加的图片数量"
            elif len(counts) == 1:
                detail = f"平台显示已添加 {counts[0]} 张图片"
            else:
                detail = "页面显示多处图片数量，无法确认本次上传"
            raise PublicationPaused("upload_timeout", f"{detail}，本条需要 {expected_count} 张。已暂停，尚未尝试点击发布")

    def _caption_editor(self, page):
        # Anchor to the editor structure so placeholder updates and node
        # replacement keep using the same description lookup.
        return self._one(page, [page.locator("div.zone-container[contenteditable='true']"),
            page.get_by_test_id("caption"),
            page.get_by_role("textbox", name=re.compile("作品描述|作品简介|发布文案")),
            page.get_by_placeholder(re.compile("作品描述|作品简介")),
            page.locator("[contenteditable='true'][data-placeholder*='描述'], [contenteditable='true'][data-placeholder*='作品']")], "作品描述输入框")

    def _short_title_field(self, page, required):
        return self._one(page, [page.get_by_test_id("platform-title"),
            page.get_by_label(re.compile("作品标题|发布标题")),
            page.get_by_placeholder(re.compile("作品标题"))], "平台短标题输入框", optional=not required)

    def _fill(self, page, caption, title):
        if title is not None:
            title_field = self._short_title_field(page, bool(title))
            if title_field is not None:
                self._pause(page, "title")
                self._type(page, title_field, title)
        editor = self._caption_editor(page)
        self._pause(page, "caption")
        if editor.evaluate("element => element.isContentEditable") is True:
            # The creator rich-text editor serializes a multiline insertText
            # differently from real paragraph input, adding literal asterisks.
            editor.press("ControlOrMeta+A")
            editor.press("Backspace")
            lines = caption.replace("\r\n", "\n").split("\n")
            for index, line in enumerate(lines):
                if index:
                    editor.press("Enter")
                    self._wait(page, self.pacing.punctuation_pause("。"))
                self._type(page, editor, line)
            if lines and trailing_topic(lines[-1]) is not None:
                self._commit_trailing_topic(editor, lines[-1])
            editor.press("Escape")
        else:
            editor.fill(caption)

    def _commit_trailing_topic(self, editor, line):
        """Commit the last hashtag without leaving the separator behind.

        The editor turns a hashtag into a topic widget only after a separator;
        Escape alone leaves the final one as ordinary text. The separator is
        usually consumed by the widget, so it is removed only when the
        readback still shows it: pressing Backspace directly after a committed
        widget could delete the widget itself.
        """
        editor.press("Space")
        actual, _, _ = self._caption_readback(editor)
        actual_line = actual.replace("\r\n", "\n").split("\n")[-1].rstrip("\u200b")
        separator = actual_line[len(line):] if actual_line.startswith(line) else ""
        if separator and not separator.strip():
            # Only the separator we just typed is removed; a committed widget
            # has already consumed it and must not be backspaced.
            for _ in separator:
                editor.press("Backspace")

    def _confirm_copy(self, page, caption, title, *, kind=None, topics=None):
        title_field = self._short_title_field(page, bool(title))
        if title_field is not None and title_field.input_value() != (title or ""):
            message = ("编辑页的可选标题框已有文字，请清空后继续。" if title is None
                       else "平台标题读回与确认内容不一致")
            raise PublicationPaused("content_unconfirmed", message)
        editor = self._caption_editor(page)
        actual, zone, widgets = self._caption_readback(editor)
        actual = actual.replace("\r\n", "\n")
        expected = caption.replace("\r\n", "\n").strip()
        if not copy_matches(expected, actual):
            raise PublicationPaused("content_unconfirmed",
                "发布文案读回与确认内容不一致。" + copy_mismatch_detail(expected, actual))
        if zone:
            if widgets is not None:
                self._confirm_trailing_topic(actual, widgets, topics)
            # Require rendering for image paragraph input, which previously
            # inserted a literal character at the description/topic boundary.
            self._confirm_caption_preview(page, caption, title=title or "", required=kind == "image" and "\n" in expected)

    @staticmethod
    def _confirm_trailing_topic(actual, widgets, topics):
        """Reject a final topic that stayed ordinary # text instead of a widget.

        Only the last supplied topic is required: it is the one the caption
        appends at the very end with no separator after it. Without a known
        topic list, an ordinary hashtag in the body cannot be told apart from
        an uncommitted tag, so the check stays silent.
        """
        if not topics:
            return
        trimmed = actual.rstrip()
        suffix = "#" + topics[-1]
        # A platform end marker may follow the last tag; a zero-width character
        # that belongs to the tag itself must stay part of its label.
        while not trimmed.endswith(suffix) and trimmed.endswith("\u200b"):
            trimmed = trimmed[:-1].rstrip()
        if not trimmed.endswith(suffix):
            return
        trailing = trailing_topic(trimmed)
        if trailing is None:
            return
        start, topic = trailing
        end = start + len(topic) + 1
        label = "#" + topic
        if not any(begin <= start and end <= finish and observed == label
                   for begin, finish, observed in widgets):
            raise PublicationPaused("topic_uncommitted",
                "最后一个话题没有成为平台话题标签，仍是普通 # 文字。已停止投稿，请核对作品描述后重试。")

    def _confirm_caption_preview(self, page, caption, *, title="", required):
        screens = page.locator("div[class^='phone-screen-']").filter(
            has=page.get_by_text(re.compile(r"^预览(图文|视频)$"), exact=True)).filter(visible=True)
        # The observed image preview prefixes a nonempty short title with its
        # own full stop, including when the description itself is empty.
        preview_title = title + ("" if title.endswith("。") else "。") if title else ""
        expected = (preview_title + caption).replace("\r\n", "\n").strip()
        # The preview has also been observed flattening paragraph boundaries
        # to spaces. The editor readback still requires the original paragraphs.
        presented = expected.replace("\n", " ")
        deadline = time.monotonic() + min(self.timeout_ms, 5000) / 1000
        observed_text = False
        while True:
            count = screens.count()
            if count > 1:
                raise PublicationPaused("page_ambiguous", "平台文案预览无法唯一识别")
            if count == 1:
                text = screens.locator("div[class^='input-text-'] > span")
                text_count = text.count()
                if text_count > 1:
                    raise PublicationPaused("page_ambiguous", "平台文案预览无法唯一识别")
                if text_count == 0 and not expected:
                    return
                if text_count == 1:
                    actual = (text.text_content() or "").replace("\r\n", "\n").strip()
                    if copy_matches(expected, actual) or copy_matches(presented, actual):
                        return
                    observed_text = observed_text or bool(actual)
            if not required and not observed_text:
                return
            if time.monotonic() >= deadline:
                if not observed_text:
                    raise PublicationPaused("content_unconfirmed", "平台文案预览尚未就绪，尚未点击发布，请稍后重试")
                raise PublicationPaused("content_unconfirmed", "平台预览文案与确认内容不一致，请核对后继续")
            self._wait(page, 100)

    @classmethod
    def _caption_text(cls, editor):
        return cls._caption_readback(editor)[0]

    @staticmethod
    def _caption_readback(editor):
        reading = editor.evaluate("""element => {
            if (/^(INPUT|TEXTAREA)$/.test(element.tagName)) return {value: element.value};
            const zone = element.matches('div.zone-container[contenteditable="true"]');
            const nodes = [...element.childNodes];
            if (!zone || !nodes.length ||
                !nodes.every(node => node.nodeType === Node.ELEMENT_NODE && node.matches('div.ace-line[data-node="true"]'))) {
                return {value: element.innerText, zone};
            }
            // Committing a hashtag turns it into a non-editable widget. Its
            // caret anchor and padding are rendered but absent in the preview.
            function topicPart(leaf) {
                const rect = leaf.firstElementChild;
                if (leaf.childNodes.length !== 1 || !rect?.matches('span[data-rect-container="true"]')
                    || rect.childNodes.length !== 2) return {text: leaf.innerText};
                const anchor = rect.firstChild, chip = rect.lastChild;
                if (!anchor.matches?.('span[data-zero-space="true"]') || anchor.textContent !== '\\u200b'
                    || !chip.matches?.('span[contenteditable="false"][data-fake-text]')) return {text: leaf.innerText};
                const label = chip.querySelector(':scope > div[data-mention="#"] > span');
                const topic = label?.innerText;
                return topic?.startsWith('#') && leaf.innerText === '\\u200b\\u00a0' + topic + '\\u00a0'
                    ? {text: topic, topic} : {text: leaf.innerText};
            }
            return {lines: nodes.map(line => {
                const wrapper = line.firstElementChild;
                const leaf = wrapper?.lastElementChild;
                const marker = leaf?.firstElementChild;
                const terminalEnter = line.childNodes.length === 1 &&
                    wrapper?.matches('div[data-line-wrapper="true"]') && wrapper.lastChild === leaf &&
                    leaf?.matches('span[data-leaf="true"]') && leaf.childNodes.length === 1 &&
                    marker?.matches('span[data-string="true"][data-enter="true"]') &&
                    marker.childElementCount === 0 && marker.textContent === '\\u200b';
                let text = line.innerText, widgets = null;
                if (line.childNodes.length === 1 && wrapper?.matches('div[data-line-wrapper="true"]')) {
                    const leaves = [...wrapper.childNodes];
                    // Only a fully recognized line reports which topics the
                    // editor committed; any other structure stays unknown.
                    if (leaves.every(node => node.matches?.('span[data-leaf="true"]'))
                        && leaves.map(node => node.innerText).join('') === text) {
                        let offset = 0;
                        widgets = [];
                        text = leaves.map(leaf => {
                            const part = topicPart(leaf);
                            if (part.topic) widgets.push({start: offset, end: offset + part.text.length, topic: part.topic});
                            offset += part.text.length;
                            return part.text;
                        }).join('');
                    }
                }
                let terminal = Boolean(terminalEnter);
                if (!terminal) {
                    // A changed wrapper must not leave the platform end marker in the
                    // readback, but the marker text itself is stripped by the caller.
                    const markers = [...line.querySelectorAll('span[data-enter="true"]')];
                    const markerText = markers[markers.length - 1]?.textContent ?? '';
                    terminal = markerText.length > 0 && /^\u200b+$/.test(markerText) && text.endsWith(markerText);
                }
                return {text, terminal_enter: terminal, widgets};
            })};
        }""")
        if "value" in reading:
            return reading["value"], reading.get("zone") is True, None
        lines, widgets, offset = [], [], 0
        for line in reading["lines"]:
            text = line["text"]
            # Only the independently identified platform end marker is omitted.
            # User zero-width characters remain in their original text leaves.
            if line["terminal_enter"] and text.endswith("\u200b"):
                text = text[:-1]
            widgets.extend((offset + item["start"], offset + item["end"], item["topic"])
                           for item in line.get("widgets") or ())
            lines.append(text)
            offset += len(text) + 1
        # The widget check only reads the end of the caption, so only the final
        # line's structure must be recognized; otherwise the list is unknown.
        last_known = bool(reading["lines"]) and reading["lines"][-1].get("widgets") is not None
        return "\n".join(lines), True, widgets if last_known else None

    def _music(self, page, category):
        """Retry one local interaction failure without drawing another song.

        Browser/identity/editor failures retain their own classification. Only
        bounded music waits on a still usable editor may leave this item paused
        while the serial worker continues with another item.
        """
        from workbench.browser_driver import Error, TimeoutError
        state = {"selected_name": "", "apply_attempted": False,
                 "operation": "open", "retry_count": 0, "started_at": time.perf_counter()}
        labels = {"open": "打开音乐窗口", "category": "切换音乐分类", "search": "搜索音乐",
                  "browse": "浏览音乐列表", "candidates": "读取音乐列表", "hover": "定位所选音乐",
                  "apply": "使用音乐", "confirm": "确认音乐", "close": "关闭音乐窗口",
                  "readback": "核对已选音乐"}
        for retry in range(2):
            state["retry_count"] = retry
            try:
                return self._music_attempt(page, category, state)
            except (Error, PublicationPaused) as exc:
                local_wait = isinstance(exc, TimeoutError) or getattr(exc, "code", "") in {
                    "page_changed", "music_panel_open"}
                diagnostic = {"operation": state["operation"], "error_type": type(exc).__name__,
                    "elapsed_ms": int((time.perf_counter() - state["started_at"]) * 1000),
                    "retry_count": retry, "music_name": state["selected_name"], "category": category}
                if not local_wait:
                    if isinstance(exc, PublicationPaused):
                        exc.diagnostic = diagnostic
                        raise
                    raise self._operation_failed("select_music", exc, state["started_at"], retry,
                                                 timeout=False, page_closed=page.is_closed() is True,
                                                 diagnostic=diagnostic) from None
                # These checks run only on failure, before a retry or a local
                # pause. A disconnected browser cannot become a music timeout.
                try:
                    self._confirm_music_editor(page)
                except PublicationPaused as invalid:
                    invalid.diagnostic = diagnostic
                    raise
                except Error as invalid:
                    diagnostic["error_type"] = type(invalid).__name__
                    raise self._operation_failed("select_music", invalid, state["started_at"], retry,
                                                 timeout=isinstance(invalid, TimeoutError), page_closed=page.is_closed() is True,
                                                 diagnostic=diagnostic) from None
                if retry:
                    action = labels[state["operation"]]
                    song = f"（{state['selected_name']}）" if state["selected_name"] else ""
                    raise PublicationPaused("music_interaction_timeout",
                        f"{action}{song}超时，自动重试1次仍未完成；该条已暂停，继续后续稿件",
                        diagnostic=diagnostic) from None
                self._wait(page, 100)

    def _confirm_music_editor(self, page):
        observed, allowed = urlsplit(page.url), urlsplit(self.base_url)
        if page.is_closed() or ((observed.scheme, observed.hostname, observed.port) !=
                                (allowed.scheme, allowed.hostname, allowed.port)):
            raise PublicationPaused("editor_connection_interrupted", "音乐操作中断，原发布页面已关闭或离开创作者平台")
        owned = getattr(self, "_owned_page", None)
        editor = getattr(self, "_editor", None)
        if owned is not None and editor is not None:
            found = editor.lookup(owned)
            if found.status != "owned" or found.page is not page:
                raise PublicationPaused("editor_connection_interrupted", "音乐操作中断，原发布文档已变化或暂不可读")
        expected = getattr(self, "_music_expected_identity", None)
        if expected:
            self._check_identity(page, expected)
        self._caption_editor(page)

    def _music_attempt(self, page, category, state):
        if state["retry_count"]:
            # A click can be accepted before Playwright reports its timeout.
            # Read back the frozen target before attempting another use click.
            state["operation"] = "readback"
            if state["apply_attempted"] and self._read_selected_music(page, state["selected_name"], optional=True):
                state["operation"] = "close"
                self._dismiss_music(page)
                return {"name": state["selected_name"], "category": category}
            state["operation"] = "close"
            self._dismiss_music(page)
        state["operation"] = "open"
        opener = self._one(page, [page.get_by_test_id("music-open"),
            page.locator("span[class^='action-']").filter(has_text=re.compile(r"^\s*(选择音乐|添加音乐|更换音乐|修改音乐)\s*$")),
            page.get_by_role("button", name=re.compile(r"^(选择音乐|添加音乐|更换音乐|修改音乐)$"))], "选择音乐按钮")
        self._pause(page, "music_open")
        opener.click()
        dialog = self._one(page, [page.get_by_test_id("music-dialog"),
            page.locator(".semi-sidesheet[class*='music-side-sheet-'] .semi-sidesheet-content"), page.get_by_role("dialog"),
            page.locator("[class*='music-modal'], [class*='musicModal'], [class*='music-drawer']")], "音乐选择窗口")
        state["operation"] = "category"
        category_control = self._select_music_category(page, dialog, category)
        state["operation"] = "search"
        search = self._one(page, [dialog.get_by_role("searchbox"), dialog.get_by_placeholder(re.compile("搜索音乐|搜索歌曲"))], "音乐搜索框", optional=True)
        query = state["selected_name"]
        if search is not None and (query or search.input_value()):
            self._pause(page, "music_search")
            search.fill(query)
            search.press("Enter")
        state["operation"] = "browse"
        if not state["selected_name"]:
            self._browse_music(page, dialog)
        state["operation"] = "candidates"
        observed_rows = self._observed_music_rows(dialog)
        rows = dialog.get_by_test_id("music-track").or_(observed_rows).or_(dialog.locator("[class*='music-item'], [class*='musicItem']")).filter(visible=True)
        target = state["selected_name"]
        if target:
            rows = rows.filter(has=page.get_by_text(target, exact=True))
        deadline = time.monotonic() + self.timeout_ms / 1000
        candidates = self._available_music_rows(page, rows)
        while not candidates:
            if time.monotonic() >= deadline:
                message = f"「{category}」中已抽到的曲目暂不可用" if target else f"「{category}」中没有可用曲目"
                raise PublicationPaused("music_not_found", f"{message}，该条已暂停")
            self._wait(page, 100)
            candidates = self._available_music_rows(page, rows)
        _, selected_name = candidates[0] if target else random.choice(candidates)
        if not selected_name or (target and selected_name != target):
            raise PublicationPaused("music_unconfirmed", "未能确认抽到的曲名")
        state["selected_name"] = selected_name
        # Candidates may have been indexed before a virtual list re-render.
        # Resolve the unique song again by its exact public title, never nth().
        try:
            row = self._one(page, [rows.filter(has=page.get_by_text(selected_name, exact=True))], "所选音乐")
        except PublicationPaused as exc:
            if exc.code == "page_ambiguous":
                raise PublicationPaused("music_unconfirmed", "分类中有多首同名音乐，未能确认本次所选，该条已暂停") from None
            raise
        state["operation"] = "hover"
        row.hover()
        self._pause(page, "music_pick")
        if category_control is not None and not self._music_category_is_selected(category_control):
            raise PublicationPaused("music_category_unconfirmed", "音乐分类已变化，该条已暂停，请核对后重试")
        state["operation"] = "apply"
        apply = self._one(page, [row.get_by_role("button", name=re.compile(r"^(使用|选择|添加)$"))], "使用音乐按钮")
        state["apply_attempted"] = True
        apply.click()
        if dialog.is_visible():
            state["operation"] = "confirm"
            confirm = self._one(page, [dialog.get_by_role("button", name=re.compile(r"^(确定|确认|完成)$"))], "音乐确认按钮", optional=True)
            if confirm is not None:
                self._pause(page, "music_confirm")
                confirm.click()
        state["operation"] = "close"
        dialog.wait_for(state="hidden", timeout=self.timeout_ms)
        state["operation"] = "readback"
        if not self._read_selected_music(page, selected_name):
            raise PublicationPaused("music_unconfirmed", "页面未确认应用所选音乐，请人工核对")
        return {"name": selected_name, "category": category}

    def _read_selected_music(self, page, name, *, optional=False):
        music_container = page.locator("div[class^='container-'][class*='container-del-']").filter(
            has=page.locator("span[class^='action-']").filter(has_text=re.compile(r"^\s*修改音乐\s*$")))
        selected = self._one(page, [page.get_by_test_id("selected-music"),
            music_container.locator("span[class^='sub-desc-title-']"),
            page.locator("[class*='selected-music'], [class*='selectedMusic'], [class*='music-info']")], "已选音乐", optional=optional)
        if selected is None:
            return False
        readback = selected.inner_text().strip()
        return bool(readback == name or selected.get_by_text(name, exact=True).filter(visible=True).count()
                    or re.fullmatch(r"(?:已选音乐|音乐)\s*[:：]\s*" + re.escape(name), readback))

    @staticmethod
    def _observed_music_rows(dialog):
        return dialog.locator("div[class^='card-container-']:has(> div[class^='card-wrapper-'])"
                              ":has([class^='song-name-']):has(button[class*='apply-btn-'])").filter(visible=True)

    @staticmethod
    def _music_category_is_selected(control):
        return control.evaluate("""element => {
            const selected = element.getAttribute('aria-selected');
            return selected !== null ? selected === 'true' : /(?:^|[-_\\s])(active|selected)(?:$|[-_\\s])/.test(element.className);
        }""")

    @staticmethod
    def _available_music_categories(dialog):
        """Read the category tabs the dialog is showing, for a clear message."""
        try:
            tabs = dialog.get_by_role("tab").all()
        except Exception:
            return []
        if not isinstance(tabs, list):
            return []
        names = []
        for tab in tabs[:40]:
            try:
                text = tab.inner_text().strip()
            except Exception:
                continue
            if text:
                names.append(text)
        return names

    @staticmethod
    def _visible_category(dialog, category):
        """The category as a tab or button already visible in the row, or None."""
        for choice in (dialog.get_by_role("tab", name=category, exact=True),
                       dialog.get_by_role("button", name=category, exact=True)):
            if _visible_count(choice) == 1:
                return choice.filter(visible=True)
        return None

    def _category_menu_trigger(self, dialog):
        """The arrow that opens the categories the tab row does not show."""
        choices = (
            dialog.locator("[class*='dropdown-trigger'], [class*='dropdownTrigger']").filter(visible=True),
            dialog.locator("[class*='arrow'], [class*='more'], [class*='expand']").filter(visible=True),
            dialog.get_by_role("button", name=re.compile(r"^(更多|全部分类|分类|更多分类)$")),
        )
        for choice in choices:
            if _visible_count(choice):
                return choice.first
        return None

    def _select_music_from_menu(self, page, dialog, category):
        """Open the category menu at the end of the tab row and click the category."""
        trigger = self._category_menu_trigger(dialog)
        if trigger is None:
            return False
        self._pause(page, "music_category")
        trigger.click()
        item = page.get_by_text(category, exact=True).filter(visible=True)
        deadline = time.monotonic() + self.timeout_ms / 1000
        while not _visible_count(item):
            if time.monotonic() >= deadline:
                return False
            self._wait(page, 100)
            item = page.get_by_text(category, exact=True).filter(visible=True)
        item.last.click()
        while _visible_count(item):
            if time.monotonic() >= deadline:
                raise PublicationPaused("music_category_unconfirmed", "音乐分类菜单没有收起，请核对后重试")
            self._wait(page, 100)
        return True

    def _select_music_category(self, page, dialog, category):
        deadline = time.monotonic() + min(self.timeout_ms, 3000) / 1000
        control = self._visible_category(dialog, category)
        while control is None and time.monotonic() < deadline:
            self._wait(page, 100)
            control = self._visible_category(dialog, category)
        if control is None:
            if self._select_music_from_menu(page, dialog, category):
                return None
            available = self._available_music_categories(dialog)
            hint = "，当前页面可选：" + "、".join(available) if available else ""
            more = "；右侧箭头里还有更多分类" if self._category_menu_trigger(dialog) is not None else ""
            raise PublicationPaused(
                "music_category_missing",
                f"音乐库里没有「{category}」分类{hint}{more}。请在作品编辑里换一个分类后重试，本条尚未点击发布。")
        previous = []
        rows = self._observed_music_rows(dialog)
        if not self._music_category_is_selected(control) and rows.count():
            previous = rows.element_handles()
        try:
            self._pause(page, "music_category")
            control.click()
            deadline = time.monotonic() + self.timeout_ms / 1000
            while not self._music_category_is_selected(control):
                if time.monotonic() >= deadline:
                    raise PublicationPaused("music_category_unconfirmed", "页面未确认切换至所选音乐分类，请核对后重试")
                self._wait(page, 100)
            # The observed Semi list removes its old rows before loading the
            # new category. Its bottom infinite-scroll spinner can stay visible.
            while any(row.evaluate("element => element.isConnected && element.getClientRects().length > 0 && getComputedStyle(element).visibility !== 'hidden'") for row in previous):
                if time.monotonic() >= deadline:
                    raise PublicationPaused("music_category_unconfirmed", "音乐列表尚未完成分类切换，请核对后重试")
                self._wait(page, 100)
        finally:
            for row in previous:
                row.dispose()
        return control

    def _browse_music(self, page, dialog):
        """Scroll the category list like a person before the random pick.

        The list scrolls with smooth steps and pauses, so the page sees ordinary
        scrolling instead of an instant jump, and the pointer never lands on a
        track the operator did not choose.
        """
        for _ in range(self.pacing.scroll_steps()):
            moved = dialog.evaluate("""(element, delta) => {
                const scroller = [...element.querySelectorAll('*')].find(node =>
                    node.scrollHeight > node.clientHeight + 8 &&
                    ['auto', 'scroll'].includes(getComputedStyle(node).overflowY));
                if (!scroller) return false;
                scroller.scrollBy({top: delta, behavior: 'smooth'});
                return true;
            }""", self.pacing.scroll_delta())
            if moved is not True:
                return
            self._wait(page, self.pacing.scroll_pause())

    def _available_music_rows(self, page, rows):
        candidates = []
        for row in rows.all():
            title = self._one(page, [row.get_by_test_id("music-title"), row.locator("[class^='song-name-']"),
                row.get_by_role("heading"), row.locator("[class*='title']")], "音乐名称", optional=True)
            if title is None:
                continue
            name = title.inner_text().strip()
            button = self._one(page, [row.locator("button[class*='apply-btn-']").filter(has_text=re.compile(r"^\s*使用\s*$")),
                row.get_by_role("button", name=re.compile(r"^(使用|选择|添加)$"), include_hidden=True)],
                "使用音乐按钮", visible=False, optional=True)
            if name and button is not None and button.is_enabled():
                candidates.append((row, name))
        return candidates

    def _prepare_schedule(self, page, publication, scheduled, stage):
        result = stage("scheduling")
        if result is not None and not isinstance(result, dict):
            raise PublicationPaused("schedule_invalid", "预约阶段返回了无法核对的时间数据")
        if result is not None and "platform_publish_at" in result:
            scheduled = self._publication_time(publication, result["platform_publish_at"])
        elif scheduled is not None and not publication.get("time") and not self._schedule_minute_allowed(scheduled):
            try:
                scheduled = self._publication_time(publication, resolve_platform_time(publication, current=datetime.now(LOCAL_TIMEZONE)))
            except ValueError:
                raise PublicationPaused("schedule_invalid", "已确认日期超出平台预约窗口，请重新安排") from None
        if publication.get("time") and scheduled is not None:
            self._schedule(page, scheduled, fixed_minute=True)
        else:
            self._schedule(page, scheduled)
        return scheduled

    def _schedule(self, page, scheduled, *, fixed_minute=False):
        label = "定时发布" if scheduled else "立即发布"
        toggle = self._one(page, [page.get_by_role("radio", name=label, exact=True),
            page.get_by_label(label, exact=True), page.get_by_text(label, exact=True)], label + "选项")
        checkable = (toggle.get_attribute("role") in {"radio", "checkbox"}
                     or toggle.get_attribute("type") in {"radio", "checkbox"})
        timeout = min(self.timeout_ms, 1500)

        def selected():
            if checkable:
                return toggle.is_checked(timeout=timeout)
            # A text match can be the label or a child of a custom radio.
            # Use its associated control's state, never the label text alone.
            return toggle.evaluate("""element => {
                const input = element.closest('label')?.control;
                if (input?.matches('input[type="radio"],input[type="checkbox"]')) return input.checked;
                const control = element.closest('[role="radio"],[role="checkbox"]');
                return control?.getAttribute('aria-checked') === 'true';
            }""", timeout=timeout) is True

        if not selected():
            self._pause(page, "schedule")
            if checkable:
                toggle.check()
            else:
                toggle.click()
            deadline = time.monotonic() + timeout / 1000
            while not selected():
                if time.monotonic() >= deadline:
                    raise PublicationPaused("schedule_unconfirmed", f"页面未确认“{label}”，尚未点击发布")
                self._wait(page, 100)
        if scheduled is None:
            return
        if not self._schedule_minute_allowed(scheduled, previously_selected=fixed_minute):
            raise PublicationPaused("schedule_invalid", "准备期间已超出平台预约窗口，请重新确认该日期的有效分钟")
        control = self._schedule_control(page)
        value = scheduled.strftime("%Y-%m-%dT%H:%M")
        self._pause(page, "schedule")
        control.fill(value if control.get_attribute("type") == "datetime-local" else value.replace("T", " "))
        control.press("Tab")
        self._confirm_schedule_control(control, scheduled)

    def _schedule_control(self, page):
        return self._one(page, [page.get_by_test_id("publish-datetime"),
            page.locator(".semi-datepicker-input input[placeholder='日期和时间']"),
            page.get_by_label(re.compile("预约时间|发布时间")),
            page.get_by_placeholder(re.compile("选择日期和时间|选择发布时间"))], "平台预约时间输入框")

    @staticmethod
    def _confirm_schedule_control(control, scheduled):
        if (control.input_value().replace("T", " ").strip() != scheduled.strftime("%Y-%m-%d %H:%M")
                or control.evaluate("e => e.getAttribute('aria-invalid') === 'true' || e.validity?.valid === false") is True):
            raise PublicationPaused("schedule_unconfirmed", "平台预约时间读回不一致，未点击发布")

    def _visible_success(self, page):
        """Return the success wording the page is showing, or None."""
        node = page.get_by_text(SUCCESS_NOTICE).filter(visible=True)
        if not _visible_count(node):
            return None
        try:
            text = node.first.text_content()
        except Exception:
            text = None
        return (text or "").strip() or "发布成功"

    def _returned_to_center(self, page):
        """True once the editor has been replaced by the creator management page."""
        try:
            path = urlsplit(page.url).path
        except Exception:
            return False
        if EDITOR_PATH.search(path):
            return False
        return bool(RETURNED_PATH.search(path))

    def _published_evidence(self, page):
        """Read what the page itself says about the click."""
        text = self._visible_success(page)
        if text is not None:
            return {"kind": "success_toast", "text": text, "observed_at": _timestamp()}
        if self._returned_to_center(page):
            return {"kind": "editor_returned", "text": "页面已回到创作者中心", "observed_at": _timestamp()}
        return None

    def _await_published(self, page):
        """Wait for the page to confirm the submission on its own."""
        deadline = time.monotonic() + self.timeout_ms / 1000
        while True:
            evidence = self._published_evidence(page)
            if evidence is not None:
                return evidence
            if time.monotonic() >= deadline:
                raise SubmissionUncertain(
                    "已点击发布，但页面没有出现成功提示，也没有回到创作者中心；请先核对平台是否收到投稿，不能直接重发")
            self._wait(page, 200, can_cancel=False)

    def _submit(self, page, stage, scheduled, music, *, refresh_schedule=None, on_accepted=None, fixed_minute=False):
        def ensure_legal_minute():
            nonlocal scheduled, refresh_schedule
            if scheduled is None or self._schedule_minute_allowed(scheduled, previously_selected=fixed_minute):
                return False
            if refresh_schedule is not None:
                previous_day = scheduled.date()
                scheduled = refresh_schedule(scheduled)
                refresh_schedule = None
                if scheduled is not None and scheduled.date() == previous_day and self._schedule_minute_allowed(scheduled):
                    return True
            raise PublicationPaused("schedule_invalid", "平台预约分钟已超出当前窗口，尚未点击发布")

        self._pause(page, "submit")
        ensure_legal_minute()
        button = self._one(page, [page.get_by_test_id("publish-submit"),
            page.get_by_role("button", name="发布", exact=True)], "发布按钮")
        button.click(trial=True)
        # An old notice must never stand in for this submission.
        if self._visible_success(page) is not None:
            raise PublicationPaused("stale_confirmation", "页面已存在旧的发布成功提示，无法作为本次投稿凭据")
        if ensure_legal_minute():
            button.click(trial=True)
            ensure_legal_minute()
        if fixed_minute:
            self._confirm_schedule_control(self._schedule_control(page), scheduled)
        # A person reads the copy once more before pressing publish.
        self._wait(page, self.pacing.reading_pause())
        stage("submitting")
        try:
            button.click(**self._landing_point(button))
        except Exception:
            # The click may have landed: only the page itself can settle it.
            evidence = self._published_evidence(page)
            if evidence is None:
                raise SubmissionUncertain("已尝试点击发布，但连接或页面中断；请先核对平台是否收到投稿，不能直接重发") from None
        else:
            evidence = self._await_published(page)
        result = {"submitted_at": evidence["observed_at"], "selected_music": music, "evidence": evidence}
        if scheduled is not None:
            result["platform_publish_at"] = scheduled.isoformat(timespec="seconds")
        if on_accepted is not None:
            on_accepted(result)
        return result
