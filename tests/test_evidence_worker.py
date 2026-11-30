"""Publication success and screenshot retries remain independent end to end."""

import csv
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib

from server import WorkbenchServer
from workbench.evidence_queue import ReceiptCaptures
from workbench.publisher_types import PublicationPaused


POST_ID = "7700000000000000001"


def png():
    def chunk(kind, value):
        return struct.pack('!I', len(value)) + kind + value + struct.pack('!I', zlib.crc32(kind + value))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 2, 2, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(b'\0' + b'\x80\x90\xa0'*2 + b'\0' + b'\x80\x90\xa0'*2)) + chunk(b'IEND', b'')


class EvidenceWorkerTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / 'output/tests'
        root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix='evidence-worker-', dir=root)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.publish_count = 0
        self.post_url = f'https://www.douyin.com/video/{POST_ID}'
        outer = self

        class Publisher:
            def publish(self, snapshot, **callbacks):
                outer.publish_count += 1
                callbacks['on_stage']('submitting')
                return {'url': outer.post_url, 'platform_post_id': POST_ID if outer.post_url else None,
                        'evidence': {'kind': 'success_toast', 'text': '发布成功'},
                        'selected_music': {'name': '实际使用测试曲', 'category': '卡点'}}

        self.server = WorkbenchServer(('127.0.0.1', 0), self.directory, publisher_factory=lambda plan: Publisher(), capture_factory=lambda job: None, start_workers=False)
        self.addCleanup(self.server.server_close)
        self.store = self.server.store
        account = self.store.add_account({'name': '虚构截图工作流账号'})
        self.store.integration.bind_account(account, {'expected_revision': 1, 'handle': 'fixture-evidence-handle'})
        self.asset = {'id': 'e'*32, 'file': 'e'*32+'.mp4', 'name': '测试视频.mp4', 'mime': 'video/mp4', 'url': '/media/'+'e'*32+'.mp4'}
        (self.directory / 'media' / self.asset['file']).write_bytes(b'fixture-container-only-never-uploaded')
        self.store.register_assets([self.asset])
        self.work = self.store.create_work({'title': '虚构视频', 'kind': 'video', 'account_id': account, 'music_name': '原来指定曲', 'asset_ids': [self.asset['id']]})

    def publish(self):
        self.store.create_batch({'items': [{'id': self.work['id'], 'expected_revision': 1}], 'idempotency_key': 'capture-workflow'})
        self.server.worker.tick()
        return self.store.state()['receipts'][0]

    def test_screenshot_failure_and_retry_do_not_repeat_submission_or_overwrite_note(self):
        receipt = self.publish()
        self.assertTrue(self.server.state()['receipts'][0]['receipt_complete'])
        self.assertFalse(self.server.state()['receipts'][0]['evidence_complete'])

        class Unavailable:
            def capture(self, job, path):
                raise PublicationPaused('page_not_ready', '作品页还未显示')

        worker = self.server.evidence_worker
        worker.factory = lambda job: Unavailable()
        self.assertTrue(worker.tick())
        state = self.store.state()
        self.assertEqual(state['captures'][0]['state'], 'retry')
        self.assertEqual(state['tasks'][0]['status'], 'recorded')
        self.assertEqual(self.publish_count, 1)
        self.store.captures.schedule(receipt['id'])
        outer = self

        class Available:
            def capture(self, job, path):
                outer.store.update_receipt(job['receipt_id'], {'expected_revision': 1, 'note': '截图期间保存的备注'})
                path.write_bytes(png())
                return {'path': str(path), 'observed_at': '2026-11-11T12:30:00+08:00', 'platform_post_id': POST_ID}

        worker.factory = lambda job: Available()
        self.assertTrue(worker.tick())
        state = self.server.state()
        saved = state['receipts'][0]
        self.assertEqual(state['captures'][0]['state'], 'done')
        self.assertEqual(saved['note'], '截图期间保存的备注')
        self.assertEqual(len(saved['screenshots']), 1)
        self.assertEqual(saved['attachments_revision'], 2)
        self.assertTrue(saved['receipt_complete'])
        self.assertTrue(saved['evidence_complete'])
        self.assertEqual(self.publish_count, 1)
        self.assertFalse(list((self.directory / 'capture-staging').iterdir()))
        archive = zipfile.ZipFile(BytesIO(self.server.media.export_receipts(state)))
        rows = list(csv.DictReader(StringIO(archive.read('发布清单.csv').decode('utf-8-sig'))))
        self.assertEqual(rows[0]['实际音乐'], '实际使用测试曲')
        self.assertNotEqual(rows[0]['实际音乐'], '原来指定曲')

    def test_missing_identifier_waits_and_saving_link_wakes_existing_job(self):
        self.post_url = ''
        receipt = self.publish()
        worker = self.server.evidence_worker
        worker.factory = lambda job: self.fail('no browser should open without a known work link')
        self.assertFalse(worker.tick())
        self.assertEqual(self.store.state()['captures'][0]['state'], 'waiting_link')
        self.store.update_receipt(receipt['id'], {'expected_revision': 1, 'url': f'https://www.douyin.com/video/{POST_ID}'})
        self.assertEqual(self.store.state()['captures'][0]['state'], 'queued')
        self.assertEqual(self.publish_count, 1)

    def test_normal_scheduled_submission_completes_receipt_and_captures_after_saved_editor_minute(self):
        current = [datetime.now(timezone.utc)]
        tomorrow = (current[0].astimezone(timezone(timedelta(hours=8))) + timedelta(days=1)).date().isoformat()
        claim_time = f'{tomorrow}T12:00:00+08:00'
        actual_time = f'{tomorrow}T17:43:00+08:00'
        publication = datetime.fromisoformat(actual_time)
        self.store.captures = ReceiptCaptures(self.store, clock=lambda: current[0])
        updated = self.store.update_draft(self.work['id'], {'expected_revision': 1,
            'publication': {'mode': 'platform_scheduled', 'date': tomorrow}})
        self.store.create_batch({'items': [{'id': self.work['id'], 'expected_revision': updated['revision']}],
                                 'idempotency_key': 'scheduled-capture-fixture'})
        with patch('workbench.publication.resolve_platform_time', return_value=claim_time):
            attempt = self.store.claim_execution()
        with patch('workbench.publication.resolve_platform_time', return_value=actual_time):
            self.store.advance_execution(attempt['id'], attempt['attempt_id'], 'scheduling')
        self.store.advance_execution(attempt['id'], attempt['attempt_id'], 'submitting')
        saved = self.store.complete_execution(attempt['id'], attempt['attempt_id'], {
            'url': '', 'platform_post_id': POST_ID,
            'evidence': {'kind': 'success_toast', 'text': '提交成功', 'observed_at': current[0].isoformat()}})
        worker = self.server.evidence_worker
        worker.factory = lambda job: self.fail('capture must wait for the saved actual public minute')
        state = self.server.state()
        self.assertTrue(state['receipts'][0]['receipt_complete'])
        self.assertFalse(state['receipts'][0]['evidence_complete'])
        self.assertEqual(state['receipts'][0]['platform_publish_at'], actual_time)
        self.assertEqual(state['tasks'][0]['status'], 'recorded')
        self.assertEqual(datetime.fromisoformat(state['captures'][0]['next_attempt_at']), publication)
        self.assertFalse(worker.tick())
        self.store.save_receipt({'task_id': attempt['id'], 'expected_revision': saved['revision'],
            'url': f'https://www.douyin.com/video/{POST_ID}', 'note': '公开前保留的备注'})
        self.store.captures.schedule(saved['id'])
        current[0] = publication - timedelta(microseconds=1)
        self.assertFalse(worker.tick())
        self.assertEqual(self.store.state()['captures'][0]['attempts'], 0)
        captures = []

        class Available:
            def capture(self, job, path):
                captures.append(job)
                path.write_bytes(png())
                return {'path': str(path), 'observed_at': actual_time, 'platform_post_id': POST_ID}

        worker.factory = lambda job: Available()
        current[0] = publication
        self.assertTrue(worker.tick())
        state = self.server.state()
        self.assertEqual(len(captures), 1)
        self.assertEqual(state['captures'][0]['attempts'], 1)
        self.assertEqual(state['captures'][0]['state'], 'done')
        self.assertEqual(state['receipts'][0]['note'], '公开前保留的备注')
        self.assertTrue(state['receipts'][0]['receipt_complete'])
        self.assertTrue(state['receipts'][0]['evidence_complete'])
        self.assertEqual(self.publish_count, 0)
        self.assertEqual(len(state['receipts']), 1)


if __name__ == '__main__':
    unittest.main()
