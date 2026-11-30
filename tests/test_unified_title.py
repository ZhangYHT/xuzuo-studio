"""The title edited in the library is the title approved for a new submission."""

from pathlib import Path
import tempfile
import unittest

from workbench.errors import DomainError
from workbench.store import Store


class UnifiedTitleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root)
        self.account = self.store.add_account({"name": "测试账号"})
        self.asset = "d" * 32
        self.store.register_assets([{"id": self.asset, "mime": "image/png", "name": "图.png",
                                     "file": self.asset + ".png", "url": "/media/" + self.asset + ".png"}])

    def work(self, title, **values):
        return self.store.create_work({"title": title, "asset_ids": [self.asset],
                                       "account_id": self.account, **values})

    def test_alias_update_is_one_title_and_conflict_does_not_write(self):
        item = self.work("新标题", platform_title="")
        self.store.update_draft(item["id"], {"expected_revision": 1, "platform_title": "改过的标题"})
        with self.assertRaises(DomainError) as error:
            self.store.update_draft(item["id"], {"expected_revision": 2, "title": "甲", "platform_title": "乙"})
        self.assertEqual(error.exception.field, "title")
        self.store.create_plan({"work_id": item["id"], "expected_revision": 2, "idempotency_key": "good-title"})
        state = self.store.state()
        self.assertNotIn("platform_title", state["drafts"][0])
        self.assertEqual(state["drafts"][0]["title"], "改过的标题")
        self.assertEqual(state["tasks"][0]["snapshot"]["platform_title"], "改过的标题")
        self.assertEqual(state["tasks"][0]["snapshot"]["description_body"], "")

    def test_legacy_titles_do_not_rewrite_submitted_or_approved_history(self):
        first, second = self.work("旧管理名"), self.work("未填短标题的旧稿")
        plan = self.store.create_plan({"work_id": first["id"], "expected_revision": 1, "idempotency_key": "old"})
        self.store.save_receipt({"task_id": plan["id"], "status": "submitted", "submitted_at": "2026-11-12T09:30:00+08:00"})
        waiting = self.store.create_plan({"work_id": second["id"], "expected_revision": 1, "idempotency_key": "waiting"})
        with self.store.write() as db:
            db.execute("PRAGMA user_version=5")
            for draft, task, old in ((first, plan, "当时的发布标题"), (second, waiting, "")):
                db.execute("UPDATE drafts SET content=json_set(content,'$.platform_title',?) WHERE id=?", (old, draft["id"]))
                db.execute("UPDATE tasks SET snapshot=json_set(json_remove(snapshot,'$.description_body'),'$.platform_title',?) WHERE id=?", (old, task["id"]))
                db.execute("UPDATE receipts SET content=json_set(json_remove(content,'$.snapshot.description_body'),'$.snapshot.platform_title',?) WHERE task_id=?", (old, task["id"]))
            before = dict(db.execute("SELECT id,snapshot FROM tasks"))
            receipt = db.execute("SELECT content FROM receipts").fetchone()[0]
        for _ in range(2):
            self.store = Store(self.root)
            with self.store.connect() as db:
                self.assertEqual(dict(db.execute("SELECT id,snapshot FROM tasks")), before)
                self.assertEqual(db.execute("SELECT content FROM receipts").fetchone()[0], receipt)
            drafts = {w["id"]: w for w in self.store.state()["drafts"]}
            self.assertEqual((drafts[first["id"]]["title"], drafts[first["id"]]["previous_local_title"],
                              drafts[first["id"]]["revision"]), ("当时的发布标题", "旧管理名", 2))
            self.assertEqual((drafts[second["id"]]["title"], drafts[second["id"]]["body"], drafts[second["id"]]["revision"]),
                             ("", "未填短标题的旧稿", 1))

    def test_legacy_unapplied_preview_cannot_change_what_will_be_published(self):
        work = self.work("旧标题")
        preview = self.store.batch_preview({"items": [{"id": work["id"], "expected_revision": 1,
                                                       "changes": {"title": "旧版预览的管理名"}}]})
        with self.store.write() as db:
            db.execute("PRAGMA user_version=5")
        self.store = Store(self.root)
        result = self.store.batch_apply({"preview_id": preview["preview_id"], "idempotency_key": "original"})
        self.assertEqual(result["items"][0]["code"], "preview_obsolete")
        draft = self.store.state()["drafts"][0]
        self.assertEqual((draft["title"], draft["body"]), ("", "旧标题"))

    def test_multiline_text_reaches_the_description_without_touching_the_short_title(self):
        work = self.work("", body="上行\n下行")
        self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": "multiline"})
        state = self.store.state()
        self.assertEqual(state["drafts"][0]["title"], "")
        self.assertEqual(state["tasks"][0]["snapshot"]["description_body"], "上行\n下行")
        self.assertEqual(state["tasks"][0]["snapshot"]["platform_title"], "")

    def test_repeated_or_long_filename_copy_needs_no_short_title(self):
        text = "一张图讲清新手如何判断装备应该保留还是分解"
        for title in ("", text):
            work = self.work(title, body=text, tags=["攻略"])
            self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": work["id"]})
            snapshot = next(task["snapshot"] for task in self.store.state()["tasks"] if task["draft_id"] == work["id"])
            self.assertEqual((snapshot["platform_title"], snapshot["description_body"], snapshot["tags"]), ("", text, ["攻略"]))

    def test_distinct_manually_entered_fields_are_frozen_separately(self):
        work = self.work("装备攻略", body="这张图讲了三种搭配。")
        self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": "manual-fields"})
        snapshot = self.store.state()["tasks"][0]["snapshot"]
        self.assertEqual((snapshot["platform_title"], snapshot["description_body"]), ("装备攻略", "这张图讲了三种搭配。"))

