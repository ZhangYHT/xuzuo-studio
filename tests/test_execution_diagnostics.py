"""Keep safe music failure facts after the execution monitor has finished."""

import json
import unittest
from unittest.mock import Mock, patch

import test_publication_checkpoints as checkpoint_fixture
from workbench.execution import ExecutionWorker
from workbench.publisher_types import PublicationPaused, safe_publication_diagnostic


FACTS = {"operation": "apply_track", "error_type": "TimeoutError", "elapsed_ms": 30120,
         "retry_count": 1, "music_name": "生成音乐", "category": "卡点"}


class ExecutionDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.fixture = checkpoint_fixture.PublicationCheckpointTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store
        media = self.fixture.directory / "media"
        media.mkdir(exist_ok=True)
        for asset in self.fixture.assets:
            (media / asset["file"]).write_bytes(b"generated diagnostic fixture")

    def diagnostics(self):
        with self.store.connect() as db:
            return [(row["entity_id"], json.loads(row["content"])) for row in db.execute(
                "SELECT entity_id,content FROM changes WHERE entity='execution_attempt'")]

    def worker(self, exception, *, submit=False):
        def publish(snapshot, **callbacks):
            callbacks["on_stage"]("music")
            if submit:
                callbacks["on_stage"]("submitting")
            raise exception

        publisher = Mock()
        publisher.publish.side_effect = publish
        return ExecutionWorker(self.store, Mock(), publisher_factory=lambda plan: publisher)

    def test_music_timeout_pauses_one_and_keeps_the_next_plan_claimable(self):
        first = self.fixture.plan()
        second = self.fixture.plan(self.fixture.new_work())
        worker = self.worker(PublicationPaused("music_interaction_timeout", "生成音乐操作超时", diagnostic=FACTS))
        self.assertTrue(worker.tick())
        self.assertEqual(self.fixture.task(first["id"])["status"], "paused")
        self.assertTrue(self.store.state()["executor"]["enabled"])
        diagnostics = self.diagnostics()
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0][1], {"action": "failure_diagnostic", "phase": "music",
                                           "status": "stopped", "diagnostic": FACTS})
        self.assertEqual(self.store.claim_execution()["id"], second["id"])
        self.assertIsNone(worker.active_attempt)

    def test_real_page_change_keeps_global_stop_and_attempt_diagnostic(self):
        self.fixture.plan()
        self.fixture.plan(self.fixture.new_work())
        worker = self.worker(PublicationPaused("page_changed", "生成页面结构无法识别", diagnostic=FACTS))
        worker.tick()
        self.assertFalse(self.store.state()["executor"]["enabled"])
        self.assertIsNone(self.store.claim_execution())
        self.assertEqual(self.diagnostics()[0][1]["status"], "stopped")

    def test_existing_submit_intent_still_requires_reconciliation(self):
        plan = self.fixture.plan()
        worker = self.worker(PublicationPaused("music_interaction_timeout", "生成异常", diagnostic=FACTS), submit=True)
        worker.tick()
        self.assertEqual(self.fixture.task(plan["id"])["status"], "unknown")
        self.assertEqual(self.diagnostics()[0][1]["status"], "uncertain")
        self.assertEqual(self.diagnostics()[0][1]["phase"], "submitting")

    def test_diagnostic_storage_failure_does_not_block_saved_failure_or_next_plan(self):
        first = self.fixture.plan()
        second = self.fixture.plan(self.fixture.new_work())
        worker = self.worker(PublicationPaused("music_interaction_timeout", "生成超时", diagnostic=FACTS))
        with patch.object(self.store, "record_execution_diagnostic", side_effect=OSError("generated private details")):
            with self.assertLogs("xuzuo.launcher", level="ERROR") as logs:
                worker.tick()
        self.assertIn("OSError", logs.output[0])
        self.assertNotIn("private details", logs.output[0])
        self.assertEqual(self.fixture.task(first["id"])["status"], "paused")
        self.assertIsNone(worker._outcome)
        self.assertEqual(self.store.claim_execution()["id"], second["id"])

    def test_diagnostic_is_idempotent_when_finished_state_feedback_is_retried(self):
        self.fixture.plan()
        worker = self.worker(PublicationPaused("music_interaction_timeout", "生成超时", diagnostic=FACTS))
        original_feedback = self.store.execution_feedback
        calls = 0

        def feedback(task_id):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("generated state read failure")
            return original_feedback(task_id)

        with patch.object(self.store, "execution_feedback", side_effect=feedback):
            worker.tick()
            self.assertIsNotNone(worker._outcome)
            worker.tick()
        self.assertIsNone(worker._outcome)
        self.assertEqual(len(self.diagnostics()), 1)

    def test_diagnostic_whitelist_drops_browser_payloads_and_invalid_fields(self):
        raw = {**FACTS, "error": "generated raw browser error", "cookie": "generated cookie",
               "url": "https://example.invalid/?signed=generated", "dom": "<div>generated</div>",
               "phase": "overridden"}
        paused = PublicationPaused("fixture", "生成安全消息", diagnostic=raw)
        self.assertEqual(paused.diagnostic, FACTS)
        raw["music_name"] = "later mutation"
        self.assertEqual(paused.diagnostic["music_name"], "生成音乐")
        self.assertEqual(safe_publication_diagnostic({
            "operation": "raw browser message with spaces", "error_type": "Error\nprivate",
            "elapsed_ms": True, "retry_count": 2, "music_name": "https://example.invalid/",
            "category": "x" * 41}), {})


if __name__ == "__main__":
    unittest.main()
