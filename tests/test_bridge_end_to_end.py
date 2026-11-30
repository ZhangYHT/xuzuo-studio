"""Python publisher notifications through Node bridge and an owned collection-service DB."""

import base64
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from workbench.errors import DomainError
from workbench.integration import request_bridge
from workbench.media import Media
from workbench.publication import LOCAL_TIMEZONE
from workbench.store import Store


ROOT = Path(__file__).resolve().parents[1]
TOKEN_A = 'fixture-e2e-only-a-never-real'
TOKEN_B = 'fixture-e2e-only-b-never-real'
POST_ID = '7700000000000000001'
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')


class MemoryCredentials:
    def __init__(self):
        self.values = {}

    def put(self, target, value):
        self.values[target] = value

    def get(self, target):
        return self.values.get(target)


class FixtureHost:
    def __init__(self, node, source_project, directory, *, port=None):
        creation_flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        arguments = [str(node), '--no-warnings', str(ROOT / 'tests' / 'fixtures' / 'publish_bridge_fixture.cjs'), str(source_project), str(directory)]
        if port is not None:
            arguments.append(str(port))
        self.process = subprocess.Popen(arguments,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding='utf-8', creationflags=creation_flags)
        self.responses = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            ready = self.receive()
            if not ready.get('ready'):
                raise AssertionError('isolated sync fixture did not start')
        except BaseException:
            self.close()
            raise
        self.endpoint = ready['endpoint']

    def _read(self):
        for line in self.process.stdout:
            try:
                self.responses.put(json.loads(line))
            except ValueError:
                self.responses.put({'ok': False, 'error': 'invalid fixture output'})

    def receive(self):
        try:
            return self.responses.get(timeout=15)
        except queue.Empty as error:
            raise AssertionError('isolated sync fixture timed out') from error

    def command(self, operation, **values):
        self.process.stdin.write(json.dumps({'operation': operation, **values}) + '\n')
        self.process.stdin.flush()
        response = self.receive()
        if not response.get('ok'):
            raise AssertionError(response.get('error', 'fixture operation failed'))
        return response['result']

    def close(self):
        if self.process.poll() is None:
            try:
                self.command('shutdown')
                self.process.wait(timeout=5)
            except (OSError, AssertionError, subprocess.TimeoutExpired):
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            if pipe:
                pipe.close()
        self.reader.join(timeout=2)


class BridgeEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source_project = Path(os.environ.get('BRIDGE_TEST_WATCH_PROJECT_DIR', ROOT.parent / '三方号每日爬取留痕')).resolve()
        if not (cls.source_project / 'lib' / 'store.cjs').is_file():
            raise unittest.SkipTest('requires collection-service source via BRIDGE_TEST_WATCH_PROJECT_DIR')
        bundled = Path.home() / '.cache' / 'codex-runtimes' / 'codex-primary-runtime' / 'dependencies' / 'node' / 'bin' / 'node.exe'
        cls.node = os.environ.get('BRIDGE_E2E_NODE') or (str(bundled) if bundled.is_file() else shutil.which('node'))
        if not cls.node:
            raise unittest.SkipTest('requires Node 24')
        version = subprocess.run([str(cls.node), '--version'], capture_output=True, text=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        if version.returncode or int(version.stdout.strip().lstrip('v').split('.')[0]) < 24:
            raise unittest.SkipTest('requires Node 24')

    def setUp(self):
        temporary_root = ROOT / 'output' / 'tests'
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix='bridge-e2e-', dir=temporary_root)
        self.directory = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)
        self.host = FixtureHost(self.node, self.source_project, self.directory)
        self.addCleanup(self.host.close)
        self.vault_guard = patch('workbench.credentials.WindowsCredentials._api', side_effect=AssertionError('fixture must never use Windows Vault'))
        self.vault_guard.start()
        self.addCleanup(self.vault_guard.stop)
        self.credentials = MemoryCredentials()
        self.calls = []
        self.drop_response = False

        def transport(endpoint, token, path, payload=None):
            self.calls.append({'path': path, 'payload': json.loads(json.dumps(payload)) if payload else None})
            response = request_bridge(endpoint, token, path, payload)
            if payload is not None and self.drop_response:
                self.drop_response = False
                raise DomainError('fixture response lost after remote commit', 'bridge_unavailable', 503)
            return response

        self.transport = transport
        self.publisher = Store(self.directory / 'publisher', credentials=self.credentials, bridge_transport=self.transport)
        self.publisher.integration.configure({'endpoint': self.host.endpoint, 'device_id': 'fixture-device-a', 'enabled': True, 'token': TOKEN_A})
        accounts = self.publisher.integration.refresh_accounts()['accounts']
        self.assertEqual([account['sec_uid'] for account in accounts], ['fixture-sec-a'])
        self.account_id = self.publisher.add_account({'name': '自造投稿账号'})
        self.publisher.integration.bind_account(self.account_id, {'expected_revision': 1, 'sec_uid': 'fixture-sec-a'})
        self.asset = Media(self.directory / 'publisher', ROOT / 'web').save('fixture.png', PNG)
        self.publisher.register_assets([self.asset])

    def event(self):
        with self.publisher.connect() as db:
            return dict(db.execute('SELECT * FROM collection_outbox').fetchone())

    def manual_submission(self):
        work = self.publisher.create_work({'title': '自造图文', 'body': '自造测试正文', 'kind': 'image', 'account_id': self.account_id, 'asset_ids': [self.asset['id']]})
        task = self.publisher.create_plan({'work_id': work['id'], 'expected_revision': work['revision'], 'idempotency_key': 'fixture-plan'})
        self.publisher.save_receipt({'task_id': task['id'], 'submitted_at': datetime.now(LOCAL_TIMEZONE).isoformat(timespec='seconds'), 'status': 'submitted'})
        return task

    def platform_submission(self, *, scheduled=False, known_id=True):
        publication = {'mode': 'platform_scheduled', 'date': (datetime.now(LOCAL_TIMEZONE) + timedelta(days=3)).date().isoformat()} if scheduled else {'mode': 'immediate'}
        work = self.publisher.create_work({'title': '自造平台图文', 'body': '自造测试正文', 'kind': 'image', 'account_id': self.account_id, 'asset_ids': [self.asset['id']], 'publication': publication})
        batch = self.publisher.create_batch({'items': [{'id': work['id'], 'expected_revision': work['revision']}], 'idempotency_key': 'fixture-run'})
        plan = self.publisher.claim_execution()
        self.publisher.advance_execution(plan['id'], plan['attempt_id'], 'submitting')
        result = {'evidence': {'kind': 'success_toast', 'text': '投稿成功'}}
        if known_id:
            result['platform_post_id'] = POST_ID
        self.publisher.complete_execution(plan['id'], plan['attempt_id'], result)
        return batch, plan

    def poll_now(self):
        self.publisher.integration.retry(self.event()['id'])
        self.publisher.integration.tick()
        return self.event()

    def test_actual_http_lost_response_replays_one_event_and_existing_queue_then_polls_checked(self):
        task = self.manual_submission()
        self.drop_response = True
        self.publisher.integration.tick()
        first = self.event()
        self.assertIsNone(first['remote'])
        remote = self.host.command('snapshot')
        self.assertEqual(len(remote['events']), 1)
        self.assertEqual(len(remote['tasks']), 1)
        self.assertEqual(remote['events'][0]['payload']['batch_id'], task['id'])
        self.publisher.integration.retry(first['id'])
        self.publisher.integration.tick()
        self.assertEqual(self.event()['payload'], first['payload'])
        remote = self.host.command('snapshot')
        self.assertEqual(len(remote['events']), 1)
        self.assertEqual(len(remote['tasks']), 1)
        self.assertEqual(len([call for call in remote['requests'] if call['method'] == 'POST']), 2)
        self.host.command('complete', job_id=remote['tasks'][0]['id'], post_ids=[POST_ID], added=1)
        result = self.poll_now()
        self.assertEqual(result['state'], 'checked')
        self.assertEqual(json.loads(result['remote'])['added_scope'], 'account_scan')
        self.assertIsNone(self.calls[-1]['payload'])
        self.assertFalse(self.publisher.integration.tick())
        self.assertIsNone(self.host.command('snapshot')['worker_owner'])

    def test_platform_ids_cross_both_stores_and_finish_synced_after_fixture_sync_evidence(self):
        batch, _ = self.platform_submission()
        self.publisher.integration.tick()
        remote = self.host.command('snapshot')
        payload = remote['events'][0]['payload']
        self.assertEqual(payload['source'], 'platform')
        self.assertEqual(payload['publication_ids'], [POST_ID])
        self.assertEqual(payload['batch_id'], batch['batch_id'])
        self.host.command('complete', job_id=remote['tasks'][0]['id'], post_ids=[POST_ID], added=1)
        result = self.poll_now()
        self.assertEqual(result['state'], 'synced')
        self.assertEqual(json.loads(result['remote'])['added_scope'], 'expected_ids')
        self.assertEqual(self.host.command('snapshot')['posts'], [{'id': POST_ID, 'author_sec_uid': 'fixture-sec-a'}])

    def test_zero_new_scans_remain_pending_until_bounded_check_budget_completes(self):
        self.manual_submission()
        self.publisher.integration.tick()
        remote = self.host.command('snapshot')
        start = remote['events'][0]['due_at']
        self.host.command('complete', job_id=remote['tasks'][0]['id'], added=0)
        self.assertEqual(self.poll_now()['state'], 'pending_visibility')
        for deadline, expected in [(start + 11, 'pending_visibility'), (start + 32, 'checked')]:
            pending = self.host.command('set_clock', value=deadline)
            task = next(item for item in pending['tasks'] if item['status'] == 'queued')
            self.host.command('complete', job_id=task['id'], added=0)
            self.assertEqual(self.poll_now()['state'], expected)
        result = json.loads(self.event()['remote'])
        self.assertEqual(result['added'], 0)
        self.assertEqual(result['added_scope'], 'account_scan')
        self.assertIn('暂未识别本轮作品', result['message'])
        remote = self.host.command('snapshot')
        self.assertEqual(len(remote['events']), 1)
        self.assertEqual(len(remote['tasks']), 3)

    def test_scheduled_event_waits_until_its_time_even_when_daily_queue_already_exists(self):
        daily = self.host.command('daily')['job_ids'][0]
        batch, plan = self.platform_submission(scheduled=True, known_id=False)
        self.publisher.integration.tick()
        waiting = self.poll_now()
        self.assertEqual(waiting['state'], 'waiting_publication')
        remote = self.host.command('snapshot')
        self.assertEqual(len(remote['tasks']), 1)
        self.assertEqual(remote['tasks'][0]['id'], daily)
        self.assertEqual(remote['events'][0]['acceptance']['job_ids'], [])
        self.assertEqual(remote['events'][0]['payload']['batch_id'], batch['batch_id'])
        expected = int(datetime.fromisoformat(plan['platform_publish_at']).timestamp() * 1000)
        self.host.command('complete', job_id=daily, added=0)
        self.host.command('set_clock', value=expected - 1)
        self.assertEqual(self.poll_now()['state'], 'waiting_publication')
        self.assertEqual(len(self.host.command('snapshot')['tasks']), 1)
        after = self.host.command('set_clock', value=expected + 1)
        new_task = next(item for item in after['tasks'] if item['id'] != daily)
        self.assertEqual(self.poll_now()['state'], 'queued')
        self.host.command('complete', job_id=new_task['id'], post_ids=[POST_ID], added=1)
        self.assertEqual(self.poll_now()['state'], 'checked')

    def test_device_scope_and_event_owner_are_enforced_by_actual_node_http(self):
        other_accounts = request_bridge(self.host.endpoint, TOKEN_B, '/v1/accounts')['accounts']
        self.assertEqual([item['sec_uid'] for item in other_accounts], ['fixture-sec-b'])
        self.manual_submission()
        self.publisher.integration.tick()
        input_event = json.loads(self.event()['payload'])
        forbidden = {**input_event, 'event_id': 'fixture-out-of-scope', 'account_sec_uid': 'fixture-sec-b'}
        with self.assertRaises(DomainError) as blocked:
            request_bridge(self.host.endpoint, TOKEN_A, '/v1/publication-events', forbidden)
        self.assertEqual(blocked.exception.status, 403)
        with self.assertRaises(DomainError) as hidden:
            request_bridge(self.host.endpoint, TOKEN_B, '/v1/publication-events/' + self.event()['id'])
        self.assertEqual(hidden.exception.status, 404)
        self.assertEqual(len(self.host.command('snapshot')['events']), 1)

    def test_paused_monitoring_preserves_notification_and_resumes_after_explicit_retry(self):
        self.host.command('set_enabled', sec_uid='fixture-sec-a', enabled=False)
        self.manual_submission()
        self.publisher.integration.tick()
        self.assertEqual(self.poll_now()['state'], 'needs_attention')
        self.assertEqual(self.host.command('snapshot')['tasks'], [])
        resumed = self.host.command('set_enabled', sec_uid='fixture-sec-a', enabled=True)
        self.assertEqual(len(resumed['tasks']), 1)
        self.assertEqual(self.poll_now()['state'], 'queued')
        self.host.command('complete', job_id=resumed['tasks'][0]['id'], post_ids=[POST_ID], added=1)
        self.assertEqual(self.poll_now()['state'], 'checked')

    def test_fixed_receipt_target_crosses_actual_http_and_survives_store_and_node_restarts(self):
        second_id = '7700000000000000002'
        task = self.manual_submission()
        self.assertTrue(self.publisher.integration.tick())
        initial = self.event()
        self.assertEqual(initial['payload_receipt_revision'], 1)
        self.assertEqual(initial['evidence_ack_revision'], 1)
        remote = self.host.command('snapshot')
        original = remote['events'][0]
        self.assertEqual(original['payload']['publication_ids'], [])
        self.assertEqual(original['payload']['accepted_count'], 1)
        self.host.command('complete', job_id=remote['tasks'][0]['id'], post_ids=[POST_ID, second_id], added=2)
        self.assertEqual(self.poll_now()['state'], 'checked')

        def update_receipt(**changes):
            receipt = self.publisher.receipt_by_task(task['id'])
            return self.publisher.update_receipt(receipt['id'], {
                'expected_revision': receipt['revision'], 'idempotency_key': uuid4().hex, **changes})['revision']

        revisions = [update_receipt(url='https://www.douyin.com/note/' + POST_ID)]
        for value in ('https://www.douyin.com/note/' + second_id, ''):
            with self.subTest(value=value), self.assertRaises(DomainError) as blocked:
                update_receipt(url=value)
            self.assertEqual((blocked.exception.code, blocked.exception.status), ('receipt_target_readonly', 409))
        for index in range(2):
            revision = revisions[0] if index == 0 else update_receipt(note='生成的同作品补充说明')
            if index:
                revisions.append(revision)
            self.assertTrue(self.publisher.integration.tick())
            current = self.event()
            self.assertEqual(current['id'], initial['id'])
            self.assertEqual(current['payload'], initial['payload'])
            self.assertEqual(current['evidence_ack_revision'], revision)
            self.assertEqual(current['state'], 'synced')
            status = json.loads(current['remote'])
            self.assertEqual(status['evidence_revision'], revision)
            self.assertEqual(status['publication_ids'], [POST_ID])

        revisions.append(update_receipt(note='生成的重启前补充说明'))
        endpoint = self.host.endpoint
        self.host.close()
        self.host = FixtureHost(self.node, self.source_project, self.directory, port=urlsplit(endpoint).port)
        self.addCleanup(self.host.close)
        self.assertEqual(self.host.endpoint, endpoint)
        self.publisher = Store(self.directory / 'publisher', credentials=self.credentials, bridge_transport=self.transport)
        self.assertTrue(self.publisher.integration.tick())
        resumed = self.event()
        self.assertEqual(resumed['state'], 'synced')
        self.assertEqual(resumed['id'], initial['id'])
        self.assertEqual(resumed['payload'], initial['payload'])
        self.assertEqual(resumed['evidence_ack_revision'], revisions[-1])
        resumed_status = json.loads(resumed['remote'])
        self.assertEqual(resumed_status['evidence_revision'], revisions[-1])
        self.assertEqual(resumed_status['publication_ids'], [POST_ID])

        remote = self.host.command('snapshot')
        self.assertEqual(len(remote['events']), 1)
        self.assertEqual(len(remote['tasks']), 1)
        self.assertEqual(remote['events'][0]['payload'], original['payload'])
        self.assertEqual(remote['events'][0]['acceptance'], original['acceptance'])
        self.assertEqual(remote['events'][0]['payload']['accepted_count'], 1)
        self.assertEqual([row['receipt_revision'] for row in remote['evidence']], revisions)
        self.assertEqual([row['publication_ids'] for row in remote['evidence']], [[POST_ID]] * 3)
        self.assertEqual(len(self.publisher.state()['receipts']), 1)
        self.assertEqual(len(self.publisher.state()['integration']['events']), 1)
        self.assertEqual(sum(call['path'] == '/v1/publication-events' and call['payload'] is not None for call in self.calls), 1)
        evidence_calls = [call for call in self.calls if call['path'].endswith('/evidence')]
        self.assertEqual([call['payload']['receipt_revision'] for call in evidence_calls], revisions)
        self.assertEqual([call['payload']['publication_ids'] for call in evidence_calls], [[POST_ID]] * 3)

        call_count = len(self.calls)
        self.publisher = Store(self.directory / 'publisher', credentials=self.credentials, bridge_transport=self.transport)
        self.assertEqual(self.event()['evidence_ack_revision'], revisions[-1])
        self.assertFalse(self.publisher.integration.tick())
        self.assertEqual(len(self.calls), call_count)

    def test_legacy_device_evidence_protocol_still_accepts_replacement_and_clear(self):
        self.manual_submission()
        self.assertTrue(self.publisher.integration.tick())
        original = self.host.command('snapshot')['events'][0]
        event_id = self.event()['id']
        targets = [[POST_ID], ['7700000000000000002'], []]
        for revision, identifiers in enumerate(targets, start=2):
            response = request_bridge(self.host.endpoint, TOKEN_A,
                '/v1/publication-events/' + event_id + '/evidence',
                {'schema_version': 1, 'receipt_revision': revision, 'publication_ids': identifiers})
            self.assertEqual(response['accepted_receipt_revision'], revision)
            self.assertEqual(response['publication_ids'], identifiers)
        remote = self.host.command('snapshot')
        self.assertEqual(len(remote['events']), 1)
        self.assertEqual(remote['events'][0]['payload'], original['payload'])
        self.assertEqual(remote['events'][0]['acceptance'], original['acceptance'])
        self.assertEqual(remote['events'][0]['payload']['accepted_count'], 1)
        self.assertEqual([row['receipt_revision'] for row in remote['evidence']], [2, 3, 4])
        self.assertEqual([row['publication_ids'] for row in remote['evidence']], targets)


if __name__ == '__main__':
    unittest.main()
