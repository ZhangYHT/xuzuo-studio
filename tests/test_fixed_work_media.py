"""A saved work keeps its original media membership through every update entry."""

from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from server import WorkbenchServer
from workbench.errors import DomainError
from workbench.store import LOCAL_TIMEZONE, Store, encode, now


class NoCredentials:
    def get(self, target):
        return None

    def put(self, target, value):
        raise AssertionError("Generated work fixtures never save credentials")


class FixedWorkMediaTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="fixed-work-media-", dir=root)
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.store = Store(self.directory, credentials=NoCredentials())
        self.account = self.store.add_account({"name": "生成素材固定账号"})
        self.assets = [{"id": str(index) * 32, "file": str(index) * 32 + ".png",
                        "name": f"生成图片{index}.png", "mime": "image/png"} for index in (1, 2, 3)]
        self.video = {"id": "4" * 32, "file": "4" * 32 + ".mp4", "name": "生成视频.mp4", "mime": "video/mp4"}
        self.store.register_assets(self.assets + [self.video])

    def work(self, **changes):
        return self.store.create_work({"title": "生成固定作品", "account_id": self.account,
            "asset_ids": [item["id"] for item in self.assets[:2]], **changes})

    def saved(self, work):
        return next(item for item in self.store.state()["drafts"] if item["id"] == work["id"])

    def test_existing_media_cannot_be_added_removed_replaced_or_retyped(self):
        work = self.work()
        before = self.saved(work)
        changes = [
            {"asset_ids": []}, {"asset_ids": [self.assets[0]["id"]]},
            {"asset_ids": [item["id"] for item in self.assets]},
            {"asset_ids": [self.assets[2]["id"]]},
            {"kind": "video", "asset_ids": [self.video["id"]]},
        ]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(DomainError) as blocked:
                self.store.update_draft(work["id"], {"expected_revision": 1, **change})
            self.assertEqual((blocked.exception.code, blocked.exception.status), ("work_media_readonly", 409))
            self.assertEqual(self.saved(work), before)

    def test_unchanged_media_and_kind_are_idempotent_while_metadata_remains_editable(self):
        work = self.work()
        original_ids = [item["id"] for item in self.assets[:2]]
        unchanged = {"expected_revision": 1, "asset_ids": original_ids, "asset_order": original_ids,
                     "kind": "image", "idempotency_key": uuid4().hex}
        self.assertEqual(self.store.update_draft(work["id"], unchanged), work)
        self.assertEqual(Store(self.directory, credentials=NoCredentials()).update_draft(work["id"], unchanged), work)
        publication = {"mode": "platform_scheduled", "date": (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).date().isoformat()}
        saved = self.store.update_draft(work["id"], {"expected_revision": 1, "body": "新的发布正文", "tags": ["新话题"],
            "music_name": "生成歌曲", "music_category": "卡点", "publication": publication})
        self.assertEqual(saved["revision"], 2)
        current = self.saved(work)
        self.assertEqual(current["assets"], self.assets[:2])
        self.assertEqual(current["publication"], publication)

    def test_empty_legacy_work_can_choose_its_first_media_and_then_becomes_fixed(self):
        work = self.work(asset_ids=[])
        self.store.update_draft(work["id"], {"expected_revision": 1, "body": "仍待选择素材"})
        saved = self.store.update_draft(work["id"], {"expected_revision": 2, "kind": "video", "asset_ids": [self.video["id"]]})
        self.assertEqual(self.saved(work)["assets"], [self.video])
        with self.assertRaises(DomainError) as blocked:
            self.store.update_draft(work["id"], {"expected_revision": saved["revision"], "asset_ids": []})
        self.assertEqual(blocked.exception.code, "work_media_readonly")

    def test_save_and_queue_rejects_media_changes_atomically_and_retains_history(self):
        work = self.work()
        before = self.saved(work)
        with self.assertRaises(DomainError) as blocked:
            self.store.save_and_queue(work["id"], {"expected_revision": 1, "idempotency_key": uuid4().hex, "start": True,
                "changes": {"body": "不可部分保存", "asset_ids": [self.assets[2]["id"]]}})
        self.assertEqual(blocked.exception.code, "work_media_readonly")
        self.assertEqual(self.saved(work), before)
        self.assertFalse(self.store.state()["executor"]["enabled"])
        self.assertEqual(self.store.state()["tasks"], [])
        task = self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": uuid4().hex})
        snapshot = deepcopy(self.store.state()["tasks"][0]["snapshot"])
        with self.assertRaises(DomainError) as locked:
            self.store.update_draft(work["id"], {"expected_revision": 1, "asset_ids": []})
        self.assertEqual(locked.exception.code, "work_locked")
        self.store.cancel_task(task["id"], {"expected_revision": 1})
        self.store.update_draft(work["id"], {"expected_revision": 1, "body": "取消后可改文案"})
        self.assertEqual(self.store.state()["tasks"][0]["snapshot"], snapshot)

    def test_batch_preview_and_old_preview_apply_cannot_bypass_fixed_media(self):
        fixed, editable = self.work(), self.work(asset_ids=[])
        preview = self.store.batch_preview({"items": [
            {"id": fixed["id"], "expected_revision": 1, "changes": {"asset_ids": [self.assets[2]["id"]]}},
            {"id": editable["id"], "expected_revision": 1, "changes": {"asset_ids": [self.assets[2]["id"]]}},
        ]})
        self.assertFalse(preview["items"][0]["ok"])
        self.assertEqual(preview["items"][0]["code"], "work_media_readonly")
        applied = self.store.batch_apply({"preview_id": preview["preview_id"], "idempotency_key": uuid4().hex})
        self.assertEqual((applied["succeeded"], applied["failed"]), (1, 1))
        self.assertEqual(self.saved(fixed)["assets"], self.assets[:2])
        self.assertEqual(self.saved(editable)["assets"], [self.assets[2]])
        legacy_preview = uuid4().hex
        with self.store.write() as db:
            db.execute("INSERT INTO batch_previews VALUES(?,?,?)", (legacy_preview, encode([
                {"id": fixed["id"], "expected_revision": 1, "changes": {"asset_ids": [self.assets[2]["id"]]}}]), now()))
        applied = self.store.batch_apply({"preview_id": legacy_preview, "idempotency_key": uuid4().hex})
        self.assertEqual(applied["items"][0]["code"], "work_media_readonly")
        self.assertEqual(self.saved(fixed)["assets"], self.assets[:2])

    def test_creation_copy_and_merge_keep_independent_media_and_order(self):
        first = self.work(asset_ids=[self.assets[0]["id"]])
        second = self.work(asset_ids=[self.assets[1]["id"]])
        copied = self.store.copy_work(first["id"], {"idempotency_key": uuid4().hex})
        merged = self.store.merge_works({"items": [{"id": first["id"], "expected_revision": 1},
            {"id": second["id"], "expected_revision": 1}], "asset_ids": [self.assets[1]["id"], self.assets[0]["id"]],
            "changes": {"publication": {"mode": "immediate"}}, "idempotency_key": uuid4().hex})
        self.assertNotEqual(copied["id"], first["id"])
        self.assertEqual(self.saved(copied)["assets"], [self.assets[0]])
        self.assertEqual(self.saved(merged)["assets"], [self.assets[1], self.assets[0]])
        self.assertEqual(self.saved(first)["assets"], [self.assets[0]])
        self.assertEqual(self.saved(second)["assets"], [self.assets[1]])

    def test_normal_http_update_and_save_queue_return_readonly_without_mutation(self):
        work = self.work()
        server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=NoCredentials(), start_workers=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for suffix, method, data in [
                ("", "PATCH", {"expected_revision": 1, "asset_order": [self.assets[0]["id"]]}),
                ("/save-and-queue", "POST", {"expected_revision": 1, "changes": {"asset_ids": []}, "idempotency_key": uuid4().hex}),
            ]:
                request = Request(f"http://127.0.0.1:{server.server_port}/api/v2/works/{work['id']}" + suffix,
                    json.dumps(data).encode(), method=method,
                    headers={"Content-Type": "application/json", "X-Workspace-Token": server.workspace_token})
                with self.assertRaises(HTTPError) as blocked:
                    urlopen(request, timeout=5)
                self.assertEqual(blocked.exception.code, 409)
                self.assertEqual(json.loads(blocked.exception.read())["code"], "work_media_readonly")
            self.assertEqual(self.saved(work)["revision"], 1)
            self.assertEqual(self.store.state()["tasks"], [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
