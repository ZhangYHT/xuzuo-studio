"""Use the native collection HTTP reads with a generated workbench and in-memory bridge."""

from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from server import WorkbenchServer
from test_integration import CENTRAL_ACCOUNT, FIXTURE_TOKEN, FakeBridge, MemoryCredentials
from workbench.store import Store, now


class CollectionApiTests(unittest.TestCase):
    def setUp(self):
        output = Path(__file__).resolve().parents[1] / "output" / "tests"
        output.mkdir(parents=True, exist_ok=True)
        workspace = Path(self.enterContext(TemporaryDirectory(prefix="collection-api-", dir=output)))
        self.credentials = MemoryCredentials()
        self.bridge = FakeBridge()
        self.server = self.enterContext(WorkbenchServer(("127.0.0.1", 0), workspace, credentials=self.credentials,
                                                        bridge_transport=self.bridge, publisher_factory=lambda _: None,
                                                        start_workers=False))
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)
        self.store = self.server.store
        self.asset = uuid4().hex
        self.store.register_assets([{"id": self.asset, "file": self.asset + ".png", "name": "fixture.png", "mime": "image/png"}])
        self.request("/api/v2/integration/config", {"endpoint": "https://sync.fixture.invalid", "device_id": "fixture-only",
                                                     "enabled": True, "token": FIXTURE_TOKEN})

    def request(self, path, data=None, expected=200):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)) as connection:
            headers = {"Content-Type": "application/json", "X-Workspace-Token": self.server.workspace_token}
            connection.request("GET" if data is None else "POST", path, json.dumps(data) if data is not None else None, headers)
            response = connection.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, result)
        return result

    def plan(self, account_id, title):
        work = self.store.create_work({"title": title, "account_id": account_id, "asset_ids": [self.asset]})
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"], "idempotency_key": uuid4().hex})
        return work, plan

    def test_paginated_event_read_preserves_history_and_reuses_recycle_retry_rules(self):
        account = self.store.add_account({"name": "历史账号样本"})
        self.store.integration.bind_account(account, {"expected_revision": 1, "handle": "fixture-event-account"})
        first_work, first = self.plan(account, "历史第一篇")
        _, second = self.plan(account, "历史第二篇")
        submitted = "2026-11-14T12:10:00+08:00"
        first_receipt = self.store.save_receipt({"task_id": first["id"], "submitted_at": submitted, "status": "submitted"})
        second_receipt = self.store.save_receipt({"task_id": second["id"], "submitted_at": submitted, "status": "submitted"})
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET created_at=? WHERE receipt_id=?", ("2026-11-14T04:10:00+00:00", first_receipt["id"]))
            db.execute("UPDATE collection_outbox SET remote=? WHERE receipt_id=?",
                       (json.dumps({"message": {"unexpected_object": FIXTURE_TOKEN}}), first_receipt["id"]))
            db.execute("""UPDATE collection_outbox SET created_at=?,state='synced',attempts=2,remote=?,payload=? WHERE receipt_id=?""",
                       ("2026-11-14T04:11:00+00:00", json.dumps({"message": "已更新目标工作表", "token": FIXTURE_TOKEN}),
                        json.dumps({"internal_request": FIXTURE_TOKEN}), second_receipt["id"]))
        self.store.recycle("works", first_work["id"], {"expected_revision": first_work["revision"]})

        with patch.object(self.credentials, "get", side_effect=AssertionError("Read must not access the credential store")):
            newest = self.request("/api/v4/collection?limit=1")
            older = self.request("/api/v4/collection?limit=1&offset=1")
            self.assertEqual(self.request("/api/v4/collection?offset=2")["events"], [])
        self.assertEqual(self.bridge.calls, [])
        self.assertEqual((newest["total"], newest["offset"], newest["limit"], newest["counts"]),
                         (2, 0, 1, {"pending": 1, "synced": 1}))
        newest_event, = newest["events"]
        older_event, = older["events"]
        self.assertEqual((newest_event["receipt_id"], newest_event["account_name"], newest_event["submitted_at"]),
                         (second_receipt["id"], "历史账号样本", submitted))
        self.assertEqual((newest_event["work_label"], newest_event["state_label"], newest_event["message"]),
                         ("历史第二篇", "已匹配并同步", "已更新目标工作表"))
        self.assertTrue(newest_event["can_retry"])
        self.assertNotIn(FIXTURE_TOKEN, json.dumps(newest))
        self.assertNotIn("remote", newest_event)
        self.assertEqual(older_event["receipt_id"], first_receipt["id"])
        self.assertFalse(older_event["can_retry"])
        self.assertEqual(older_event["message"], "作品在回收站，恢复后可重试")
        retry = f"/api/v2/integration/events/{older_event['id']}/retry"
        self.assertEqual(self.request(retry, {}, expected=409)["code"], "collection_source_recycled")
        recycled, = self.store.state()["trash"]["drafts"]
        self.store.recycle("works", first_work["id"], {"expected_revision": recycled["revision"]}, restore=True)
        restored, = self.request("/api/v4/collection?limit=1&offset=1")["events"]
        self.assertTrue(restored["can_retry"])
        self.assertIsNone(restored["message"])
        self.assertEqual(self.request(retry, {})["id"], restored["id"])

    def test_collection_page_rejects_unbounded_or_duplicate_parameters(self):
        for query in ("limit=0", "limit=101", "limit=1&limit=2", "offset=-1", "offset=0000000000", "offset="):
            with self.subTest(query=query):
                self.request("/api/v4/collection?" + query, expected=422)

    def test_receipt_reopens_with_its_own_collection_state(self):
        account = self.store.add_account({"name": "隔离回执账号"})
        cases = [
            ("accepted", "已受理", "采集服务已经接收通知"),
            ("pending_visibility", "等待公开列表更新", "等待平台公开列表出现这篇作品"),
            ("checked", "增量检查完成", "完成账号增量检查，未逐条匹配"),
            ("synced", "已匹配并同步", "目标作品已同步"),
            ("pending", "待通知", {"unexpected_object": "不展示非字符串"}),
        ]
        receipts = []
        for state, label, message in cases:
            _, plan = self.plan(account, "同名隔离回执")
            receipt = self.store.save_receipt({"task_id": plan["id"], "submitted_at": now()})
            with self.store.write() as db:
                db.execute("UPDATE collection_outbox SET state=?,remote=? WHERE receipt_id=?",
                           (state, json.dumps({"message": message}, ensure_ascii=False), receipt["id"]))
            receipts.append((receipt["id"], {"state": state, "state_label": label,
                                              "message": message if isinstance(message, str) else ""}))

        reopened = Store(self.store.directory, credentials=self.credentials, bridge_transport=self.bridge)
        with patch.object(self.credentials, "get", side_effect=AssertionError("Receipt status read cannot access credentials")):
            for receipt_id, collection in receipts:
                with self.subTest(state=collection["state"]):
                    via_http = self.request(f"/api/v2/receipts/{receipt_id}")
                    saved, = reopened.state("receipts", receipt_id)["receipts"]
                    self.assertEqual(via_http["collection"], collection)
                    self.assertEqual(saved["collection"], collection)
                    self.assertTrue(via_http["accepted"] and saved["accepted"])
                    self.assertEqual(via_http["status"], "submitted")
        self.assertEqual(self.bridge.calls, [])

    def test_cached_browser_binding_matches_write_fences_and_keeps_verified_identity(self):
        account = uuid4().hex
        with self.store.write() as db:
            db.execute("""INSERT INTO account_login_sessions(id,state,channel,result,created_at,updated_at)
                VALUES (?,'waiting_login','chrome','{}',?,?)""", (account, now(), now()))
        self.store.complete_account_login(account, {"handle": CENTRAL_ACCOUNT["handle"], "sec_uid": CENTRAL_ACCOUNT["sec_uid"],
                                                    "nickname": "已核验账号"})
        self.bridge.accounts.extend([{"id": "another-id", "sec_uid": "another-sec-uid", "handle": "another-handle", "nickname": "其他账号",
                                      "enabled": False, "private_field": FIXTURE_TOKEN}])
        self.request("/api/v2/integration/accounts", {})
        self.bridge.calls.clear()
        path = f"/api/v4/accounts/{account}/collection"
        with patch.object(self.credentials, "get", side_effect=AssertionError("Read must not access the credential store")):
            first = self.request(path)
        choices = {option["sec_uid"]: option for option in first["options"]}
        self.assertEqual(first["account_status"], "active")
        self.assertEqual((first["account_handle"], first["binding_label"], first["current_sec_uid"]),
                         (CENTRAL_ACCOUNT["handle"], "未绑定", None))
        self.assertTrue(first["checked_at"])
        self.assertTrue(choices[CENTRAL_ACCOUNT["sec_uid"]]["selectable"])
        self.assertFalse(choices["another-sec-uid"]["selectable"])
        self.assertIn("监控已暂停", choices["another-sec-uid"]["label"])
        self.assertNotIn(FIXTURE_TOKEN, json.dumps(first))
        self.assertNotIn("id", choices[CENTRAL_ACCOUNT["sec_uid"]])
        self.assertEqual(self.bridge.calls, [])

        _, plan = self.plan(account, "等待中的投稿")
        selected = self.request(path)
        self.assertTrue(next(option for option in selected["options"] if option["sec_uid"] == CENTRAL_ACCOUNT["sec_uid"])["selectable"])
        identity_path = f"/api/v2/accounts/{account}/identity"
        saved = self.request(identity_path, {"expected_revision": selected["revision"], "collection_sec_uid": CENTRAL_ACCOUNT["sec_uid"]})
        locked = self.request(path)
        self.assertEqual((locked["revision"], locked["current_sec_uid"], locked["binding_label"]),
                         (saved["revision"], CENTRAL_ACCOUNT["sec_uid"], "已绑定"))
        self.assertFalse(locked["can_unbind"])
        self.assertEqual(self.request(identity_path, {"expected_revision": locked["revision"], "collection_sec_uid": ""},
                                      expected=409)["code"], "account_locked")

        self.store.cancel_task(plan["id"], {"expected_revision": 1})
        ready = self.request(path)
        self.assertTrue(ready["can_unbind"])
        self.request(identity_path, {"expected_revision": ready["revision"], "collection_sec_uid": ""})
        unbound = self.request(path)
        self.assertEqual(unbound["account_handle"], CENTRAL_ACCOUNT["handle"])
        self.assertIsNone(unbound["current_sec_uid"])
