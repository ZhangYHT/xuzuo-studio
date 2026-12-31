"""Exercise management invariants through the shipped HTTP entry point."""

import base64
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from server import WorkbenchServer


PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
)


class ManagementHTTPTests(unittest.TestCase):
    def setUp(self):
        parent = Path(__file__).resolve().parents[1] / 'output/tests'
        parent.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=parent)
        self.directory = Path(self.temp.name)
        self.start_server()

    def start_server(self):
        self.server = WorkbenchServer(('127.0.0.1', 0), self.directory)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.server.server_port}'
        self.token = self.server.workspace_token

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def tearDown(self):
        self.stop_server()
        self.temp.cleanup()

    def request(self, path, data=None, *, method='POST', headers=None, expected=200):
        request_headers = {'X-Workspace-Token': getattr(self, 'token', '')}
        request_headers.update(headers or {})
        if isinstance(data, bytes):
            body = data
        elif data is None:
            body = None
        else:
            body = json.dumps(data).encode('utf-8')
            request_headers['Content-Type'] = 'application/json'
        request = Request(self.base + path, body, request_headers, method=method)
        try:
            response = urlopen(request, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            payload = response.read()
            self.assertEqual(response.status, expected, payload.decode('utf-8', errors='replace')[:500])
            if response.headers.get_content_type() == 'application/json':
                return json.loads(payload)
            return payload

    def state(self):
        return self.request('/api/state', method='GET')

    def test_reads_require_the_loopback_token_and_never_return_it(self):
        for path in ("/api/state", "/api/v4/workspace", "/api/v2/works", "/api/v2/accounts"):
            with self.subTest(path=path):
                self.request(path, method="GET", headers={"X-Workspace-Token": ""}, expected=403)
        workspace = self.request("/api/v4/workspace", method="GET")
        self.assertNotIn("workspace_token", workspace)
        self.assertNotIn("workspace_token", self.state())
        self.request("/api/health", method="GET", headers={"X-Workspace-Token": ""})

    def test_local_import_progress_and_cancel_are_explicit_and_token_bound(self):
        key = "fixture-import-progress"
        self.server.import_progress.begin(key, 2, 100)
        self.server.import_progress.advance(key, 1, 25)
        try:
            progress = self.request("/api/v2/imports/local/progress?key=" + key, method="GET")
            self.assertEqual((progress["active"], progress["files"], progress["total_files"],
                              progress["bytes"], progress["total_bytes"]), (True, 1, 2, 25, 100))
            self.request("/api/v2/imports/local/progress?key=" + key, method="GET",
                         headers={"X-Workspace-Token": ""}, expected=403)
            cancelled = self.request("/api/v2/imports/local/cancel", {"key": key})
            self.assertTrue(cancelled["cancelled"])
            self.assertTrue(self.server.import_progress.cancelled(key))
        finally:
            self.server.import_progress.finish(key)

    def test_history_retention_scopes_are_opt_in_and_independent(self):
        path = "/api/v4/storage-retention"
        original = self.request(path, method="GET")
        self.assertFalse(original["completed_history_enabled"])
        self.assertFalse(original["recycled_history_enabled"])
        changes = {"completed_history_enabled": True, "completed_history_days": 90}
        updated = self.request(path, changes, method="PATCH")
        self.assertEqual(updated, {**original, **changes})
        self.request(path, {"recycled_history_days": 0}, method="PATCH", expected=422)
        self.request(path, changes, expected=405)
        self.assertEqual(self.request(path, method="GET"), updated)

    def upload(self, path, *, headers=None):
        boundary = 'xuzuo-management-test-boundary'
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="real.png"\r\n'
            'Content-Type: image/png\r\n\r\n'
        ).encode() + PNG + f'\r\n--{boundary}--\r\n'.encode()
        return self.request(path, body, headers={
            'Content-Type': f'multipart/form-data; boundary={boundary}', **(headers or {}),
        })

    def make_work(self):
        account = self.request('/api/v2/accounts', {'name': '测试账号', 'note': ''})['id']
        asset = self.upload('/api/v2/media')['assets'][0]['id']
        work_id = self.request('/api/v2/works', {
            'title': '确认过的作品', 'body': '', 'tags': [], 'kind': 'image',
            'account_id': account, 'music_name': '', 'asset_ids': [asset],
        })['id']
        return account, work_id

    def work(self, work_id):
        return next(item for item in self.state()['drafts'] if item['id'] == work_id)

    def plan(self, task_id):
        return next(item for item in self.state()['tasks'] if item['id'] == task_id)

    def queue(self, work_id, key):
        return self.request('/api/v2/publication-plans', {
            'work_id': work_id, 'expected_revision': self.work(work_id)['revision'],
            'idempotency_key': key,
        })['id']

    def test_folder_collection_returns_empty_nodes_and_revision_without_projecting_other_records(self):
        root = '/api/v2/library-folders'
        organize = '/api/v2/library/organize'
        initial = self.request(root, method='GET')
        self.assertEqual(initial, {'items': [], 'revision': 1})
        created = self.request(organize, {'operation': 'create_folder', 'name': '待处理',
                                        'expected_revision': initial['revision'], 'idempotency_key': 'folder-root'})
        child = self.request(organize, {'operation': 'create_folder', 'name': '空目录', 'parent_id': created['id'],
                                       'expected_revision': created['revision'], 'idempotency_key': 'folder-child'})
        with patch.object(self.server.store, 'state', side_effect=AssertionError("folder listing requested the workspace")):
            tree = self.request(root, method='GET')
        self.assertEqual(tree['revision'], child['revision'])
        self.assertEqual({item['id']: item['parent_id'] for item in tree['items']},
                         {created['id']: None, child['id']: created['id']})
        edited = self.request(organize, {'operation': 'rename_folder', 'id': created['id'], 'name': '新名称',
                                       'expected_revision': tree['revision'], 'idempotency_key': 'folder-rename'})
        self.request(organize, {'operation': 'remove_folder', 'id': created['id'],
                                'expected_revision': edited['revision'], 'idempotency_key': 'folder-recycle'})
        self.assertEqual(self.request(root, method='GET')['items'], [])
        recycled = self.request(root + '/' + created['id'], method='GET')
        self.request(root + '/' + created['id'] + '/restore',
                     {'expected_revision': recycled['revision'], 'idempotency_key': 'folder-restore'})
        restored = {item['id']: item for item in self.request(root, method='GET')['items']}
        self.assertEqual(restored[created['id']]['name'], '新名称')
        self.assertEqual(restored[child['id']]['parent_id'], created['id'])

    def test_lock_cancel_edit_and_history_survive_restart(self):
        _, work_id = self.make_work()
        task_id = self.queue(work_id, 'first-plan')
        current = self.work(work_id)
        self.assertTrue(current['locked'])
        self.request(f'/api/v2/works/{work_id}', {
            'expected_revision': current['revision'], 'title': '不应写入',
        }, method='PATCH', expected=409)
        self.request(f'/api/v2/works/{work_id}/trash', {
            'expected_revision': current['revision'],
        }, expected=409)
        self.request(f'/api/v2/publication-plans/{task_id}/cancel', {
            'expected_revision': self.plan(task_id)['control_revision'],
        })
        self.request(f'/api/v2/works/{work_id}', {
            'expected_revision': self.work(work_id)['revision'], 'title': '取消后修订',
        }, method='PATCH')
        second = self.queue(work_id, 'second-plan')
        self.assertNotEqual(task_id, second)
        self.stop_server()
        self.start_server()
        self.assertEqual(self.plan(task_id)['snapshot']['title'], '确认过的作品')
        self.assertEqual(self.plan(task_id)['status'], 'cancelled')
        self.assertEqual(self.plan(second)['snapshot']['title'], '取消后修订')
        self.assertTrue(self.work(work_id)['locked'])

    def test_account_recycle_pauses_plan_and_restore_does_not_resume(self):
        account_id, work_id = self.make_work()
        task_id = self.queue(work_id, 'account-recycle')
        account = next(a for a in self.state()['accounts'] if a['id'] == account_id)
        self.request(f'/api/v2/accounts/{account_id}/trash', {
            'expected_revision': account['revision'],
        })
        state = self.state()
        self.assertFalse(any(a['id'] == account_id for a in state['accounts']))
        self.assertEqual(self.plan(task_id)['status'], 'paused')
        self.assertNotIn('resume', self.plan(task_id)['allowed_actions'])
        self.assertNotIn('reschedule', self.plan(task_id)['allowed_actions'])
        self.assertTrue(self.work(work_id)['locked'])
        self.request(f'/api/v2/publication-plans/{task_id}/resume', {
            'expected_revision': self.plan(task_id)['control_revision'],
        }, expected=409)
        recycled = next(a for a in state['trash']['accounts'] if a['id'] == account_id)
        self.request(f'/api/v2/accounts/{account_id}/restore', {
            'expected_revision': recycled['revision'],
        })
        self.assertEqual(self.plan(task_id)['status'], 'paused')
        self.assertTrue(self.work(work_id)['locked'])

    def test_save_and_queue_failure_rolls_back_content(self):
        _, work_id = self.make_work()
        original = self.work(work_id)
        self.request(f'/api/v2/works/{work_id}/save-and-queue', {
            'expected_revision': original['revision'], 'idempotency_key': 'invalid-plan',
            'changes': {'title': '不能残留的修改', 'account_id': None},
        }, expected=422)
        current = self.work(work_id)
        self.assertEqual(current['title'], original['title'])
        self.assertEqual(current['revision'], original['revision'])
        self.assertFalse(current['locked'])

    def test_edit_preserves_recycled_account_until_explicit_reassignment(self):
        account_id, work_id = self.make_work()
        account = next(a for a in self.state()['accounts'] if a['id'] == account_id)
        self.request(f'/api/v2/accounts/{account_id}/trash', {
            'expected_revision': account['revision'],
        })
        self.request(f'/api/v2/works/{work_id}', {
            'expected_revision': self.work(work_id)['revision'],
            'title': '保留原绑定的修订', 'account_id': account_id,
        }, method='PATCH')
        self.assertEqual(self.work(work_id)['account_id'], account_id)
        result = self.request('/api/v2/publication-plans', {
            'work_id': work_id, 'expected_revision': self.work(work_id)['revision'],
            'idempotency_key': 'recycled-account-must-not-queue',
        }, expected=409)
        self.assertEqual(result['code'], 'account_disabled')
        self.assertFalse(self.work(work_id)['locked'])


if __name__ == '__main__':
    unittest.main()
