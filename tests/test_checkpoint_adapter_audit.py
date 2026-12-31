"""Exercise checkpoint adapter boundaries with generated data and mock CDP only."""

from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests import test_publication_checkpoints as checkpoint_fixture
from workbench.douyin import DouyinPublisher
from workbench.execution import ExecutionWorker
from workbench.publisher_types import PublicationPaused, SubmissionUncertain
from workbench.store import now
from tests import driver_fixture


class GeneratedPlaywrightError(Exception):
    pass


class GeneratedPlaywrightTimeout(GeneratedPlaywrightError):
    pass


class CheckpointAdapterAuditTests(unittest.TestCase):
    def setUp(self):
        directory = Path(__file__).resolve().parents[1] / "output/tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="checkpoint-adapter-audit-", dir=directory)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        asset = self.root / "generated.png"
        asset.write_bytes(b"generated mock-only image")
        self.snapshot = {"kind": "image", "body": "生成正文", "tags": ["生成话题"],
                         "assets": [{"id": "a" * 32, "path": str(asset.resolve())}],
                         "publication": {"mode": "immediate"}}
        self.checkpoint = {
            "id": "generated-checkpoint", "work_id": "generated-work", "account_id": "generated-account",
            "task_id": "generated-plan", "source_attempt_id": "generated-attempt",
            "lease_id": "generated-lease", "state": "reserved", "kind": "image",
            "asset_ids": ["a" * 32], "page": {"target_id": "", "nonce": "b" * 32},
            "media_evidence": None, "page_closed": True, "upload_pending": False,
            "retired": False, "media_matches": True,
        }
        self.events = []
        self.stages = []
        self.cancelled = False
        self.page = Mock()
        self.page.url = "http://127.0.0.1:43123/creator-micro/content/upload"
        self.page.is_closed.return_value = False
        self.control = Mock()
        self.control.get_attribute.return_value = ""
        self.control.set_input_files.side_effect = lambda files: self.events.append(("set_files", files))
        self.page.locator.return_value.count.return_value = 1
        self.editor = Mock()
        self.editor.new_page.return_value = self.page
        self.editor.bind.return_value = {"target_id": "generated-target", "nonce": "b" * 32}
        self.editor.lookup.return_value = SimpleNamespace(status="owned", page=self.page)
        self.editor.close_original.return_value = True
        self.context = Mock()
        self.playwright = Mock()
        self.playwright.chromium.connect_over_cdp.return_value.contexts = [self.context]
        self.module = SimpleNamespace(Error=GeneratedPlaywrightError, TimeoutError=GeneratedPlaywrightTimeout,
                                      sync_playwright=lambda: nullcontext(self.playwright))
        self.publisher = DouyinPublisher(self.root / "profiles", cdp_endpoint="http://127.0.0.1:43123",
                                         base_url="http://127.0.0.1:43123", timeout_ms=100)
        self.publisher._check_identity = Mock()
        self.publisher._one = Mock(return_value=self.control)
        self.publisher._caption_editor = Mock()
        self.publisher._fill = Mock()
        self.publisher._music = Mock(return_value={"name": "生成音乐"})
        self.publisher._schedule = Mock()
        self.publisher._confirm_copy = Mock()
        self.publisher._wait_image_upload = Mock()
        self.publisher._uploaded_media_ids = Mock(return_value=["fixture.generated-media"])
        self.publisher._dismiss_music = Mock()
        self.publisher._submit = Mock(side_effect=self.submit_success)

    def persist(self, event, data):
        self.events.append((event, deepcopy(data)))
        updated = deepcopy(self.checkpoint)
        if event == "editor_attached":
            updated.update(page=data["page"], state="uploading", page_closed=False, upload_pending=True)
        elif event == "upload_complete":
            updated.update(media_evidence=data["media_evidence"], state="uploaded", upload_pending=False)
        elif event == "page_closed":
            updated.update(state="invalid", page_closed=True, upload_pending=False)
        self.checkpoint = updated
        return updated

    def submit_success(self, page, stage, scheduled, music):
        stage("submitting")
        return {"evidence": {"kind": "success_toast", "text": "发布成功",
                             "observed_at": "2026-11-13T12:00:00+08:00"}}

    def publish(self, **options):
        options.setdefault("on_stage", self.stages.append)
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: self.module}), \
                patch("workbench.publication_editor.PublicationEditor", return_value=self.editor):
            return self.publisher.publish(self.snapshot, account_id="generated-account",
                                          expected_identity={"handle": "generated-handle"},
                                          checkpoint=deepcopy(self.checkpoint), on_checkpoint=self.persist,
                                          should_cancel=lambda: self.cancelled, **options)

    def uploaded_candidate(self):
        self.checkpoint.update(state="uploaded", page_closed=False,
                               page={"target_id": "generated-target", "nonce": "b" * 32},
                               media_evidence={"kind": "image", "media_ids": ["fixture.generated-media"],
                                               "observed_at": "2026-11-13T11:00:00+08:00"})

    def test_new_page_login_failure_closes_only_the_fresh_page(self):
        self.publisher._check_identity.side_effect = PublicationPaused("login_required", "生成登录失效")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "login_required")
        self.page.close.assert_called_once_with()
        self.editor.bind.assert_not_called()
        self.editor.close_original.assert_not_called()
        self.control.set_input_files.assert_not_called()
        self.context.close.assert_not_called()
        self.assertEqual(self.events, [])

    def test_new_page_navigation_failure_closes_only_the_fresh_page(self):
        self.page.goto.side_effect = GeneratedPlaywrightError("generated private navigation details")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "editor_navigation_interrupted")
        self.assertEqual(stopped.exception.diagnostic["operation"], "navigate_editor")
        self.assertEqual(stopped.exception.diagnostic["retry_count"], 0)
        self.assertNotIn("private", str(stopped.exception))
        self.page.goto.assert_called_once()
        self.page.close.assert_called_once_with()
        self.editor.bind.assert_not_called()
        self.control.set_input_files.assert_not_called()
        self.context.close.assert_not_called()
        self.assertEqual(self.stages, ["checking_identity"])
        self.assertEqual(self.events, [])

    def test_transient_navigation_retries_once_in_the_same_tab_before_any_upload(self):
        self.page.goto.side_effect = [GeneratedPlaywrightError("Page.goto: net::ERR_CONNECTION_RESET"), None]
        self.publish()
        self.editor.new_page.assert_called_once_with()
        self.assertEqual(self.page.goto.call_count, 2)
        self.assertEqual(*self.page.goto.call_args_list)
        self.control.set_input_files.assert_called_once()
        self.editor.bind.assert_called_once()
        self.publisher._submit.assert_called_once()

    def test_server_error_navigation_retries_only_once_before_identity_and_upload(self):
        self.page.goto.return_value = SimpleNamespace(status=503)
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "editor_navigation_unavailable")
        self.assertIn("HTTP 503", stopped.exception.message)
        self.assertEqual(stopped.exception.diagnostic["retry_count"], 1)
        self.assertEqual(self.page.goto.call_count, 2)
        self.assertEqual(*self.page.goto.call_args_list)
        self.editor.new_page.assert_called_once()
        self.publisher._check_identity.assert_not_called()
        self.editor.bind.assert_not_called()
        self.assertEqual(self.events, [])

    def test_forbidden_and_rate_limited_navigation_never_retry_or_read_identity(self):
        for status, code in ((403, "editor_navigation_forbidden"), (429, "editor_navigation_rate_limited")):
            with self.subTest(status=status):
                self.page.goto.reset_mock()
                self.page.goto.return_value = SimpleNamespace(status=status)
                with self.assertRaises(PublicationPaused) as stopped:
                    self.publish()
                self.assertEqual(stopped.exception.code, code)
                self.assertIn(f"HTTP {status}", stopped.exception.message)
                self.assertEqual(stopped.exception.diagnostic["retry_count"], 0)
                self.page.goto.assert_called_once()
                self.publisher._check_identity.assert_not_called()
                self.editor.bind.assert_not_called()
                self.assertEqual(self.events, [])

    def test_exhausted_cdp_attach_never_opens_or_uploads_and_records_safe_operation(self):
        connect = self.playwright.chromium.connect_over_cdp
        connect.side_effect = GeneratedPlaywrightTimeout("generated private endpoint")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "browser_connection_timeout")
        self.assertEqual(stopped.exception.diagnostic["operation"], "connect_cdp")
        self.assertEqual(stopped.exception.diagnostic["error_type"], "GeneratedPlaywrightTimeout")
        self.assertEqual(stopped.exception.diagnostic["retry_count"], 1)
        self.assertEqual(connect.call_count, 2)
        self.assertEqual(*connect.call_args_list)
        self.assertNotIn("private", str(stopped.exception))
        self.assertEqual(self.events, [])
        self.editor.new_page.assert_not_called()
        self.playwright.chromium.launch_persistent_context.assert_not_called()

    def test_attach_recovery_does_not_repeat_navigation_again_on_second_transient_failure(self):
        connect = self.playwright.chromium.connect_over_cdp
        connect.side_effect = [GeneratedPlaywrightTimeout(), connect.return_value]
        self.page.goto.side_effect = GeneratedPlaywrightTimeout()
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "editor_navigation_timeout")
        self.assertEqual(connect.call_count, 2)
        self.page.goto.assert_called_once()
        self.page.close.assert_called_once()
        self.assertEqual(self.events, [])

    def test_transient_identity_context_reloads_once_in_same_unbound_page(self):
        self.publisher._check_identity.side_effect = [GeneratedPlaywrightError(
            "Execution context was destroyed, most likely because of a navigation"), None, None]
        self.publish()
        self.editor.new_page.assert_called_once()
        self.assertEqual(self.publisher._check_identity.call_count, 3)
        self.assertTrue(all(call.args[0] is self.page for call in self.publisher._check_identity.call_args_list))
        self.assertEqual([event for event, _ in self.events[:2]], ["editor_attached", "set_files"])
        self.control.set_input_files.assert_called_once()

    def test_manually_closed_page_does_not_recreate_or_retry(self):
        self.page.is_closed.return_value = True
        self.publisher._check_identity.side_effect = GeneratedPlaywrightError(
            "Execution context was destroyed, most likely because of a navigation")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "editor_connection_interrupted")
        self.assertEqual(stopped.exception.diagnostic["operation"], "verify_identity")
        self.assertEqual(stopped.exception.diagnostic["retry_count"], 0)
        self.editor.new_page.assert_called_once()
        self.publisher._check_identity.assert_called_once()
        self.playwright.chromium.launch_persistent_context.assert_not_called()
        self.assertEqual(self.events, [])

    def test_identity_and_binding_errors_report_operation_without_upload(self):
        for operation, call in (("verify_identity", self.publisher._check_identity), ("bind_editor", self.editor.bind)):
            with self.subTest(operation=operation):
                call.side_effect = GeneratedPlaywrightTimeout("generated private document")
                try:
                    with self.assertRaises(PublicationPaused) as stopped:
                        self.publish()
                    self.assertEqual(stopped.exception.code, "editor_interaction_timeout")
                    self.assertEqual(stopped.exception.diagnostic["operation"], operation)
                    self.assertEqual(stopped.exception.diagnostic["retry_count"], 0)
                    self.assertEqual(self.events, [])
                finally:
                    call.side_effect = None

    def test_scheduling_timeout_is_local_and_keeps_uploaded_checkpoint_without_submission(self):
        self.publisher._schedule.side_effect = GeneratedPlaywrightTimeout("generated private control details")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "editor_interaction_timeout")
        self.assertEqual(stopped.exception.diagnostic["operation"], "set_schedule")
        self.assertEqual(stopped.exception.diagnostic["retry_count"], 0)
        self.assertEqual(self.checkpoint["state"], "uploaded")
        self.assertEqual([event for event, _ in self.events], ["editor_attached", "set_files", "upload_complete"])
        self.assertNotIn("submitting", self.stages)
        self.publisher._submit.assert_not_called()

    def test_confirmed_selector_failure_keeps_the_channel_structural_code(self):
        self.publisher._fill.side_effect = PublicationPaused("page_changed", "生成描述控件结构变化")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "page_changed")
        self.assertEqual(stopped.exception.diagnostic["operation"], "fill_copy")
        self.publisher._submit.assert_not_called()

    def test_raw_playwright_failure_after_submit_intent_is_uncertain(self):
        def fail(_, stage, *args):
            stage("submitting")
            raise GeneratedPlaywrightError("generated private submission details")

        self.publisher._submit.side_effect = fail
        with self.assertRaises(SubmissionUncertain) as stopped:
            self.publish()
        self.assertNotIn("private", str(stopped.exception))
        self.assertEqual(self.stages[-1], "submitting")
        self.publisher._submit.assert_called_once()
        self.editor.close_original.assert_not_called()

    def test_failed_fresh_page_cleanup_preserves_the_login_error(self):
        self.publisher._check_identity.side_effect = PublicationPaused("login_required", "生成登录失效")
        self.page.close.side_effect = GeneratedPlaywrightError("generated close response lost")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "login_required")
        self.page.close.assert_called_once_with()
        self.assertEqual(self.events, [])

    def test_durable_upload_pending_precedes_file_assignment(self):
        def assign(files):
            self.assertEqual(self.checkpoint["state"], "uploading")
            self.assertTrue(self.checkpoint["upload_pending"])
            self.assertFalse(self.checkpoint["page_closed"])
            self.events.append(("set_files", files))

        self.control.set_input_files.side_effect = assign
        self.publish()
        self.assertEqual([event for event, _ in self.events],
                         ["editor_attached", "set_files", "upload_complete", "page_closed"])
        self.editor.close_original.assert_called_once_with({"target_id": "generated-target", "nonce": "b" * 32})
        self.context.close.assert_not_called()

    def test_attach_persistence_failure_never_assigns_files(self):
        original = self.persist

        def fail_attached(event, data):
            if event == "editor_attached":
                raise OSError("generated persistence failure before commit")
            return original(event, data)

        self.persist = fail_attached
        with self.assertRaises(OSError):
            self.publish()
        self.control.set_input_files.assert_not_called()
        self.publisher._submit.assert_not_called()
        self.editor.close_original.assert_called_once()

    def test_music_failure_after_positive_upload_keeps_the_owned_candidate(self):
        self.publisher._music.side_effect = PublicationPaused("music_not_found", "生成音乐未找到")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "music_not_found")
        self.assertEqual(self.checkpoint["state"], "uploaded")
        self.assertFalse(self.checkpoint["upload_pending"])
        self.assertEqual([event for event, _ in self.events], ["editor_attached", "set_files", "upload_complete"])
        self.editor.close_original.assert_not_called()
        self.page.close.assert_not_called()

    def test_music_failure_with_unsettled_upload_closes_the_exact_document(self):
        self.publisher._music.side_effect = PublicationPaused("music_not_found", "生成音乐未找到")
        self.publisher._wait_image_upload.side_effect = PublicationPaused("upload_incomplete", "生成上传未完成")
        with self.assertRaises(PublicationPaused):
            self.publish()
        self.assertTrue(self.checkpoint["page_closed"])
        self.assertFalse(self.checkpoint["upload_pending"])
        self.editor.close_original.assert_called_once_with(self.checkpoint["page"])
        self.publisher._submit.assert_not_called()

    def test_explicit_cancellation_preserves_a_completed_upload_for_a_new_plan(self):
        confirm = self.publisher._confirm_upload

        def cancel_after_completion(page):
            confirm(page)
            self.cancelled = True

        self.publisher._confirm_upload = cancel_after_completion
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "cancelled")
        self.editor.close_original.assert_not_called()
        self.assertFalse(self.checkpoint["page_closed"])
        self.assertFalse(self.checkpoint["upload_pending"])
        self.assertEqual(self.checkpoint["state"], "uploaded")
        self.assertEqual(self.checkpoint["media_evidence"]["media_ids"], ["fixture.generated-media"])
        self.assertNotIn("submitting", self.stages)

    def test_explicit_cancellation_closes_an_upload_without_positive_completion(self):
        def cancel_after_filling(page, caption, title):
            self.cancelled = True

        self.publisher._fill.side_effect = cancel_after_filling
        self.publisher._wait_image_upload.side_effect = PublicationPaused("upload_incomplete", "生成上传未完成")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "cancelled")
        self.editor.close_original.assert_called_once()
        self.assertTrue(self.checkpoint["page_closed"])
        self.assertFalse(self.checkpoint["upload_pending"])
        self.assertNotIn("submitting", self.stages)

    def test_same_verified_media_resumes_without_a_second_upload(self):
        self.uploaded_candidate()
        result = self.publish()
        self.assertEqual(result["evidence"]["text"], "发布成功")
        self.editor.new_page.assert_not_called()
        self.page.goto.assert_not_called()
        self.control.set_input_files.assert_not_called()
        self.publisher._fill.assert_called_once_with(self.page, "生成正文\n#生成话题", "")
        self.assertEqual([event for event, _ in self.events], ["upload_complete", "page_closed"])

    def test_unreadable_existing_candidate_never_creates_or_uploads_a_replacement(self):
        self.uploaded_candidate()
        self.editor.lookup.return_value = SimpleNamespace(status="unreadable", page=None)
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "checkpoint_page_unreadable")
        self.editor.new_page.assert_not_called()
        self.editor.close_original.assert_not_called()
        self.control.set_input_files.assert_not_called()
        self.assertEqual(self.events, [])

    def test_existing_candidate_login_failure_preserves_the_original_document(self):
        self.uploaded_candidate()
        self.publisher._check_identity.side_effect = PublicationPaused("login_required", "生成登录失效")
        with self.assertRaises(PublicationPaused) as stopped:
            self.publish()
        self.assertEqual(stopped.exception.code, "login_required")
        self.editor.new_page.assert_not_called()
        self.editor.close_original.assert_not_called()
        self.page.close.assert_not_called()
        self.control.set_input_files.assert_not_called()
        self.assertEqual(self.events, [])

    def test_existing_candidate_management_redirect_never_replays_submission(self):
        self.uploaded_candidate()
        self.page.url = "http://127.0.0.1:43123/creator-micro/content/manage"
        with self.assertRaises(SubmissionUncertain):
            self.publish()
        self.editor.new_page.assert_not_called()
        self.editor.close_original.assert_not_called()
        self.page.close.assert_not_called()
        self.control.set_input_files.assert_not_called()
        self.publisher._submit.assert_not_called()
        self.assertEqual(self.events, [])

    def test_uncertain_submission_retains_the_exact_page_without_cleanup_or_replay(self):
        def uncertain(page, stage, scheduled, music):
            stage("submitting")
            raise SubmissionUncertain("生成提交结果未知")

        self.publisher._submit.side_effect = uncertain
        with self.assertRaises(SubmissionUncertain):
            self.publish()
        self.publisher._submit.assert_called_once()
        self.editor.close_original.assert_not_called()
        self.page.close.assert_not_called()
        self.assertEqual([event for event, _ in self.events], ["editor_attached", "set_files", "upload_complete"])

    def test_success_survives_exact_page_cleanup_failure(self):
        self.editor.close_original.side_effect = PublicationPaused("checkpoint_page_unreadable", "生成关页暂不明确")
        result = self.publish()
        self.assertEqual(result["evidence"]["text"], "发布成功")
        self.publisher._submit.assert_called_once()
        self.assertFalse(self.checkpoint["page_closed"])
        self.assertEqual(self.checkpoint["state"], "uploaded")
        self.assertEqual([event for event, _ in self.events], ["editor_attached", "set_files", "upload_complete"])

    def test_cancelled_adapter_releases_its_uploaded_lease_and_new_plan_reuses_the_page(self):
        fixture = checkpoint_fixture.PublicationCheckpointTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        media = fixture.directory / "media"
        media.mkdir(exist_ok=True)
        for asset in fixture.assets:
            (media / asset["file"]).write_bytes(b"generated mock-only image")
        first = fixture.plan()
        browsers = Mock()
        browsers.ensure_execution_browser.return_value = "http://127.0.0.1:43123"
        worker = ExecutionWorker(fixture.store, browsers)
        self.publisher.profile_root = (fixture.directory / "profiles").resolve()
        self.publisher._uploaded_media_ids.return_value = ["fixture.generated-one", "fixture.generated-two"]
        self.editor.bind.side_effect = lambda page, nonce: {"target_id": "generated-target", "nonce": nonce}

        def cancel_in_music(page, category):
            fixture.cancel(first["id"])
            return {"name": "生成音乐"}

        self.publisher._music.side_effect = cancel_in_music
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: self.module}), \
                patch("workbench.publication_editor.PublicationEditor", return_value=self.editor), \
                patch("workbench.douyin.DouyinPublisher", return_value=self.publisher):
            self.assertTrue(worker.tick())
            self.assertEqual(fixture.task(first["id"])["status"], "cancelled")
            with fixture.store.connect() as db:
                row = db.execute("SELECT * FROM publication_checkpoints WHERE task_id=?", (first["id"],)).fetchone()
            kept = fixture.store.checkpoint_status(row["checkpoint_id"])
            self.assertEqual(kept["state"], "uploaded")
            self.assertIsNone(kept["lease_id"])
            self.assertFalse(kept["upload_pending"])
            self.assertFalse(kept["page_closed"])
            self.assertIsNone(fixture.store.claim_checkpoint_recovery())
            self.assertEqual(self.control.set_input_files.call_count, 1)
            self.editor.close_original.assert_not_called()
            self.publisher._submit.assert_not_called()
            self.publisher._wait_image_upload.assert_called_once_with(
                self.page, 2, timeout_ms=1, can_cancel=False)

            fixture.store.update_draft(fixture.work["id"],
                                       {"expected_revision": 1, "body": "取消后修改正文", "music_category": "推荐"})
            second = fixture.plan()
            self.publisher._music.side_effect = None

            def complete(page, stage, scheduled, music, *, on_accepted=None):
                active = fixture.store.checkpoint_status(kept["id"])
                self.assertEqual(active["page"], kept["page"])
                self.assertNotEqual(active["lease_id"], row["lease_id"])
                self.assertIsNotNone(active["lease_id"])
                stage("submitting")
                result = {"evidence": {"kind": "success_toast", "text": "发布成功", "observed_at": now()}}
                if on_accepted is not None:
                    on_accepted(result)
                return result

            self.publisher._submit.side_effect = complete
            self.assertTrue(worker.tick())
        self.assertEqual(fixture.task(second["id"])["status"], "recorded")
        self.assertEqual(self.editor.new_page.call_count, 1)
        self.assertEqual(self.page.goto.call_count, 1)
        self.assertEqual(self.control.set_input_files.call_count, 1)
        self.assertEqual(self.publisher._submit.call_count, 1)
        self.assertEqual(self.publisher._fill.call_args.args[1], "取消后修改正文")
        consumed = fixture.store.checkpoint_status(kept["id"])
        self.assertEqual(consumed["state"], "consumed")
        self.assertTrue(consumed["page_closed"])
        self.assertIsNone(consumed["lease_id"])


if __name__ == "__main__":
    unittest.main()
