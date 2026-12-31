from contextlib import closing
from datetime import datetime, timedelta
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from uuid import uuid4
from urllib.parse import urlencode
from zipfile import ZipFile

from server import WorkbenchServer
from workbench import native_arrangements
from workbench.errors import DomainError
from workbench.publication import LOCAL_TIMEZONE
from workbench.store import Store


class PublicationQueueTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="publication-queue-", dir=root)
        self.addCleanup(temporary.cleanup)
        self.server = WorkbenchServer(("127.0.0.1", 0), Path(temporary.name),
                                      publisher_factory=lambda plan: None, start_workers=False, native_host=True)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.store = self.server.store
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.account = self.account_for("queue_fixture")
        self.asset = "a" * 32
        self.store.register_assets([{"id": self.asset, "file": self.asset + ".png", "name": "测试图.png",
                                     "mime": "image/png", "url": "/media/" + self.asset + ".png"}])

    def account_for(self, handle):
        account = self.store.add_account({"name": handle})
        self.store.integration.bind_account(account, {"expected_revision": 1, "handle": handle})
        return account

    def work(self, name, account=None):
        return self.store.create_work({"title": name, "account_id": account or self.account, "asset_ids": [self.asset]})

    def plan(self, name, account=None):
        work = self.work(name, account)
        return self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                       "idempotency_key": uuid4().hex})["id"]

    def test_legacy_default_account_only_locks_the_same_publication_pair(self):
        other = self.account_for("queue_fixture_other_target")
        for batch in (False, True):
            with self.subTest(batch=batch):
                work = self.work(f"默认账号稿件 {batch}")
                source = {"work_id": work["id"], "expected_revision": work["revision"]}
                self.post("/api/v2/publication-plans", {**source, "account_id": other,
                          "idempotency_key": uuid4().hex})
                with self.assertRaises(DomainError) as edited:
                    self.store.update_draft(work["id"], {"expected_revision": work["revision"], "body": "改文案"})
                self.assertEqual(edited.exception.code, "work_locked")

                if batch:
                    result = self.post("/api/v2/publication-batches", {
                        "items": [{"id": work["id"], "expected_revision": work["revision"]}],
                        "start": False, "idempotency_key": uuid4().hex})
                    self.assertEqual(result["succeeded"], 1)
                    task_id = result["items"][0]["task_id"]
                else:
                    task_id = self.post("/api/v2/publication-plans",
                                        {**source, "idempotency_key": uuid4().hex})["id"]
                self.assertEqual(self.store.state("tasks", task_id)["tasks"][0]["account_id"], self.account)

                duplicate = self.post("/api/v2/publication-plans", {**source, "idempotency_key": uuid4().hex},
                                      expected=409)
                self.assertEqual(duplicate["code"], "work_locked")

    def test_confirmed_negative_can_requeue_exact_snapshot_without_authorizing_or_replaying(self):
        original = self.plan("核对后重试")
        attempt = self.claim(original)
        self.store.advance_execution(original, attempt, "submitting")
        self.store.fail_execution(original, attempt, "结果待核对", uncertain=True)
        row = self.get_queue()["items"][0]
        url = f"/api/v2/publication-plans/{original}"
        self.post(url + "/requeue-unsent", {"expected_revision": row["control_revision"]}, expected=409)
        self.post(url + "/resolve-not-submitted", {"expected_revision": row["control_revision"],
                                                   "note": "核对平台列表", "confirmed": True})
        row = self.get_queue()["items"][0]
        self.assertIn("requeue-unsent", row["allowed_actions"])
        self.assertEqual(row["error_code"], "verified_not_submitted")
        self.assertIsNone(row["phase"])
        payload = {"expected_revision": row["control_revision"], "idempotency_key": uuid4().hex}
        replacement = self.post(url + "/requeue-unsent", payload)["id"]
        self.assertEqual(self.post(url + "/requeue-unsent", payload)["id"], replacement)
        self.post(url + "/requeue-unsent", {**payload, "idempotency_key": uuid4().hex}, expected=409)
        rows = self.get_queue()["items"]
        self.assertEqual([(r["id"], r["state"]) for r in rows], [(replacement, "awaiting_start")])
        self.assertIn("start", rows[0]["allowed_actions"])
        self.assertIsNone(self.store.claim_execution())
        with self.store.connect() as db:
            snapshots = db.execute("SELECT snapshot FROM tasks WHERE id IN (?,?)", (original, replacement)).fetchall()
            self.assertEqual(snapshots[0][0], snapshots[1][0])
            self.assertIsNotNone(db.execute("SELECT submit_intent_at FROM execution_attempts WHERE id=?", (attempt,)).fetchone()[0])
        self.assertNotEqual(self.claim(replacement), attempt)

    def claim(self, task_id):
        self.store.start_plan(task_id, {"expected_revision": 1})
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["id"], task_id)
        return attempt["attempt_id"]

    def get_queue(self, query="", expected=200):
        return self.get("/api/v4/publication-queue" + query, expected)

    def test_selected_id_filter_reconciles_only_live_entries_at_current_revision(self):
        kept = self.plan("仍在队列")
        removed = self.plan("已移出队列")
        self.plan("未勾选")
        self.store.cancel_task(kept, {"expected_revision": 1})
        self.store.remove_queue_entries({"items": [{"id": removed, "expected_revision": 1}], "idempotency_key": uuid4().hex})
        query = "?" + urlencode({"selected_id": [kept, removed]}, doseq=True)
        items = self.get_queue(query)["items"]
        self.assertEqual([(item["id"], item["state"], item["control_revision"]) for item in items], [(kept, "cancelled", 2)])
        self.assertNotIn("start", items[0]["allowed_actions"])
        self.get_queue("?" + urlencode({"selected_id": [kept] * 41}, doseq=True), expected=422)

    def test_queue_exposes_only_the_active_serial_claim_interval(self):
        current = datetime(2026, 11, 25, 13, 50, 11, tzinfo=LOCAL_TIMEZONE)
        self.store.clock = lambda: current
        submitted = self.plan("上一条已由平台接收")
        attempt = self.claim(submitted)
        self.store.configure_execution({"post_delay_min_seconds": 30, "post_delay_max_seconds": 30})
        self.store.advance_execution(submitted, attempt, "submitting")
        self.store.complete_execution(submitted, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        next_task = self.plan("等待下一次接领")
        self.store.start_plan(next_task, {"expected_revision": 1})

        cutoff = self.get_queue()["next_claim_at"]
        self.assertEqual(datetime.fromisoformat(cutoff), current + timedelta(seconds=30))
        self.assertIsNone(self.get_queue("?section=completed")["next_claim_at"])
        self.assertIsNone(self.store.claim_execution())
        current += timedelta(seconds=30)
        self.assertIsNone(self.get_queue()["next_claim_at"])
        self.assertEqual(self.store.claim_execution()["id"], next_task)

    def test_queue_reports_editor_cleanup_only_when_it_blocks_ready_work(self):
        submitted = self.plan("需确认旧编辑页的稿件")
        self.store.start_plan(submitted, {"expected_revision": 1})
        attempt = self.store.claim_execution()
        self.assertEqual(attempt["id"], submitted)
        attempt_id, checkpoint = attempt["attempt_id"], attempt["checkpoint"]
        checkpoint_id = checkpoint["id"]
        page = {**checkpoint["page"], "target_id": "fixture-editor-cleanup"}
        self.store.checkpoint_update(checkpoint_id, checkpoint["lease_id"], "editor_attached", {"page": page})
        self.store.checkpoint_update(checkpoint_id, checkpoint["lease_id"], "upload_complete", {
            "media_evidence": {"kind": "image", "media_ids": ["fixture-media"],
                               "observed_at": self.store.clock().isoformat()}})
        self.store.advance_execution(submitted, attempt_id, "submitting")
        self.store.fail_execution(submitted, attempt_id, "未观察到明确提交结果")
        unknown = self.get_queue()["items"][0]
        self.assertEqual(unknown["state"], "verify_submission")
        self.assertFalse(self.get_queue().get("waiting_for_editor_cleanup"))
        self.post_queue(f"/{submitted}/confirm-received", {
            "expected_revision": unknown["control_revision"], "account_id": self.account,
            "confirmed": True, "idempotency_key": uuid4().hex})
        next_task = self.plan("等待接领的另一条稿件")
        self.assertFalse(self.get_queue().get("waiting_for_editor_cleanup"))

        self.store.start_plan(next_task, {"expected_revision": 1})
        self.assertTrue(self.get_queue().get("waiting_for_editor_cleanup"))
        self.assertIsNone(self.store.claim_execution())
        self.assertFalse(self.get_queue("?section=completed").get("waiting_for_editor_cleanup"))
        self.store.configure_execution({"enabled": False})
        self.assertFalse(self.get_queue().get("waiting_for_editor_cleanup"))
        self.store.configure_execution({"enabled": True})

        cleanup = self.store.claim_checkpoint_recovery()
        self.assertEqual((cleanup["id"], cleanup["state"]), (checkpoint_id, "consumed"))
        self.assertTrue(self.get_queue().get("waiting_for_editor_cleanup"))
        self.store.checkpoint_update(checkpoint_id, cleanup["lease_id"], "page_closed", {"page": page})
        self.assertFalse(self.get_queue().get("waiting_for_editor_cleanup"))
        self.assertEqual(self.store.claim_execution()["id"], next_task)

    def get(self, path, expected=200):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)) as connection:
            connection.request("GET", path, headers={"X-Workspace-Token": self.server.workspace_token})
            response = connection.getresponse()
            result = json.loads(response.read())
        self.assertEqual(response.status, expected, result)
        return result

    def remove(self, items, key=None):
        payload = {"items": [{"id": item["id"], "expected_revision": item["control_revision"]} for item in items],
                   "idempotency_key": key or uuid4().hex}
        return self.post_queue("/remove", payload)

    def post_queue(self, path, payload, expected=200):
        return self.post("/api/v4/publication-queue" + path, payload, expected)

    def post(self, path, payload, expected=200):
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)) as connection:
            connection.request("POST", path, json.dumps(payload),
                               {"X-Workspace-Token": self.server.workspace_token, "Content-Type": "application/json"})
            response = connection.getresponse()
            result = json.loads(response.read())
        self.assertEqual(response.status, expected, result)
        return result

    def test_native_host_prevents_unverified_receipt_creation_and_preserves_saved_receipts(self):
        task = self.plan("无平台接收证据的计划")
        payload = {"task_id": task, "submitted_at": self.store.clock().isoformat()}
        for mode in ("ready", "isolated"):
            self.server.dispatch_mode = mode
            for path in ("/api/receipts", "/api/v2/receipts"):
                with self.subTest(mode=mode, path=path):
                    error = self.post(path, payload, expected=409)
                    self.assertEqual(error["code"], "verified_receipt_required")
        task_row, = self.get_queue()["items"]
        self.assertEqual((task_row["id"], task_row["state"]), (task, "awaiting_start"))
        self.assertEqual(self.get_queue("?section=completed")["items"], [])
        self.assertEqual(self.store.state()["integration"]["events"], [])

        self.server.native_host = False
        for path in ("/api/receipts", "/api/v2/receipts"):
            with self.subTest(path=path):
                manual = self.plan("旧版支持登记的手动投稿")
                recorded = self.post(path, {**payload, "task_id": manual})
                self.assertEqual(recorded["revision"], 1)
        self.server.native_host = True
        updated = self.post("/api/v2/receipts", {"task_id": manual, "expected_revision": 1, "note": "既有回执"})
        self.assertEqual((updated["id"], updated["revision"]), (recorded["id"], 2))
        self.assertEqual(self.store.receipt_by_task(manual)["content"]["note"], "既有回执")
        self.assertEqual(self.get_queue("?section=completed")["counts"]["completed"], 2)

    def test_native_host_resumes_only_selected_entries_and_keeps_other_executor_controls(self):
        selected = self.plan("选定继续")
        other = self.plan("仍停在原队列")
        for task in (selected, other):
            self.store.start_plan(task, {"expected_revision": 1})
        self.post("/api/v2/executor", {"enabled": False, "preview_enabled": False})
        for mode in ("ready", "isolated"):
            self.server.dispatch_mode = mode
            with self.subTest(mode=mode):
                error = self.post("/api/v2/executor", {"enabled": True}, expected=409)
                self.assertEqual(error["code"], "queue_selection_required")
                self.assertFalse(self.get_queue()["claiming_enabled"])
                self.assertIsNone(self.store.claim_execution())
        self.assertFalse(self.server.runtime_settings()["preview_enabled"])
        self.post("/api/v2/executor", {"preview_enabled": True})
        self.assertTrue(self.server.runtime_settings()["preview_enabled"])

        self.server.dispatch_mode = "ready"
        self.server.native_host = False
        self.post("/api/v2/executor", {"enabled": True})
        self.assertTrue(self.get_queue()["claiming_enabled"])
        self.assertEqual(len(self.get_queue("?state=queued")["items"]), 2)

        self.post("/api/v2/executor", {"enabled": False})
        self.server.native_host = True
        self.post(f"/api/v2/publication-plans/{selected}/start", {"expected_revision": 2, "only_if_claiming_stopped": True})
        self.assertEqual(self.store.claim_execution()["id"], selected)
        waiting, = self.get_queue("?state=awaiting_start")["items"]
        self.assertEqual(waiting["id"], other)

    def test_failures_remain_processing_and_only_recorded_submission_is_complete(self):
        submitted = self.plan("确认接收")
        attempt = self.claim(submitted)
        self.store.advance_execution(submitted, attempt, "submitting")
        receipt = self.store.complete_execution(submitted, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        paused = self.plan("提交前失败")
        attempt = self.claim(paused)
        self.store.fail_execution(paused, attempt, "测试选曲失败", error_code="music_unavailable")
        uncertain = self.plan("结果不明")
        attempt = self.claim(uncertain)
        self.store.advance_execution(uncertain, attempt, "submitting")
        self.store.fail_execution(uncertain, attempt, "等待结果超时")
        awaiting_start = self.plan("待开始确认")
        cancelled = self.plan("用户取消")
        self.store.cancel_task(cancelled, {"expected_revision": 1})

        result = self.get_queue()
        self.assertEqual(result["counts"], {"processing": 4, "completed": 1})
        items = {item["id"]: item for item in result["items"]}
        self.assertEqual({key: value["state"] for key, value in items.items()}, {
            paused: "paused", uncertain: "verify_submission", awaiting_start: "awaiting_start", cancelled: "cancelled",
        })
        self.assertEqual(items[paused]["error_code"], "music_unavailable")
        self.assertIn("start", items[paused]["allowed_actions"])
        self.assertNotIn("start", items[uncertain]["allowed_actions"])
        self.assertIn("resolve-not-submitted", items[uncertain]["allowed_actions"])
        self.assertNotIn("snapshot", items[awaiting_start])

        completed, = self.get_queue("?section=completed")["items"]
        self.assertEqual((completed["id"], completed["receipt_id"], completed["state"]),
                         (submitted, receipt["id"], "completed"))
        self.assertIsNotNone(completed["completed_at"])
        self.assertNotIn("receipt_status", completed)

    def test_cancelled_items_hold_their_processing_position(self):
        first, second = self.plan("甲"), self.plan("乙")
        self.store.start_plan(second, {"expected_revision": 1})
        self.assertEqual(self.store.claim_execution()["id"], second)
        before = self.get_queue()["items"]
        revision = next(item["control_revision"] for item in before if item["id"] == first)
        self.store.cancel_task(first, {"expected_revision": revision})
        after = self.get_queue()["items"]
        self.assertEqual([item["id"] for item in before], [first, second])
        self.assertEqual([item["id"] for item in after], [first, second])
        self.assertEqual(after[0]["state"], "cancelled")

    def test_arrangement_restrictions_are_scoped_to_active_or_uncertain_pairs(self):
        other = self.account_for("matrix_fixture_other")

        def new_pair(label, account=self.account):
            work = self.work(label, account)
            target = {"work_id": work["id"], "account_id": account, "expected_revision": work["revision"]}
            task = self.store.create_plan({**target, "idempotency_key": uuid4().hex})["id"]
            return target, task

        active, active_task = new_pair("已有计划")
        unknown, unknown_task = new_pair("提交结果不明")
        finished, finished_task = new_pair("平台已接收")
        legacy, legacy_task, *_ = self.legacy_ambiguous_submission()
        attempt = self.claim(unknown_task)
        self.store.advance_execution(unknown_task, attempt, "submitting")
        self.store.fail_execution(unknown_task, attempt, "模拟等待结果超时")
        attempt = self.claim(finished_task)
        self.store.advance_execution(finished_task, attempt, "submitting")
        self.store.complete_execution(finished_task, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        new_pair("未选择的作品", other)

        def restrictions(ids, expected=200):
            query = urlencode([("work_id", work_id) for work_id in ids])
            return self.get("/api/v4/native-arrangements/restrictions?" + query, expected)

        selected = [target["work_id"] for target in (active, unknown, finished, legacy)]
        read_cursor = self.server.state_cursor()
        response = restrictions(selected)
        self.assertEqual(self.server.state_cursor(), read_cursor)
        self.assertEqual({(row["work_id"], row["account_id"]): (row["task_id"], row["status"], row["can_view_queue"])
                          for row in response["items"]}, {
            (active["work_id"], self.account): (active_task, "active", True),
            (unknown["work_id"], self.account): (unknown_task, "verification", True),
            (legacy["work_id"], self.account): (legacy_task, "verification", True),
        })
        self.assertEqual(restrictions([active["work_id"], active["work_id"]], 422)["field"], "work_id")
        self.assertEqual(restrictions([uuid4().hex for _ in range(501)], 422)["field"], "work_id")
        allowed = self.post("/api/v3/publication-batches", {"targets": [{**active, "account_id": other}, finished],
                            "start": False, "idempotency_key": uuid4().hex})
        self.assertEqual(allowed["succeeded"], 2)
        raced = self.post("/api/v3/publication-batches", {"targets": [finished], "start": False,
                          "idempotency_key": uuid4().hex})
        self.assertEqual(raced["items"][0]["code"], "work_locked")

    def test_onboarding_routes_using_only_visible_queue_and_accepted_records(self):
        def destinations():
            with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)) as connection:
                connection.request("GET", "/api/v4/onboarding", headers={
                    "X-Workspace-Token": self.server.workspace_token})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                result = json.loads(response.read())
            return (result["outstanding_queue"], result["completed_queue"], result["received"])

        self.assertEqual(destinations(), (False, False, False))
        cancelled = self.plan("已取消")
        self.store.cancel_task(cancelled, {"expected_revision": 1})
        self.assertEqual(destinations(), (False, False, False))
        removed = self.plan("稍后从队列移出")
        self.assertEqual(destinations(), (True, False, False))
        self.assertEqual(self.remove([next(item for item in self.get_queue()["items"] if item["id"] == removed)])["succeeded"], 1)
        self.assertEqual(destinations(), (False, False, False))
        completed = self.plan("平台已接收")
        attempt = self.claim(completed)
        self.store.advance_execution(completed, attempt, "submitting")
        receipt = self.store.complete_execution(completed, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        self.assertEqual(destinations(), (False, True, True))
        with self.store.write() as db:
            db.execute("DELETE FROM receipts WHERE id=?", (receipt["id"],))
        self.assertEqual(destinations(), (False, True, False))

    def test_legacy_recorded_history_requires_receipt_or_matching_submission_evidence(self):
        stamp = self.store.clock().isoformat()
        accepted_receipt, legacy_failed, legacy_unknown, legacy_cancelled, legacy_mismatched = (
            self.plan(name) for name in ("合法旧回执", "旧回执失败", "旧回执未知", "旧回执标记取消", "旧回执绑定错误"))
        accepted_attempt = self.plan("匹配的已提交尝试")
        attempt = self.claim(accepted_attempt)
        self.store.advance_execution(accepted_attempt, attempt, "submitting")
        receipt = self.store.complete_execution(accepted_attempt, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        no_receipt = self.plan("仅有旧结束状态")
        wrong_attempt = self.plan("不属于原账号的尝试")
        wrong_attempt_id = self.claim(wrong_attempt)
        self.store.advance_execution(wrong_attempt, wrong_attempt_id, "submitting")
        other = self.account_for("legacy_receipt_other")

        with self.store.write() as db:
            for task, status, cancelled, account_id in (
                (accepted_receipt, "rejected", False, self.account),
                (legacy_failed, "failed", False, self.account),
                (legacy_unknown, "unknown", False, self.account),
                (legacy_cancelled, "submitted", True, self.account),
                (legacy_mismatched, "submitted", False, other),
            ):
                db.execute("UPDATE tasks SET status='recorded',execution_authorized=1 WHERE id=?", (task,))
                db.execute("""INSERT INTO receipts(id,task_id,content,created_at,plan_cancelled,work_id)
                    SELECT ?,id,?,?,?,draft_id FROM tasks WHERE id=?""", (uuid4().hex,
                    json.dumps({"status": status, "submitted_at": stamp, "source": "manual", "account_id": account_id}),
                    stamp, cancelled, task))
            db.execute("DELETE FROM receipts WHERE id=?", (receipt["id"],))
            db.execute("UPDATE tasks SET status='recorded' WHERE id IN (?,?)", (no_receipt, wrong_attempt))
            db.execute("UPDATE execution_attempts SET status='submitted',account_id=?,finished_at=? WHERE id=?",
                       (other, stamp, wrong_attempt_id))

        expected_uncertain = {legacy_failed, legacy_unknown, legacy_cancelled, legacy_mismatched, no_receipt, wrong_attempt}
        result = self.get_queue("?state=verify_submission")
        self.assertEqual(result["counts"], {"processing": len(expected_uncertain), "completed": 2})
        self.assertEqual({row["id"] for row in result["items"]}, expected_uncertain)
        for row in result["items"]:
            self.assertEqual((row["state"], row["error_code"], row["accepted_at"]),
                             ("verify_submission", "legacy_acceptance_unverified", None))
            self.assertFalse(row["execution_authorized"])
            self.assertEqual(set(row["allowed_actions"]), {"view", "remove", *(["receipt"] if row["receipt_id"] else [])})
        completed = {row["id"]: row for row in self.get_queue("?section=completed")["items"]}
        self.assertEqual(set(completed), {accepted_receipt, accepted_attempt})
        self.assertTrue(completed[accepted_attempt]["accepted_at"])
        self.assertIsNone(completed[accepted_attempt]["receipt_id"])

        sample = next(row for row in result["items"] if row["id"] == legacy_failed)
        retry = self.post(f"/api/v2/publication-plans/{sample['id']}/start",
                          {"expected_revision": sample["control_revision"]}, expected=409)
        self.assertEqual(retry["code"], "state_conflict")
        rejection = self.post(f"/api/v4/accounts/{self.account}/open-rejected", {"task_id": sample["id"]}, expected=409)
        self.assertEqual(rejection["code"], "queue_account_unavailable")
        self.assertEqual(self.remove([sample])["succeeded"], 1)
        self.assertNotIn(sample["id"], {row["id"] for row in self.get_queue()["items"]})
        self.assertEqual(self.store.receipt_by_task(sample["id"])["content"]["status"], "failed")
        unanchored = next(row for row in result["items"] if row["id"] == no_receipt)
        planned = self.store.create_plan({"work_id": unanchored["work_id"], "account_id": self.account,
                                         "expected_revision": 1, "idempotency_key": uuid4().hex})
        self.assertNotEqual(planned["id"], no_receipt)

    def legacy_ambiguous_submission(self, *, falsely_submitted=False):
        work = self.work("旧投稿待核对")
        target = {"work_id": work["id"], "account_id": self.account, "expected_revision": work["revision"]}
        task = self.store.create_plan({**target, "idempotency_key": uuid4().hex})["id"]
        attempt = self.claim(task)
        self.store.advance_execution(task, attempt, "submitting")
        self.store.fail_execution(task, attempt, "生成的旧提交缺少响应")
        receipt = self.store.save_receipt({"task_id": task, "submitted_at": self.store.clock().isoformat()})["id"]
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=json_set(content,'$.status','failed') WHERE id=?", (receipt,))
            if falsely_submitted:
                db.execute("UPDATE execution_attempts SET status='submitted' WHERE id=?", (attempt,))
        return target, task, attempt, receipt

    def test_attributed_legacy_submission_requires_review_before_new_pair_and_keeps_positive_history(self):
        target, task, attempt, receipt = self.legacy_ambiguous_submission(falsely_submitted=True)
        work = target["work_id"]
        related, = self.get_queue(f"?work_id={work}")["items"]
        self.assertEqual((related["id"], related["state"]), (task, "verify_submission"))
        self.assertTrue(self.store.state("drafts", work)["drafts"][0]["has_related_queue_entries"])
        self.assertIn("confirm-received", related["allowed_actions"])
        self.assertIn("resolve-not-submitted", related["allowed_actions"])
        self.assertNotIn("remove", related["allowed_actions"])
        self.assertEqual(self.remove([related])["items"][0]["code"], "queue_entry_active")
        failed = self.post("/api/v3/publication-batches", {"targets": [target], "start": True, "idempotency_key": uuid4().hex})
        self.assertEqual(failed["items"][0]["code"], "legacy_submission_unverified")
        self.assertIsNone(self.store.claim_execution())

        unrelated = {**target, "account_id": self.account_for("legacy_reconcile_unrelated")}
        sibling = self.store.create_plan({**unrelated, "idempotency_key": uuid4().hex})["id"]
        with self.store.connect() as db:
            original_attempt = dict(db.execute("SELECT * FROM execution_attempts WHERE id=?", (attempt,)).fetchone())
            original_receipt = dict(db.execute("SELECT * FROM receipts WHERE id=?", (receipt,)).fetchone())
            sibling_before = dict(db.execute("SELECT * FROM tasks WHERE id=?", (sibling,)).fetchone())
            original_events = db.execute("SELECT count(*) FROM collection_outbox").fetchone()[0]
        confirm = {"expected_revision": related["control_revision"], "account_id": self.account,
                   "confirmed": True, "idempotency_key": uuid4().hex}
        path = f"/{task}/confirm-received"
        self.assertEqual(self.post_queue(path, {**confirm, "account_id": unrelated["account_id"]}, expected=409)["code"], "identity_mismatch")
        confirmed = self.post_queue(path, confirm)
        self.assertEqual(self.post_queue(path, confirm), confirmed)
        self.assertEqual((confirmed["id"], confirmed["state"]), (receipt, "completed"))
        row, = self.get_queue("?section=completed")["items"]
        self.assertEqual((row["id"], row["acceptance_source"], row["accepted_at"]),
                         (task, "manual_creator_center", original_attempt["submit_intent_at"]))
        displayed = self.get(f"/api/v2/receipts/{receipt}")
        self.assertTrue(displayed["accepted"])
        self.assertTrue(displayed["submission_complete"])
        self.assertEqual((displayed["status"], displayed["accepted_at"], displayed["submitted_at_source"]),
                         ("submitted", row["accepted_at"], "submit_intent_at"))
        self.assertEqual(displayed["submission_evidence"]["attempt_id"], attempt)
        self.assertTrue(self.get("/api/v4/onboarding")["received"])
        with self.store.connect() as db:
            self.assertEqual(dict(db.execute("SELECT * FROM execution_attempts WHERE id=?", (attempt,)).fetchone()), original_attempt)
            self.assertEqual(dict(db.execute("SELECT * FROM receipts WHERE id=?", (receipt,)).fetchone()), original_receipt)
            self.assertEqual(dict(db.execute("SELECT * FROM tasks WHERE id=?", (sibling,)).fetchone()), sibling_before)
            self.assertEqual(db.execute("SELECT count(*) FROM collection_outbox").fetchone()[0], original_events)
        accepted = self.post("/api/v3/publication-batches", {"targets": [target], "start": True, "idempotency_key": uuid4().hex})
        self.assertEqual(accepted["succeeded"], 1)
        self.assertEqual(self.store.claim_execution()["id"], accepted["items"][0]["task_id"])

    def test_legacy_negative_review_resolves_previously_hidden_row_without_starting_a_newer_plan(self):
        target, original, attempt, receipt = self.legacy_ambiguous_submission()
        with self.store.write() as db:
            # Recreate a sibling allowed by 0.6.5 before it had the review guard.
            db.execute("UPDATE receipts SET content=json_set(content,'$.status','submitted') WHERE id=?", (receipt,))
        newer = self.store.create_plan({**target, "idempotency_key": uuid4().hex})["id"]
        self.store.start_plan(newer, {"expected_revision": 1})
        unrelated = self.plan("此篇不受影响")
        self.store.start_plan(unrelated, {"expected_revision": 1})
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=json_set(content,'$.status','failed') WHERE id=?", (receipt,))
            db.execute("UPDATE tasks SET queue_removed_at=? WHERE id=?", (self.store.clock().isoformat(), original))
        self.assertIsNone(next((row for row in self.get_queue()["items"] if row["id"] == original), None))
        related = {row["id"]: row for row in self.get_queue(f"?work_id={target['work_id']}")["items"]}
        self.assertIn(original, related)
        claim = self.store.claim_execution()
        self.assertEqual(claim["id"], unrelated)
        self.store.fail_execution(unrelated, claim["attempt_id"], "生成的独立计划暂停")
        waiting = self.store.state("tasks", newer)["tasks"][0]
        self.assertEqual((waiting["status"], waiting["last_error_code"], waiting["execution_authorized"]),
                         ("paused", "legacy_submission_unverified", 0))
        bad = self.post(f"/api/v2/publication-plans/{newer}/start", {"expected_revision": waiting["control_revision"]}, expected=409)
        self.assertEqual(bad["code"], "legacy_submission_unverified")

        data = {"expected_revision": related[original]["control_revision"], "confirmed": True,
                "note": "在创作者后台核对未收到", "idempotency_key": uuid4().hex}
        route = f"/api/v2/publication-plans/{original}/resolve-not-submitted"
        resolved = self.post(route, data)
        self.assertEqual(self.post(route, data), resolved)
        self.assertEqual((resolved["status"], resolved["execution_authorized"]), ("cancelled", False))
        self.assertEqual(self.store.receipt_by_task(original)["content"]["status"], "failed")
        with self.store.connect() as db:
            observation = json.loads(db.execute("SELECT content FROM changes WHERE entity='plan' AND entity_id=? ORDER BY id DESC LIMIT 1", (original,)).fetchone()[0])
        self.assertEqual(observation["resolution"]["attempt_id"], attempt)
        self.assertIsNone(self.store.claim_execution())
        self.post(f"/api/v2/publication-plans/{newer}/start", {"expected_revision": waiting["control_revision"]})
        self.assertEqual(self.store.claim_execution()["id"], newer)

    def test_legacy_guard_does_not_rewrite_newer_attempt_already_submitting(self):
        target, original, _, receipt = self.legacy_ambiguous_submission()
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=json_set(content,'$.status','submitted') WHERE id=?", (receipt,))
        newer = self.store.create_plan({**target, "idempotency_key": uuid4().hex})["id"]
        attempt = self.claim(newer)
        self.store.advance_execution(newer, attempt, "submitting")
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=json_set(content,'$.status','failed') WHERE id=?", (receipt,))
        earlier, = self.get_queue("?state=verify_submission")["items"]
        self.assertEqual(earlier["id"], original)
        with self.store.connect() as db:
            newer_attempt = dict(db.execute("SELECT * FROM execution_attempts WHERE id=?", (attempt,)).fetchone())
        self.post_queue(f"/{original}/confirm-received", {"expected_revision": earlier["control_revision"],
                        "account_id": self.account, "confirmed": True, "idempotency_key": uuid4().hex})
        with self.store.connect() as db:
            self.assertEqual(dict(db.execute("SELECT * FROM execution_attempts WHERE id=?", (attempt,)).fetchone()), newer_attempt)
        self.store.complete_execution(newer, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        self.assertEqual({row["id"] for row in self.get_queue("?section=completed")["items"]}, {original, newer})

    def test_cancel_batch_preserves_queue_positions_and_skips_finished_without_mutations(self):
        completed = self.plan("平台已收到")
        attempt = self.claim(completed)
        self.store.advance_execution(completed, attempt, "submitting")
        self.store.complete_execution(completed, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        cancelled, waiting, stale = self.plan("已取消"), self.plan("仍在等待"), self.plan("过时版本")
        self.store.cancel_task(cancelled, {"expected_revision": 1})
        self.store.start_plan(waiting, {"expected_revision": 1})
        before = self.store.state()
        rows = self.get_queue()["items"]
        revisions = {row["id"]: row["control_revision"] for row in rows}
        request = {"idempotency_key": uuid4().hex, "items": [
            {"id": completed, "expected_revision": 1}, {"id": cancelled, "expected_revision": 1},
            {"id": waiting, "expected_revision": revisions[waiting]}, {"id": stale, "expected_revision": 0}]}

        result = self.post_queue("/cancel", request)

        self.assertEqual(result, self.post_queue("/cancel", request))
        self.assertEqual((result["succeeded"], result["skipped"], result["failed"]), (1, 2, 1))
        self.assertEqual([row["id"] for row in result["items"]], [completed, cancelled, waiting, stale])
        self.assertEqual([row["code"] for row in result["items"] if "code" in row],
                         ["already_finished", "already_finished", "revision_conflict"])
        self.assertEqual(result["items"][2]["status"], "cancelled")
        after = self.store.state()
        before_tasks, after_tasks = ({task["id"]: task for task in state["tasks"]} for state in (before, after))
        for identifier in (completed, cancelled, stale):
            self.assertEqual(before_tasks[identifier], after_tasks[identifier])
        self.assertFalse(after_tasks[waiting]["execution_authorized"])
        self.assertEqual([row["id"] for row in self.get_queue()["items"]], [row["id"] for row in rows])
        self.assertEqual(after["receipts"], before["receipts"])
        self.assertEqual(after["integration"]["events"], before["integration"]["events"])
        self.assertIsNone(self.store.claim_execution())

    def test_cancel_batch_preserves_submit_fence_pending_reconciliation(self):
        task = self.plan("可能已经提交")
        attempt = self.claim(task)
        self.store.advance_execution(task, attempt, "submitting")
        row, = self.get_queue()["items"]
        request = {"idempotency_key": uuid4().hex, "items": [{"id": task, "expected_revision": row["control_revision"]}]}

        result = self.post_queue("/cancel", request)

        self.assertEqual((result["succeeded"], result["items"][0]["status"]), (1, "reconciling"))
        row, = self.get_queue()["items"]
        self.assertEqual(row["state"], "verify_submission")
        self.assertNotIn("start", row["allowed_actions"])
        repeat = self.post_queue("/cancel", {**request, "idempotency_key": uuid4().hex})
        self.assertEqual((repeat["skipped"], repeat["items"][0]["code"]), (1, "already_cancelling"))
        self.assertEqual(self.get_queue()["items"], [row])

    def test_failed_arrangement_is_visible_until_a_later_valid_arrangement_exists(self):
        work = self.work("旧版本安排失败")
        target = {"work_id": work["id"], "account_id": self.account, "expected_revision": 0}
        failure = self.store.create_batch({"targets": [target], "idempotency_key": uuid4().hex}, strict_targets=True)
        self.assertFalse(failure["items"][0]["ok"])
        failed, = self.get_queue()["items"]
        self.assertEqual((failed["kind"], failed["state"], failed["allowed_actions"]),
                         ("failed_target", "not_created", ["view-work", "remove"]))
        self.assertEqual(failed["work_id"], work["id"])
        self.assertEqual(failed["error"], failure["items"][0]["error"])

        second = self.store.create_batch({"targets": [{**target, "expected_revision": work["revision"]}],
                                          "idempotency_key": uuid4().hex}, strict_targets=True)
        self.assertTrue(second["items"][0]["ok"])
        replacement, = self.get_queue()["items"]
        self.assertEqual((replacement["state"], replacement["id"]), ("awaiting_start", second["items"][0]["task_id"]))

    def test_removing_tasks_does_not_recycle_work_or_interrupt_receipt_delivery(self):
        submitted = self.plan("有回执")
        attempt = self.claim(submitted)
        self.store.advance_execution(submitted, attempt, "submitting")
        receipt = self.store.complete_execution(submitted, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        self.store.captures.schedule(receipt["id"])
        cancelled = self.plan("已取消")
        self.store.cancel_task(cancelled, {"expected_revision": 1})
        waiting = self.plan("仍在等待")
        self.store.start_plan(waiting, {"expected_revision": 1})
        before = self.store.state()
        completed, = self.get_queue("?section=completed")["items"]
        processing = {item["id"]: item for item in self.get_queue()["items"]}
        key = uuid4().hex
        entries = [completed, processing[cancelled], processing[waiting]]
        result = self.remove(entries, key)
        self.assertEqual(result, self.remove(entries, key))
        self.assertEqual([item["cancelled"] for item in result["items"]], [False, False, True])
        self.assertEqual(self.get_queue()["counts"], {"processing": 0, "completed": 0})
        after = self.store.state()
        event = before["integration"]["events"][0]
        self.assertEqual([work["id"] for work in after["drafts"]], [work["id"] for work in before["drafts"]])
        self.assertFalse(next(work for work in after["drafts"] if work["id"] == processing[waiting]["work_id"])["locked"])
        waiting_after = next(task for task in after["tasks"] if task["id"] == waiting)
        self.assertEqual(waiting_after["status"], "cancelled")
        self.assertFalse(waiting_after["execution_authorized"])
        self.assertIsNone(self.store.claim_execution())
        self.assertEqual(after["receipts"], before["receipts"])
        self.assertEqual(after["captures"], before["captures"])
        self.assertEqual(after["integration"]["events"], before["integration"]["events"])
        self.assertEqual(self.store.integration.retry(event["id"])["id"], event["id"])
        self.assertEqual(len(after["tasks"]), len(before["tasks"]))
        self.assertFalse(after["trash"]["tasks"])

    def test_edit_pauses_selected_target_and_preserves_sibling_snapshot_and_target_schedule(self):
        other = self.account_for("queue_edit_other")
        work = self.work("原标题")
        tomorrow = (self.store.clock() + timedelta(days=1)).date().isoformat()
        scheduled = {"mode": "platform_scheduled", "date": tomorrow}
        target = {"work_id": work["id"], "expected_revision": work["revision"]}
        result = self.store.create_batch({"targets": [{**target, "account_id": self.account, "publication": scheduled},
                                                    {**target, "account_id": other}],
                                          "start": True, "idempotency_key": uuid4().hex}, strict_targets=True)
        self.assertEqual(result["succeeded"], 2, result)
        first, sibling = [item["task_id"] for item in result["items"]]
        sibling_before = self.store.state("tasks", sibling)["tasks"][0]
        begin = {"expected_revision": 1, "idempotency_key": uuid4().hex}

        opened = self.post_queue(f"/{first}/begin-edit", begin)
        self.assertEqual(opened, self.post_queue(f"/{first}/begin-edit", begin))
        self.assertEqual(opened["work"]["title"], "原标题")
        self.assertEqual(opened["target"]["publication"], scheduled)
        self.assertEqual(opened["target"]["account_id"], self.account)
        current = {item["id"]: item for item in self.get_queue()["items"]}
        self.assertEqual(current[first]["state"], "paused")
        self.assertFalse(current[first]["execution_authorized"])
        self.assertEqual(current[sibling]["state"], "queued")

        changes = {"title": "修订标题", "body": "编辑后正文", "tags": ["封面"], "music_category": "通用"}
        save = {"expected_revision": opened["control_revision"], "expected_work_revision": opened["work_revision"],
                "idempotency_key": uuid4().hex, "changes": changes}
        forbidden = {**save, "changes": {"publication": {"mode": "immediate"}}}
        self.assertEqual(self.post_queue(f"/{first}/save-edit", forbidden, expected=422)["field"], "changes")
        saved = self.post_queue(f"/{first}/save-edit", save)
        self.assertEqual(saved, self.post_queue(f"/{first}/save-edit", save))
        self.assertEqual(saved["state"], "paused")
        self.assertEqual(saved["target"], opened["target"])
        self.assertEqual(saved["work_revision"], work["revision"] + 1)

        state_after = self.store.state()
        self.assertEqual(next(item for item in state_after["drafts"] if item["id"] == work["id"])["title"], "修订标题")
        tasks = {item["id"]: item for item in state_after["tasks"]}
        self.assertEqual(tasks[sibling]["snapshot"], sibling_before["snapshot"])
        self.assertEqual(tasks[sibling]["control_revision"], sibling_before["control_revision"])
        self.assertEqual(tasks[first]["snapshot"]["platform_title"], "修订标题")
        self.assertEqual(tasks[first]["snapshot"]["description_body"], "编辑后正文")
        self.assertEqual(tasks[first]["snapshot"]["publication"], scheduled)
        self.assertFalse(tasks[first]["execution_authorized"])
        self.assertEqual(self.store.claim_execution()["id"], sibling)

    def test_while_running_or_submission_unknown_edit_and_remove_are_blocked(self):
        plan = self.plan("需核对提交")
        attempt = self.claim(plan)
        for state in ("running", "verify_submission"):
            current, = self.get_queue()["items"]
            self.assertEqual(current["state"], state)
            self.assertNotIn("edit", current["allowed_actions"])
            self.assertNotIn("remove", current["allowed_actions"])
            outcome = self.post_queue(f"/{plan}/begin-edit", {"expected_revision": current["control_revision"],
                                     "idempotency_key": uuid4().hex}, expected=409)
            self.assertEqual(outcome["code"], "queue_edit_unavailable")
            self.assertEqual(self.remove([current])["items"][0]["code"], "queue_entry_active")
            if state == "running":
                self.store.advance_execution(plan, attempt, "submitting")
                self.store.fail_execution(plan, attempt, "等待结果超时")

    def test_explicit_receipt_confirmation_records_confirmed_account_and_exact_attempt_once(self):
        tomorrow = (self.store.clock() + timedelta(days=1)).date().isoformat()
        schedule = {"mode": "platform_scheduled", "date": tomorrow}
        work = self.work("已在后台找到的预约投稿")
        result = self.store.create_batch({"targets": [{"work_id": work["id"], "account_id": self.account,
                                                       "expected_revision": 1, "publication": schedule}],
                                          "idempotency_key": uuid4().hex}, strict_targets=True)
        task = result["items"][0]["task_id"]
        attempt = self.claim(task)
        self.assertNotIn("confirm-received", self.get_queue()["items"][0]["allowed_actions"])
        self.store.advance_execution(task, attempt, "scheduling")
        self.store.advance_execution(task, attempt, "submitting")
        self.store.fail_execution(task, attempt, "接收提示未出现")
        with self.store.connect() as db:
            boundary = dict(db.execute("SELECT * FROM execution_attempts WHERE id=?", (attempt,)).fetchone())
        observed = datetime.fromisoformat(boundary["submit_intent_at"]) + timedelta(minutes=7)
        self.store.clock = lambda: observed
        row, = self.get_queue()["items"]
        self.assertIn("confirm-received", row["allowed_actions"])
        self.store.cancel_task(task, {"expected_revision": row["control_revision"]})
        row, = self.get_queue()["items"]
        self.assertIn("confirm-received", row["allowed_actions"])
        data = {"expected_revision": row["control_revision"], "account_id": self.account, "confirmed": True,
                "idempotency_key": uuid4().hex}
        route = f"/{task}/confirm-received"
        wrong = self.post_queue(route, {**data, "account_id": self.account_for("wrong_confirm_identity")}, expected=409)
        self.assertEqual(wrong["code"], "identity_mismatch")
        self.post_queue(route, {**data, "confirmed": False}, expected=422)
        self.post_queue(route, {**data, "submitted_at": "2099-01-01T00:00:00+08:00"}, expected=422)
        self.post_queue(route, {**data, "expected_revision": 1}, expected=409)

        recorded = self.post_queue(route, data)
        self.assertEqual(self.post_queue(route, data), recorded)
        self.post_queue(route, {**data, "idempotency_key": uuid4().hex}, expected=409)
        state = self.store.state()
        receipt, = state["receipts"]
        self.assertEqual((receipt["id"], receipt["source"], receipt["account_id"]), (recorded["id"], "manual", self.account))
        self.assertEqual(receipt["submission_evidence"]["kind"], "creator_center_user_confirmation")
        self.assertEqual(receipt["submission_evidence"]["attempt_id"], attempt)
        self.assertEqual(receipt["submission_evidence"]["observed_at"], observed.isoformat())
        self.assertEqual((receipt["submitted_at"], receipt["submitted_at_source"]), (boundary["submit_intent_at"], "submit_intent_at"))
        self.assertEqual(receipt["platform_publish_at"], boundary["platform_publish_at"])
        self.assertEqual(receipt["platform_publish_at_source"], "submission_attempt")
        self.assertEqual(receipt["requested_publish_date"], tomorrow)
        self.assertEqual(receipt["url"], "")
        self.assertNotIn("platform_post_id", receipt)
        self.assertEqual(len(state["integration"]["events"]), 1)
        self.assertTrue(state["tasks"][0]["cancel_requested"])
        completed, = self.get_queue("?section=completed")["items"]
        self.assertEqual((completed["acceptance_source"], completed["moderation_status"]), ("manual_creator_center", "unknown"))
        self.assertEqual(completed["accepted_at"], receipt["submitted_at"])
        exported = self.server.media.export_receipts(state, [receipt["id"]], allow_missing=True)
        with ZipFile(BytesIO(exported)) as archive:
            record, = json.loads(archive.read("记录.json"))
            self.assertEqual(record["submitted_at_source"], "submit_intent_at")
            self.assertIn("创作者后台人工核对", archive.read("发布清单.csv").decode("utf-8-sig"))
            self.assertIn(observed.isoformat(), archive.read("发布回执.html").decode("utf-8"))
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM execution_attempts WHERE id=?", (attempt,)).fetchone()[0], "uncertain")
        self.assertIsNone(self.store.claim_execution())

        with self.store.write() as db:
            db.execute("DELETE FROM receipts WHERE id=?", (recorded["id"],))
        retained, = self.get_queue("?section=completed")["items"]
        self.assertEqual((retained["id"], retained["acceptance_source"], retained["accepted_at"]),
                         (task, "manual_creator_center", boundary["submit_intent_at"]))
        self.assertEqual(retained["estimated_public_at"], boundary["platform_publish_at"])

    def test_confirmation_cannot_revive_cancelled_or_unanchored_submission(self):
        work = self.plan("待人工确认")
        attempt = self.claim(work)
        self.store.fail_execution(work, attempt, "运行结果待核对", uncertain=True)
        row, = self.get_queue()["items"]
        self.assertEqual(row["state"], "verify_submission")
        self.assertNotIn("confirm-received", row["allowed_actions"])
        command = {"expected_revision": row["control_revision"], "account_id": self.account, "confirmed": True,
                   "idempotency_key": uuid4().hex}
        self.post_queue(f"/{work}/confirm-received", command, expected=409)
        self.store.task_action(work, "resolve-not-submitted", {**command, "note": "后台未找到本次投稿"})
        self.post_queue(f"/{work}/confirm-received", {**command, "expected_revision": row["control_revision"] + 1,
                        "idempotency_key": uuid4().hex}, expected=409)
        after, = self.get_queue()["items"]
        self.assertEqual(after["state"], "cancelled")
        self.assertFalse(self.store.state()["receipts"])

    def test_confirmation_rejects_rebound_account_or_ambiguous_attempts(self):
        work = self.plan("不能误关联另一个提交")
        attempt = self.claim(work)
        self.store.advance_execution(work, attempt, "submitting")
        self.store.fail_execution(work, attempt, "接收提示未出现")
        entry, = self.get_queue()["items"]
        self.assertIn("confirm-received", entry["allowed_actions"])
        command = {"expected_revision": entry["control_revision"], "account_id": self.account, "confirmed": True,
                   "idempotency_key": uuid4().hex}
        with self.store.write() as db:
            original = db.execute("SELECT content FROM account_links WHERE account_id=?", (self.account,)).fetchone()[0]
            changed = {**json.loads(original), "handle": "rebound_fixture_account"}
            db.execute("UPDATE account_links SET content=? WHERE account_id=?", (json.dumps(changed), self.account))
        self.assertNotIn("confirm-received", self.get_queue()["items"][0]["allowed_actions"])
        self.post_queue(f"/{work}/confirm-received", command, expected=409)
        with self.store.write() as db:
            db.execute("UPDATE account_links SET content=? WHERE account_id=?", (original, self.account))
            db.execute("""INSERT INTO execution_attempts(
                id,task_id,account_id,status,phase,owner_pid,heartbeat_at,started_at,submit_intent_at,platform_id)
                SELECT ?,task_id,account_id,status,phase,owner_pid,heartbeat_at,started_at,submit_intent_at,platform_id
                FROM execution_attempts WHERE id=?""", (uuid4().hex, attempt))
        self.assertNotIn("confirm-received", self.get_queue()["items"][0]["allowed_actions"])
        self.post_queue(f"/{work}/confirm-received", command, expected=409)
        self.assertFalse(self.store.state()["receipts"])

    def test_concurrent_copy_edits_fail_at_work_revision(self):
        other = self.account_for("queue_revision_other")
        work = self.work("同稿两份")
        base = {"work_id": work["id"], "expected_revision": work["revision"]}
        result = self.store.create_batch({"targets": [{**base, "account_id": account} for account in (self.account, other)],
                                          "idempotency_key": uuid4().hex}, strict_targets=True)
        first, second = [item["task_id"] for item in result["items"]]
        editors = [self.post_queue(f"/{task}/begin-edit", {"expected_revision": 1, "idempotency_key": uuid4().hex})
                   for task in (first, second)]
        def save(editor, title, expected):
            return self.post_queue(f"/{editor['id']}/save-edit", {"expected_revision": editor["control_revision"],
                "expected_work_revision": editor["work_revision"], "idempotency_key": uuid4().hex,
                "changes": {"title": title}}, expected=expected)
        first_saved = save(editors[0], "第一份保存", 200)
        self.assertEqual(save(editors[1], "不能静默覆盖第一份", 409)["code"], "revision_conflict")
        self.assertEqual(self.store.state("drafts", work["id"])["drafts"][0]["title"], "第一份保存")
        reopened_second = self.post_queue(f"/{second}/begin-edit", {"expected_revision": editors[1]["control_revision"],
                                           "idempotency_key": uuid4().hex})
        self.assertEqual(reopened_second["work_revision"], first_saved["work_revision"])
        self.assertEqual(reopened_second["work"]["title"], "同稿两份")
        second_saved = self.post_queue(f"/{second}/save-edit", {"expected_revision": reopened_second["control_revision"],
            "expected_work_revision": reopened_second["work_revision"], "idempotency_key": uuid4().hex,
            "changes": {"body": "只在第二份另写正文"}})
        self.assertEqual(second_saved["work"]["title"], "同稿两份")
        self.assertEqual(self.store.state("tasks", first)["tasks"][0]["snapshot"]["title"], "第一份保存")
        self.assertIsNone(self.store.claim_execution())

    def test_repeated_confirmation_and_explicit_repost_have_different_effects(self):
        work = self.work("可以明确再次安排的作品")
        command = {"targets": [{"work_id": work["id"], "account_id": self.account, "expected_revision": 1}],
                   "operation_id": uuid4().hex, "expected_targets": 1, "idempotency_key": uuid4().hex, "start": True}
        result = self.store.create_batch(command, strict_targets=True)
        task = result["items"][0]["task_id"]
        attempt = self.store.claim_execution()["attempt_id"]
        self.store.advance_execution(task, attempt, "submitting")
        self.store.complete_execution(task, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})

        self.assertEqual(self.store.create_batch(command, strict_targets=True), result)
        self.assertIsNone(self.store.claim_execution())
        repeated = self.store.create_batch({**command, "operation_id": uuid4().hex, "idempotency_key": uuid4().hex},
                                           strict_targets=True)
        self.assertTrue(repeated["items"][0]["ok"])
        self.assertNotEqual(repeated["items"][0]["task_id"], task)
        active_duplicate = self.store.create_batch({**command, "operation_id": uuid4().hex, "idempotency_key": uuid4().hex},
                                                   strict_targets=True)
        self.assertEqual(active_duplicate["items"][0]["code"], "work_locked")
        self.assertEqual(self.get_queue()["counts"], {"processing": 1, "completed": 1})

    def test_atomic_batch_waits_across_restart_and_releases_only_remaining_targets_in_order(self):
        operation = uuid4().hex
        works = [self.work(name) for name in ("第一条", "中途暂停", "最后一条")]
        targets = [{"work_id": work["id"], "account_id": self.account, "expected_revision": work["revision"]}
                   for work in works]
        base = {"operation_id": operation, "expected_targets": len(targets), "start": True}
        initial = {**base, "chunk_offset": 0, "targets": targets[:2], "idempotency_key": uuid4().hex}
        last = {**base, "chunk_offset": 2, "targets": targets[2:], "idempotency_key": uuid4().hex}
        with self.store.write() as db:
            native_arrangements.remember(db, {"operation_id": operation, "targets": targets})
        with self.assertRaises(DomainError) as alternate_path:
            self.store.create_batch(initial)
        self.assertEqual(alternate_path.exception.code, "batch_scope_conflict")
        with self.assertRaises(DomainError) as out_of_order:
            self.store.create_batch(last, strict_targets=True)
        self.assertEqual(out_of_order.exception.code, "batch_scope_conflict")

        staged = self.store.create_batch(initial, strict_targets=True)
        first_id, paused_id = [item["task_id"] for item in staged["items"]]
        self.assertFalse(staged["execution_authorized"])
        self.assertIsNone(self.store.claim_execution())
        self.assertTrue(all("start" not in item["allowed_actions"] for item in self.get_queue()["items"]))
        with self.assertRaises(DomainError) as early_start:
            self.store.start_plan(first_id, {"expected_revision": 1})
        self.assertEqual(early_start.exception.code, "batch_incomplete")
        self.store.task_action(paused_id, "pause", {"expected_revision": 1})

        reopened = Store(self.store.directory, browser_available=True)
        self.assertIsNone(reopened.claim_execution())
        self.assertEqual(reopened.create_batch(initial, strict_targets=True), staged)
        for altered in ({**last, "expected_targets": 7}, {**last, "start": False},
                        {**last, "targets": [{**targets[-1], "expected_revision": 2}]},
                        {key: value for key, value in last.items() if key != "expected_targets"}):
            with self.assertRaises(DomainError) as changed:
                reopened.create_batch(altered, strict_targets=True)
            self.assertEqual(changed.exception.code, "batch_scope_conflict")
        self.assertIsNone(reopened.claim_execution())

        released = reopened.create_batch(last, strict_targets=True)
        self.assertTrue(released["execution_authorized"])
        self.assertEqual(reopened.create_batch(last, strict_targets=True), released)
        self.assertEqual(reopened.create_batch(initial, strict_targets=True), staged)
        first = reopened.claim_execution()
        self.assertEqual(first["id"], first_id)
        reopened.fail_execution(first_id, first["attempt_id"], "模拟第一份执行结束")
        next_plan = reopened.claim_execution()
        self.assertEqual(next_plan["id"], released["items"][0]["task_id"])
        paused = reopened.state("tasks", paused_id)["tasks"][0]
        self.assertEqual(paused["status"], "paused")
        self.assertFalse(paused["execution_authorized"])

    def test_v2_declared_batches_keep_existing_incremental_execution(self):
        work = self.work("旧调用的首份仍立即入队")
        result = self.store.create_batch({
            "targets": [{"work_id": work["id"], "account_id": self.account, "expected_revision": work["revision"]}],
            "operation_id": uuid4().hex, "expected_targets": 2, "idempotency_key": uuid4().hex, "start": True,
        })
        self.assertTrue(result["execution_authorized"])
        self.assertEqual(self.store.claim_execution()["id"], result["items"][0]["task_id"])

    def test_final_slice_authorizes_all_501_targets_as_one_confirmation(self):
        imported = {"title": "隔离容量测试", "account_id": self.account,
                    "assets": [{"id": self.asset, "file": self.asset + ".png", "name": "测试图.png",
                                "mime": "image/png", "url": "/media/" + self.asset + ".png"}]}
        works = self.store.add_drafts([imported] * 501)
        targets = [{"work_id": work, "account_id": self.account, "expected_revision": 1} for work in works]
        operation = uuid4().hex
        common = {"operation_id": operation, "expected_targets": 501, "start": True}
        initial = self.store.create_batch({**common, "targets": targets[:500], "chunk_offset": 0,
                                           "idempotency_key": uuid4().hex}, strict_targets=True)
        self.assertEqual(initial["succeeded"], 500)
        self.assertFalse(initial["execution_authorized"])
        self.assertIsNone(self.store.claim_execution())
        last = self.store.create_batch({**common, "targets": targets[500:], "chunk_offset": 500,
                                        "idempotency_key": uuid4().hex}, strict_targets=True)
        self.assertTrue(last["execution_authorized"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tasks WHERE batch_id=? AND execution_authorized=1",
                                        (operation,)).fetchone()[0], 501)
        self.assertEqual(self.store.claim_execution()["id"], initial["items"][0]["task_id"])

    def test_discarded_failed_target_does_not_resurface_older_failure_or_change_ledger(self):
        work = self.work("未建单目标")
        target = {"work_id": work["id"], "account_id": self.account, "expected_revision": 0}
        batches = [self.store.create_batch({"targets": [target], "idempotency_key": uuid4().hex}, strict_targets=True)
                   for _ in range(2)]
        failure, = self.get_queue()["items"]
        self.assertEqual(failure["batch_id"], batches[-1]["batch_id"])
        self.assertEqual(self.remove([failure])["succeeded"], 1)
        self.assertEqual(self.get_queue()["items"], [])
        for batch in batches:
            self.assertEqual(self.store.batch_progress(batch["batch_id"])["items"][0]["status"], "not_created")

    def test_filter_accounts_and_page_items_without_loading_unrelated_catalog_sections(self):
        first, second = self.plan("甲"), self.plan("乙")
        other = self.account_for("queue_fixture_other")
        self.plan("丙", other)

        first_page = self.get_queue(f"?account_id={self.account}&limit=1")
        second_page = self.get_queue(f"?account_id={self.account}&limit=1&offset=1")
        self.assertEqual(first_page["counts"]["processing"], 2)
        self.assertEqual([item["id"] for page in (first_page, second_page) for item in page["items"]], [first, second])
        self.assertNotIn("drafts", first_page)
        self.assertNotIn("workspace_token", first_page)
        self.assertEqual(self.get_queue("?section=other", expected=422)["field"], "section")
        self.assertEqual(self.get_queue("?limit=201", expected=422)["field"], "limit")
        self.assertEqual(self.get_queue("?offset=-1", expected=422)["field"], "offset")

    def test_directory_uses_current_placement_and_intersects_account_state_batch_and_work(self):
        other = self.account_for("queue_folder_other")

        def work(title, path, account=self.account):
            return self.store.create_work({"title": title, "account_id": account, "asset_ids": [self.asset],
                                           "category_path": path})

        parent, nested, outsider, unfiled, cancelled = (
            work("目录直稿", ["例行"]), work("目录子稿", ["例行", "子目录"]),
            work("不同账号", ["例行"], other), work("无目录", []), work("目录取消", ["例行"]),
        )
        selections = [{"work_id": draft["id"], "account_id": account, "expected_revision": draft["revision"]}
                      for draft, account in ((parent, self.account), (nested, self.account), (outsider, other),
                                             (unfiled, self.account), (cancelled, self.account))]
        batch = self.store.create_batch({"targets": selections, "idempotency_key": uuid4().hex}, strict_targets=True)
        ids = {row["work_id"]: row["task_id"] for row in batch["items"]}
        self.store.cancel_task(ids[cancelled["id"]], {"expected_revision": 1})
        extra = work("批次之外", ["例行"])
        self.store.create_plan({"work_id": extra["id"], "expected_revision": 1, "idempotency_key": uuid4().hex})

        def queue(path, **filters):
            return self.get_queue("?" + urlencode({"folder_path": json.dumps(path), **filters}))

        scope = {"account_id": self.account, "state": "awaiting_start", "batch_id": batch["batch_id"]}
        page = queue(["例行"], limit=1, include_folders=1, **scope)
        self.assertEqual(page["counts"]["processing"], 2)
        self.assertEqual(page["folder_paths"], [["例行"], ["例行", "子目录"]])
        self.assertEqual(len(page["items"]), 1)
        matching = queue(["例行"], folder_selection=1, **scope)
        self.assertEqual({item["id"] for item in matching["items"]}, {ids[parent["id"]], ids[nested["id"]]})
        self.assertEqual([item["id"] for item in queue(["例行"], folder_descendants=0, **scope)["items"]], [ids[parent["id"]]])
        self.assertEqual([item["id"] for item in queue(["例行"], work_id=nested["id"], **scope)["items"]], [ids[nested["id"]]])
        self.assertEqual([item["id"] for item in queue([], folder_selection=1, **scope)["items"]], [ids[unfiled["id"]]])

        destination = work("新目录锚点", ["已整理"])
        locations = self.store.state("drafts", destination["id"])["drafts"]
        folder_id = locations[0]["folder_id"]
        with self.store.connect() as db:
            library_revision = self.store.library.state(db)["revision"]
        self.store.library.command({"operation": "move_works", "parent_id": folder_id, "ids": [cancelled["id"]],
                                    "expected_revision": library_revision, "idempotency_key": uuid4().hex})
        self.assertEqual(queue(["例行"], state="cancelled", batch_id=batch["batch_id"])["items"], [])
        self.assertEqual([item["id"] for item in queue(["已整理"], state="cancelled", batch_id=batch["batch_id"])["items"]],
                         [ids[cancelled["id"]]])

    def test_processing_state_and_account_filters_apply_before_pagination(self):
        other = self.account_for("queue_fixture_other")
        selected_first, completed = self.plan("甲"), self.plan("乙")
        self.plan("另一个账号", other)
        selected_last, cancelled = self.plan("丙"), self.plan("丁")
        attempt = self.claim(completed)
        self.store.advance_execution(completed, attempt, "submitting")
        self.store.complete_execution(completed, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        self.store.cancel_task(cancelled, {"expected_revision": 1})

        scoped = f"?account_id={self.account}&state=awaiting_start&include_accounts=1&limit=1"
        first_page, second_page = self.get_queue(scoped), self.get_queue(scoped + "&offset=1")
        self.assertEqual(first_page["counts"], {"processing": 2, "completed": 1})
        self.assertEqual([item["id"] for page in (first_page, second_page) for item in page["items"]],
                         [selected_first, selected_last])
        self.assertEqual({option["id"] for option in first_page["account_options"]}, {self.account, other})
        self.assertEqual(self.get_queue(scoped + "&section=completed")["items"][0]["id"], completed)
        self.assertEqual(self.get_queue("?state=cancelled")["items"][0]["id"], cancelled)
        self.assertEqual(self.get_queue("?state=bogus", expected=422)["field"], "state")

    def test_queue_state_filter_agrees_with_projected_schedule_expiry(self):
        now = datetime(2031, 2, 4, 10, tzinfo=LOCAL_TIMEZONE)
        self.store.clock = lambda: now
        draft = self.work("预约时间已过")
        revision = self.store.update_draft(draft["id"], {"expected_revision": 1, "publication": {
            "mode": "platform_scheduled", "date": "2031-02-05"}})["revision"]
        task = self.store.create_plan({"work_id": draft["id"], "expected_revision": revision,
                                       "idempotency_key": uuid4().hex})["id"]
        self.assertEqual(self.get_queue("?state=awaiting_start")["items"][0]["id"], task)
        now += timedelta(days=2)
        self.assertEqual(self.get_queue("?state=awaiting_start")["items"], [])
        projected, = self.get_queue("?state=expired")["items"]
        self.assertEqual((projected["id"], projected["state"]), (task, "expired"))

    def test_related_work_scope_and_library_link_count_only_existing_open_plans(self):
        work = self.work("待处理和历史混合")
        unrelated = self.plan("另一条作品")

        def make_plan(account):
            return self.store.create_plan({"work_id": work["id"], "account_id": account,
                                           "expected_revision": work["revision"], "idempotency_key": uuid4().hex})["id"]

        accepted = make_plan(self.account)
        attempt = self.claim(accepted)
        self.store.advance_execution(accepted, attempt, "submitting")
        self.store.complete_execution(accepted, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        cancelled = make_plan(self.account_for("queue_related_cancelled"))
        self.store.cancel_task(cancelled, {"expected_revision": 1})
        account = self.account_for("queue_related_waiting")
        live = make_plan(account)

        self.assertTrue(self.store.state("drafts", work["id"])["drafts"][0]["has_related_queue_entries"])
        filtered = self.get_queue(f"?work_id={work['id']}&limit=1&include_accounts=1")
        self.assertEqual(filtered["counts"], {"processing": 1, "completed": 0})
        self.assertEqual(filtered["items"][0]["id"], live)
        self.assertEqual([option["id"] for option in filtered["account_options"]], [account])
        self.assertEqual(self.get_queue(f"?work_id={work['id']}&section=completed")["items"], [])
        self.assertIn(unrelated, {item["id"] for item in self.get_queue()["items"]})
        self.assertEqual(self.get_queue("?work_id=wrong", expected=422)["field"], "work_id")

        self.store.cancel_task(live, {"expected_revision": 1})
        self.assertFalse(self.store.state("drafts", work["id"])["drafts"][0]["has_related_queue_entries"])
        self.assertEqual(self.get_queue(f"?work_id={work['id']}")["items"], [])

    def test_resume_while_claiming_stopped_preserves_confirmed_scope_and_replay(self):
        start, exclude = self.plan("仅继续这条"), self.plan("其他稿件保持等待")
        for task in (start, exclude):
            self.store.start_plan(task, {"expected_revision": 1})
        self.store.configure_execution({"enabled": False})
        queue = self.get_queue("?state=queued")
        self.assertFalse(queue["claiming_enabled"])
        self.assertEqual({item["id"] for item in queue["items"]}, {start, exclude})
        revision = next(item["control_revision"] for item in queue["items"] if item["id"] == start)
        request = {"expected_revision": revision, "only_if_claiming_stopped": True, "idempotency_key": uuid4().hex}
        outcome = self.store.start_plan(start, request)
        self.assertEqual(self.store.start_plan(start, request), outcome)
        self.assertTrue(self.get_queue()["claiming_enabled"])
        waiting, = self.get_queue("?state=awaiting_start")["items"]
        self.assertEqual(waiting["id"], exclude)
        with self.assertRaises(DomainError) as conflict:
            self.store.start_plan(exclude, {**request, "expected_revision": waiting["control_revision"],
                                            "idempotency_key": uuid4().hex})
        self.assertEqual(conflict.exception.code, "claiming_state_changed")
        self.assertEqual(self.store.claim_execution()["id"], start)

    def test_batch_resume_does_not_restore_unselected_prior_grants(self):
        tasks = [self.plan(name) for name in ("只继续甲", "只继续乙", "暂不继续丙")]
        for task in tasks:
            self.store.start_plan(task, {"expected_revision": 1})
        self.store.configure_execution({"enabled": False})
        revisions = {item["id"]: item["control_revision"] for item in self.get_queue()["items"]}
        request = {"only_if_claiming_stopped": True, "idempotency_key": uuid4().hex,
                   "items": [{"id": task, "expected_revision": revisions[task]} for task in tasks[:2]]}
        result = self.store.batch_plan_action("start", request)
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(self.store.batch_plan_action("start", request), result)
        self.assertEqual({item["id"] for item in self.get_queue("?state=queued")["items"]}, set(tasks[:2]))
        self.assertEqual(self.get_queue("?state=awaiting_start")["items"][0]["id"], tasks[2])

    def test_batch_filter_counts_completed_and_failed_members_for_that_confirmation(self):
        accepted, failed = self.work("首批接收"), self.work("首批未建单")
        valid = {"work_id": accepted["id"], "account_id": self.account, "expected_revision": accepted["revision"]}
        invalid = {"work_id": failed["id"], "account_id": self.account, "expected_revision": 0}
        first = self.store.create_batch({"targets": [valid, invalid], "start": True, "idempotency_key": uuid4().hex},
                                        strict_targets=True)
        task = first["items"][0]["task_id"]
        attempt = self.store.claim_execution()["attempt_id"]
        self.store.advance_execution(task, attempt, "submitting")
        self.store.complete_execution(task, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        second = self.store.create_batch({"targets": [{**invalid, "expected_revision": failed["revision"]}],
                                          "idempotency_key": uuid4().hex}, strict_targets=True)
        self.assertEqual(self.get_queue()["items"][0]["id"], second["items"][0]["task_id"])
        first_batch = f"?batch_id={first['batch_id']}"
        processing = self.get_queue(first_batch + "&limit=1")
        self.assertEqual(processing["counts"], {"processing": 1, "completed": 1})
        self.assertEqual(processing["items"][0]["state"], "not_created")
        self.assertEqual(self.get_queue(first_batch + "&offset=1")["items"], [])
        self.assertEqual(self.get_queue(first_batch + "&section=completed")["items"][0]["id"], task)
        self.assertEqual(self.get_queue("?batch_id=" + second["batch_id"])["counts"], {"processing": 1, "completed": 0})
        self.assertEqual(self.get_queue("?batch_id=other", expected=422)["field"], "batch_id")

    def test_completed_history_pages_original_batches_and_only_reads_expanded_members(self):
        other = self.account_for("group_fixture_other")
        older_works = [self.store.create_work({"title": name, "account_id": account, "asset_ids": [self.asset],
                                              "category_path": [folder]})
                       for name, account, folder in (("旧批甲", self.account, "旧目录"), ("旧批乙", other, "另一目录"))]
        newer_work = self.work("新批甲", other)

        def batch_for(works):
            batch = self.store.create_batch({"items": [{"id": work["id"], "expected_revision": work["revision"]} for work in works],
                                             "start": False, "idempotency_key": uuid4().hex})
            self.assertEqual(batch["succeeded"], len(works))
            return batch["batch_id"], [item["task_id"] for item in batch["items"]]

        older, (old_first, old_second) = batch_for(older_works)
        newer, (new_first,) = batch_for([newer_work])
        legacy = self.plan("无批次的旧稿件")
        for task, hour in ((old_first, 13), (old_second, 11), (new_first, 12), (legacy, 14)):
            self.store.save_receipt({"task_id": task, "status": "submitted", "submitted_at": f"2026-11-03T{hour}:00:00+08:00"})
        older_created = "2026-11-01T09:00:00+08:00"
        newer_created = "2026-11-02T09:00:00+08:00"
        with self.store.write() as db:
            db.executemany("UPDATE publication_batches SET created_at=? WHERE id=?", ((older_created, older), (newer_created, newer)))
            db.execute("""INSERT INTO publication_batch_selections(batch_id,selection_key,work_id,account_id,task_id,work_label,account_label,result)
                SELECT ?,selection_key,work_id,account_id,task_id,work_label,account_label,result
                FROM publication_batch_selections WHERE batch_id=? AND task_id=?""", (newer, older, old_second))

        flat = self.get_queue("?section=completed")
        self.assertNotIn("groups", flat)
        self.assertEqual([item["id"] for item in flat["items"]], [legacy, old_first, new_first, old_second])
        direct = self.get_queue(f"?section=completed&batch_id={newer}")
        self.assertEqual([item["id"] for item in direct["items"]], [new_first, old_second])

        grouped = "?section=completed&group_batches=1&limit=1&member_limit=1"
        recent = self.get_queue(grouped)
        self.assertEqual((recent["group_total"], recent["counts"]["completed"]), (3, 4))
        self.assertEqual(recent["groups"], [{"id": newer, "created_at": newer_created, "total": 1}])
        self.assertEqual((recent["expanded_group"], recent["items"][0]["id"]), (newer, new_first))
        closed = self.get_queue(grouped + "&expanded_group=none")
        self.assertIsNone(closed["expanded_group"])
        self.assertEqual(closed["items"], [])

        history = self.get_queue(grouped + "&offset=1")
        self.assertEqual(history["groups"], [{"id": older, "created_at": older_created, "total": 2}])
        self.assertIsNone(history["expanded_group"])
        self.assertEqual(history["items"], [])
        old_page = self.get_queue(grouped + f"&offset=1&expanded_group={older}&member_offset=1")
        self.assertEqual((old_page["offset"], old_page["member_offset"], old_page["member_limit"]), (1, 1, 1))
        self.assertEqual((old_page["expanded_group"], old_page["items"][0]["id"]), (older, old_second))
        unbatched = self.get_queue(grouped + "&offset=2&expanded_group=legacy")
        self.assertEqual(unbatched["groups"], [{"id": "legacy", "created_at": None, "total": 1}])
        self.assertEqual([item["id"] for item in unbatched["items"]], [legacy])

        filtered = self.get_queue(grouped + "&" + urlencode({"account_id": self.account, "include_accounts": "1",
                                                             "folder_path": json.dumps(["旧目录"])}))
        self.assertEqual(filtered["groups"], [{"id": older, "created_at": older_created, "total": 1}])
        self.assertEqual((filtered["group_total"], filtered["counts"]["completed"]), (1, 1))
        self.assertEqual([item["id"] for item in filtered["items"]], [old_first])
        self.assertEqual({account["id"] for account in filtered["account_options"]}, {self.account, other})

        legacy_only = self.get_queue(grouped + "&" + urlencode({"account_id": self.account, "folder_path": "[]"}))
        self.assertEqual(legacy_only["groups"], [{"id": "legacy", "created_at": None, "total": 1}])
        self.assertIsNone(legacy_only["expanded_group"])
        self.assertEqual(legacy_only["items"], [])

        self.assertTrue(self.remove(old_page["items"])["items"][0]["ok"])
        retained = self.get_queue(grouped + f"&offset=1&expanded_group={older}&member_offset=1")
        self.assertEqual((retained["expanded_group"], retained["member_offset"]), (older, 0))
        self.assertEqual([item["id"] for item in retained["items"]], [old_first])
        self.assertEqual(self.get_queue(grouped + "&offset=99")["group_total"], 3)

    def test_completed_history_grouping_rejects_incompatible_scopes_and_invalid_paging(self):
        for query, field in (("?group_batches=1", "group_batches"),
                             (f"?section=completed&group_batches=1&batch_id={uuid4().hex}", "group_batches"),
                             ("?section=completed&group_batches=1&expanded_group=other", "expanded_group"),
                             ("?section=completed&group_batches=1&member_limit=201", "member_limit")):
            with self.subTest(query=query):
                self.assertEqual(self.get_queue(query, expected=422)["field"], field)

    def test_publication_window_matches_draft_validation_and_preserves_old_date_on_copy_edit(self):
        current = datetime(2031, 2, 4, 23, 11, tzinfo=LOCAL_TIMEZONE)
        self.store.clock = lambda: current
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)) as connection:
            connection.request("GET", "/api/v4/publication-window", headers={
                "X-Workspace-Token": self.server.workspace_token})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            bounds = json.loads(response.read())
        self.assertEqual((bounds["min_date"], bounds["max_date"]), ("2031-02-05", "2031-02-18"))
        draft = self.work("使用平台时间窗")
        bad_date = {"mode": "platform_scheduled", "date": "2031-02-04"}
        with self.assertRaises(DomainError) as out_of_range:
            self.store.update_draft(draft["id"], {"expected_revision": 1, "publication": bad_date})
        self.assertEqual(out_of_range.exception.field, "publication")
        allowed = {"mode": "platform_scheduled", "date": bounds["min_date"]}
        saved = self.store.update_draft(draft["id"], {"expected_revision": 1, "publication": allowed})
        current += timedelta(days=3)
        revised = self.store.update_draft(draft["id"], {"expected_revision": saved["revision"], "body": "只修改文案"})
        result, = self.store.state("drafts", revised["id"])["drafts"]
        self.assertEqual(result["publication"], allowed)
        self.assertEqual(result["body"], "只修改文案")
