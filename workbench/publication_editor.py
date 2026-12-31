"""Locate and settle only the exact editor document owned by a checkpoint."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import re
import time

from workbench import browser_driver
from workbench.publisher_types import PublicationPaused


NONCE_PROPERTY = "__xuzuo_publication_editor_nonce__"
NONCE = re.compile(r"[a-f0-9]{32}")
TARGET_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}")


@dataclass(frozen=True)
class EditorLookup:
    status: str
    page: object = None


class PublicationEditor:
    """Keep document ownership separate from navigation, upload and Store leases.

    The immutable nonce lives in the current JavaScript global only. Reloading
    the page ends that ownership, even when Chrome retains its target identifier.
    """

    def __init__(self, context, *, timeout_ms=30000):
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
            raise ValueError("编辑页等待时限须为正整数毫秒")
        self.context = context
        self.timeout_ms = timeout_ms

    @contextmanager
    def _session(self, page=None):
        if page is None:
            session = self.context.browser.new_browser_cdp_session()
        else:
            session = self.context.new_cdp_session(page)
        try:
            yield session
        finally:
            try:
                session.detach()
            except Exception:
                # A page/browser closing can detach its session first.
                pass

    def _send(self, session, method, parameters=None, *, timeout_ms=None):
        return browser_driver.cdp_send(session, method, parameters,
                                       timeout_ms=self.timeout_ms if timeout_ms is None else timeout_ms)

    def _target_info(self, page, *, timeout_ms=None):
        with self._session(page) as session:
            response = self._send(session, "Target.getTargetInfo", timeout_ms=timeout_ms)
        info = response.get("targetInfo", {})
        target_id = info.get("targetId")
        if not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id):
            raise PublicationPaused("checkpoint_page_unreadable", "无法核对编辑页标识，请稍后重试")
        # Do not return the protocol response's title, URL or other metadata.
        return {"target_id": target_id, "context_id": info.get("browserContextId"),
                "blank": info.get("url") == "about:blank"}

    def target_id(self, page):
        try:
            return self._target_info(page)["target_id"]
        except PublicationPaused:
            raise
        except Exception:
            raise PublicationPaused("checkpoint_page_unreadable", "无法核对编辑页标识，请稍后重试") from None

    def _targets(self):
        with self._session() as session:
            response = self._send(session, "Target.getTargets", {"filter": [{}]})
        targets = response.get("targetInfos")
        if not isinstance(targets, list) or any(not isinstance(item, dict) or not isinstance(item.get("targetId"), str) for item in targets):
            raise PublicationPaused("checkpoint_page_unreadable", "无法确认原编辑页是否仍然存在")
        return {item["targetId"] for item in targets}

    @staticmethod
    def _nonce(nonce):
        if not isinstance(nonce, str) or not NONCE.fullmatch(nonce):
            raise PublicationPaused("checkpoint_page_invalid", "编辑页归属标记有误")

    def _descriptor(self, descriptor):
        if not isinstance(descriptor, dict) or set(descriptor) != {"target_id", "nonce"}:
            raise PublicationPaused("checkpoint_page_invalid", "编辑页归属记录有误")
        self._nonce(descriptor["nonce"])
        if not isinstance(descriptor["target_id"], str) or not TARGET_ID.fullmatch(descriptor["target_id"]):
            raise PublicationPaused("checkpoint_page_invalid", "编辑页标识有误")
        return descriptor

    def _document(self, page, descriptor, *, bind=False):
        self._nonce(descriptor["nonce"])
        property_name = json.dumps(NONCE_PROPERTY)
        nonce = json.dumps(descriptor["nonce"])
        definition = ""
        if bind:
            definition = f"""
                if (current === undefined) {{
                    Object.defineProperty(globalThis, {property_name}, {{
                        value: {nonce}, writable: false, configurable: false,
                        enumerable: false
                    }});
                    current = Object.getOwnPropertyDescriptor(globalThis, {property_name});
                }}
            """
        expression = f"""(() => {{
            let current = Object.getOwnPropertyDescriptor(globalThis, {property_name});
            {definition}
            return Boolean(current && Object.hasOwn(current, 'value')
                && current.value === {nonce}
                && current.writable === false && current.configurable === false);
        }})()"""
        with self._session(page) as session:
            info = self._send(session, "Target.getTargetInfo").get("targetInfo", {})
            if info.get("targetId") != descriptor["target_id"]:
                return "unreadable"
            response = self._send(session, "Runtime.evaluate", {
                "expression": expression, "returnByValue": True,
                "awaitPromise": False, "timeout": self.timeout_ms,
            })
        if response.get("exceptionDetails"):
            return "unreadable"
        result = response.get("result", {})
        if result.get("type") != "boolean" or not isinstance(result.get("value"), bool):
            return "unreadable"
        return "owned" if result["value"] else "replaced"

    def bind(self, page, nonce):
        """Call after the initial navigation and before assigning upload files."""
        self._nonce(nonce)
        try:
            descriptor = {"target_id": self.target_id(page), "nonce": nonce}
            status = self._document(page, descriptor, bind=True)
        except PublicationPaused:
            raise
        except Exception:
            raise PublicationPaused("checkpoint_page_unreadable", "无法确认新编辑页归属，请稍后重试") from None
        if status != "owned":
            raise PublicationPaused("checkpoint_page_conflict", "编辑页已有其它归属标记，不能接管该页面")
        return descriptor

    def _page_for_target(self, target_id):
        matches = []
        for page in list(self.context.pages):
            try:
                if not page.is_closed() and self.target_id(page) == target_id:
                    matches.append(page)
            except Exception:
                # Metadata failure on another tab does not grant ownership.
                continue
        return matches[0] if len(matches) == 1 else None

    def lookup(self, descriptor):
        """Return owned, missing, replaced or unreadable without reading other tabs."""
        self._descriptor(descriptor)
        try:
            if descriptor["target_id"] not in self._targets():
                return EditorLookup("missing")
            page = self._page_for_target(descriptor["target_id"])
            if page is None:
                return EditorLookup("unreadable")
            status = self._document(page, descriptor)
            return EditorLookup(status, page if status == "owned" else None)
        except Exception:
            return EditorLookup("unreadable")

    def _context_id(self):
        for page in list(self.context.pages):
            if not page.is_closed():
                return self._target_info(page)["context_id"]
        with self._session() as session:
            response = self._send(session, "Target.getBrowserContexts")
        if response.get("browserContextIds") == [] and self.context.browser.contexts == [self.context]:
            return None
        raise PublicationPaused("checkpoint_page_unreadable", "无法确认后台编辑页所属的浏览器环境")

    def new_page(self):
        """Create an about:blank tab in the verified context without activation."""
        try:
            parameters = {"url": "about:blank", "background": True}
            context_id = self._context_id()
            if context_id:
                parameters["browserContextId"] = context_id
            existing_pages = set(self.context.pages)
            with self._session() as session:
                response = self._send(session, "Target.createTarget", parameters)
                target_id = response.get("targetId")
                if not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id):
                    raise PublicationPaused("checkpoint_page_unreadable", "后台编辑页未返回有效标识")
                try:
                    return self._wait_for_new_page(session, target_id, existing_pages)
                except PublicationPaused as exc:
                    if exc.code != "editor_attach_replaced":
                        self._close_new_blank_target(session, target_id, context_id)
                    raise
                except Exception:
                    self._close_new_blank_target(session, target_id, context_id)
                    raise
        except PublicationPaused:
            raise
        except Exception:
            raise PublicationPaused("checkpoint_page_unreadable", "无法建立后台编辑页，请稍后重试") from None

    def _wait_for_new_page(self, session, target_id, existing_pages):
        # Chrome can acknowledge creation before Playwright publishes the Page.
        # An unrelated tab opened during this wait does not establish ownership.
        deadline = time.monotonic() + self.timeout_ms / 1000
        while time.monotonic() < deadline:
            for page in self.context.pages:
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    break
                if page in existing_pages or page.is_closed():
                    continue
                try:
                    info = self._target_info(page, timeout_ms=remaining_ms)
                except Exception:
                    continue  # An announced page can still be initializing.
                if info["target_id"] == target_id:
                    if not info["blank"]:
                        raise PublicationPaused("editor_attach_replaced", "新建后台标签页已被使用，尚未上传素材。请重新开始此计划。")
                    return page
                existing_pages.add(page)
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            try:
                # The protocol round trip also delivers Playwright's page events.
                self._send(session, "Target.getTargetInfo", {"targetId": target_id}, timeout_ms=remaining_ms)
            except Exception:
                if time.monotonic() < deadline:
                    raise
                break
            time.sleep(min(0.02, remaining_ms / 1000))
        raise PublicationPaused("editor_attach_timeout", "Chrome 已创建后台标签页，但尚未接入投稿编辑器。未上传素材，请稍后重试。")

    def _close_new_blank_target(self, session, target_id, context_id):
        """Release our unbound blank tab only while it remains our creation."""
        try:
            timeout_ms = min(self.timeout_ms, 500)
            response = self._send(session, "Target.getTargetInfo", {"targetId": target_id}, timeout_ms=timeout_ms)
            info = response.get("targetInfo", {})
            if (info.get("targetId") == target_id and info.get("type") == "page" and info.get("url") == "about:blank"
                    and (context_id is None or info.get("browserContextId") == context_id)):
                self._send(session, "Target.closeTarget", {"targetId": target_id}, timeout_ms=timeout_ms)
        except Exception:
            # No upload began. Cleanup failure must not mask the attach failure.
            pass

    def close_original(self, descriptor):
        """Confirm the original document ended, preserving a replacement document."""
        self._descriptor(descriptor)
        found = self.lookup(descriptor)
        if found.status in {"missing", "replaced"}:
            return True
        if found.status != "owned":
            raise PublicationPaused("checkpoint_page_unreadable", "原编辑页暂不可读，尚未确认上传终止")
        try:
            # Keep the immutable document check adjacent to the exact close.
            current = self._document(found.page, descriptor)
            if current == "replaced":
                return True
            if current != "owned":
                raise PublicationPaused("checkpoint_page_unreadable", "原编辑页归属暂时无法确认")
            with self._session() as session:
                self._send(session, "Target.closeTarget", {"targetId": descriptor["target_id"]})
            deadline = time.monotonic() + self.timeout_ms / 1000
            while descriptor["target_id"] in self._targets():
                if time.monotonic() >= deadline:
                    raise PublicationPaused("checkpoint_page_unreadable", "原编辑页仍存在，尚未确认上传终止")
                time.sleep(0.02)
            return True
        except PublicationPaused:
            raise
        except Exception:
            # A failed close response is not proof that the target disappeared.
            try:
                if descriptor["target_id"] not in self._targets():
                    return True
            except Exception:
                pass
            raise PublicationPaused("checkpoint_page_unreadable", "尚未确认原编辑页已关闭，请稍后重试") from None
