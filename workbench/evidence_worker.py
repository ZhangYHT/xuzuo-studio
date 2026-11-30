"""Complete receipt screenshots without invoking any publication operation."""

import importlib.util
from pathlib import Path
import re
import threading
from uuid import uuid4

from workbench.errors import DomainError
from workbench.publisher_types import PublicationPaused


OUTCOME_SAVE_WAIT = "截图结果尚未保存，正在重试保存。后续稿件等待中"
PROGRESS_SAVE_ERROR = "截图进度未能保存，回执保持已完成"
CAPTURE_LOOP_ERROR = "截图暂未补齐，回执保持已完成"


class EvidenceWorker:
    def __init__(self, store, browsers, media, *, capture_factory=None, enabled=True):
        self.store, self.browsers, self.media = store, browsers, media
        self.factory, self.enabled = capture_factory, enabled
        self.stop_event = threading.Event()
        self.active_job = None
        self.threads = []
        self.last_error = None
        self._outcome = None
        self._tick_lock = threading.Lock()

    def start(self):
        if self.threads or not self.enabled:
            return
        self.store.captures.recover()
        for target in (self._run, self._heartbeat):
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
            job = self.active_job
            if job:
                try:
                    self.store.captures.heartbeat(job)
                except DomainError as exc:
                    if exc.code != "capture_stale":
                        self.last_error = PROGRESS_SAVE_ERROR
                except Exception:
                    self.last_error = PROGRESS_SAVE_ERROR

    def _run(self):
        while not self.stop_event.is_set():
            try:
                if self.factory is not None or importlib.util.find_spec("playwright") is not None:
                    self.tick()
            except Exception:
                self.last_error = CAPTURE_LOOP_ERROR
            self.stop_event.wait(2)

    def tick(self):
        if self.stop_event.is_set() or not self.enabled or not self._tick_lock.acquire(blocking=False):
            return False
        try:
            return self._tick()
        finally:
            self._tick_lock.release()

    def _tick(self):
        if self._outcome is not None:
            return self._save_outcome()
        self.store.captures.recover()
        job = self.store.captures.claim()
        if not job:
            return False
        self.active_job = job
        directory = self.store.directory / "capture-staging"
        temporary = directory / (uuid4().hex + ".png")
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if self.factory is not None:
                capture = self.factory(job)
            else:
                from workbench.evidence import DouyinEvidence
                try:
                    endpoint = self.browsers.ensure_execution_browser(
                        job["account_id"], should_cancel=self.stop_event.is_set)
                except ValueError as exc:
                    raise DomainError(str(exc), "browser_unavailable", 409) from None
                capture = DouyinEvidence(self.store.directory / "profiles", channel="chrome",
                    cdp_endpoint=endpoint, should_cancel=self.stop_event.is_set)
            result = capture.capture(job, temporary)
            if self.stop_event.is_set():
                raise PublicationPaused("capture_cancelled", "截图已停止，可稍后独立重试")
            if Path(result.get("path", "")).resolve() != temporary.resolve():
                raise DomainError("截图输出位置异常，请重新核对", "capture_output_invalid", 409)
            if result.get("platform_post_id") != job["platform_post_id"]:
                raise DomainError("截图作品标识与回执不一致，请核对后重试", "evidence_post_mismatch", 409)
            asset = self.media.save("作品页截图.png", temporary.read_bytes())
            self._outcome = {"job": job, "asset": asset, "observed_at": result.get("observed_at")}
        except Exception as exc:
            self._outcome = self._failure(job, exc)
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                self.last_error = "截图暂存文件待清理，已保存的回执不受影响"
        return self._save_outcome()

    @staticmethod
    def _failure(job, exc):
        known = isinstance(exc, (DomainError, PublicationPaused))
        message = str(exc) if known else "作品页截图暂未完成，请核对链接与登录状态"
        terminal = getattr(exc, "code", "") in {"capture_target_invalid", "capture_target_changed", "capture_stale", "identity_mismatch", "account_mismatch", "capture_output_invalid", "evidence_post_mismatch", "evidence_redirected", "evidence_kind_mismatch", "evidence_url_invalid"}
        return {"job": job, "message": message, "terminal": terminal}

    def _discard_unregistered_asset(self, asset):
        """Remove this pending image after its catalog write was rejected."""
        filename = asset.get("file")
        if not isinstance(filename, str) or not re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", filename):
            raise DomainError("截图素材文件标识异常，请保留现场核对", "capture_asset_invalid", 409)
        directory = self.media.directory.resolve()
        target = (directory / filename).resolve()
        if target.parent != directory:
            raise DomainError("截图素材清理位置异常，请保留现场核对", "capture_output_invalid", 409)
        with self.store.write() as db:
            registered = db.execute("SELECT 1 FROM media_assets WHERE id=?", (asset["id"],)).fetchone()
            if not registered:
                target.unlink(missing_ok=True)

    def _save_outcome(self):
        """Keep the original capture result until its feedback has been saved."""
        outcome = self._outcome
        job = outcome["job"]
        try:
            if "asset" in outcome:
                try:
                    self.store.captures.complete(job, outcome["asset"], outcome["observed_at"])
                except DomainError as exc:
                    self._discard_unregistered_asset(outcome["asset"])
                    outcome = self._outcome = self._failure(job, exc)
            if "asset" not in outcome:
                try:
                    self.store.captures.fail(job, outcome["message"], terminal=outcome["terminal"])
                except DomainError as exc:
                    if exc.code != "capture_stale":
                        raise
            self._outcome = None
            self.active_job = None
            if self.last_error in {OUTCOME_SAVE_WAIT, PROGRESS_SAVE_ERROR, CAPTURE_LOOP_ERROR}:
                self.last_error = None
        except Exception:
            self.last_error = OUTCOME_SAVE_WAIT
        return True
