"""The requested day must survive boundary handling and submission receipts."""

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from workbench.publication import LOCAL_TIMEZONE, publication_intent, resolve_platform_time, scheduling_window
from workbench.store import DomainError, Store


class PublicationWindowTests(unittest.TestCase):
    def test_midnight_boundary_disables_today_and_never_moves_requested_day(self):
        current = datetime(2026, 11, 6, 22, 30, 15, tzinfo=LOCAL_TIMEZONE)
        window = scheduling_window(current)
        self.assertEqual(window["min_date"], "2026-11-07")
        self.assertEqual(window["min_at"], "2026-11-07T00:31:00+08:00")
        self.assertEqual(window["max_at"], "2026-11-20T22:30:00+08:00")
        with self.assertRaisesRegex(ValueError, "2 小时至 14 天"):
            publication_intent({"mode": "platform_scheduled", "date": "2026-11-06"}, current=current)
        for day in ("2026-11-07", "2026-11-20"):
            chosen = datetime.fromisoformat(resolve_platform_time({"date": day}, current=current))
            self.assertEqual(chosen.date().isoformat(), day)
            self.assertLessEqual(window["min_at"], chosen.isoformat(timespec="seconds"))
            self.assertLessEqual(chosen.isoformat(timespec="seconds"), window["max_at"])
        with self.assertRaises(ValueError):
            publication_intent({"mode": "platform_scheduled", "date": "2026-11-21"}, current=current)

    def test_dates_are_strict_and_immediate_discards_stale_date(self):
        self.assertEqual(publication_intent({"mode": "immediate", "date": "2020-01-01"}), {"mode": "immediate"})
        for invalid in (None, [], {"mode": "later"}, {"mode": "platform_scheduled", "date": "20261107"}, {"mode": "platform_scheduled", "date": "2026-02-30"}):
            with self.assertRaises(ValueError):
                publication_intent(invalid)


class PublicationStoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.store = Store(Path(self.temp.name))
        self.account = self.store.add_account({"name": "日期验证账号"})
        self.store.register_assets([{"id": "a" * 32, "file": "a" * 32 + ".png", "name": "图.png", "mime": "image/png", "url": "/media/" + "a" * 32 + ".png"}])

    def tearDown(self):
        self.temp.cleanup()

    def work(self, **changes):
        return self.store.create_work({"title": "仅本地名称", "account_id": self.account, "asset_ids": ["a" * 32], **changes})

    def test_queue_snapshot_preserves_copy_and_platform_day_separate_from_local_time(self):
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).date().isoformat()
        work = self.work(body="发布正文", tags="#梦幻西游#游戏 ＃日常", publication={"mode": "platform_scheduled", "date": day})
        self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": "queue"})
        task = self.store.state()["tasks"][0]
        self.assertIsNone(task["planned_at"])
        self.assertEqual(task["snapshot"]["publication"]["date"], day)
        self.assertEqual(task["snapshot"]["tags"], ["梦幻西游", "游戏", "日常"])
        self.assertEqual(task["snapshot"]["platform_title"], task["snapshot"]["title"])
        self.assertIn("发布正文", task["snapshot"]["description_body"])
        self.assertEqual(task["snapshot"]["music_category"], "卡点")
        with self.assertRaisesRegex(DomainError, "锁定"):
            self.store.update_draft(work["id"], {"expected_revision": 1, "platform_title": "新标题"})

    def test_stale_saved_date_can_be_edited_but_cannot_be_queued(self):
        work = self.work()
        # Represents an intent that was valid before the computer was shut down.
        with self.store.write() as db:
            import json
            row = db.execute("SELECT content FROM drafts WHERE id=?", (work["id"],)).fetchone()
            content = json.loads(row[0])
            content["publication"] = {"mode": "platform_scheduled", "date": "2020-01-01"}
            db.execute("UPDATE drafts SET content=? WHERE id=?", (json.dumps(content), work["id"]))
        result = self.store.update_draft(work["id"], {"expected_revision": 1, "body": "可继续整理"})
        with self.assertRaisesRegex(DomainError, "2 小时至 14 天"):
            self.store.create_plan({"work_id": work["id"], "expected_revision": result["revision"], "idempotency_key": "stale"})
        self.assertEqual(self.store.state()["tasks"], [])
        for changes in ({"publication": {"mode": "platform_scheduled", "date": "2100-01-01"}}, {"title": "长" * 201}):
            with self.assertRaises(DomainError):
                self.store.update_draft(work["id"], {"expected_revision": result["revision"], **changes})

    def test_local_time_is_rejected_and_an_expired_platform_day_keeps_the_work_locked(self):
        current = datetime.now(LOCAL_TIMEZONE)
        work = self.work(publication={"mode": "platform_scheduled", "date": (current + timedelta(days=1)).date().isoformat()})
        too_late = (current + timedelta(days=7)).isoformat(timespec="seconds")
        with self.assertRaises(DomainError) as removed:
            self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": "bad-time", "planned_at": too_late})
        self.assertEqual(removed.exception.code, "local_schedule_removed")
        self.assertEqual(removed.exception.status, 410)
        self.assertEqual(self.store.state()["tasks"], [])
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": "valid"})
        with self.assertRaises(DomainError) as removed_action:
            self.store.task_action(plan["id"], "reschedule", {"expected_revision": 1, "planned_at": too_late})
        self.assertEqual(removed_action.exception.status, 410)
        with self.store.write() as db:
            import json
            snapshot = json.loads(db.execute("SELECT snapshot FROM tasks WHERE id=?", (plan["id"],)).fetchone()[0])
            snapshot["publication"]["date"] = "2020-01-01"
            db.execute("UPDATE tasks SET status='paused',snapshot=? WHERE id=?", (json.dumps(snapshot), plan["id"]))
        with self.assertRaises(DomainError):
            self.store.task_action(plan["id"], "resume", {"expected_revision": 1})
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='ready' WHERE id=?", (plan["id"],))
        state = self.store.state()
        self.assertEqual(state["tasks"][0]["status"], "expired")
        self.assertTrue(state["drafts"][0]["locked"])

    def test_batch_normalizes_raw_topic_chains_and_preserves_partial_results(self):
        good, locked = self.work(), self.work()
        self.store.create_plan({"work_id": locked["id"], "expected_revision": 1, "idempotency_key": "locked"})
        preview = self.store.batch_preview({"items": [{"id": item["id"], "expected_revision": 1} for item in (good, locked)], "operations": {"tags": {"mode": "append", "value": "#一#二 ＃三"}}})
        result = self.store.batch_apply({"preview_id": preview["preview_id"], "idempotency_key": "batch"})
        self.assertEqual((result["succeeded"], result["failed"]), (1, 1))
        saved = next(row for row in self.store.state()["drafts"] if row["id"] == good["id"])
        self.assertEqual(saved["tags"], ["一", "二", "三"])

    def test_accepted_submission_completes_without_link_or_screenshot_and_keeps_future_day(self):
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=3)).date().isoformat()
        work = self.work(publication={"mode": "platform_scheduled", "date": day})
        task = self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": "queue"})
        submitted = datetime.now(LOCAL_TIMEZONE).isoformat(timespec="seconds")
        result = self.store.save_receipt({"task_id": task["id"], "submitted_at": submitted, "status": "submitted", "requested_publish_date": "2099-01-01"})
        receipt = self.store.state()["receipts"][0]
        self.assertEqual(receipt["submitted_at"], submitted)
        self.assertEqual(receipt["published_at"], submitted)
        self.assertEqual(receipt["requested_publish_date"], day)
        self.assertEqual(receipt["url"], "")
        self.assertFalse(self.store.state()["drafts"][0]["locked"])
        with self.assertRaisesRegex(DomainError, "请求公开日期"):
            self.store.update_receipt(result["id"], {"expected_revision": 1, "platform_publish_at": submitted})

    def test_merging_requires_confirmed_copy_and_order_preserves_originals_and_is_idempotent(self):
        second_asset = {"id": "b" * 32, "file": "b" * 32 + ".png", "name": "二.png", "mime": "image/png", "url": "/media/" + "b" * 32 + ".png"}
        self.store.register_assets([second_asset])
        first = self.work(body="第一份文案", tags=["一"])
        second = self.work(body="第二份文案", tags=["二"], asset_ids=[second_asset["id"]])
        data = {"items": [{"id": item["id"], "expected_revision": 1} for item in (first, second)], "asset_ids": ["b" * 32, "a" * 32], "idempotency_key": "merge"}
        with self.assertRaisesRegex(DomainError, "文案不同"):
            self.store.merge_works(data)
        data["changes"] = {"title": "确认合并", "body": "第二份文案", "tags": "#二#游戏"}
        data["changes"]["publication"] = {"mode": "immediate"}
        merged = self.store.merge_works(data)
        self.assertEqual(self.store.merge_works(data), merged)
        works = self.store.state()["drafts"]
        self.assertEqual(len(works), 3)
        saved = next(row for row in works if row["id"] == merged["id"])
        self.assertEqual([asset["id"] for asset in saved["assets"]], ["b" * 32, "a" * 32])
        self.assertEqual(saved["tags"], ["二", "游戏"])
        self.assertEqual(saved["merge_sources"][0]["revision"], 1)
        self.assertEqual(saved["merge_sources"][0]["snapshot"]["body"], "第一份文案")
        self.assertEqual(next(row for row in works if row["id"] == first["id"])["body"], "第一份文案")
        self.store.create_plan({"work_id": first["id"], "expected_revision": 1, "idempotency_key": "lock"})
        with self.assertRaisesRegex(DomainError, "锁定"):
            self.store.merge_works({**data, "idempotency_key": "locked-merge"})
        self.assertEqual(len(self.store.state()["drafts"]), 3)

    def test_merge_requires_a_new_publication_choice_even_when_both_sources_match(self):
        tomorrow = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).date()
        original = {"mode": "platform_scheduled", "date": tomorrow.isoformat()}
        sources = [self.work(publication=original) for _ in range(2)]
        data = {"items": [{"id": work["id"], "expected_revision": 1} for work in sources],
                "idempotency_key": "fresh-merge-date"}
        for changes in ({}, {"publication": None}, {"publication": {"mode": "platform_scheduled"}},
                        {"publication": {"mode": "platform_scheduled", "date": "2001-01-01"}}):
            with self.subTest(changes=changes):
                with self.assertRaises(DomainError) as rejected:
                    self.store.merge_works({**data, "changes": changes})
                self.assertEqual(rejected.exception.field, "publication")
                self.assertEqual(len(self.store.state()["drafts"]), 2)
        for choice in ({"mode": "platform_scheduled", "date": (tomorrow + timedelta(days=1)).isoformat()},
                       {"mode": "immediate"}):
            request = {**data, "changes": {"publication": choice}, "idempotency_key": choice["mode"]}
            merged = self.store.merge_works(request)
            self.assertEqual(self.store.merge_works(request), merged)
            works = {row["id"]: row for row in self.store.state()["drafts"]}
            self.assertEqual(works[merged["id"]]["publication"], choice)
            self.assertTrue(all(works[work["id"]]["publication"] == original for work in sources))
            self.assertEqual(self.store.state()["tasks"], [])


if __name__ == "__main__":
    unittest.main()
