"""A receipt's known Douyin work cannot be rebound by metadata edits."""

from copy import deepcopy
from datetime import datetime
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import test_fixed_work_media as fixtures
from server import WorkbenchServer
from workbench.errors import DomainError
from workbench.store import LOCAL_TIMEZONE


POST_A = "7700000000000000001"
POST_B = "7700000000000000002"


class ReceiptTargetReadonlyTests(unittest.TestCase):
    setUp = fixtures.FixedWorkMediaTests.setUp
    work = fixtures.FixedWorkMediaTests.work

    def receipt(self, *, platform_id=False, url=""):
        work = self.work()
        if platform_id:
            self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "fixture_readonly_receipt"})
            batch = self.store.create_batch({"items": [{"id": work["id"], "expected_revision": 1}], "idempotency_key": uuid4().hex})
            task_id = batch["items"][0]["task_id"]
            attempt = self.store.claim_execution()
            self.store.advance_execution(task_id, attempt["attempt_id"], "submitting")
            self.store.complete_execution(task_id, attempt["attempt_id"], {
                "evidence": {"kind": "success_toast", "text": "发布成功"}, "platform_post_id": POST_A})
        else:
            task_id = self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": uuid4().hex})["id"]
            self.store.save_receipt({"task_id": task_id, "url": url,
                "submitted_at": datetime.now(LOCAL_TIMEZONE).isoformat(timespec="seconds")})
        return self.store.receipt_by_task(task_id)

    def update(self, receipt, **changes):
        return self.store.update_receipt(receipt["id"], {"expected_revision": receipt["revision"],
            "idempotency_key": uuid4().hex, **changes})

    def test_known_legacy_url_cannot_change_id_clear_or_become_unverifiable(self):
        receipt = self.receipt(url="https://www.douyin.com/note/" + POST_A)
        with self.store.connect() as db:
            initial_outbox = [dict(row) for row in db.execute("SELECT * FROM collection_outbox")]
        for changes in ({"url": "https://www.douyin.com/note/" + POST_B}, {"url": ""},
                        {"url": "https://fixture.invalid/"}, {"platform_post_id": POST_B}, {"platform_post_id": ""}):
            with self.subTest(changes=changes), self.assertRaises(DomainError) as blocked:
                self.update(receipt, **changes)
            self.assertEqual((blocked.exception.code, blocked.exception.status), ("receipt_target_readonly", 409))
            self.assertEqual(self.store.receipt_by_task(receipt["task_id"]), receipt)
        with self.store.connect() as db:
            self.assertEqual([dict(row) for row in db.execute("SELECT * FROM collection_outbox")], initial_outbox)

    def test_unknown_link_can_be_filled_once_and_same_id_metadata_stays_editable(self):
        receipt = self.receipt()
        url = "https://www.douyin.com/note/" + POST_A
        saved = self.update(receipt, url=url)
        receipt = self.store.receipt_by_task(receipt["task_id"])
        self.assertEqual(saved["revision"], 2)
        updated = self.update(receipt, url="  " + url + "  ", note="补充回执备注", status="public")
        receipt = self.store.receipt_by_task(receipt["task_id"])
        self.assertEqual(updated["revision"], 3)
        self.assertEqual(receipt["content"]["url"], url)
        self.assertEqual(receipt["content"]["note"], "补充回执备注")

    def test_platform_id_keeps_empty_original_url_editable_and_only_accepts_its_own_link(self):
        receipt = self.receipt(platform_id=True)
        detail, = self.store.state("receipts", receipt["id"])["receipts"]
        self.assertEqual(detail["recorded_publication_url"], "https://www.douyin.com/note/" + POST_A)
        self.assertEqual(detail["url"], "")
        saved = self.update(receipt, url="", note="补充截图信息")
        receipt = self.store.receipt_by_task(receipt["task_id"])
        self.assertEqual(saved["revision"], 2)
        with self.assertRaises(DomainError) as blocked:
            self.update(receipt, url="https://www.douyin.com/note/" + POST_B)
        self.assertEqual(blocked.exception.code, "receipt_target_readonly")
        self.update(receipt, url="https://www.douyin.com/note/" + POST_A)
        receipt = self.store.receipt_by_task(receipt["task_id"])
        with self.assertRaises(DomainError) as blocked:
            self.update(receipt, url="")
        self.assertEqual(blocked.exception.code, "receipt_target_readonly")

    def test_legacy_url_still_binds_the_target_when_kind_is_missing_or_incorrect(self):
        for kind in (None, "video"):
            with self.subTest(kind=kind):
                receipt = self.receipt(url="https://www.douyin.com/note/" + POST_A)
                legacy = deepcopy(receipt["content"])
                if kind is None:
                    legacy["snapshot"].pop("kind")
                else:
                    legacy["snapshot"]["kind"] = kind
                with self.store.write() as db:
                    db.execute("UPDATE receipts SET content=? WHERE id=?", (json.dumps(legacy), receipt["id"]))
                for url in ("https://www.douyin.com/note/" + POST_B, ""):
                    with self.assertRaises(DomainError) as blocked:
                        self.update(receipt, url=url)
                    self.assertEqual(blocked.exception.code, "receipt_target_readonly")
                self.update(receipt, note="保留历史类型")
                current = self.store.receipt_by_task(receipt["task_id"])
                self.assertEqual(current["content"]["snapshot"], legacy["snapshot"])

    def test_conflicting_legacy_url_can_be_normalized_to_the_existing_valid_platform_id(self):
        receipt = self.receipt(platform_id=True)
        legacy = deepcopy(receipt["content"])
        legacy["url"] = "https://www.douyin.com/note/" + POST_B
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=? WHERE id=?", (json.dumps(legacy), receipt["id"]))
        detail, = self.store.state("receipts", receipt["id"])["receipts"]
        self.assertIsNone(detail["recorded_publication_url"])
        self.update(receipt, url="https://www.douyin.com/note/" + POST_A, note="整理同一主体链接")
        current = self.store.receipt_by_task(receipt["task_id"])
        self.assertEqual(current["content"]["platform_post_id"], POST_A)
        self.assertEqual(current["content"]["url"], "https://www.douyin.com/note/" + POST_A)
        self.assertEqual(current["content"]["snapshot"], receipt["content"]["snapshot"])
        with self.assertRaises(DomainError) as blocked:
            self.update(current, url="")
        self.assertEqual(blocked.exception.code, "receipt_target_readonly")

    def test_legacy_invalid_id_does_not_hide_a_valid_url_binding(self):
        receipt = self.receipt(url="https://www.douyin.com/note/" + POST_A)
        legacy = deepcopy(receipt["content"])
        legacy["platform_post_id"] = "old-invalid-value"
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=? WHERE id=?", (json.dumps(legacy), receipt["id"]))
        with self.assertRaises(DomainError) as blocked:
            self.update(receipt, url="https://www.douyin.com/note/" + POST_B)
        self.assertEqual(blocked.exception.code, "receipt_target_readonly")
        self.update(receipt, note="合法修改修复旧ID")
        current = self.store.receipt_by_task(receipt["task_id"])
        self.assertEqual(current["content"]["platform_post_id"], POST_A)

    def test_save_receipt_existing_record_uses_the_same_target_guard(self):
        receipt = self.receipt(url="https://www.douyin.com/note/" + POST_A)
        with self.assertRaises(DomainError) as blocked:
            self.store.save_receipt({"task_id": receipt["task_id"], "expected_revision": 1,
                "url": "https://www.douyin.com/note/" + POST_B, "idempotency_key": uuid4().hex})
        self.assertEqual(blocked.exception.code, "receipt_target_readonly")

    def test_normal_http_receipt_patch_rejects_rebinding_and_allows_metadata(self):
        receipt = self.receipt(url="https://www.douyin.com/note/" + POST_A)
        server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=fixtures.NoCredentials(), start_workers=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        address = f"http://127.0.0.1:{server.server_port}/api/v2/receipts/{receipt['id']}"
        headers = {"Content-Type": "application/json", "X-Workspace-Token": server.workspace_token}
        try:
            with urlopen(Request(address, headers=headers), timeout=5) as response:
                detail = json.loads(response.read())
                self.assertEqual(detail["recorded_publication_url"], "https://www.douyin.com/note/" + POST_A)
            for changes in ({"url": ""}, {"url": "https://www.douyin.com/note/" + POST_B}):
                request = Request(address, json.dumps({"expected_revision": 1, "idempotency_key": uuid4().hex,
                    **changes}).encode(), method="PATCH", headers=headers)
                with self.assertRaises(HTTPError) as blocked:
                    urlopen(request, timeout=5)
                self.assertEqual(blocked.exception.code, 409)
                self.assertEqual(json.loads(blocked.exception.read())["code"], "receipt_target_readonly")
            request = Request(address, json.dumps({"expected_revision": 1, "note": "正常API补充备注",
                "idempotency_key": uuid4().hex}).encode(), method="PATCH", headers=headers)
            with urlopen(request, timeout=5) as response:
                self.assertEqual(json.loads(response.read())["revision"], 2)
            current = self.store.receipt_by_task(receipt["task_id"])
            self.assertEqual(current["content"]["url"], receipt["content"]["url"])
            self.assertEqual(current["content"]["note"], "正常API补充备注")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
