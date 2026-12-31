"""Supervise local publication and collection without confusing their success."""

from datetime import datetime, timezone
import logging
import threading
import time

from workbench import browser_driver
from workbench.errors import DomainError
from workbench.execution_monitor import ExecutionMonitor, WATCHDOG_PAUSED, WATCHDOG_PRE_SUBMIT
from workbench.publication_checkpoints import CLEANUP_ATTENTION
from workbench.publisher_types import PublicationPaused, SubmissionUncertain


OUTCOME_SAVE_WAIT = "执行结果保存尚未确认，正在重试，后续稿件等待中"
CHECKPOINT_RECOVERY_WAIT = "正在确认上次上传的结束状态，后续稿件等待中"
OWNER_RECHECK_SECONDS = 5


def dependency_status():
    available = browser_driver.available()
    return {"available": available, "message": "自动投稿组件可用；需绑定账号身份后开始本轮发布" if available else "当前缺少自动投稿组件，可继续管理内容；安装版会包含所需运行环境"}


class ExecutionWorker:
    def __init__(self, store, browsers, *, publisher_factory=None):
        self.store, self.browsers = store, browsers
        self.factory = publisher_factory
        self.stop_event = threading.Event()
        self.active_attempt = None
        self._last_error = None
        self.notification_error = None
        self.threads = []
        self.last_tick_at = time.time()
        self.progress_failed = threading.Event()
        self.monitor = ExecutionMonitor()
        self._tick_lock = threading.Lock()
        self._outcome = None
        self._recovery = None
        self._next_owner_recheck = time.monotonic() + OWNER_RECHECK_SECONDS

    @property
    def last_error(self):
        return self.monitor.watchdog() or self._last_error

    @last_error.setter
    def last_error(self, value):
        self._last_error = value

    def start(self):
        if self.threads:
            return
        self.store.recover_execution()
        self._next_owner_recheck = time.monotonic() + OWNER_RECHECK_SECONDS
        for target in (self._publications, self._notifications, self._heartbeat):
            thread = threading.Thread(target=target, daemon=True)
            self.threads.append(thread)
            thread.start()

    def stop(self):
        self.stop_event.set()
        for thread in self.threads:
            if thread is not threading.current_thread():
                thread.join(timeout=2)

    def _heartbeat(self):
        while not self.stop_event.wait(5):
            if self.active_attempt:
                try:
                    self.monitor.watchdog(self.active_attempt)
                    self.store.heartbeat_execution(self.active_attempt)
                except Exception:
                    self.progress_failed.set()
                    self.last_error = "执行进度暂未能写入，将在下个安全边界停止"

    def _publications(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                self.last_error = "执行监督暂时异常，请检查本机日志与计划状态"
            self.stop_event.wait(1)

    def _notifications(self):
        while not self.stop_event.is_set():
            try:
                self.store.integration.tick()
                self.notification_error = None
            except Exception:
                self.notification_error = "采集通知暂未完成，记录已保留"
            self.stop_event.wait(2)

    def tick(self):
        if self.stop_event.is_set() or not self._tick_lock.acquire(blocking=False):
            return False
        try:
            return self._tick()
        finally:
            # A continuous upload can legitimately take minutes while other due works queue.
            self.last_tick_at = time.time()
            self._tick_lock.release()

    def _tick(self):
        if self._outcome is not None:
            return self._save_outcome()
        if self._recovery is None:
            current = time.monotonic()
            recheck_owners = current >= self._next_owner_recheck
            self._recovery = self.store.claim_checkpoint_recovery(recheck_owners=recheck_owners)
            if recheck_owners:
                self._next_owner_recheck = current + OWNER_RECHECK_SECONDS
        if self._recovery is not None:
            return self._recover_checkpoint()
        current = time.time()
        if current - self.last_tick_at > 5:
            self.store.expire_missed_execution()
        self.last_tick_at = current
        plan = self.store.claim_execution(browser_available=bool(self.factory) or self.store.browser_runtime_available())
        if not plan:
            return False
        self.active_attempt = plan["attempt_id"]
        self.progress_failed.clear()
        options = plan.get("execution_options", {})
        self.monitor.begin(plan, enabled=options.get("preview_enabled", True))
        observed_acceptance = None
        try:
            snapshot = dict(plan["snapshot"])
            identity = snapshot.get("publisher_identity", {})
            channel = self.store.channels.require(plan["platform_id"])
            channel.require_identity(identity)
            media_root = (self.store.directory / "media").resolve()
            assets = []
            for asset in snapshot["assets"]:
                target = (media_root / asset["file"]).resolve()
                if not target.is_relative_to(media_root) or not target.is_file():
                    raise DomainError("原始素材不存在或路径异常，请取消计划后重新整理", "asset_missing", 409)
                assets.append({**asset, "path": str(target)})
            snapshot["assets"] = assets

            cancel_after, cancelled = 0.0, False

            def should_cancel():
                nonlocal cancel_after, cancelled
                if (self.stop_event.is_set() or self.progress_failed.is_set()
                        or self.monitor.watchdog(plan["attempt_id"]) == WATCHDOG_PRE_SUBMIT):
                    return True
                current = time.monotonic()
                if not cancelled and current >= cancel_after:
                    cancelled = self.store.execution_should_cancel(plan["id"], plan["attempt_id"])
                    cancel_after = current + 0.5
                # advance_execution rechecks the attempt and stop flags inside
                # the submit-intent transaction immediately before the click.
                return cancelled

            if self.factory:
                publisher = self.factory(plan)
                adapter_options = {}
            else:
                publisher = channel.publisher(self.store, self.browsers, plan, should_cancel)

                def checkpoint_changed(event, data):
                    current = plan["checkpoint"]
                    plan["checkpoint"] = self.store.checkpoint_update(current["id"], current["lease_id"], event, data)
                    return plan["checkpoint"]

                adapter_options = {"checkpoint": plan["checkpoint"], "on_checkpoint": checkpoint_changed} if plan["checkpoint"] else {}

            def stage(phase):
                if self.monitor.watchdog(plan["attempt_id"]) == WATCHDOG_PRE_SUBMIT:
                    raise PublicationPaused("publication_timeout", WATCHDOG_PAUSED)
                result = self.store.advance_execution(plan["id"], plan["attempt_id"], phase)
                self.monitor.stage(plan["attempt_id"], phase)
                return result

            def remember_acceptance(result):
                nonlocal observed_acceptance
                observed_acceptance = result
                try:
                    self.store.record_execution_acceptance(plan["id"], plan["attempt_id"], result)
                except Exception:
                    # Keep the result for the ordinary commit retry if the
                    # early durable write itself is temporarily unavailable.
                    pass

            if getattr(publisher, "reports_acceptance", False) is True:
                adapter_options["on_accepted"] = remember_acceptance
            if getattr(publisher, "supports_activity", False) is True:
                adapter_options["on_activity"] = lambda: self.monitor.activity(plan["attempt_id"])
            def publish():
                return publisher.publish(snapshot, account_id=plan["account_id"], expected_identity=identity,
                    platform_publish_at=plan["platform_publish_at"], on_stage=stage,
                    on_preview=lambda frame: self.monitor.receive_preview(plan["attempt_id"], frame),
                    should_preview=self.monitor.wants_preview, should_cancel=should_cancel, **adapter_options)

            try:
                result = publish()
            except PublicationPaused as exc:
                original = adapter_options.get("checkpoint")
                replacement = plan.get("checkpoint")
                # Closing the original unsubmitted editor creates a fresh durable
                # reservation under this attempt. An unsettled/fenced page cannot retry.
                if (exc.code != "image_upload_stalled" or not original or not replacement
                        or replacement["id"] == original["id"] or replacement["state"] != "reserved"
                        or not replacement["page_closed"] or replacement["upload_pending"]
                        or observed_acceptance is not None or should_cancel()):
                    raise
                adapter_options["checkpoint"] = replacement
                try:
                    result = publish()
                except PublicationPaused as retry:
                    raise PublicationPaused(retry.code, f"已重新上传一次。{retry.message}",
                                            diagnostic={**retry.diagnostic, "retry_count": 1}) from None
            if observed_acceptance is not None:
                result = {**(result if isinstance(result, dict) else {}), **observed_acceptance}
            self._outcome = {"plan": plan, "result": result}
        except Exception as exc:
            if observed_acceptance is not None:
                self._outcome = {"plan": plan, "result": observed_acceptance}
            else:
                # Unexpected library errors may contain page text or local endpoints.
                if isinstance(exc, (PublicationPaused, SubmissionUncertain, DomainError)):
                    message = str(exc)
                    uncertain = isinstance(exc, SubmissionUncertain) or getattr(exc, "code", "") == "submission_uncertain"
                else:
                    message, uncertain = "执行未完成，请核对当前页面与计划阶段", False
                self._outcome = {"plan": plan, "message": message, "uncertain": uncertain,
                                 "error_code": getattr(exc, "code", None),
                                 "diagnostic": exc.diagnostic if isinstance(exc, PublicationPaused) else {}}
                if (self.monitor.watchdog(plan["attempt_id"]) == WATCHDOG_PRE_SUBMIT
                        and getattr(exc, "code", "") in {"cancelled", "execution_stopped"}):
                    self._outcome.update(message=WATCHDOG_PAUSED, error_code="publication_timeout")
        finally:
            self.monitor.publisher_returned(plan["attempt_id"])
        return self._save_outcome()

    def _save_outcome(self):
        """Retry the observed result without claiming or submitting another work."""
        outcome = self._outcome
        plan = outcome["plan"]
        try:
            if "result" in outcome:
                try:
                    self.store.complete_execution(plan["id"], plan["attempt_id"], outcome["result"])
                except DomainError as exc:
                    outcome = self._outcome = {"plan": plan, "message": str(exc),
                                               "uncertain": True, "error_code": exc.code}
            if "result" not in outcome:
                try:
                    self.store.fail_execution(plan["id"], plan["attempt_id"], outcome["message"],
                                              uncertain=outcome["uncertain"], error_code=outcome["error_code"])
                except DomainError as exc:
                    if exc.code != "checkpoint_upload_unsettled":
                        raise
                    checkpoint = plan["checkpoint"]
                    try:
                        cleanup = self._close_checkpoint(checkpoint, uncertain=outcome["uncertain"])
                        if cleanup == "waiting":
                            self.last_error = CHECKPOINT_RECOVERY_WAIT
                            self.monitor.notice(plan["attempt_id"], self.last_error)
                            return True
                        if cleanup == "attention":
                            outcome["message"] += " " + CLEANUP_ATTENTION
                            self.last_error = self.store.checkpoint_attention_message()
                    except DomainError as cleanup_error:
                        if cleanup_error.code != "checkpoint_stale":
                            raise
                    self.store.fail_execution(plan["id"], plan["attempt_id"], outcome["message"],
                                              uncertain=outcome["uncertain"], error_code=outcome["error_code"])
                if outcome.get("diagnostic"):
                    try:
                        self.store.record_execution_diagnostic(plan["id"], plan["attempt_id"], outcome["diagnostic"])
                    except Exception as diagnostic_error:
                        logging.getLogger("xuzuo.launcher").error(
                            "投稿诊断保存失败，尝试 %s，类型 %s", plan["attempt_id"], type(diagnostic_error).__name__)
            task = self.store.execution_feedback(plan["id"])
            status = {"unknown": "uncertain", "reconciling": "uncertain", "cancelled": "cancelled",
                      "recorded": "completed"}.get(task.get("status"), "paused")
            self.monitor.finish(plan["attempt_id"], status, task.get("last_error") or outcome.get("message", ""))
            self._outcome = None
            self.active_attempt = None
            if self.last_error == CHECKPOINT_RECOVERY_WAIT:
                self.last_error = self.store.checkpoint_attention_message()
            elif self.last_error == OUTCOME_SAVE_WAIT:
                self.last_error = None
        except Exception:
            self.last_error = OUTCOME_SAVE_WAIT
            self.monitor.notice(plan["attempt_id"], self.last_error)
        return True

    def _close_checkpoint(self, checkpoint, *, uncertain=False):
        owned = self.store.owned_checkpoint(checkpoint["id"], checkpoint["lease_id"])
        if owned["cleanup_after"] and datetime.fromisoformat(owned["cleanup_after"]) > datetime.now(timezone.utc):
            return "waiting"
        if not owned["page_closed"]:
            try:
                self._confirm_original_closed(owned)
            except (PublicationPaused, DomainError) as exc:
                code = exc.code
            except Exception:
                code = "browser_connection_interrupted"
            else:
                code = None
            if code:
                escalated = self.store.checkpoint_cleanup_failed(owned, code, uncertain=uncertain)
                return "attention" if escalated else "waiting"
        # A failed database write is retried separately. It is not evidence
        # that the browser is unreadable or permission to release the fence.
        self.store.checkpoint_update(owned["id"], owned["lease_id"], "page_closed", {"page": owned["page"]})
        return "closed"

    def _confirm_original_closed(self, owned):
        endpoint = self.browsers.execution_endpoint(owned["account_id"])
        if endpoint is None:
            if not self.browsers.execution_browser_closed(owned["account_id"]):
                raise DomainError("原 Chrome 连接暂不可用，正在等待原上传结束", "browser_busy", 409)
            return
        from workbench.browser_driver import sync_playwright
        from workbench.publication_editor import PublicationEditor
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(endpoint, timeout=3000)
            if len(browser.contexts) != 1:
                raise DomainError("原账号浏览器无法唯一识别，请核对后继续", "browser_ambiguous", 409)
            if not PublicationEditor(browser.contexts[0], timeout_ms=3000).close_original(owned["page"]):
                raise DomainError("原上传页面尚未确认结束，后续稿件等待中", "checkpoint_upload_unsettled", 409)

    def _recover_checkpoint(self):
        checkpoint = self._recovery
        result = None
        try:
            result = self._close_checkpoint(checkpoint)
            if result == "waiting":
                self.last_error = CHECKPOINT_RECOVERY_WAIT
            else:
                self._recovery = None
                if result == "attention":
                    self.last_error = self.store.checkpoint_attention_message()
        except DomainError as exc:
            if exc.code == "checkpoint_stale":
                current = self.store.checkpoint_status(checkpoint["id"])
                if current is None or current["page_closed"] or current["lease_id"] != checkpoint["lease_id"]:
                    self._recovery = None
            if self._recovery is not None:
                self.last_error = CHECKPOINT_RECOVERY_WAIT
        except Exception:
            self.last_error = CHECKPOINT_RECOVERY_WAIT
        if self._recovery is None and (self.last_error == CHECKPOINT_RECOVERY_WAIT
                                       or result == "closed" and (self.last_error or "").endswith(CLEANUP_ATTENTION)):
            self.last_error = self.store.checkpoint_attention_message()
        return True
