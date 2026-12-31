"""Keep bounded, task-owned execution feedback and preview frames in memory."""

from datetime import datetime, timezone
import threading
import time

from workbench.content_text import snapshot_titles
from workbench.errors import DomainError


PHASE_PROGRESS = {
    "checking_identity": 5,
    "uploading": 20,
    "filling": 45,
    "music": 60,
    "scheduling": 75,
    "verifying": 85,
    "submitting": 90,
    "submitted": 100,
}
MAX_FRAME_BYTES = 600_000
# No-progress budget. Publishing calls activity() when the platform shows real
# movement, so a large upload may take longer than this limit while it keeps
# advancing; only a stalled attempt is paused.
PUBLICATION_BUDGET_SECONDS = 30 * 60
WATCHDOG_PRE_SUBMIT = "本次投稿已超过 30 分钟，将在下一个提交前安全步骤暂停。请核对该账号的专用 Chrome。"
WATCHDOG_POST_SUBMIT = "本次投稿已超过 30 分钟，已登记提交意图，正在等待原页面的受理结果。请核对平台记录。"
WATCHDOG_PAUSED = "投稿执行超时，已在提交前暂停。请检查专用 Chrome 后继续。"


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ExecutionMonitor:
    def __init__(self, *, clock=None):
        self._lock = threading.RLock()
        self._clock = clock or time.monotonic
        self._publish_deadline = None
        self._submitted_intent = False
        self._enabled = True
        self._frame = None
        self._state = {
            "status": "idle", "task_id": None, "attempt_id": None,
            "account_id": None, "title": "", "former_name": "", "phase": "", "progress": 0,
            "events": [], "preview_available": False, "preview_revision": 0,
            "preview_updated_at": None, "preview_error": "", "watchdog_message": "",
        }

    def state(self):
        with self._lock:
            return {**self._state, "events": [dict(event) for event in self._state["events"]],
                    "preview_enabled": self._enabled}

    def set_enabled(self, enabled):
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._clear_frame()

    def wants_preview(self):
        with self._lock:
            return self._enabled and self._state["status"] == "running"

    def _clear_frame(self):
        self._frame = None
        self._state.update(preview_available=False, preview_updated_at=None, preview_error="")

    def _event(self, phase, status="running", message=""):
        event = {"at": timestamp(), "phase": phase, "status": status, "message": message}
        events = self._state["events"]
        if not events or any(events[-1].get(key) != event[key] for key in ("phase", "status", "message")):
            events.append(event)
            del events[:-40]

    def begin(self, plan, *, enabled=True):
        with self._lock:
            self._enabled = bool(enabled)
            self._publish_deadline = self._clock() + PUBLICATION_BUDGET_SECONDS
            self._submitted_intent = False
            self._clear_frame()
            title, former_name = snapshot_titles(plan["snapshot"])
            self._state.update(
                status="running", task_id=plan["id"], attempt_id=plan["attempt_id"],
                account_id=plan["account_id"], title=title, former_name=former_name,
                phase="checking_identity", progress=PHASE_PROGRESS["checking_identity"], events=[],
                preview_revision=0, watchdog_message="",
            )
            self._event("checking_identity")

    def activity(self, attempt_id=None):
        """Extend the no-progress budget after an observed platform change."""
        with self._lock:
            if self._state["status"] != "running":
                return False
            if attempt_id is not None and self._state["attempt_id"] != attempt_id:
                return False
            self._publish_deadline = self._clock() + PUBLICATION_BUDGET_SECONDS
            self._state["watchdog_message"] = ""
            return True

    def stage(self, attempt_id, phase):
        with self._lock:
            if self._state["status"] != "running" or self._state["attempt_id"] != attempt_id:
                return
            if phase in {"submitting", "submitted"}:
                self._submitted_intent = True
            if phase != self._state["phase"]:
                self._publish_deadline = self._clock() + PUBLICATION_BUDGET_SECONDS
                self._state["watchdog_message"] = ""
            self._state.update(phase=phase, progress=PHASE_PROGRESS.get(phase, self._state["progress"]))
            self._event(phase)

    def watchdog(self, attempt_id=None):
        with self._lock:
            if (self._publish_deadline is None or self._clock() < self._publish_deadline
                    or attempt_id is not None and self._state["attempt_id"] != attempt_id):
                return ""
            phase = self._state["phase"]
            message = WATCHDOG_POST_SUBMIT if self._submitted_intent else WATCHDOG_PRE_SUBMIT
            if message != self._state["watchdog_message"]:
                self._state["watchdog_message"] = message
                self._event(phase, message=message)
            return message

    def publisher_returned(self, attempt_id):
        with self._lock:
            if self._state["attempt_id"] == attempt_id:
                self._publish_deadline = None
                self._state["watchdog_message"] = ""

    def notice(self, attempt_id, message):
        with self._lock:
            if self._state["status"] == "running" and self._state["attempt_id"] == attempt_id:
                self._event(self._state["phase"], message=message)

    def receive_preview(self, attempt_id, frame):
        with self._lock:
            if not self.wants_preview() or self._state["attempt_id"] != attempt_id:
                return
            if not isinstance(frame, bytes) or not frame.startswith(b"\xff\xd8") or len(frame) > MAX_FRAME_BYTES:
                self._state["preview_error"] = "当前页面画面暂不可用，发布进度继续更新"
                return
            self._frame = frame
            self._state.update(preview_available=True, preview_revision=self._state["preview_revision"] + 1,
                               preview_updated_at=timestamp(), preview_error="")

    def finish(self, attempt_id, status, message=""):
        with self._lock:
            if self._state["attempt_id"] != attempt_id:
                return
            phase = "submitted" if status == "completed" else self._state["phase"]
            self._state.update(status=status, phase=phase,
                               progress=100 if status == "completed" else self._state["progress"])
            self._event(phase, status, message)
            self.publisher_returned(attempt_id)
            self._clear_frame()

    def frame(self, attempt_id, revision=None):
        with self._lock:
            if not self.wants_preview() or self._state["attempt_id"] != attempt_id or self._frame is None:
                raise DomainError("当前发布画面已结束或尚未就绪", "preview_unavailable", 404)
            if revision is not None and revision != self._state["preview_revision"]:
                raise DomainError("发布画面已更新，请读取最新进度", "preview_changed", 409)
            return self._frame
