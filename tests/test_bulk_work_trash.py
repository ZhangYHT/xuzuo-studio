"""Recycle works or publication records in one durable command against generated data."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from server import WorkbenchServer
from test_receipt_work_history import NoCredentials
from workbench.errors import DomainError
from workbench.store import Store, now


def selection(ids, key=None):
    return {"operation_id": key or uuid4().hex, "items": [{"id": i, "expected_revision": 1} for i in ids]}


class BulkWorkTrashTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        fixture = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(fixture.cleanup)
        self.directory = Path(fixture.name)
        self.store = self.reopen()

    def reopen(self):
        return Store(self.directory, credentials=NoCredentials())

    def works(self, count):
        return self.store.add_drafts({"title": f"合成作品 {n}"} for n in range(count))

    def revisions(self):
        with self.store.connect() as db:
            return {r["id"]: (r["revision"], bool(r["trashed_at"])) for r in db.execute(
                "SELECT id,revision,trashed_at FROM drafts")}

    def post_trash(self):
        server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=NoCredentials(), start_workers=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(payload, expected_status, *, resource="works"):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("POST", f"/api/v3/{resource}/trash", json.dumps(payload).encode(),
                                   {"Content-Type": "application/json", "X-Workspace-Token": server.workspace_token})
                response = connection.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, expected_status, result)
                return result
            finally:
                connection.close()

        return post

    def test_http_partial_results_history_restore_and_durable_replay(self):
        account = self.store.add_account({"name": "合成账号"})
        asset = {"id": "a" * 32, "file": "a" * 32 + ".png", "mime": "image/png", "name": "合成图片.png"}
        self.store.register_assets([asset])
        asset_path = self.directory / "media" / asset["file"]
        asset_path.parent.mkdir(exist_ok=True)
        asset_path.write_bytes(b"generated media")
        works = [self.store.create_work({"title": title, "account_id": account, "asset_ids": [asset["id"]],
                                         "category_path": ["原分类"]})["id"] for title in ("历史", "已锁定", "已修改", "已回收")]
        history, locked, stale, recycled = works
        plans = [self.store.create_plan({"work_id": w, "expected_revision": 1, "idempotency_key": uuid4().hex})["id"]
                 for w in (history, locked)]
        receipt = self.store.save_receipt({"task_id": plans[0], "submitted_at": now()})
        self.store.update_draft(stale, {"expected_revision": 1, "title": "新标题"})
        self.store.recycle("works", recycled, {"expected_revision": 1})
        with self.store.connect() as db:
            folder = self.store.library.placements(db, [history])
            plan_row = dict(db.execute("SELECT * FROM tasks WHERE id=?", (plans[0],)).fetchone())
            receipt_row = dict(db.execute("SELECT * FROM receipts WHERE id=?", (receipt["id"],)).fetchone())

        post = self.post_trash()
        missing = uuid4().hex
        command = selection([locked, history, stale, recycled, missing])
        result = post(command, 200)
        rows = result["results"]
        self.assertTrue(result["ok"])
        self.assertEqual([row["id"] for row in rows], [locked, history, stale, recycled, missing])
        self.assertEqual([row.get("code") for row in rows], ["work_locked", None, "revision_conflict", "not_found", "not_found"])
        self.assertTrue(all(not row["ok"] and row["error"] for row in (rows[0], *rows[2:])))
        self.assertEqual(rows[1], {"id": history, "ok": True, "revision": 2})
        self.assertEqual(self.revisions(), {history: (2, True), locked: (1, False), stale: (2, False), recycled: (2, True)})
        self.assertEqual(post(command, 200), result)
        self.assertEqual(post(selection([locked], command["operation_id"]), 409)["code"], "idempotency_conflict")
        self.assertEqual(post({"items": command["items"]}, 422)["field"], "operation_id")

        self.store = self.reopen()
        self.store.recycle("works", history, {"expected_revision": 2}, restore=True)
        self.assertEqual(self.store.trash_works(command), {"results": rows})
        self.assertEqual(self.revisions()[history], (3, False))
        self.assertEqual(asset_path.read_bytes(), b"generated media")
        with self.store.connect() as db:
            self.assertEqual(self.store.library.placements(db, [history]), folder)
            self.assertEqual(dict(db.execute("SELECT * FROM tasks WHERE id=?", (plans[0],)).fetchone()), plan_row)
            self.assertEqual(dict(db.execute("SELECT * FROM receipts WHERE id=?", (receipt["id"],)).fetchone()), receipt_row)
            self.assertTrue(db.execute("SELECT 1 FROM media_references WHERE source='drafts' AND source_id=? AND file=?",
                                       (history, asset["file"])).fetchone())

    def test_http_receipt_trash_keeps_history_and_replays_mixed_results(self):
        account = self.store.add_account({"name": "生成账号", "handle": "fixture_receipt_trash"})
        asset = {"id": "a" * 32, "file": "a" * 32 + ".png", "mime": "image/png", "name": "合成图片.png"}
        self.store.register_assets([asset])
        works = [self.store.create_work({"title": title, "account_id": account, "asset_ids": [asset["id"]]})["id"]
                 for title in ("截图中", "准备回收", "回执已改")]
        plans = [self.store.create_plan({"work_id": work, "expected_revision": 1, "idempotency_key": uuid4().hex})["id"]
                 for work in works]
        active, archived, stale = [self.store.save_receipt({"task_id": plan, "submitted_at": now(),
                 "url": "https://www.douyin.com/note/7000000000000000000" if index == 0 else ""})["id"]
                 for index, plan in enumerate(plans)]
        self.store.captures.schedule(active)
        job = self.store.captures.claim()
        self.assertEqual(job["receipt_id"], active)
        self.store.update_receipt(stale, {"expected_revision": 1, "note": "新的备注"})
        with self.store.connect() as db:
            original_plan = dict(db.execute("SELECT * FROM tasks WHERE id=?", (plans[1],)).fetchone())
            original_event = dict(db.execute("SELECT * FROM collection_outbox WHERE receipt_id=?", (archived,)).fetchone())

        post = self.post_trash()
        command = selection([active, archived, stale])
        result = post(command, 200, resource="receipts")
        self.assertEqual([row["id"] for row in result["results"]], [active, archived, stale])
        self.assertEqual([row.get("code") for row in result["results"]], ["capture_running", None, "revision_conflict"])
        self.assertEqual(result["results"][1], {"id": archived, "ok": True, "revision": 2})
        self.assertEqual(post(command, 409)["code"], "idempotency_conflict")
        self.assertEqual(post(selection([active, active]), 422, resource="receipts")["field"], "items")
        self.assertEqual(post(selection([stale], command["operation_id"]), 409, resource="receipts")["code"], "idempotency_conflict")
        with self.store.connect() as db:
            self.assertEqual(dict(db.execute("SELECT * FROM tasks WHERE id=?", (plans[1],)).fetchone()), original_plan)
            self.assertEqual(dict(db.execute("SELECT * FROM collection_outbox WHERE receipt_id=?", (archived,)).fetchone()), original_event)
            self.assertEqual({r["id"]: (r["revision"], bool(r["trashed_at"])) for r in db.execute("SELECT id,revision,trashed_at FROM receipts")},
                             {active: (1, False), archived: (2, True), stale: (2, False)})

        self.store.captures.fail(job, "生成的截图处理完毕", terminal=True)
        reopened = self.reopen()
        reopened.recycle("receipts", archived, {"expected_revision": 2}, restore=True)
        self.assertEqual(reopened.trash_receipts(command), {"results": result["results"]})
        self.assertEqual(reopened.receipt_by_task(plans[1])["revision"], 3)
        self.assertEqual(reopened.receipt_by_task(plans[2])["content"]["note"], "新的备注")

    def test_selection_validated_before_any_write_and_limit_is_inclusive(self):
        ids = self.works(500)
        command = selection(ids)
        first = command["items"][0]
        for bad in ([], [first, first], [first, None], [first, {"id": ids[1]}],
                    [first, {"id": ids[1], "expected_revision": True}], [first, {"id": [], "expected_revision": 1}],
                    [*command["items"], {"id": uuid4().hex, "expected_revision": 1}]):
            with self.subTest(length=len(bad)), self.assertRaises(DomainError) as exc:
                self.store.trash_works({**command, "items": bad})
            self.assertEqual(exc.exception.field, "items")
        self.assertTrue(all(row == (1, False) for row in self.revisions().values()))
        with patch.object(self.store, "_trash_blockers", wraps=self.store._trash_blockers) as blockers:
            result = self.store.trash_works(command)
        blockers.assert_called_once()
        self.assertEqual(result["results"], [{"id": i, "ok": True, "revision": 2} for i in ids])

    def test_concurrent_retries_are_applied_only_once(self):
        ids = self.works(3)
        command = selection(ids)
        clients = [self.store, self.reopen()]
        ready = threading.Barrier(len(clients))

        def send(client):
            ready.wait(timeout=5)
            return client.trash_works(command)

        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            first, second = pool.map(send, clients)
        self.assertEqual(first, second)
        self.assertTrue(all(row["ok"] for row in first["results"]))
        self.assertTrue(all(row == (2, True) for row in self.revisions().values()))

    def test_partial_row_failure_and_unexpected_fault_rollback(self):
        ids = self.works(3)
        command = selection(ids)
        original = self.store._recycle

        def inject(exception):
            def recycle(db, table, row, restore, **kwargs):
                result = original(db, table, row, restore, **kwargs)
                if row["id"] == ids[1]:
                    raise exception
                return result
            return recycle

        with patch.object(self.store, "_recycle", inject(RuntimeError("fixture failure"))), self.assertRaises(RuntimeError):
            self.store.trash_works(command)
        self.assertTrue(all(row == (1, False) for row in self.revisions().values()))
        with patch.object(self.store, "_recycle", inject(DomainError("模拟锁定", "work_locked", 409))):
            result = self.store.trash_works(command)
        self.assertEqual([row["ok"] for row in result["results"]], [True, False, True])
        self.assertEqual(self.revisions(), {ids[0]: (2, True), ids[1]: (1, False), ids[2]: (2, True)})
        self.assertEqual(self.store.trash_works(command), result)
