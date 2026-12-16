"""Publication arrangement reads work content and preserves saved historical requests."""

from copy import deepcopy
import json
import unittest
from uuid import uuid4

import test_explorer_adversary as fixtures
import test_plan_batch_controls as http_fixtures
from workbench import native_arrangements
from workbench.errors import DomainError
from workbench.store import Store, encode, now


class PublicationResponsibilityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ExplorerAdversaryTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store = self.fixture.store

    def task(self, identifier):
        return next(task for task in self.store.state()["tasks"] if task["id"] == identifier)

    def remember_legacy(self, operation, payload, result, task_id):
        snapshot = deepcopy(self.task(task_id)["snapshot"])
        snapshot.update(title="旧版本单次名称", body="旧版本单次正文", tags=["旧话题"], platform_title="旧标题",
                        music_name="旧版本单次音乐", music_category="推荐", publication={"mode": "immediate"})
        with self.store.write() as db:
            db.execute("UPDATE tasks SET snapshot=? WHERE id=?", (encode(snapshot), task_id))
            self.store._request(db, payload["idempotency_key"], {"operation": operation, **payload},
                                lambda: deepcopy(result))
        self.store = Store(self.fixture.directory, credentials=fixtures.NoCredentials())
        with self.store.connect() as db:
            raw_snapshot = db.execute("SELECT snapshot FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        self.assertEqual(raw_snapshot, encode(snapshot))
        return {field: value for field, value in snapshot.items() if field != "music_name"}

    def test_legacy_pending_song_expires_at_execution_and_completed_receipt_keeps_actual_track(self):
        work = self.fixture.work(account_id=self.fixture.accounts[0])
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": uuid4().hex})
        with self.store.write() as db:
            for table, field, identifier in (("drafts", "content", work["id"]), ("tasks", "snapshot", plan["id"])):
                db.execute(f"UPDATE {table} SET {field}=json_set({field},'$.music_name','旧指定曲','$.music_category',' 推荐 ') WHERE id=?",
                           (identifier,))
        self.assertNotIn("music_name", self.fixture.draft(work["id"]))
        self.assertEqual(self.task(plan["id"])["snapshot"]["music_category"], "推荐")
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        claim = self.store.claim_execution()
        self.assertNotIn("music_name", claim["snapshot"])
        self.assertEqual(claim["snapshot"]["music_category"], "推荐")
        self.store.advance_execution(plan["id"], claim["attempt_id"], "submitting")
        self.assertNotIn("music_name", self.task(plan["id"])["snapshot"])
        music = {"name": "本次实际选中", "category": "推荐"}
        self.store.complete_execution(plan["id"], claim["attempt_id"], {
            "evidence": {"kind": "success_toast", "text": "发布成功"}, "selected_music": music})
        receipt, = self.store.state()["receipts"]
        self.assertEqual(receipt["actual_music"], music)
        self.assertNotIn("music_name", receipt["snapshot"])
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=json_set(content,'$.snapshot.music_name','历史指定曲') WHERE id=?", (receipt["id"],))
        restarted = Store(self.fixture.directory, credentials=fixtures.NoCredentials())
        history, = restarted.state()["receipts"]
        self.assertEqual(history["snapshot"]["music_name"], "历史指定曲")
        self.assertEqual(history["actual_music"], music)

    def test_manual_receipt_uses_category_only_unless_the_legacy_plan_already_attempted_submission(self):
        for attempted in (False, True):
            with self.subTest(attempted=attempted):
                work = self.fixture.work(account_id=self.fixture.accounts[0])
                plan = self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": uuid4().hex})
                if attempted:
                    self.store.start_plan(plan["id"], {"expected_revision": 1})
                    claim = self.store.claim_execution()
                    self.store.advance_execution(plan["id"], claim["attempt_id"], "submitting")
                with self.store.write() as db:
                    db.execute("UPDATE tasks SET snapshot=json_set(snapshot,'$.music_name','旧指定曲') WHERE id=?", (plan["id"],))
                receipt = self.store.save_receipt({"task_id": plan["id"], "submitted_at": now()})
                saved = next(item for item in self.store.state()["receipts"] if item["id"] == receipt["id"])
                self.assertEqual(saved["snapshot"], self.task(plan["id"])["snapshot"])
                self.assertEqual(saved["snapshot"].get("music_name"), "旧指定曲" if attempted else None)

    def test_merged_work_inherits_the_shared_music_category_and_requires_a_choice_on_conflict(self):
        first, second = self.fixture.work(), self.fixture.work()
        def set_category(work, category):
            return self.store.update_draft(work["id"], {"music_category": category, "expected_revision": work["revision"]})
        def merge(category=None):
            changes = {"publication": {"mode": "immediate"}}
            if category is not None:
                changes["music_category"] = category
            return self.store.merge_works({"items": [{"id": work["id"], "expected_revision": work["revision"]}
                                                    for work in (first, second)], "changes": changes, "idempotency_key": uuid4().hex})
        first = set_category(first, "推荐")
        for choice in (None, "  "):
            with self.assertRaises(DomainError) as caught:
                merge(choice)
            self.assertEqual(caught.exception.field, "music_category")
        self.assertEqual(self.fixture.draft(merge("卡点")["id"])["music_category"], "卡点")
        second = set_category(second, " 推荐 ")
        self.assertEqual(self.fixture.draft(merge()["id"])["music_category"], "推荐")
        self.assertEqual(self.fixture.draft(merge("卡点")["id"])["music_category"], "推荐")

    def test_single_plan_rejects_work_edits_with_or_without_explicit_account(self):
        account = self.fixture.accounts[0]
        work = self.fixture.work(account_id=account)
        title = self.fixture.draft(work["id"])["title"]
        for explicit_account in (False, True):
            for field, value in (("title", title), ("platform_title", ""), ("body", "改后正文"), ("tags", []),
                                 ("music_name", ""), ("music_category", "卡点"),
                                 ("publication", {"mode": "immediate"})):
                with self.subTest(explicit_account=explicit_account, field=field):
                    payload = {"work_id": work["id"], "expected_revision": work["revision"],
                               "idempotency_key": uuid4().hex, "overrides": {field: value}}
                    if explicit_account:
                        payload["account_id"] = account
                    with self.assertRaises(DomainError) as error:
                        self.store.create_plan(payload)
                    self.assertEqual((error.exception.code, error.exception.status), ("work_content_readonly", 409))
        self.assertEqual(self.store.state()["tasks"], [])
        self.assertEqual(self.fixture.draft(work["id"])["body"], "源正文")

    def test_empty_override_containers_keep_the_legacy_request_shape_compatible(self):
        work = self.fixture.work()
        for account, overrides in zip(self.fixture.accounts[:2], (None, {})):
            plan = self.store.create_plan({"work_id": work["id"], "account_id": account,
                "expected_revision": work["revision"], "overrides": overrides, "idempotency_key": uuid4().hex})
            self.assertEqual(self.task(plan["id"])["snapshot"]["body"], "源正文")
        self.assertEqual(len(self.store.state()["tasks"]), 2)

    def test_batch_reports_content_edit_per_target_and_keeps_clean_targets(self):
        work = self.fixture.work()
        first, second = self.fixture.accounts[:2]
        result = self.store.create_batch({"targets": [
            self.fixture.target(work, first, overrides={"body": "应在作品库编辑"}),
            self.fixture.target(work, second)], "start": False, "idempotency_key": uuid4().hex})
        self.assertEqual((result["succeeded"], result["failed"]), (1, 1))
        self.assertEqual(result["items"][0]["code"], "work_content_readonly")
        task = self.task(result["items"][1]["task_id"])
        self.assertEqual((task["account_id"], task["snapshot"]["body"]), (second, "源正文"))
        self.assertFalse(task["execution_authorized"])
        self.assertEqual(self.fixture.draft(work["id"])["body"], "源正文")

    def test_saved_legacy_single_request_replays_after_restart(self):
        work = self.fixture.work(account_id=self.fixture.accounts[0])
        result = self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                         "idempotency_key": uuid4().hex})
        payload = {"work_id": work["id"], "account_id": self.fixture.accounts[0],
                   "expected_revision": work["revision"], "overrides": {"body": "旧版本单次正文", "music_name": "旧版本单次音乐",
                                 "publication": {"mode": "immediate"}},
                   "idempotency_key": "generated-legacy-single-content"}
        snapshot = self.remember_legacy("create_plan", payload, result, result["id"])
        self.assertEqual(self.store.create_plan(payload), result)
        self.assertEqual(self.task(result["id"])["snapshot"], snapshot)
        self.assertEqual(len(self.store.state()["tasks"]), 1)
        with self.assertRaises(DomainError) as error:
            self.store.create_plan({**payload, "idempotency_key": uuid4().hex})
        self.assertEqual(error.exception.code, "work_content_readonly")

    def test_saved_legacy_partial_batch_replays_without_repeating_failed_targets(self):
        work = self.fixture.work()
        first = self.fixture.target(work, self.fixture.accounts[0])
        second = self.fixture.target(work, self.fixture.accounts[1], expected_revision=99)
        result = self.store.create_batch({"targets": [first, second], "start": False,
                                          "idempotency_key": uuid4().hex})
        self.assertEqual((result["succeeded"], result["failed"]), (1, 1))
        payload = {"targets": [{**first, "overrides": {"body": "旧版本单次正文", "music_name": "旧版本单次音乐",
                                                   "publication": {"mode": "immediate"}}}, second],
                   "start": False, "idempotency_key": "generated-legacy-partial-content"}
        snapshot = self.remember_legacy("create_target_batch", payload, result, result["items"][0]["task_id"])
        self.assertEqual(self.store.create_batch(payload), result)
        self.assertEqual(len(self.store.state()["tasks"]), 1)
        self.assertEqual(self.task(result["items"][0]["task_id"])["snapshot"], snapshot)
        rejected = self.store.create_batch({**payload, "idempotency_key": uuid4().hex})
        self.assertEqual((rejected["succeeded"], rejected["failed"]), (0, 2))
        self.assertEqual(rejected["items"][0]["code"], "work_content_readonly")
        self.assertEqual(len(self.store.state()["tasks"]), 1)

    def test_target_overrides_shape_only_the_snapshot_copy(self):
        work = self.fixture.work(title="源名称")
        account = self.fixture.accounts[0]
        tags = ["甲", "乙", "丙", "丁", "戊", "己"]
        result = self.store.create_batch({
            "targets": [{**self.fixture.target(work, account), "overrides": {"title": " 本次名称 ", "tags": tags}}],
            "start": False, "idempotency_key": uuid4().hex}, strict_targets=True)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 0))
        snapshot = self.task(result["items"][0]["task_id"])["snapshot"]
        self.assertEqual((snapshot["title"], snapshot["platform_title"]), ("本次名称", "本次名称"))
        self.assertEqual(snapshot["tags"], tags)
        draft = self.fixture.draft(work["id"])
        self.assertEqual((draft["title"], draft["tags"]), ("源名称", ["源话题"]))

    def test_target_overrides_reject_only_the_invalid_target(self):
        work = self.fixture.work()
        first, second = self.fixture.accounts[:2]
        base = self.fixture.target(work, first)
        invalid = [
            {"title": "名" * 201},
            {"tags": [f"标签{index}" for index in range(31)]},
            {"tags": ["长" * 51]},
            {"tags": "不是列表"},
            {"title": 1},
            {"body": "无权修改正文"},
        ]
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                clean = self.fixture.work()
                result = self.store.create_batch({
                    "targets": [{**base, "overrides": overrides}, self.fixture.target(clean, second)],
                    "start": False, "idempotency_key": uuid4().hex}, strict_targets=True)
                self.assertEqual((result["succeeded"], result["failed"]), (1, 1))
                self.assertEqual(result["items"][0]["code"], "invalid")
                self.assertEqual(self.fixture.draft(work["id"])["tags"], ["源话题"])

    def test_native_arrangement_keeps_overrides_for_replay_and_rejects_changed_ones(self):
        work = self.fixture.work()
        target = {**self.fixture.target(work, self.fixture.accounts[0]),
                  "overrides": {"title": "确认名称", "tags": ["甲", "乙", "丙", "丁", "戊", "己"]}}
        operation = uuid4().hex
        with self.store.write() as db:
            native_arrangements.remember(db, {"operation_id": operation, "targets": [target]})
        with self.store.connect() as db:
            self.assertEqual(native_arrangements.pending(db)["arrangement"]["targets"], [target])
        result = self.store.create_batch({"targets": [target], "operation_id": operation, "expected_targets": 1,
                                          "chunk_offset": 0, "start": True, "idempotency_key": uuid4().hex},
                                         strict_targets=True)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 0))
        self.assertEqual(self.task(result["items"][0]["task_id"])["snapshot"]["tags"],
                         ["甲", "乙", "丙", "丁", "戊", "己"])
        with self.assertRaises(DomainError) as conflict:
            self.store.create_batch({"targets": [{**target, "overrides": {"title": "确认名称"}}],
                                     "operation_id": operation, "expected_targets": 1, "chunk_offset": 0,
                                     "start": True, "idempotency_key": uuid4().hex}, strict_targets=True)
        self.assertEqual(conflict.exception.code, "batch_scope_conflict")

    def test_native_arrangement_without_overrides_stays_compatible(self):
        target = self.fixture.target(self.fixture.work(), self.fixture.accounts[1])
        operation = uuid4().hex
        with self.store.write() as db:
            native_arrangements.remember(db, {"operation_id": operation, "targets": [target]})
        with self.store.connect() as db:
            stored = json.loads(db.execute("SELECT targets FROM native_arrangements WHERE id=?",
                                           (operation,)).fetchone()[0])
        self.assertEqual(stored, [target])

    def test_native_arrangement_rejects_unbounded_or_unknown_overrides(self):
        target = self.fixture.target(self.fixture.work(), self.fixture.accounts[0])
        for overrides in ({"body": "正文"}, {"title": "名" * 201}, {"tags": ["长" * 51]},
                          {"tags": [f"标签{index}" for index in range(31)]}, {"tags": "文本"}):
            with self.subTest(overrides=overrides), self.assertRaises(DomainError):
                with self.store.write() as db:
                    native_arrangements.remember(db, {"operation_id": uuid4().hex,
                                                      "targets": [{**target, "overrides": overrides}]})


class PublicationResponsibilityHttpTests(unittest.TestCase):
    def setUp(self):
        self.fixture = http_fixtures.PlanBatchControlsTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.work = self.fixture.request("/api/v2/works", {
            "title": "生成HTTP稿件", "body": "已保存正文", "tags": ["已保存话题"],
            "kind": "image", "account_id": self.fixture.account,
            "asset_ids": [self.fixture.asset["id"]]})

    def test_single_http_plan_returns_content_readonly_without_creating_a_plan(self):
        result = self.fixture.request("/api/v2/publication-plans", {
            "work_id": self.work["id"], "expected_revision": self.work["revision"],
            "overrides": {"body": "无权从安排窗口改写"}, "idempotency_key": uuid4().hex}, expected=409)
        self.assertEqual(result["code"], "work_content_readonly")
        self.assertEqual(self.fixture.store.state()["tasks"], [])

    def test_http_batch_reports_the_failed_edit_and_queues_only_the_clean_target(self):
        other = self.fixture.store.add_account({"name": "生成HTTP另一账号"})
        base = {"work_id": self.work["id"], "expected_revision": self.work["revision"]}
        result = self.fixture.request("/api/v2/publication-batches", {
            "targets": [{**base, "account_id": self.fixture.account, "overrides": {"title": "无权改名"}},
                        {**base, "account_id": other}],
            "start": False, "idempotency_key": uuid4().hex})
        self.assertEqual((result["succeeded"], result["failed"]), (1, 1))
        self.assertEqual(result["items"][0]["code"], "work_content_readonly")
        tasks = self.fixture.store.state()["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual((tasks[0]["account_id"], tasks[0]["snapshot"]["body"]), (other, "已保存正文"))

    def test_http_strict_batch_accepts_more_than_five_tags_as_one_override(self):
        tags = ["甲", "乙", "丙", "丁", "戊", "己"]
        result = self.fixture.request("/api/v3/publication-batches", {
            "targets": [{"work_id": self.work["id"], "account_id": self.fixture.account,
                         "expected_revision": self.work["revision"],
                         "overrides": {"title": "窗口内改名", "tags": tags}}],
            "start": False, "idempotency_key": uuid4().hex})
        self.assertEqual((result["succeeded"], result["failed"]), (1, 0))
        task = self.fixture.store.state("tasks", result["items"][0]["task_id"])["tasks"][0]
        self.assertEqual((task["snapshot"]["title"], task["snapshot"]["tags"]), ("窗口内改名", tags))
        work = self.fixture.store.state("drafts", self.work["id"])["drafts"][0]
        self.assertEqual((work["title"], work["tags"]), ("生成HTTP稿件", ["已保存话题"]))


if __name__ == "__main__":
    unittest.main()
