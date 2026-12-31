"""Music failures keep their submission boundary and queue scope."""

import unittest
from unittest.mock import Mock

from workbench.browser_driver import TimeoutError

from tests import test_execution as fixture
from workbench.douyin import DouyinPublisher
from workbench.publisher_types import PublicationPaused


class MusicFailureScopeTests(unittest.TestCase):
    setUp = fixture.ExecutionTests.setUp
    tearDown = fixture.ExecutionTests.tearDown
    work = fixture.ExecutionTests.work
    batch = fixture.ExecutionTests.batch
    worker = fixture.ExecutionTests.worker

    def queue(self):
        works = [self.work(title) for title in ("音乐故障", "后续账号甲", "后续账号乙")]
        self.assertEqual(self.batch(works)["succeeded"], 3)
        self.assertEqual(len({task["account_id"] for task in self.store.state()["tasks"]}), 3)
        return works

    def publisher(self, code, *, after_intent=False, attempt_music=None):
        class Publisher:
            def publish(inner, snapshot, **callbacks):
                callbacks["on_stage"]("music")
                if snapshot["title"] == "音乐故障":
                    if after_intent:
                        callbacks["on_stage"]("submitting")
                    if attempt_music is not None:
                        attempt_music()
                    raise PublicationPaused(code, "生成音乐交互故障")
                callbacks["on_stage"]("submitting")
                return {"evidence": {"kind": "success_toast", "text": "发布成功"}}

        return Publisher()

    def test_local_music_timeout_pauses_only_one_item_and_other_accounts_continue(self):
        self.queue()
        worker = self.worker(lambda plan: self.publisher("music_interaction_timeout"))
        self.assertTrue(worker.tick())
        state = self.store.state()
        self.assertTrue(state["executor"]["enabled"])
        self.assertEqual([task["status"] for task in state["tasks"]].count("paused"), 1)
        self.assertTrue(worker.tick())
        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        self.assertEqual(sorted(task["status"] for task in self.store.state()["tasks"]),
                         ["paused", "recorded", "recorded"])

    def test_unusable_page_still_stops_later_account_claims(self):
        self.queue()
        worker = self.worker(lambda plan: self.publisher("page_changed"))
        self.assertTrue(worker.tick())
        state = self.store.state()
        self.assertFalse(state["executor"]["enabled"])
        self.assertEqual([task["status"] for task in state["tasks"]].count("ready"), 2)
        self.assertFalse(worker.tick())

    def test_closing_one_editor_during_music_does_not_stop_the_channel(self):
        self.queue()
        adapter = DouyinPublisher(self.store.directory / "profiles")
        page = Mock(url="https://creator.douyin.com/creator-micro/content/upload")
        page.is_closed.return_value = True
        adapter._music_attempt = Mock(side_effect=TimeoutError("generated music interaction timeout"))
        publisher = self.publisher("fixture_invalid", attempt_music=lambda: adapter._music(page, "卡点"))
        worker = self.worker(lambda plan: publisher)

        self.assertTrue(worker.tick())
        state = self.store.state()
        self.assertTrue(state["executor"]["enabled"])
        stopped, = [task for task in state["tasks"] if task["status"] == "paused"]
        self.assertEqual(stopped["last_error_code"], "editor_connection_interrupted")
        adapter._music_attempt.assert_called_once()
        self.assertTrue(worker.tick())
        self.assertTrue(worker.tick())
        self.assertEqual(len(self.store.state()["receipts"]), 2)

    def test_submit_intent_keeps_a_local_error_uncertain_instead_of_retrying_submission(self):
        self.queue()
        worker = self.worker(lambda plan: self.publisher("music_interaction_timeout", after_intent=True))
        self.assertTrue(worker.tick())
        state = self.store.state()
        self.assertTrue(state["executor"]["enabled"])
        self.assertEqual([task["status"] for task in state["tasks"]].count("unknown"), 1)
        self.assertTrue(worker.tick())
        self.assertTrue(worker.tick())
        self.assertFalse(worker.tick())
        self.assertEqual(len(self.store.state()["receipts"]), 2)


if __name__ == "__main__":
    unittest.main()
