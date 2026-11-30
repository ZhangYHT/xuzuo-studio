"""Check submission outcome ownership without a browser or platform request."""

from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch

from workbench.douyin import DouyinPublisher
from workbench.errors import DomainError
from workbench.publication import LOCAL_TIMEZONE
from workbench.publisher_types import PublicationPaused, SubmissionUncertain


class SubmissionBoundaryUnitTests(unittest.TestCase):
    def harness(self, *, stale=False, on_click=None):
        page = Mock()
        page.main_frame = object()
        page.evaluate.return_value = stale
        observed = {}
        actual_clicks = []

        def expose(name, callback):
            observed["callback"] = callback

        page.expose_binding.side_effect = expose
        button = Mock()

        def click(*, trial=False):
            if trial:
                return
            actual_clicks.append(True)
            if on_click:
                on_click(page, observed["callback"])

        button.click.side_effect = click
        publisher = DouyinPublisher(Path.cwd() / "output/tests/submission-boundary-unlaunched", timeout_ms=1)
        publisher._pause = Mock()
        publisher._one = Mock(return_value=button)
        publisher._wait = Mock()
        return publisher, page, button, actual_clicks

    def test_old_success_confirmation_never_records_submit_intent_or_clicks(self):
        publisher, page, button, clicks = self.harness(stale=True)
        stage = Mock()
        with self.assertRaises(PublicationPaused) as caught:
            publisher._submit(page, stage, None, {})
        self.assertEqual(caught.exception.code, "stale_confirmation")
        stage.assert_not_called()
        self.assertEqual(clicks, [])
        button.click.assert_called_once_with(trial=True)

    def test_atomic_stage_cancellation_prevents_the_actual_publish_click(self):
        publisher, page, button, clicks = self.harness()
        cancelled = DomainError("生成的提交前取消", "execution_stopped", 409)
        stage = Mock(side_effect=cancelled)
        with self.assertRaises(DomainError) as caught:
            publisher._submit(page, stage, None, {})
        self.assertIs(caught.exception, cancelled)
        stage.assert_called_once_with("submitting")
        self.assertEqual(clicks, [])

    def test_missing_confirmation_keeps_one_click_and_an_uncertain_result(self):
        publisher, page, button, clicks = self.harness()
        accepted = Mock()
        with self.assertRaises(SubmissionUncertain):
            publisher._submit(page, Mock(), None, {}, on_accepted=accepted)
        self.assertEqual(len(clicks), 1)
        accepted.assert_not_called()

    def test_minute_aging_during_final_check_gets_one_same_day_recovery_before_fence(self):
        minute = datetime(2026, 11, 25, 12, 0, tzinfo=LOCAL_TIMEZONE)
        current = minute - timedelta(hours=2)
        fresh = minute + timedelta(minutes=1)
        events = []

        class Clock(datetime):
            @classmethod
            def now(cls, zone=None):
                return current.astimezone(zone)

        def ready(page, observed):
            events.append("click")
            observed({"page": page, "frame": page.main_frame}, "发布成功")

        def install_observer(*_):
            nonlocal current
            current += timedelta(seconds=1)
            return False

        def stage(phase):
            events.append(phase)
            if phase == "scheduling":
                return {"platform_publish_at": fresh.isoformat()}

        publisher, page, button, clicks = self.harness(on_click=ready)
        page.evaluate.side_effect = install_observer
        publisher._schedule = Mock(side_effect=lambda *_: events.append("readback"))
        publication = {"mode": "platform_scheduled", "date": minute.date().isoformat()}
        refresh = Mock(side_effect=lambda selected: publisher._prepare_schedule(page, publication, selected, stage))

        with patch("workbench.douyin.datetime", Clock):
            result = publisher._submit(page, stage, minute, {}, refresh_schedule=refresh)
        self.assertEqual(events, ["scheduling", "readback", "submitting", "click"])
        self.assertEqual(result["platform_publish_at"], fresh.isoformat())
        refresh.assert_called_once_with(minute)
        publisher._schedule.assert_called_once_with(page, fresh)
        self.assertEqual(button.click.call_args_list, [call(trial=True), call(trial=True), call()])
        self.assertEqual(len(clicks), 1)

    def test_legal_minute_needs_no_refresh(self):
        def ready(page, observed):
            observed({"page": page, "frame": page.main_frame}, "发布成功")

        publisher, page, button, clicks = self.harness(on_click=ready)
        minute = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).replace(second=0, microsecond=0)
        refresh = Mock()
        stage = Mock()
        result = publisher._submit(page, stage, minute, {}, refresh_schedule=refresh)
        self.assertEqual(result["platform_publish_at"], minute.isoformat())
        stage.assert_called_once_with("submitting")
        refresh.assert_not_called()
        self.assertEqual(button.click.call_args_list, [call(trial=True), call()])
        self.assertEqual(len(clicks), 1)

    def test_last_minute_or_wrong_day_refresh_never_records_submit_intent(self):
        minute = datetime(2026, 11, 25, 23, 59, tzinfo=LOCAL_TIMEZONE)
        publication = {"mode": "platform_scheduled", "date": minute.date().isoformat()}

        class Clock(datetime):
            @classmethod
            def now(cls, zone=None):
                return (minute - timedelta(hours=2) + timedelta(seconds=1)).astimezone(zone)

        for result in (None, {"platform_publish_at": (minute + timedelta(minutes=1)).isoformat()}):
            with self.subTest(result=result):
                publisher, page, button, clicks = self.harness()
                publisher._schedule = Mock()
                stage = Mock(return_value=result)
                refresh = Mock(side_effect=lambda selected: publisher._prepare_schedule(page, publication, selected, stage))
                with patch("workbench.douyin.datetime", Clock), self.assertRaises(PublicationPaused) as caught:
                    publisher._submit(page, stage, minute, {}, refresh_schedule=refresh)
                self.assertEqual(caught.exception.code, "schedule_invalid")
                stage.assert_called_once_with("scheduling")
                refresh.assert_called_once_with(minute)
                publisher._schedule.assert_not_called()
                button.click.assert_not_called()
                self.assertEqual(clicks, [])

    def test_another_page_or_frame_and_nonexact_text_cannot_confirm_submission(self):
        for source_kind in ("other_page", "other_frame", "different_text"):
            with self.subTest(source_kind=source_kind):
                def callback(page, observed):
                    source = {"page": Mock() if source_kind == "other_page" else page,
                              "frame": object() if source_kind == "other_frame" else page.main_frame}
                    observed(source, "提交成功" if source_kind == "different_text" else "发布成功")

                publisher, page, button, clicks = self.harness(on_click=callback)
                with self.assertRaises(SubmissionUncertain):
                    publisher._submit(page, Mock(), None, {})
                self.assertEqual(len(clicks), 1)

    def test_explicit_success_survives_a_later_click_command_error(self):
        def callback(page, observed):
            observed({"page": page, "frame": page.main_frame}, "发布成功")
            raise RuntimeError("生成的成功提示之后页面连接中断")

        publisher, page, button, clicks = self.harness(on_click=callback)
        music = {"category": "卡点", "name": "生成的已选音乐"}
        accepted = Mock()
        result = publisher._submit(page, Mock(), None, music, on_accepted=accepted)
        self.assertEqual(len(clicks), 1)
        accepted.assert_called_once_with(result)
        self.assertEqual(result["evidence"]["text"], "发布成功")
        self.assertEqual(result["evidence"]["kind"], "success_toast")
        self.assertEqual(result["selected_music"], music)

    def test_acceptance_callback_sees_only_the_first_new_evidence_in_order(self):
        events = []

        def callback(page, observed):
            events.append("click")
            observed({"page": page, "frame": page.main_frame}, "发布成功")
            observed({"page": page, "frame": page.main_frame}, "发布成功")

        publisher, page, button, clicks = self.harness(on_click=callback)
        report = Mock(side_effect=lambda result: events.append("accepted"))
        result = publisher._submit(page, events.append, None, {}, on_accepted=report)
        self.assertEqual(len(clicks), 1)
        self.assertEqual(events, ["submitting", "click", "accepted"])
        report.assert_called_once_with(result)
        self.assertEqual(result["evidence"]["text"], "发布成功")


if __name__ == "__main__":
    unittest.main()
