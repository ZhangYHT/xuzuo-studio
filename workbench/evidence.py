"""Capture a verified public work page in an application-owned browser session."""

from datetime import datetime
from pathlib import Path
import re
import time
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from workbench import browser_driver
from workbench.publication import LOCAL_TIMEZONE
from workbench.publisher_types import PublicationPaused


DOUYIN_ORIGIN = "https://www.douyin.com"
WORK_PATH = re.compile(r"^/(video|note)/([0-9]{18,20})/?$")


class DouyinEvidence:
    """Check the work ID, author and visible media before returning a PNG path.

    Production page selectors require acceptance against the current public
    Douyin page. Missing or ambiguous page information pauses collection.
    The capture flow never uses a creator management list as work evidence.
    """

    def __init__(self, profile_root, channel="msedge", headless=False,
                 timeout_ms=30000, base_url=DOUYIN_ORIGIN, cdp_endpoint=None,
                 should_cancel=lambda: False, executable_path=None):
        parsed = urlsplit(base_url)
        self.fixture = base_url.rstrip("/") != DOUYIN_ORIGIN
        if self.fixture and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                                 and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment):
            raise ValueError("自定义作品页入口只允许本机测试页面")
        if channel not in {"msedge", "chrome", "chromium"}:
            raise ValueError("浏览器通道须为 msedge、chrome 或 chromium")
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0:
            raise ValueError("页面等待时限须为正整数毫秒")
        if cdp_endpoint is not None:
            endpoint = urlsplit(cdp_endpoint)
            if endpoint.scheme not in {"http", "ws"} or endpoint.hostname != "127.0.0.1" or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
                raise ValueError("只允许工作台已核验的本机专用浏览器连接")
        self.profile_root = Path(profile_root).resolve()
        self.channel, self.headless, self.timeout_ms = channel, headless, timeout_ms
        self.base_url, self.cdp_endpoint = base_url.rstrip("/"), cdp_endpoint
        self.executable_path = executable_path
        if not callable(should_cancel):
            raise ValueError("截图取消检查需要为可调用函数")
        self.should_cancel = should_cancel

    def _check_cancelled(self):
        if self.should_cancel():
            raise PublicationPaused("capture_cancelled", "截图已停止，可稍后独立重试")

    def capture(self, job, output_path):
        """Check cancellation between operations and before committing the PNG.

        An active Playwright operation may finish or reach its timeout before a
        stop request is observed. Cleanup closes only this capture's resources.
        """
        self._check_cancelled()
        work_path, post_id, kind, identity, profile = self._validate(job)
        output = Path(output_path).resolve()
        if output.suffix.lower() != ".png":
            raise PublicationPaused("evidence_output_invalid", "作品页截图需要保存为 PNG 文件")
        try:
            from workbench.browser_driver import Error, sync_playwright
        except ImportError:
            raise PublicationPaused("dependency_missing", browser_driver.dependency_message()) from None

        temporary = None
        with sync_playwright() as playwright:
            context = page = None
            try:
                self._check_cancelled()
                if self.cdp_endpoint:
                    browser = playwright.chromium.connect_over_cdp(self.cdp_endpoint, timeout=self.timeout_ms)
                    if len(browser.contexts) != 1:
                        raise PublicationPaused("browser_ambiguous", "专用浏览器会话无法唯一识别")
                    context = browser.contexts[0]
                    from workbench.publication_editor import PublicationEditor
                    page = PublicationEditor(context, timeout_ms=self.timeout_ms).new_page()
                else:
                    options = {"headless": self.headless, "accept_downloads": False,
                               "viewport": {"width": 1440, "height": 1000}}
                    if self.executable_path is not None:
                        options["executable_path"] = self.executable_path
                    elif self.channel != "chromium":
                        options["channel"] = self.channel
                    # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
                    options["args"] = ["--disable-features=AutofillAiWalletPrivatePasses"]
                    context = playwright.chromium.launch_persistent_context(str(profile), **options)
                    page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(self.timeout_ms)
                self._check_cancelled()
                page.goto(self.base_url + work_path, wait_until="domcontentloaded")
                self._check_cancelled()
                self._check_work_url(page, post_id, kind)
                container = self._work_container(page, post_id)
                self._wait_media(page, container, kind)
                self._check_author(page, context, container, identity)
                self._check_work_url(page, post_id, kind)
                output.parent.mkdir(parents=True, exist_ok=True)
                temporary = output.with_name(".capture-" + uuid4().hex + ".png")
                self._check_cancelled()
                container.screenshot(path=str(temporary), timeout=self.timeout_ms)
                self._check_cancelled()
                self._check_work_url(page, post_id, kind)
                self._wait_media(page, container, kind)
                self._check_author(page, context, container, identity)
                observed_at = datetime.now(LOCAL_TIMEZONE).isoformat(timespec="seconds")
                self._check_cancelled()
                temporary.replace(output)
                temporary = None
                return {"path": str(output), "observed_at": observed_at, "platform_post_id": post_id}
            except PublicationPaused:
                raise
            except Error:
                self._check_cancelled()
                raise PublicationPaused("evidence_capture_failed", "作品页面或截图未能完成，请稍后重试") from None
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
                if self.cdp_endpoint and page is not None:
                    try:
                        page.close()
                    except Error:
                        pass
                elif context is not None:
                    try:
                        context.close()
                    except Error:
                        pass

    def _validate(self, job):
        if not isinstance(job, dict) or not job.get("url"):
            raise PublicationPaused("evidence_url_missing", "尚无明确的作品链接，等待补齐后再截图")
        if not isinstance(job["url"], str):
            raise PublicationPaused("evidence_url_invalid", "作品链接需要为文本")
        try:
            url = urlsplit(job["url"])
            port = url.port
        except ValueError:
            raise PublicationPaused("evidence_url_invalid", "作品页链接格式无效") from None
        match = WORK_PATH.fullmatch(url.path)
        if url.scheme != "https" or url.hostname not in {"www.douyin.com", "douyin.com"} or url.username or url.password or port not in {None, 443} or not match:
            raise PublicationPaused("evidence_url_invalid", "截图需要抖音 video 或 note 的明确作品页链接")
        route, post_id = match.groups()
        kind = job.get("kind")
        if kind not in {"image", "video"} or route != ("note" if kind == "image" else "video"):
            raise PublicationPaused("evidence_kind_mismatch", "作品链接类型与发布类型不一致")
        if job.get("platform_post_id") is not None and str(job["platform_post_id"]) != post_id:
            raise PublicationPaused("evidence_post_mismatch", "作品链接与已记录的作品 ID 不一致")
        identity = job.get("expected_identity")
        if not isinstance(identity, dict) or not any(isinstance(identity.get(key), str) and identity[key].strip() for key in ("sec_uid", "handle")):
            raise PublicationPaused("identity_missing", "缺少可核对的作品作者 sec_uid 或抖音号")
        account_id = job.get("account_id")
        if not isinstance(account_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", account_id):
            raise PublicationPaused("account_invalid", "账号档案标识无效")
        profile = (self.profile_root / account_id).resolve()
        if profile.parent != self.profile_root:
            raise PublicationPaused("account_invalid", "账号档案位置超出专用目录")
        return f"/{route}/{post_id}", post_id, kind, identity, profile

    def _actual_path(self, url):
        parsed = urlsplit(url)
        if self.fixture:
            base = urlsplit(self.base_url)
            prefix = base.path.rstrip("/")
            if (parsed.scheme, parsed.hostname, parsed.port) != (base.scheme, base.hostname, base.port) or not parsed.path.startswith(prefix + "/"):
                return None
            return parsed.path[len(prefix):]
        if parsed.scheme == "https" and parsed.hostname in {"www.douyin.com", "douyin.com"} and parsed.port in {None, 443} and not parsed.username and not parsed.password:
            return parsed.path
        return None

    def _check_work_url(self, page, post_id, kind):
        self._check_cancelled()
        self._check_access(page)
        match = WORK_PATH.fullmatch(self._actual_path(page.url) or "")
        if not match or match.groups() != ("note" if kind == "image" else "video", post_id):
            raise PublicationPaused("evidence_redirected", "页面跳转后作品 ID 或类型不一致，未生成截图证据")

    def _check_access(self, page):
        blockers = page.get_by_text(re.compile(r"^(作品不存在|作品已删除|作品已下架|当前作品不可见|暂时无法查看|暂无权限查看|登录后查看作品|请先登录)$"))
        if any(self._visible(item) for item in blockers.all()):
            raise PublicationPaused("evidence_unavailable", "作品当前不可见或需要登录，等待页面可见后再截图")
        dialogs = page.get_by_role("dialog", name=re.compile("登录|安全验证|验证码"))
        if any(self._visible(item) for item in dialogs.all()):
            raise PublicationPaused("login_required", "作品页面需要人工登录或验证")

    @staticmethod
    def _visible(locator):
        return locator.evaluate("""el => {
            const rect = el.getBoundingClientRect(), style = getComputedStyle(el);
            return rect.width > 0 && rect.height > 0 && rect.right > 0 && rect.bottom > 0 &&
              rect.left < innerWidth && rect.top < innerHeight && style.visibility !== 'hidden' &&
              style.display !== 'none' && Number(style.opacity) > 0 &&
              (!el.checkVisibility || el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}));
        }""")

    def _unique(self, page, choices, label):
        deadline = time.monotonic() + self.timeout_ms / 1000
        while True:
            self._check_cancelled()
            self._check_access(page)
            for choice in choices:
                visible = [item for item in choice.all()[:40] if self._visible(item)]
                if len(visible) == 1:
                    return visible[0]
                if len(visible) > 1:
                    raise PublicationPaused("evidence_ambiguous", f"{label}无法唯一识别，等待人工核对")
            if time.monotonic() >= deadline:
                raise PublicationPaused("evidence_not_visible", f"{label}尚未可见，等待页面准备后再截图")
            page.wait_for_timeout(100)

    def _work_container(self, page, post_id):
        container = self._unique(page, [
            page.locator(f"[data-post-id='{post_id}'],[data-aweme-id='{post_id}']"),
            page.get_by_test_id("work-detail"),
            page.get_by_role("article", name=re.compile("作品详情|视频详情|图文详情")),
            page.locator("[data-e2e='aweme-detail'],[data-e2e='video-detail'],[data-e2e='note-detail']"),
        ], "作品详情容器")
        for name in ("data-post-id", "data-aweme-id"):
            claimed = container.get_attribute(name)
            if claimed is not None and claimed != post_id:
                raise PublicationPaused("evidence_post_mismatch", "页面作品容器的 ID 与请求不一致")
        return container

    def _wait_media(self, page, container, kind):
        deadline = time.monotonic() + self.timeout_ms / 1000
        while True:
            self._check_cancelled()
            self._check_access(page)
            if self._visible(container):
                for media in container.locator("video" if kind == "video" else "img").all()[:40]:
                    if not self._visible(media):
                        continue
                    ready = media.evaluate("""el => {
                        if(el.tagName === 'VIDEO') return el.readyState >= 2 && el.videoWidth > 0 && el.videoHeight > 0;
                        const rect = el.getBoundingClientRect();
                        return !el.closest('[data-testid="work-author"],[class*="author"],[data-e2e*="author"]') &&
                          el.complete && el.naturalWidth > 0 && el.naturalHeight > 0 && rect.width >= 100 && rect.height >= 100;
                    }""")
                    if ready:
                        return
            if time.monotonic() >= deadline:
                raise PublicationPaused("evidence_not_visible", "作品媒体尚未加载或当前不可见，未生成截图证据")
            page.wait_for_timeout(100)

    def _check_author(self, page, context, container, expected):
        self._check_cancelled()
        author = self._unique(page, [container.get_by_test_id("work-author"),
            container.locator("[data-e2e='video-author'],[data-e2e='note-author'],[class*='author-info'],[class*='authorInfo']"),
            container.locator("[data-e2e='video-author-name'],a[rel='author']")], "作品作者信息")
        links = [author] if author.evaluate("el => el.tagName === 'A'") else author.locator("a[href]").all()
        identities = set()
        for link in links:
            if not self._visible(link):
                continue
            parsed = urlsplit(link.get_attribute("href") or "")
            match = re.fullmatch(r"/user/([^/]+)/?", parsed.path)
            if parsed.scheme == "https" and parsed.hostname in {"www.douyin.com", "douyin.com"} and match:
                identities.add(unquote(match.group(1)))
        handles = set(re.findall(r"抖音号\s*[:：]\s*([^\s|]+)", author.inner_text()))
        matched = False
        for key, values in (("sec_uid", identities), ("handle", handles)):
            value = expected.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            if values and values != {value.strip()}:
                raise PublicationPaused("identity_mismatch", "作品作者与该账号已绑定的公开身份不一致")
            matched = matched or bool(values)
        if matched:
            return
        if expected.get("handle") and len(identities) == 1:
            self._profile_handle(context, next(iter(identities)), expected["handle"].strip())
            return
        raise PublicationPaused("identity_unverifiable", "作品作者缺少可核验的公开身份，等待人工核对")

    def _profile_handle(self, context, sec_uid, expected_handle):
        self._check_cancelled()
        profile = context.new_page()
        try:
            profile.set_default_timeout(self.timeout_ms)
            profile_path = "/user/" + quote(sec_uid, safe="")
            self._check_cancelled()
            profile.goto(self.base_url + profile_path, wait_until="domcontentloaded")
            self._check_cancelled()
            self._check_access(profile)
            if self._actual_path(profile.url) != profile_path:
                raise PublicationPaused("identity_unverifiable", "作者公开主页发生跳转，未能核对抖音号")
            info = self._unique(profile, [profile.get_by_test_id("profile-info"),
                profile.locator("[data-e2e='user-info'],[class*='user-info'],[class*='userInfo']")], "作者公开主页信息")
            handles = set(re.findall(r"抖音号\s*[:：]\s*([^\s|]+)", info.inner_text()))
            if not handles:
                raise PublicationPaused("identity_unverifiable", "作者公开主页未显示可核验的抖音号")
            if handles != {expected_handle}:
                raise PublicationPaused("identity_mismatch", "作品作者公开主页的抖音号与绑定账号不一致")
            self._check_cancelled()
        finally:
            profile.close()
