"""Exercise durable publication boundaries with three fictitious identities."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from workbench.browser import BrowserManager
from workbench.execution import ExecutionWorker, OWNER_RECHECK_SECONDS
from workbench.publisher_types import PublicationPaused, SubmissionUncertain
from workbench.store import DomainError, Store, process_alive
from workbench.publication import LOCAL_TIMEZONE


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF1kAAAAASUVORK5CYII=')


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / 'output/tests'
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.directory = Path(self.temp.name)
        self.store = Store(self.directory)
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.asset = {'id': 'a' * 32, 'file': 'a' * 32 + '.png', 'name': 'fixture.png', 'mime': 'image/png', 'url': '/media/' + 'a' * 32 + '.png'}
        (self.directory / 'media').mkdir()
        (self.directory / 'media' / self.asset['file']).write_bytes(PNG)
        self.store.register_assets([self.asset])

    def tearDown(self):
        self.temp.cleanup()

    def work(self, title):
        account = self.store.add_account({'name': '虚构账号-' + title})
        self.store.integration.bind_account(account, {'expected_revision': 1, 'handle': 'fixture-' + str(len(self.store.state()['accounts']))})
        return self.store.create_work({'title': title, 'kind': 'image', 'account_id': account, 'asset_ids': [self.asset['id']]})

    def batch(self, works):
        return self.store.create_batch({'items': [{'id': work['id'], 'expected_revision': 1} for work in works], 'idempotency_key': 'batch'})

    def worker(self, factory):
        return ExecutionWorker(self.store, BrowserManager(self.directory), publisher_factory=factory)

    def test_three_accounts_success_pause_and_uncertain_remain_independent(self):
        works = [self.work(title) for title in ('成功', '音乐暂停', '提交不明')]
        result = self.batch(works)
        self.assertEqual(result['succeeded'], 3)

        class Publisher:
            def publish(inner, snapshot, **callbacks):
                callbacks['on_stage']('checking_identity')
                if snapshot['title'] == '音乐暂停':
                    raise PublicationPaused('music_unavailable', '虚构音乐不可用')
                callbacks['on_stage']('submitting')
                if snapshot['title'] == '提交不明':
                    raise SubmissionUncertain('虚构平台提交后断连')
                return {'evidence': {'kind': 'success_toast', 'text': '发布成功'}, 'selected_music': {'name': 'Fixture song', 'category': '卡点'}}

        worker = self.worker(lambda plan: Publisher())
        self.assertTrue(all(worker.tick() for _ in range(3)))
        self.assertFalse(worker.tick())
        state = self.store.state()
        self.assertEqual({task['status'] for task in state['tasks']}, {'recorded', 'paused', 'unknown'})
        self.assertEqual(len(state['receipts']), 1)
        self.assertEqual(state['receipts'][0]['source'], 'platform')
        self.assertEqual(len(state['integration']['events']), 1)
        self.assertEqual(state['integration']['events'][0]['batch_id'], result['batch_id'])
        self.assertEqual(sum(work['locked'] for work in state['drafts']), 2)

    def test_duplicate_batch_and_cross_instance_claim_do_not_repeat(self):
        work = self.work('并发')
        payload = {'items': [{'id': work['id'], 'expected_revision': 1}], 'idempotency_key': 'same'}
        first = self.store.create_batch(payload)
        other = Store(self.directory)
        self.assertEqual(other.create_batch(payload), first)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda store: store.claim_execution(), [self.store, other]))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_cancel_before_submit_unlocks_but_restart_after_intent_never_replays(self):
        work = self.work('取消')
        self.batch([work])

        class CancelPublisher:
            def publish(inner, snapshot, **callbacks):
                task = self.store.state()['tasks'][0]
                self.store.cancel_task(task['id'], {'expected_revision': task['control_revision']})
                callbacks['on_stage']('submitting')
                self.fail('cancelled execution must not reach submit')

        self.worker(lambda plan: CancelPublisher()).tick()
        self.assertEqual(self.store.state()['tasks'][0]['status'], 'cancelled')
        self.assertFalse(self.store.state()['drafts'][0]['locked'])
        plan = self.store.create_plan({'work_id': work['id'], 'expected_revision': 1, 'idempotency_key': 'again'})
        self.store.start_plan(plan['id'], {'expected_revision': 1})
        attempt = self.store.claim_execution()
        self.store.advance_execution(plan['id'], attempt['attempt_id'], 'submitting')
        with self.store.write() as db:
            db.execute('UPDATE execution_attempts SET owner_pid=2147483647 WHERE id=?', (attempt['attempt_id'],))
        restarted = Store(self.directory)
        restarted.recover_execution()
        self.assertIsNone(restarted.claim_execution())
        self.assertEqual(next(task for task in restarted.state()['tasks'] if task['id'] == plan['id'])['status'], 'unknown')
        self.assertTrue(restarted.state()['drafts'][0]['locked'])

    def test_binding_is_required_and_legacy_queued_plan_does_not_auto_start(self):
        account = self.store.add_account({'name': '虚构未绑定'})
        work = self.store.create_work({'title': '未绑定', 'account_id': account, 'asset_ids': [self.asset['id']]})
        batch = self.batch([work])
        self.assertEqual(batch['failed'], 1)
        self.assertEqual(self.store.state()['tasks'], [])
        self.store.create_plan({'work_id': work['id'], 'expected_revision': 1, 'idempotency_key': 'legacy'})
        self.store.configure_execution({'enabled': True})
        self.assertIsNone(self.store.claim_execution())

    def test_process_liveness_is_read_only_for_own_process(self):
        self.assertTrue(process_alive(os.getpid()))
        self.assertFalse(process_alive(2147483647))

    def test_worker_rechecks_owner_that_exits_after_startup_without_replaying_submission(self):
        batch = self.batch([self.work("原提交"), self.work("后续稿")])
        first, later = [item["task_id"] for item in batch["items"]]
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["id"], first)
        self.store.advance_execution(first, attempt["attempt_id"], "submitting")
        prior_pid = 2147483647
        with self.store.write() as db:
            db.execute("UPDATE execution_attempts SET owner_pid=? WHERE id=?", (prior_pid, attempt["attempt_id"]))
            db.execute("UPDATE publication_checkpoints SET owner_pid=? WHERE task_id=?", (prior_pid, first))
        prior_alive, elapsed = True, 0
        published = []

        def owner_alive(pid):
            return prior_alive if pid == prior_pid else process_alive(pid)

        class Publisher:
            def publish(self, snapshot, **callbacks):
                callbacks["on_stage"]("submitting")
                return {"evidence": {"kind": "success_toast", "text": "发布成功"}}

        def publisher_for(plan):
            published.append(plan["id"])
            return Publisher()

        with patch("workbench.store.process_alive", side_effect=owner_alive), \
             patch("workbench.execution.time", wraps=time) as worker_clock, \
             patch.object(self.store, "_recover_interrupted_execution", wraps=self.store._recover_interrupted_execution) as recheck:
            worker_clock.monotonic.side_effect = lambda: elapsed
            worker = self.worker(publisher_for)
            self.store.recover_execution()
            self.assertFalse(worker.tick())
            self.assertEqual(recheck.call_count, 1)
            elapsed += OWNER_RECHECK_SECONDS
            self.assertFalse(worker.tick())
            self.assertEqual(self.store.execution_feedback(first)["status"], "submitting")
            self.assertEqual(recheck.call_count, 2)

            prior_alive = False
            self.assertFalse(worker.tick())
            self.assertEqual(recheck.call_count, 2)
            elapsed += OWNER_RECHECK_SECONDS
            self.assertTrue(worker.tick())
            self.assertEqual(self.store.execution_feedback(first)["status"], "unknown")
            self.assertEqual(self.store.execution_feedback(later)["status"], "recorded")
            self.assertEqual(published, [later])
            self.assertEqual(recheck.call_count, 3)
            with self.store.connect() as observer:
                initial_version = observer.execute("PRAGMA data_version").fetchone()[0]
                self.assertFalse(worker.tick())
                self.assertEqual(recheck.call_count, 3)
                elapsed += OWNER_RECHECK_SECONDS
                self.assertFalse(worker.tick())
                self.assertEqual(recheck.call_count, 3, "No remaining owners need a writer transaction")
                self.assertEqual(observer.execute("PRAGMA data_version").fetchone()[0], initial_version)
                self.assertEqual(observer.execute("SELECT COUNT(*) FROM receipts").fetchone()[0], 1)
                self.assertEqual(observer.execute("SELECT COUNT(*) FROM execution_attempts").fetchone()[0], 2)

    def test_schedule_minute_is_saved_after_upload_and_used_by_receipt(self):
        item = self.work('长上传后重新核对预约分钟')
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).date().isoformat()
        updated = self.store.update_draft(item['id'], {'expected_revision': 1, 'publication': {'mode': 'platform_scheduled', 'date': day}})
        self.store.create_batch({'items': [{'id': item['id'], 'expected_revision': updated['revision']}], 'idempotency_key': 'late-minute'})
        plan = self.store.claim_execution()
        later_minute = day + 'T13:00:00+08:00'
        self.assertNotEqual(plan['platform_publish_at'], later_minute)
        with patch('workbench.publication.resolve_platform_time', return_value=later_minute):
            applied = self.store.advance_execution(plan['id'], plan['attempt_id'], 'scheduling')
        self.assertEqual(applied, {'platform_publish_at': later_minute})
        self.store.advance_execution(plan['id'], plan['attempt_id'], 'submitting')
        self.store.complete_execution(plan['id'], plan['attempt_id'], {'evidence': {'kind': 'success_toast', 'text': '发布成功'}})
        self.assertEqual(self.store.state()['receipts'][0]['platform_publish_at'], later_minute)


if __name__ == '__main__':
    unittest.main()
