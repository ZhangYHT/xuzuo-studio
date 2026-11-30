"""Two offline channels exercise the same queue, checkpoint fence and receipt transaction."""

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from workbench.channels import DouyinChannel, PublicationChannel
from workbench.errors import DomainError
from workbench.execution import ExecutionWorker
from workbench.publication import LOCAL_TIMEZONE
from workbench.publisher_types import PublicationPaused, SubmissionUncertain
from workbench.store import Store


class OfflineChannel(PublicationChannel):
    platform_id = "sample-b"
    name = "离线渠道 B"
    account_setup = "public_subject"

    def __init__(self):
        self.submissions = []
        self.outcome = "accepted"

    def publisher(self, store, browsers, plan, should_cancel):
        return self

    def publish(self, snapshot, *, expected_identity, on_stage, platform_publish_at, **callbacks):
        if not expected_identity.get("subject") or self.outcome == "login":
            raise PublicationPaused("login_required", "请重新登录离线账号")
        if platform_publish_at:
            raise AssertionError("仅支持立即投稿的渠道收到了平台预约指令")
        on_stage("submitting")
        self.submissions.append(snapshot["title"])
        if self.outcome == "lost":
            raise SubmissionUncertain("受理响应丢失")
        return {"platform_post_id": "fixture/item-" + str(len(self.submissions)),
                "evidence": {"kind": "api_accepted", "request_id": "ack-" + str(len(self.submissions))}}

    def accepted_evidence(self, result):
        evidence = result.get("evidence", {})
        if evidence.get("kind") != "api_accepted" or not evidence.get("request_id"):
            raise DomainError("缺少渠道受理编号", "submission_uncertain", 409)
        return {"kind": "api_accepted", "request_id": evidence["request_id"]}

    def post_id(self, content):
        value = content.get("platform_post_id") or ""
        return value if isinstance(value, str) and value.startswith("fixture/item-") else ""


class OfflineDouyin(DouyinChannel):
    def publisher(self, store, browsers, plan, should_cancel):
        return self

    def publish(self, snapshot, *, on_stage, **callbacks):
        on_stage("scheduling")
        on_stage("submitting")
        return {"evidence": {"kind": "success_toast", "text": "发布成功"}}


class ChannelSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.start = datetime(2031, 2, 1, 9, tzinfo=LOCAL_TIMEZONE)
        self.current = self.start
        self.due = self.start.replace(hour=12) + timedelta(days=1)
        self.b = OfflineChannel()
        self.reopen()
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.a_id = self.store.add_account({"name": "同名", "handle": "fixture"})
        self.b_id = self.store.add_account({"name": "同名", "platform_id": self.b.platform_id, "subject": "fixture"})
        self.asset = {"id": "f"*32, "file": "f.mp4", "name": "f.mp4", "mime": "video/mp4", "url": "/media/f.mp4"}
        (self.root / "media").mkdir(exist_ok=True)
        (self.root / "media" / self.asset["file"]).write_bytes(b"offline-placeholder")
        self.store.register_assets([self.asset])

    def reopen(self):
        self.store = Store(self.root, channels=[OfflineDouyin(), self.b], clock=lambda: self.current, device="offline-device")
        self.worker = ExecutionWorker(self.store, None)

    def work(self, title):
        return self.store.create_work({"kind": "video", "asset_ids": [self.asset["id"]], "title": title})["id"]

    def target(self, work, account=None, **options):
        return {"account_id": account or self.b_id, "work_id": work, "expected_revision": 1,
                "publication": {"mode": "platform_scheduled", "date": self.due.date().isoformat()}, **options}

    def create(self, *targets):
        return self.store.create_batch({"targets": list(targets), "start": True, "idempotency_key": uuid4().hex})

    def tick(self):
        with patch("workbench.execution.dependency_status", return_value={"available": True}):
            return self.worker.tick()

    def task(self, task_id):
        return next(task for task in self.store.state()["tasks"] if task["id"] == task_id)

    def act(self, task_id, action, **options):
        return self.store.task_action(task_id, action, {"expected_revision": self.task(task_id)["control_revision"], **options})

    def test_native_and_local_acceptance_are_independent_across_restart_and_retry(self):
        work = self.work("两渠道")
        result = self.create(self.target(work, self.a_id), self.target(work, local_schedule=True))
        a, b = [item["task_id"] for item in result["items"]]
        self.assertTrue(self.tick())
        self.assertFalse(self.tick())
        self.assertEqual(self.task(a)["status"], "recorded")
        self.assertEqual(self.task(b)["local_due_at"], self.due.isoformat())
        with self.assertRaises(DomainError):
            self.act(b, "configure-schedule", local_schedule=True)
        self.reopen()
        self.store.recover_execution()
        self.current = self.due
        self.b.outcome = "login"
        self.assertTrue(self.tick())
        self.assertEqual(self.task(b)["status"], "paused")
        self.b.outcome = "accepted"
        self.store.start_plan(b, {"expected_revision": self.task(b)["control_revision"]})
        self.assertTrue(self.tick())
        state = self.store.state()
        receipts = {row["platform_id"]: row for row in state["receipts"]}
        self.assertEqual(receipts["douyin"]["platform_publish_at"], self.due.isoformat())
        simulated = receipts[self.b.platform_id]
        self.assertEqual(simulated["platform_post_id"], "fixture/item-1")
        self.assertEqual(simulated["submission_evidence"]["kind"], "api_accepted")
        self.assertEqual(simulated["submitted_at"], self.due.isoformat())
        self.assertIsNone(simulated["platform_publish_at"])
        self.assertEqual([row["receipt_id"] for row in state["integration"]["events"]], [receipts["douyin"]["id"]])
        self.assertEqual([row["receipt_id"] for row in state["captures"]], [receipts["douyin"]["id"]])
        with self.assertRaises(DomainError):
            self.store.captures.schedule(simulated["id"])
        with self.store.connect() as db:
            counts = dict(db.execute("SELECT platform_id,COUNT(*) FROM execution_attempts GROUP BY platform_id"))
        self.assertEqual(counts, {"douyin": 1, self.b.platform_id: 2})

    def test_opt_in_default_unknown_target_and_reschedule_without_authorization(self):
        work = self.work("待选择")
        result = self.create(self.target(work), self.target(work, self.a_id, platform_id="unknown"))
        task = self.task(result["items"][0]["task_id"])
        self.assertEqual((task["execution_method"], task["status"], task["execution_authorized"]), ("needs_choice", "paused", 0))
        self.assertEqual(result["items"][1]["code"], "unknown_platform")
        self.assertFalse(self.tick())
        self.assertNotIn("start", task["allowed_actions"])
        with self.assertRaises(DomainError):
            self.store.start_plan(task["id"], {"expected_revision": task["control_revision"]})
        with self.assertRaises(DomainError):
            self.act(task["id"], "configure-schedule", local_schedule="true")
        self.act(task["id"], "configure-schedule", local_schedule=True, local_due_at=self.due.isoformat())
        self.assertFalse(self.task(task["id"])["execution_authorized"])
        self.assertFalse(self.tick())
        self.act(task["id"], "configure-schedule", publication={"mode": "immediate"}, local_schedule=False)
        ready = self.task(task["id"])
        self.assertEqual((ready["status"], ready["execution_method"], ready["local_due_at"]), ("ready", "immediate", None))
        self.assertFalse(ready["execution_authorized"])
        self.assertFalse(self.tick())

    def test_rate_limit_stops_other_douyin_accounts_without_pausing_an_independent_channel(self):
        self.verify_channel_outage("editor_navigation_rate_limited", "抖音暂时限制访问投稿页（HTTP 429）。",
                                   "已暂停本渠道后续自动接领")

    def test_exhausted_service_outage_stops_douyin_but_keeps_independent_channel(self):
        self.verify_channel_outage("editor_navigation_unavailable", "抖音返回服务异常（HTTP 503）。",
                                   "创作者服务暂不可用，已暂停本渠道后续自动接领")

    def verify_channel_outage(self, code, message, notice):
        other_douyin = self.store.add_account({"name": "另一抖音号", "handle": "fixture-other"})
        first, sibling, independent = [item["task_id"] for item in self.create(
            self.target(self.work("抖音投稿故障"), self.a_id, publication={"mode": "immediate"}),
            self.target(self.work("另一抖音账号"), other_douyin, publication={"mode": "immediate"}),
            self.target(self.work("独立渠道"), publication={"mode": "immediate"}),
        )["items"]]
        claimed = self.store.claim_execution(browser_available=True)
        self.assertEqual(claimed["id"], first)
        self.store.fail_execution(first, claimed["attempt_id"], message, error_code=code)
        self.assertIn(notice, self.task(first)["last_error"])
        self.assertFalse(self.task(sibling)["execution_authorized"])
        self.assertTrue(self.tick())
        self.assertFalse(self.tick())
        self.assertEqual(self.task(independent)["status"], "recorded")
        self.assertEqual(self.b.submissions, ["独立渠道"])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM execution_attempts WHERE task_id=?", (sibling,)).fetchone()[0], 0)

    def test_restart_overdue_requires_explicit_catch_up_or_reschedule(self):
        ids = [item["task_id"] for item in self.create(*(self.target(self.work(str(i)), local_schedule=True) for i in range(2)))["items"]]
        self.current = self.due + timedelta(minutes=3)
        self.reopen()
        self.store.recover_execution()
        self.assertFalse(self.tick())
        self.assertTrue(all(self.task(task)["status"] == "expired" for task in ids))
        self.act(ids[0], "publish-now")
        self.act(ids[1], "configure-schedule", local_schedule=True, local_due_at=(self.current + timedelta(minutes=1)).isoformat())
        self.assertTrue(self.tick())
        self.current += timedelta(minutes=2)
        self.assertFalse(self.tick())
        self.assertEqual(self.b.submissions, ["0"])
        receipt = self.store.state()["receipts"][0]
        self.assertEqual(receipt["snapshot"]["missed_schedule"]["local_due_at"], self.due.isoformat())

    def test_confirmed_catch_up_rechecks_stopped_claiming_and_only_reopens_selected_plan(self):
        expired = self.create(self.target(self.work("需要补发"), local_schedule=True))["items"][0]["task_id"]
        self.current = self.due + timedelta(minutes=3)
        self.reopen()
        self.store.recover_execution()
        other = self.create(self.target(self.work("其他稿件"), publication={"mode": "immediate"}))["items"][0]["task_id"]
        self.assertTrue(self.task(other)["execution_authorized"])
        with self.assertRaises(DomainError) as failure:
            self.act(expired, "publish-now", only_if_claiming_stopped=True)
        self.assertEqual(failure.exception.code, "claiming_state_changed")
        self.assertEqual(self.task(expired)["status"], "expired")

        self.store.configure_execution({"enabled": False})
        self.act(expired, "publish-now", only_if_claiming_stopped=True)
        self.assertTrue(self.task(expired)["execution_authorized"])
        self.assertFalse(self.task(other)["execution_authorized"])
        self.assertTrue(self.tick())
        self.assertFalse(self.tick())
        self.assertEqual(self.b.submissions, ["需要补发"])

    def test_same_minute_serializes_uncertain_does_not_replay_and_next_day_expires(self):
        ids = [item["task_id"] for item in self.create(*(self.target(self.work(str(i)), local_schedule=True) for i in range(3)))["items"]]
        self.current = self.due
        first = self.store.claim_execution()
        self.assertEqual(first["id"], ids[0])
        self.assertIsNone(self.store.claim_execution())
        self.store.fail_execution(first["id"], first["attempt_id"], "预提交暂停")
        self.b.outcome = "lost"
        self.assertTrue(self.tick())
        self.assertEqual(self.task(ids[1])["status"], "unknown")
        self.current += timedelta(days=1)
        self.assertFalse(self.tick())
        self.assertEqual(self.task(ids[2])["status"], "expired")
        self.reopen()
        self.store.recover_execution()
        self.assertFalse(self.tick())
        self.assertEqual(len(self.b.submissions), 1)

    def test_capability_changes_and_forced_native_fallback_do_not_submit(self):
        work = self.work("能力变更")
        result = self.create(self.target(work, self.a_id, local_schedule=True), self.target(work, local_schedule=True))
        self.assertFalse(result["items"][0]["ok"])
        task = result["items"][1]["task_id"]
        self.b.version += 1
        self.current = self.due
        self.assertFalse(self.tick())
        self.assertEqual(self.task(task)["status"], "paused")
        self.assertFalse(self.task(task)["execution_authorized"])
        self.assertFalse(self.b.submissions)

    def test_same_minute_live_queue_keeps_fifo_even_after_long_running_submission(self):
        ids = [item["task_id"] for item in self.create(*(self.target(self.work(str(i)), local_schedule=True) for i in range(3)))["items"]]
        self.assertEqual([self.task(item)["queue_ahead"] for item in ids], [0, 1, 2])
        self.current = self.due
        for index, task in enumerate(ids):
            self.current += timedelta(minutes=index)
            self.assertTrue(self.tick())
            self.assertEqual(self.task(task)["status"], "recorded")
        self.assertFalse(self.tick())
        self.assertEqual(self.b.submissions, ["0", "1", "2"])

    def test_local_crosses_midnight_before_submit_or_capability_changes_mid_upload(self):
        first, second = [item["task_id"] for item in self.create(
            self.target(self.work("跨日"), local_schedule=True), self.target(self.work("规则"), self.a_id))["items"]]
        native = self.store.claim_execution()
        self.assertEqual(native["id"], second)
        self.store.advance_execution(second, native["attempt_id"], "scheduling")
        self.store.channels.require("douyin").platform_scheduling = False
        with self.assertRaises(DomainError) as changed:
            self.store.advance_execution(second, native["attempt_id"], "submitting")
        self.store.fail_execution(second, native["attempt_id"], str(changed.exception), error_code=changed.exception.code)
        self.current = self.due
        local = self.store.claim_execution()
        self.assertEqual(local["id"], first)
        self.current += timedelta(days=1)
        with self.assertRaises(DomainError) as missed:
            self.store.advance_execution(first, local["attempt_id"], "submitting")
        self.store.fail_execution(first, local["attempt_id"], str(missed.exception), error_code=missed.exception.code)
        self.assertEqual(self.task(first)["status"], "expired")
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM execution_attempts WHERE submit_intent_at IS NOT NULL").fetchone()[0], 0)
        self.assertFalse(self.store.state()["receipts"])

    def test_bad_optional_link_keeps_acceptance_and_bad_response_pauses_only_its_plan(self):
        works = [self.work(name) for name in ("未知响应", "坏链接")]
        ids = [item["task_id"] for item in self.create(
            *(self.target(work, publication={"mode": "immediate"}) for work in works))["items"]]
        original = self.b.publish
        def reply(snapshot, **callbacks):
            accepted = original(snapshot, **callbacks)
            return None if snapshot["title"] == "未知响应" else {**accepted, "url": "https://["}
        with patch.object(self.b, "publish", side_effect=reply):
            self.assertTrue(self.tick())
            self.assertTrue(self.tick())
            self.assertFalse(self.tick())
        self.assertEqual([self.task(task)["status"] for task in ids], ["unknown", "recorded"])
        receipt = self.store.state()["receipts"][0]
        self.assertEqual((receipt["url"], receipt["platform_post_id"]), ("", "fixture/item-2"))
