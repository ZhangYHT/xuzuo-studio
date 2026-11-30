"""Screenshot leases use owned SQLite fixtures and never open a browser."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from workbench.errors import DomainError
from workbench.evidence_queue import ReceiptCaptures, capture_target
from workbench.store import Store


POST_ID = "7700000000000000001"
OTHER_ID = "7700000000000000002"
IDENTITY = {"handle": "fixture-capture-account", "sec_uid": "fixture-capture-sec"}


class MemoryCredentials:
    def put(self, target, value):
        raise AssertionError("capture tests have no credentials")

    def get(self, target):
        raise AssertionError("capture tests have no credentials")


class ReceiptCaptureTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="capture-queue-", dir=root)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        vault = patch("workbench.credentials.WindowsCredentials._api", side_effect=AssertionError("no Windows Vault in capture fixtures"))
        vault.start()
        self.addCleanup(vault.stop)
        self.store = Store(self.directory, credentials=MemoryCredentials())
        self.current = datetime(2026, 11, 11, 1, tzinfo=timezone.utc)
        self.captures = ReceiptCaptures(self.store, clock=lambda: self.current, process_alive=lambda pid: True)
        self.account_id = self.store.add_account({"name": "自造截图账号"})

    def receipt(self, *, source="platform", kind="video", url="", post_id=POST_ID,
                identity=IDENTITY, account_id=None, platform_publish_at=None):
        account_id = account_id or self.account_id
        receipt_id, task_id = uuid.uuid4().hex, uuid.uuid4().hex
        snapshot = {"title": "自造截图作品", "kind": kind, "publisher_identity": identity}
        content = {"source": source, "snapshot": snapshot, "account_id": account_id,
                   "url": url, "screenshots": [], "status": "submitted"}
        if post_id:
            content["platform_post_id"] = post_id
        if platform_publish_at is not None:
            content["platform_publish_at"] = platform_publish_at
        task = {"id": task_id, "account_id": account_id}
        stamp = self.current.isoformat()
        with self.store.write() as db:
            db.execute("INSERT INTO tasks(id,draft_id,revision,account_id,snapshot,status,created_at,account_name) VALUES(?,?,1,?,?,'recorded',?,?)",
                       (task_id, "fixture-work-" + task_id, account_id, json.dumps(snapshot), stamp, "自造截图账号"))
            db.execute("INSERT INTO receipts(id,task_id,content,created_at) VALUES(?,?,?,?)",
                       (receipt_id, task_id, json.dumps(content), stamp))
            self.captures.record_submission(db, task, content, receipt_id)
        return receipt_id

    def job(self, receipt_id):
        with self.store.connect() as db:
            return next((item for item in self.captures.state(db) if item["receipt_id"] == receipt_id), None)

    def content(self, receipt_id):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM receipts WHERE id=?", (receipt_id,)).fetchone()
            return {**dict(row), "content": json.loads(row["content"])}

    def change(self, receipt_id, **changes):
        with self.store.write() as db:
            row = db.execute("SELECT content FROM receipts WHERE id=?", (receipt_id,)).fetchone()
            content = {**json.loads(row[0]), **changes}
            db.execute("UPDATE receipts SET content=?,revision=revision+1 WHERE id=?", (json.dumps(content), receipt_id))

    def asset(self):
        return {"id": uuid.uuid4().hex, "file": "fixture-capture.png", "mime": "image/png", "name": "自造截图.png"}

    def test_only_platform_video_automatically_queues_and_missing_link_stays_idle(self):
        video = self.receipt(post_id=None)
        image = self.receipt(kind="image")
        manual = self.receipt(source="manual")
        self.assertEqual(self.job(video)["state"], "waiting_link")
        self.assertIsNone(self.job(video)["next_attempt_at"])
        self.assertIsNone(self.job(image))
        self.assertIsNone(self.job(manual))
        for _ in range(3):
            self.assertIsNone(self.captures.claim())
        self.assertEqual(self.job(video)["attempts"], 0)
        self.change(video, url=f"https://www.douyin.com/video/{POST_ID}")
        self.captures.schedule(video)
        self.assertEqual(self.captures.claim()["receipt_id"], video)

    def test_submission_job_insert_rolls_back_with_receipt_and_repeat_is_idempotent(self):
        receipt_id = self.receipt()
        before = self.job(receipt_id)
        content = self.content(receipt_id)
        with self.store.write() as db:
            self.captures.record_submission(db, {"account_id": self.account_id}, content["content"], receipt_id)
        self.assertEqual(self.job(receipt_id), before)
        with self.assertRaises(RuntimeError):
            with self.store.write() as db:
                self.captures.record_submission(db, {"account_id": self.account_id}, content["content"], "fixture-aborted")
                raise RuntimeError("fixture transaction aborted")
        self.assertIsNone(self.job("fixture-aborted"))

    def test_receipt_change_wakes_only_existing_link_jobs_and_keeps_running_or_done(self):
        waiting = self.receipt(post_id=None)
        malformed = self.receipt(url="https://v.douyin.com/fixture/")
        manual = self.receipt(source="manual", kind="image", post_id=None)
        for receipt_id, kind in [(waiting, "video"), (malformed, "video"), (manual, "image")]:
            with self.store.write() as db:
                row = db.execute("SELECT content FROM receipts WHERE id=?", (receipt_id,)).fetchone()
                content = {**json.loads(row[0]), "url": f"https://www.douyin.com/{'video' if kind == 'video' else 'note'}/{POST_ID}"}
                db.execute("UPDATE receipts SET content=? WHERE id=?", (json.dumps(content), receipt_id))
                self.captures.receipt_changed(db, receipt_id)
        self.assertEqual(self.job(waiting)["state"], "queued")
        self.assertEqual(self.job(malformed)["state"], "queued")
        self.assertIsNone(self.job(manual))
        running = self.captures.claim()
        with self.store.write() as db:
            self.assertEqual(self.captures.receipt_changed(db, running["receipt_id"])["lease_id"], running["lease_id"])
        self.captures.complete(running, self.asset(), self.current.isoformat())
        with self.store.write() as db:
            self.assertEqual(self.captures.receipt_changed(db, running["receipt_id"])["state"], "done")
        self.assertEqual(len(self.content(running["receipt_id"])["content"]["screenshots"]), 1)
        failed = self.captures.claim()
        self.captures.fail(failed, "明确的权限失败", terminal=True)
        with self.store.write() as db:
            self.assertEqual(self.captures.receipt_changed(db, failed["receipt_id"])["state"], "needs_attention")

    def test_manual_image_can_explicitly_schedule_with_frozen_identity_and_channel(self):
        receipt_id = self.receipt(source="manual", kind="image")
        self.store.configure_execution({"channel": "chrome"})
        self.captures.schedule(receipt_id)
        job = self.captures.claim()
        self.assertEqual(job["url"], f"https://www.douyin.com/note/{POST_ID}")
        self.assertEqual(job["expected_identity"], IDENTITY)
        self.assertEqual(job["channel"], "chrome")
        self.assertEqual(job["receipt_revision"], 1)
        self.assertEqual(job["attempts"], 1)
        self.assertTrue(job["lease_id"])
        self.assertEqual(self.captures.schedule(receipt_id)["lease_id"], job["lease_id"])

    def test_missing_identity_needs_attention_and_legacy_fallback_is_rechecked(self):
        receipt_id = self.receipt(identity={})
        self.assertIsNone(self.captures.claim())
        self.assertEqual(self.job(receipt_id)["state"], "needs_attention")
        self.store.integration.bind_account(self.account_id, {"expected_revision": 1, "handle": "fixture-old-binding"})
        self.captures.schedule(receipt_id)
        job = self.captures.claim()
        self.assertEqual(job["expected_identity"], {"handle": "fixture-old-binding"})
        with self.assertRaises(DomainError) as locked:
            self.store.integration.bind_account(self.account_id, {"expected_revision": 2, "handle": "fixture-new-binding"})
        self.assertEqual(locked.exception.code, "account_locked")
        # A stale external writer can bypass today's account lock. Completion
        # must still verify the frozen fallback identity before accepting bytes.
        with self.store.write() as db:
            identity = self.store.integration.identity(db, self.account_id)
            identity["handle"] = "fixture-new-binding"
            db.execute("UPDATE account_links SET content=? WHERE account_id=?", (json.dumps(identity), self.account_id))
        with self.assertRaises(DomainError) as changed:
            self.captures.complete(job, self.asset(), self.current.isoformat())
        self.assertEqual(changed.exception.code, "capture_target_changed")
        self.assertEqual(self.content(receipt_id)["content"]["screenshots"], [])

    def test_claim_excludes_inactive_accounts_and_running_publication_or_capture(self):
        first = self.receipt()
        second = self.receipt()
        with self.store.write() as db:
            db.execute("UPDATE accounts SET status='paused' WHERE id=?", (self.account_id,))
        self.assertIsNone(self.captures.claim())
        with self.store.write() as db:
            db.execute("UPDATE accounts SET status='active' WHERE id=?", (self.account_id,))
            task_id = db.execute("SELECT task_id FROM receipts WHERE id=?", (first,)).fetchone()[0]
            stamp = self.current.isoformat()
            db.execute("INSERT INTO execution_attempts(id,task_id,account_id,status,phase,owner_pid,heartbeat_at,started_at) VALUES('fixture-running',?,?,'running','checking_identity',1,?,?)",
                       (task_id, self.account_id, stamp, stamp))
        self.assertIsNone(self.captures.claim())
        with self.store.write() as db:
            db.execute("UPDATE execution_attempts SET status='submitted'")
        claimed = self.captures.claim()
        self.assertIsNotNone(claimed)
        self.assertIsNone(self.captures.claim())
        another = self.store.add_account({"name": "自造第二截图账号"})
        other_receipt = self.receipt(account_id=another)
        self.assertIsNone(self.captures.claim(), "Another account must wait for the global browser slot")
        with self.store.write() as db:
            db.execute("UPDATE receipt_capture_jobs SET state='done' WHERE receipt_id=?", (claimed["receipt_id"],))
        next_job = self.captures.claim()
        self.assertIsNotNone(next_job)
        self.assertNotEqual(next_job["receipt_id"], claimed["receipt_id"])
        with self.store.write() as db:
            db.execute("UPDATE receipt_capture_jobs SET state='done' WHERE receipt_id=?", (next_job["receipt_id"],))
        last_job = self.captures.claim()
        self.assertEqual({claimed["receipt_id"], next_job["receipt_id"], last_job["receipt_id"]}, {first, second, other_receipt})

    def test_two_store_connections_atomically_claim_one_per_account(self):
        self.receipt()
        self.receipt()
        second = Store(self.directory, credentials=MemoryCredentials())
        other = ReceiptCaptures(second, clock=lambda: self.current)
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda queue: queue.claim(), [self.captures, other]))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_completion_appends_atomically_preserves_user_attachment_and_submission_state(self):
        receipt_id = self.receipt()
        job = self.captures.claim()
        existing = self.asset()
        self.store.receipt_attachments(receipt_id, {"expected_attachments_revision": 1}, [existing])
        self.change(receipt_id, note="截图时更新的备注")
        screenshot = self.asset()
        result = self.captures.complete(job, screenshot, self.current.isoformat())
        saved = self.content(receipt_id)
        self.assertEqual(result["attachments_revision"], 3)
        self.assertEqual(saved["revision"], 2)
        self.assertEqual([asset["id"] for asset in saved["content"]["screenshots"]], [existing["id"], screenshot["id"]])
        self.assertEqual(saved["content"]["status"], "submitted")
        self.assertEqual(saved["content"]["note"], "截图时更新的备注")
        self.assertEqual(self.job(receipt_id)["state"], "done")
        with self.store.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM media_assets WHERE id=?", (screenshot["id"],)).fetchone())
        self.assertEqual(self.captures.complete(job, screenshot, self.current.isoformat()), result)
        self.assertEqual(self.content(receipt_id), saved)
        with self.assertRaises(DomainError) as stale:
            self.captures.complete(job, self.asset(), self.current.isoformat())
        self.assertEqual(stale.exception.code, "capture_stale")
        self.assertEqual(self.content(receipt_id)["attachments_revision"], 3)

    def test_registration_failure_rolls_back_asset_receipt_and_job_completion(self):
        receipt_id = self.receipt()
        job, asset = self.captures.claim(), self.asset()
        register = self.store._register_assets

        def interrupted(db, assets):
            register(db, assets)
            raise RuntimeError("fixture registration failure")

        with patch.object(self.store, "_register_assets", side_effect=interrupted), self.assertRaises(RuntimeError):
            self.captures.complete(job, asset, self.current.isoformat())
        self.assertEqual(self.job(receipt_id)["state"], "running")
        self.assertEqual(self.content(receipt_id)["content"]["screenshots"], [])
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM media_assets WHERE id=?", (asset["id"],)).fetchone())
        self.assertEqual(self.captures.complete(job, asset, self.current.isoformat())["state"], "done")

    def test_url_change_rejects_old_evidence_but_filling_same_id_link_is_allowed(self):
        receipt_id = self.receipt()
        job = self.captures.claim()
        self.change(receipt_id, url=f"https://www.douyin.com/video/{POST_ID}")
        self.assertEqual(self.captures.complete(job, self.asset(), self.current.isoformat())["state"], "done")
        second = self.receipt(url=f"https://www.douyin.com/video/{POST_ID}")
        job = self.captures.claim()
        self.change(second, url=f"https://www.douyin.com/video/{OTHER_ID}", platform_post_id=OTHER_ID)
        with self.assertRaises(DomainError) as changed:
            self.captures.complete(job, self.asset(), self.current.isoformat())
        self.assertEqual(changed.exception.code, "capture_target_changed")
        self.assertEqual(self.job(second)["state"], "needs_attention")
        self.assertEqual(self.content(second)["content"]["screenshots"], [])

    def test_bounded_failures_back_off_and_explicit_retry_resets_budget(self):
        receipt_id = self.receipt()
        for attempt, delay in enumerate([30, 120, 600, None], start=1):
            job = self.captures.claim()
            self.assertEqual(job["attempts"], attempt)
            failed = self.captures.fail(job, "自造截图失败")
            if delay is None:
                self.assertEqual(failed["state"], "needs_attention")
                self.assertIsNone(failed["next_attempt_at"])
            else:
                self.assertEqual(datetime.fromisoformat(failed["next_attempt_at"]), self.current + timedelta(seconds=delay))
                self.assertIsNone(self.captures.claim())
                self.current += timedelta(seconds=delay)
        self.captures.schedule(receipt_id)
        self.assertEqual(self.captures.claim()["attempts"], 1)

    def test_scheduled_video_keeps_all_attempts_until_actual_publication_minute(self):
        publication = self.current + timedelta(days=2, minutes=17)
        receipt_id = self.receipt(platform_publish_at=publication.astimezone(timezone(timedelta(hours=8))).isoformat())
        self.assertEqual(datetime.fromisoformat(self.job(receipt_id)["next_attempt_at"]), publication)
        for elapsed in (0, 30, 150, 750):
            self.current = publication - timedelta(days=2, minutes=17) + timedelta(seconds=elapsed)
            self.assertIsNone(self.captures.claim())
            self.assertEqual(self.job(receipt_id)["attempts"], 0)
        self.current = publication - timedelta(microseconds=1)
        self.assertIsNone(self.captures.claim())
        self.current = publication
        for attempt, delay in enumerate((30, 120, 600, None), start=1):
            claimed = self.captures.claim()
            self.assertEqual(claimed["attempts"], attempt)
            failed = self.captures.fail(claimed, "公开后页面仍待显示")
            if delay is not None:
                self.assertEqual(datetime.fromisoformat(failed["next_attempt_at"]), self.current + timedelta(seconds=delay))
                self.current += timedelta(seconds=delay)
            else:
                self.assertEqual(failed["state"], "needs_attention")

    def test_future_legacy_jobs_do_not_block_an_immediate_receipt(self):
        publication = self.current + timedelta(days=1)
        future = self.receipt(platform_publish_at=publication.isoformat())
        with self.store.write() as db:
            db.execute("UPDATE receipt_capture_jobs SET next_attempt_at=? WHERE receipt_id=?",
                       ((self.current - timedelta(seconds=1)).isoformat(), future))
        immediate = self.receipt()
        self.assertEqual(self.captures.claim()["receipt_id"], immediate)
        self.assertEqual(self.job(future)["attempts"], 0)
        self.assertEqual(datetime.fromisoformat(self.job(future)["next_attempt_at"]), publication)

    def test_legacy_queued_and_retry_wait_across_restart_and_refund_proven_early_attempts(self):
        publication = self.current + timedelta(days=1)
        for state in ("queued", "retry"):
            with self.subTest(state=state):
                receipt_id = self.receipt(platform_publish_at=publication.isoformat())
                with self.store.write() as db:
                    db.execute("UPDATE receipt_capture_jobs SET state=?,attempts=3,started_at=?,next_attempt_at=?,error_code='capture_failed' WHERE receipt_id=?",
                               (state, self.current.isoformat(), self.current.isoformat(), receipt_id))
                reopened_store = Store(self.directory, credentials=MemoryCredentials())
                restarted = ReceiptCaptures(reopened_store, clock=lambda: self.current)
                self.assertIsNone(restarted.claim())
                self.assertEqual(self.job(receipt_id)["attempts"], 0)
                self.assertEqual(datetime.fromisoformat(self.job(receipt_id)["next_attempt_at"]), publication)
        self.current = publication
        reopened_store = Store(self.directory, credentials=MemoryCredentials())
        restarted = ReceiptCaptures(reopened_store, clock=lambda: self.current)
        for _ in range(2):
            claimed = restarted.claim()
            self.assertEqual(claimed["attempts"], 1)
            restarted.complete(claimed, self.asset(), self.current.isoformat())

    def test_legacy_retry_refund_after_publication_requires_a_known_early_start(self):
        publication = self.current - timedelta(minutes=1)
        for started, expected_attempts in ((publication - timedelta(seconds=1), 1),
                                            (publication + timedelta(seconds=1), 4), (None, 4)):
            with self.subTest(started=started):
                receipt_id = self.receipt(platform_publish_at=publication.isoformat())
                with self.store.write() as db:
                    db.execute("UPDATE receipt_capture_jobs SET state='retry',attempts=3,started_at=?,next_attempt_at=? WHERE receipt_id=?",
                               (started.isoformat() if started else None, self.current.isoformat(), receipt_id))
                claimed = self.captures.claim()
                self.assertEqual(claimed["receipt_id"], receipt_id)
                self.assertEqual(claimed["attempts"], expected_attempts)
                self.captures.complete(claimed, self.asset(), self.current.isoformat())

    def test_link_correction_and_explicit_retry_wait_for_publication(self):
        publication = self.current + timedelta(days=1)
        waiting = self.receipt(post_id=None, platform_publish_at=publication.isoformat())
        malformed = self.receipt(url="https://v.douyin.com/fixture/", platform_publish_at=publication.isoformat())
        for receipt_id in (waiting, malformed):
            self.change(receipt_id, url=f"https://www.douyin.com/video/{POST_ID}")
            with self.store.write() as db:
                self.captures.receipt_changed(db, receipt_id)
            self.assertEqual(datetime.fromisoformat(self.job(receipt_id)["next_attempt_at"]), publication)
        with self.store.write() as db:
            db.execute("UPDATE receipt_capture_jobs SET state='needs_attention',attempts=4,error_code='capture_failed',next_attempt_at=NULL WHERE receipt_id=?", (waiting,))
        self.assertEqual(self.captures.schedule(waiting)["attempts"], 0)
        self.assertEqual(datetime.fromisoformat(self.job(waiting)["next_attempt_at"]), publication)
        self.assertIsNone(self.captures.claim())

    def test_receipt_time_change_defers_pending_jobs_and_keeps_active_or_finished_ownership(self):
        publication = self.current + timedelta(days=1)
        pending = self.receipt()
        self.change(pending, platform_publish_at=publication.isoformat())
        with self.store.write() as db:
            self.captures.receipt_changed(db, pending)
        self.assertEqual(datetime.fromisoformat(self.job(pending)["next_attempt_at"]), publication)
        self.assertIsNone(self.captures.claim())
        active = self.receipt()
        claimed = self.captures.claim()
        self.change(active, platform_publish_at=publication.isoformat())
        with self.store.write() as db:
            self.captures.receipt_changed(db, active)
        self.assertEqual(self.job(active)["lease_id"], claimed["lease_id"])
        self.captures.complete(claimed, self.asset(), self.current.isoformat())
        with self.store.write() as db:
            self.captures.receipt_changed(db, active)
        self.assertEqual(self.job(active)["state"], "done")

    def test_past_or_missing_publication_time_keeps_immediate_capture(self):
        for publication in (None, "", (self.current - timedelta(minutes=1)).isoformat()):
            with self.subTest(publication=publication):
                receipt_id = self.receipt(platform_publish_at=publication)
                claimed = self.captures.claim()
                self.assertEqual(claimed["receipt_id"], receipt_id)
                self.captures.complete(claimed, self.asset(), self.current.isoformat())

    def test_normal_receipt_time_correction_can_advance_or_remove_a_queued_wait(self):
        publication = self.current + timedelta(days=2)
        receipt_id = self.receipt(platform_publish_at=publication.isoformat())
        self.store.captures = self.captures
        earlier = publication - timedelta(days=1)
        updated = self.store.update_receipt(receipt_id, {"expected_revision": 1,
            "submitted_at": self.current.isoformat(), "platform_publish_at": earlier.isoformat()})
        self.assertEqual(datetime.fromisoformat(self.job(receipt_id)["next_attempt_at"]), earlier)
        self.assertIsNone(self.captures.claim())
        self.store.update_receipt(receipt_id, {"expected_revision": updated["revision"], "platform_publish_at": None})
        claimed = self.captures.claim()
        self.assertEqual(claimed["receipt_id"], receipt_id)
        self.assertEqual(claimed["attempts"], 1)

    def test_ambiguous_exhausted_failures_are_not_automatically_restarted(self):
        publication = self.current + timedelta(days=1)
        for error in ("登录需要核对", "账号身份不一致", "作品页暂未显示"):
            with self.subTest(error=error):
                receipt_id = self.receipt(platform_publish_at=publication.isoformat())
                with self.store.write() as db:
                    db.execute("UPDATE receipt_capture_jobs SET state='needs_attention',attempts=4,error=?,error_code='capture_failed',next_attempt_at=NULL,started_at=? WHERE receipt_id=?",
                               (error, self.current.isoformat(), receipt_id))
                    self.captures.receipt_changed(db, receipt_id)
                self.assertEqual(self.captures.recover(), [])
                self.current = publication + timedelta(minutes=1)
                self.assertIsNone(self.captures.claim())
                self.assertEqual(self.job(receipt_id)["state"], "needs_attention")
                self.assertEqual(self.job(receipt_id)["error"], error)

    def test_legacy_running_recovery_waits_and_retains_a_live_lease(self):
        publication = self.current + timedelta(days=1)
        receipt_id = self.receipt()
        claimed = self.captures.claim()
        self.change(receipt_id, platform_publish_at=publication.isoformat())
        with self.store.write() as db:
            db.execute("UPDATE receipt_capture_jobs SET attempts=4 WHERE receipt_id=?", (receipt_id,))
        self.assertEqual(self.captures.recover(), [])
        self.assertEqual(self.job(receipt_id)["lease_id"], claimed["lease_id"])
        dead = ReceiptCaptures(self.store, clock=lambda: self.current, process_alive=lambda pid: False)
        self.assertEqual(dead.recover(), [receipt_id])
        self.assertEqual(self.job(receipt_id)["state"], "retry")
        self.assertEqual(self.job(receipt_id)["attempts"], 0)
        self.assertEqual(datetime.fromisoformat(self.job(receipt_id)["next_attempt_at"]), publication)
        self.assertIsNone(dead.claim())
        self.current = publication
        resumed = dead.claim()
        self.assertEqual(resumed["attempts"], 1)
        self.assertNotEqual(resumed["lease_id"], claimed["lease_id"])

    def test_early_running_failures_refund_only_nonterminal_attempts(self):
        publication = self.current + timedelta(days=1)
        for terminal in (True, False):
            with self.subTest(terminal=terminal):
                receipt_id = self.receipt()
                claimed = self.captures.claim()
                self.change(receipt_id, platform_publish_at=publication.isoformat())
                with self.store.write() as db:
                    db.execute("UPDATE receipt_capture_jobs SET attempts=4 WHERE receipt_id=?", (receipt_id,))
                failed = self.captures.fail(claimed, "账号身份需要核对" if terminal else "预约作品页尚未公开", terminal=terminal)
                self.assertEqual(failed["state"], "needs_attention" if terminal else "retry")
                self.assertEqual(failed["attempts"], 4 if terminal else 0)
                self.assertEqual(failed["next_attempt_at"], None if terminal else publication.isoformat(timespec="microseconds"))
        self.assertIsNone(self.captures.claim())

    def test_receipt_metadata_change_preserves_postpublication_retry_budget_and_backoff(self):
        publication = self.current - timedelta(minutes=1)
        receipt_id = self.receipt(platform_publish_at=publication.isoformat())
        failed = self.captures.fail(self.captures.claim(), "公开后截图暂不可用")
        self.current += timedelta(seconds=10)
        self.change(receipt_id, note="新备注")
        with self.store.write() as db:
            self.captures.receipt_changed(db, receipt_id)
        self.assertEqual(self.job(receipt_id)["attempts"], 1)
        self.assertEqual(self.job(receipt_id)["next_attempt_at"], failed["next_attempt_at"])
        self.assertIsNone(self.captures.claim())

    def test_invalid_legacy_publication_time_requires_correction_without_an_attempt(self):
        for value in ("not-a-time", "2026-11-12T12:00:00", 123):
            with self.subTest(value=value):
                receipt_id = self.receipt(platform_publish_at=value)
                self.assertEqual(self.job(receipt_id)["state"], "needs_attention")
                self.assertEqual(self.job(receipt_id)["error_code"], "capture_time_invalid")
                self.assertEqual(self.job(receipt_id)["attempts"], 0)
        legacy = self.receipt()
        self.change(legacy, platform_publish_at="invalid-legacy-time")
        self.assertIsNone(self.captures.claim())
        self.assertEqual(self.job(legacy)["error_code"], "capture_time_invalid")
        publication = self.current + timedelta(days=1)
        self.change(legacy, platform_publish_at=publication.isoformat())
        with self.store.write() as db:
            self.captures.receipt_changed(db, legacy)
        self.assertEqual(self.job(legacy)["state"], "queued")
        self.assertEqual(datetime.fromisoformat(self.job(legacy)["next_attempt_at"]), publication)

    def test_explicit_scheduled_image_capture_waits_for_the_actual_public_time(self):
        publication = self.current + timedelta(days=1)
        receipt_id = self.receipt(source="manual", kind="image", platform_publish_at=publication.isoformat())
        self.captures.schedule(receipt_id)
        self.assertIsNone(self.captures.claim())
        self.assertEqual(self.job(receipt_id)["attempts"], 0)
        self.current = publication
        self.assertEqual(self.captures.claim()["receipt_id"], receipt_id)

    def test_requested_publication_day_does_not_invent_an_actual_public_minute(self):
        receipt_id = self.receipt()
        content = self.content(receipt_id)["content"]
        day = (self.current + timedelta(days=1)).date().isoformat()
        self.change(receipt_id, requested_publish_date=day,
                    snapshot={**content["snapshot"], "publication": {"mode": "platform_scheduled", "date": day}})
        self.assertEqual(self.captures.claim()["receipt_id"], receipt_id)

    def test_recovery_preserves_live_owner_and_old_lease_cannot_finish(self):
        receipt_id = self.receipt()
        old = self.captures.claim()
        self.assertEqual(self.captures.recover(), [])
        self.current += timedelta(seconds=80)
        self.captures.heartbeat(old)
        self.current += timedelta(seconds=80)
        self.assertEqual(self.captures.recover(), [])
        self.current += timedelta(seconds=11)
        self.assertEqual(self.captures.recover(), [], "A live browser owner retains the global slot even with an old heartbeat")
        dead = ReceiptCaptures(self.store, clock=lambda: self.current, process_alive=lambda pid: False)
        self.assertEqual(dead.recover(), [receipt_id])
        self.current += timedelta(seconds=30)
        new = self.captures.claim()
        self.assertNotEqual(new["lease_id"], old["lease_id"])
        for action in (lambda: self.captures.complete(old, self.asset(), self.current.isoformat()),
                       lambda: self.captures.fail(old, "旧任务错误"), lambda: self.captures.heartbeat(old)):
            with self.assertRaises(DomainError) as stale:
                action()
            self.assertEqual(stale.exception.code, "capture_stale")
        self.assertEqual(dead.recover(), [receipt_id])
        self.assertEqual(self.job(receipt_id)["state"], "retry")

    def test_reused_live_pid_releases_capture_and_rejects_old_observation(self):
        receipt_id = self.receipt()
        old = self.captures.claim()
        with self.store.write() as db:
            db.execute("UPDATE receipt_capture_jobs SET owner_started_us=1 WHERE receipt_id=?", (receipt_id,))
        self.assertEqual(self.captures.recover(), [receipt_id])
        self.assertEqual(self.job(receipt_id)["state"], "retry")
        with self.assertRaises(DomainError) as stale:
            self.captures.complete(old, self.asset(), self.current.isoformat())
        self.assertEqual(stale.exception.code, "capture_stale")

    def test_noncanonical_links_and_mismatched_types_are_explicit_attention(self):
        links = ["https://v.douyin.com/fixture/", f"https://douyin.com/video/{POST_ID}",
                 f"https://www.douyin.com/video/{POST_ID}?tracking=fixture", "https://other.invalid/fixture",
                 f"https://www.douyin.com/note/{POST_ID}"]
        for url in links:
            with self.subTest(url=url):
                receipt_id = self.receipt(url=url)
                self.assertEqual(self.job(receipt_id)["state"], "needs_attention")
                self.assertIsNone(self.job(receipt_id)["next_attempt_at"])
        self.assertIsNone(self.captures.claim())
        self.assertEqual(capture_target({"snapshot": {"kind": "video"}, "platform_post_id": POST_ID})["url"],
                         f"https://www.douyin.com/video/{POST_ID}")


if __name__ == "__main__":
    unittest.main()
