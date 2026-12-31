"""Keep publication feedback bounded, cancellable, and owned by one attempt."""

from io import BytesIO
from pathlib import Path
import threading
from types import ModuleType
import unittest
from unittest.mock import MagicMock, Mock, patch

from PIL import Image

from workbench.channels import ChannelRegistry
from workbench.douyin import DouyinPublisher
from workbench.errors import DomainError
from workbench.execution import ExecutionWorker
from workbench.execution_monitor import ExecutionMonitor, MAX_FRAME_BYTES, PUBLICATION_BUDGET_SECONDS
from workbench.publisher_types import PublicationPaused
from tests import driver_fixture


def plan(number="1"):
    return {"id": number * 32, "attempt_id": number * 32, "account_id": "a" * 32,
            "snapshot": {"title": "生成监控作品"}}


class ExecutionMonitorTests(unittest.TestCase):
    def test_each_attempt_reports_the_frozen_submission_title_and_separate_historical_name(self):
        monitor, current = ExecutionMonitor(), plan()
        for snapshot, expected in (
            ({"title": "当前标题", "platform_title": "当前标题"}, ("当前标题", "")),
            ({"title": "原目录名", "platform_title": "实际投稿标题"}, ("实际投稿标题", "原目录名")),
            ({"title": "原目录名", "platform_title": ""}, ("", "原目录名")),
            ({"title": "早期作品名"}, ("", "早期作品名")),
        ):
            with self.subTest(snapshot=snapshot):
                monitor.begin({**current, "snapshot": snapshot})
                self.assertEqual((monitor.state()["title"], monitor.state()["former_name"]), expected)

    def test_new_attempt_cannot_read_or_repopulate_a_previous_attempt_frame(self):
        monitor = ExecutionMonitor()
        old, new = plan(), plan("2")
        monitor.begin(old)
        monitor.receive_preview(old["attempt_id"], b"\xff\xd8old")
        self.assertEqual(monitor.frame(old["attempt_id"], 1), b"\xff\xd8old")
        monitor.begin(new)
        monitor.receive_preview(old["attempt_id"], b"\xff\xd8late-old")
        self.assertFalse(monitor.state()["preview_available"])
        with self.assertRaises(DomainError) as caught:
            monitor.frame(old["attempt_id"])
        self.assertEqual(caught.exception.code, "preview_unavailable")

    def test_changed_revision_and_finished_attempt_have_distinct_denials(self):
        monitor, current = ExecutionMonitor(), plan()
        monitor.begin(current)
        monitor.receive_preview(current["attempt_id"], b"\xff\xd8frame")
        with self.assertRaises(DomainError) as caught:
            monitor.frame(current["attempt_id"], 0)
        self.assertEqual(caught.exception.code, "preview_changed")
        monitor.finish(current["attempt_id"], "completed")
        monitor.receive_preview(current["attempt_id"], b"\xff\xd8late")
        self.assertFalse(monitor.state()["preview_available"])
        self.assertEqual(monitor.state()["progress"], 100)
        with self.assertRaises(DomainError):
            monitor.frame(current["attempt_id"])

    def test_disabling_preview_clears_memory_and_cannot_change_the_plan(self):
        monitor, current = ExecutionMonitor(), plan()
        monitor.begin(current)
        monitor.receive_preview(current["attempt_id"], b"\xff\xd8frame")
        monitor.set_enabled(False)
        self.assertFalse(monitor.state()["preview_available"])
        self.assertEqual(monitor.state()["task_id"], current["id"])
        self.assertEqual(monitor.state()["status"], "running")
        with self.assertRaises(DomainError):
            monitor.frame(current["attempt_id"])

    def test_bad_frames_are_bounded_and_never_advance_publication(self):
        monitor, current = ExecutionMonitor(), plan()
        monitor.begin(current)
        for frame in (None, b"not-an-image", b"\xff\xd8" + b"x" * MAX_FRAME_BYTES):
            monitor.receive_preview(current["attempt_id"], frame)
        state = monitor.state()
        self.assertFalse(state["preview_available"])
        self.assertTrue(state["preview_error"])
        self.assertEqual(state["phase"], "checking_identity")

    def test_event_history_and_returned_state_do_not_share_mutable_values(self):
        monitor, current = ExecutionMonitor(), plan()
        monitor.begin(current)
        for phase in ("uploading", "filling") * 30:
            monitor.stage(current["attempt_id"], phase)
        state = monitor.state()
        self.assertEqual(len(state["events"]), 40)
        state["events"][0]["phase"] = "modified-by-caller"
        self.assertNotEqual(monitor.state()["events"][0]["phase"], "modified-by-caller")

    def test_observed_progress_extends_the_watchdog_without_a_total_time_cap(self):
        current = 0
        monitor, current_plan = ExecutionMonitor(clock=lambda: current), plan("7")
        monitor.begin(current_plan)
        current += PUBLICATION_BUDGET_SECONDS - 1
        self.assertEqual(monitor.watchdog(current_plan["attempt_id"]), "")
        self.assertTrue(monitor.activity(current_plan["attempt_id"]))
        current += PUBLICATION_BUDGET_SECONDS - 1
        self.assertEqual(monitor.watchdog(current_plan["attempt_id"]), "")
        current += 2
        self.assertTrue(monitor.watchdog(current_plan["attempt_id"]))

    def test_concurrent_tick_on_one_worker_does_not_claim_a_second_plan(self):
        store = Mock()
        store.claim_checkpoint_recovery.return_value = None
        store.claim_execution.return_value = None
        worker = ExecutionWorker(store, Mock())
        worker._tick_lock.acquire()
        try:
            self.assertFalse(worker.tick())
            store.claim_execution.assert_not_called()
        finally:
            worker._tick_lock.release()

    def test_failed_database_feedback_preserves_the_active_slot_until_the_original_outcome_is_saved(self):
        current = plan()
        current.update(channel="msedge", platform_id="douyin", platform_publish_at=None)
        current["snapshot"].update(publisher_identity={"handle": "simulation"}, assets=[])
        store = Mock(channels=ChannelRegistry())
        store.directory = Path.cwd() / "output/tests/monitor-failure"
        store.claim_checkpoint_recovery.return_value = None
        store.claim_execution.return_value = current
        store.fail_execution.side_effect = [OSError("fixture database unavailable"), None]
        store.execution_feedback.return_value = {"status": "paused", "last_error": None}
        worker = ExecutionWorker(store, Mock())
        publications = []
        jpeg = BytesIO()
        Image.new("RGB", (4, 4), (41, 63, 180)).save(jpeg, format="JPEG")

        class Publisher:
            def publish(self, snapshot, **callbacks):
                publications.append(snapshot)
                callbacks["on_preview"](jpeg.getvalue())
                raise PublicationPaused("fixture_pause", "生成模拟暂停")

        worker.factory = lambda item: Publisher()
        self.assertTrue(worker.tick())
        self.assertEqual(worker.monitor.state()["status"], "running")
        self.assertTrue(worker.monitor.state()["preview_available"])
        self.assertEqual(worker.active_attempt, current["attempt_id"])
        self.assertIsNotNone(worker._outcome)
        self.assertTrue(worker.tick())
        self.assertEqual(len(publications), 1)
        self.assertEqual(store.claim_execution.call_count, 1)
        self.assertEqual(store.fail_execution.call_count, 2)
        self.assertEqual(worker.monitor.state()["status"], "paused")
        self.assertFalse(worker.monitor.state()["preview_available"])
        self.assertIsNone(worker.active_attempt)
        self.assertIsNone(worker._outcome)


class PublisherFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.publisher = DouyinPublisher(Path.cwd() / "output/tests/monitor-profiles",
                                        action_delay_min_ms=1000, action_delay_max_ms=1000)
        self.page = Mock()
        self.page.url = "https://creator.douyin.com/creator-micro/content/upload"
        self.page.screenshot.return_value = b"\xff\xd8fixture"

    def test_randomized_pause_checks_cancel_in_short_slices(self):
        cancelled = threading.Event()
        self.publisher._should_cancel = cancelled.is_set
        self.page.wait_for_timeout.side_effect = lambda milliseconds: cancelled.set()
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._pause(self.page)
        self.assertEqual(caught.exception.code, "cancelled")
        self.page.wait_for_timeout.assert_called_once_with(100)

    def test_post_submit_wait_keeps_observing_despite_a_cancel_request(self):
        self.publisher._should_cancel = lambda: True
        self.publisher._wait(self.page, 250, can_cancel=False)
        self.assertEqual([call.args[0] for call in self.page.wait_for_timeout.call_args_list], [100, 100, 50])

    def test_preview_is_rate_limited_in_memory_and_keeps_page_animation_unchanged(self):
        received = []
        self.publisher._preview_ready = True
        self.publisher._should_preview = lambda: True
        self.publisher._on_preview = received.append
        with patch("workbench.douyin.time.monotonic", return_value=5):
            self.publisher._preview(self.page)
            self.publisher._preview(self.page)
        self.assertEqual(received, [b"\xff\xd8fixture"])
        self.page.screenshot.assert_called_once_with(type="jpeg", quality=55, full_page=False, scale="css", timeout=500)

    def test_preview_failure_and_redirect_cannot_break_publication(self):
        self.publisher._preview_ready = True
        self.publisher._should_preview = lambda: True
        self.publisher._on_preview = Mock(side_effect=RuntimeError("fixture observer unavailable"))
        self.page.screenshot.side_effect = RuntimeError("fixture screenshot unavailable")
        self.publisher._preview(self.page)
        self.page.url = "https://unrelated.example/"
        self.publisher._next_preview_at = 0
        self.page.screenshot.reset_mock()
        self.publisher._preview(self.page)
        self.page.screenshot.assert_not_called()

    def test_invalid_delay_ranges_are_rejected(self):
        for low, high in ((True, 10), (-1, 10), (2, 1), (0, 10001)):
            with self.assertRaises(ValueError):
                DouyinPublisher(Path.cwd(), action_delay_min_ms=low, action_delay_max_ms=high)

    def test_submit_intent_has_no_preview_capture_before_the_click(self):
        publisher = DouyinPublisher(Path.cwd() / "output/tests/mock-profiles")
        manager = MagicMock()
        context = manager.__enter__.return_value.chromium.launch_persistent_context.return_value
        context.pages = [self.page]
        module = ModuleType("playwright.sync_api")
        module.Error = RuntimeError
        module.TimeoutError = TimeoutError
        module.sync_playwright = lambda: manager
        order = []

        def submit(page, stage, scheduled, music):
            order.clear()
            stage("submitting")
            order.append("click")
            return {"evidence": {"kind": "success_toast", "text": "发布成功"}}

        publisher._validate = Mock(return_value=([], "生成文案", "", None))
        publisher._check_identity = Mock()
        publisher._upload = Mock()
        publisher._wait_image_upload = Mock()
        publisher._fill = Mock()
        publisher._music = Mock(return_value={"category": "卡点"})
        publisher._schedule = Mock()
        publisher._confirm_copy = Mock()
        publisher._preview = Mock(side_effect=lambda page: order.append("preview"))
        publisher._submit = submit
        with patch.dict("sys.modules", {driver_fixture.SYNC_API: module}):
            publisher.publish({"kind": "image", "assets": []}, account_id="generated-account",
                              expected_identity={"handle": "simulation"}, on_stage=order.append)
        self.assertEqual(order, ["submitting", "click"])


if __name__ == "__main__":
    unittest.main()
