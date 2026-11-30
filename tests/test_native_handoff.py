"""Validate the native cutover against generated database generations."""

from datetime import timedelta
from pathlib import Path
from runpy import run_path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import launcher
from server import WorkbenchServer
from workbench.errors import DomainError
from workbench.runtime import DataDirectoryError
from workbench.store import Store
from workbench.workspace import ENTRY, SCHEMA, inspect_workspace, rollback_report


class DisabledCredentials:
    def get(self, target):
        raise AssertionError("native handoff fixtures cannot read credentials")


class NativeHandoffTests(unittest.TestCase):
    def setUp(self):
        fixtures = Path(__file__).resolve().parents[1] / "output" / "tests"
        fixtures.mkdir(parents=True, exist_ok=True)
        temporary = TemporaryDirectory(prefix="native-handoff-", dir=fixtures)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.initialize_workspace()

    def initialize_workspace(self):
        self.store = self.open_store()
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.account = self.store.add_account({"name": "虚构交接账号"})
        self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "native_handoff_fixture"})
        self.asset = uuid4().hex
        self.store.register_assets([{"id": self.asset, "file": self.asset + ".png", "name": "虚构图片.png", "mime": "image/png"}])

    def open_store(self, **options):
        return Store(self.directory, browser_available=True, credentials=DisabledCredentials(), **options)

    def plan(self, body, *, start=True):
        work = self.store.create_work({"body": body, "account_id": self.account, "asset_ids": [self.asset]})
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                       "idempotency_key": uuid4().hex})
        if start:
            self.store.start_plan(plan["id"], {"expected_revision": 1})
        return plan["id"]

    def task(self, identifier):
        with self.store.connect() as db:
            return dict(db.execute("SELECT * FROM tasks WHERE id=?", (identifier,)).fetchone())

    def execution(self, claim):
        with self.store.connect() as db:
            attempt = db.execute("SELECT * FROM execution_attempts WHERE id=?", (claim["attempt_id"],)).fetchone()
            checkpoint = db.execute("SELECT * FROM publication_checkpoints WHERE checkpoint_id=?", (claim["checkpoint"]["id"],)).fetchone()
            return dict(attempt), dict(checkpoint)

    def interrupted_receipt_jobs(self):
        task = self.plan("已接收但附带任务中断")
        claim = self.store.claim_execution()
        self.store.advance_execution(task, claim["attempt_id"], "submitting")
        receipt = self.store.complete_execution(task, claim["attempt_id"],
                                                {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        receipt_id = receipt["id"]
        self.store.captures.schedule(receipt_id)
        with self.store.write() as db:
            db.execute("""UPDATE receipt_capture_jobs SET state='running',attempts=1,owner_pid=81301,lease_id=?
                WHERE receipt_id=?""", (uuid4().hex, receipt_id))
            db.execute("""UPDATE collection_outbox SET state='accepted',remote=?,sending_pid=81302
                WHERE receipt_id=?""", ('{"status":"running"}', receipt_id))
        return receipt_id

    def receipt_jobs(self, receipt_id):
        with self.store.connect() as db:
            capture = db.execute("SELECT * FROM receipt_capture_jobs WHERE receipt_id=?", (receipt_id,)).fetchone()
            notification = db.execute("SELECT * FROM collection_outbox WHERE receipt_id=?", (receipt_id,)).fetchone()
            return dict(capture), dict(notification)

    def test_first_native_open_retires_old_grants_and_preserves_explicit_schedules_and_history(self):
        complete_id = self.plan("已确认")
        complete = self.store.claim_execution()
        self.assertEqual(complete["id"], complete_id)
        self.store.advance_execution(complete_id, complete["attempt_id"], "submitting")
        self.store.complete_execution(complete_id, complete["attempt_id"],
                                      {"evidence": {"kind": "success_toast", "text": "发布成功"}})
        uncertain_id = self.plan("待核对")
        uncertain = self.store.claim_execution()
        self.assertEqual(uncertain["id"], uncertain_id)
        self.store.advance_execution(uncertain_id, uncertain["attempt_id"], "submitting")
        self.store.fail_execution(uncertain_id, uncertain["attempt_id"], "等待回复超时")
        immediate = self.plan("旧的等待执行")
        scheduled = self.plan("旧的未来排期")
        paused = self.plan("旧的暂停计划")
        not_started = self.plan("本来就没开始", start=False)
        future = (self.store.clock() + timedelta(days=1)).isoformat()
        with self.store.write() as db:
            db.execute("UPDATE tasks SET local_due_at=?,planned_at=? WHERE id=?", (future, future, scheduled))
            db.execute("UPDATE tasks SET status='paused' WHERE id=?", (paused,))
        old = {identifier: self.task(identifier) for identifier in
               (complete_id, uncertain_id, immediate, scheduled, paused, not_started)}
        previous = self.store.state()
        profile = self.directory / "profiles" / self.account
        profile.mkdir(parents=True)
        marker = profile / "fixture.txt"
        marker.write_text("fictional account profile", encoding="utf-8")

        self.assertEqual(self.store.prepare_native_handoff(), 3)
        for identifier in (immediate, scheduled, paused):
            self.assertEqual(self.task(identifier), {**old[identifier], "execution_authorized": 0,
                "control_revision": old[identifier]["control_revision"] + 1})
        for identifier in (complete_id, uncertain_id, not_started):
            self.assertEqual(self.task(identifier), old[identifier])
        after = self.store.state()
        self.assertEqual(after["receipts"], previous["receipts"])
        self.assertEqual(after["accounts"], previous["accounts"])
        self.assertEqual(marker.read_text(encoding="utf-8"), "fictional account profile")
        self.assertIsNone(self.store.claim_execution())

        self.store.start_plan(immediate, {"expected_revision": self.task(immediate)["control_revision"]})
        self.store = self.open_store()
        self.assertEqual(self.store.prepare_native_handoff(), 0)
        self.assertEqual(self.store.claim_execution()["id"], immediate)

    def test_unsettled_checkpoint_blocks_cutover_before_its_first_grant_is_changed(self):
        uploading = self.plan("仍有编辑页")
        claim = self.store.claim_execution()
        self.assertEqual(claim["id"], uploading)
        waiting = self.plan("旧计划等待")
        with self.store.write() as db:
            db.execute("""UPDATE publication_checkpoints SET state='invalid',lease_id=NULL,lease_attempt_id=NULL,
                          owner_pid=NULL,upload_pending=0,page_closed=0 WHERE checkpoint_id=?""", (claim["checkpoint"]["id"],))
            db.execute("UPDATE execution_attempts SET status='interrupted' WHERE id=?", (claim["attempt_id"],))
            db.execute("UPDATE tasks SET status='paused' WHERE id=?", (uploading,))
        before = self.task(waiting)
        project = Path(__file__).resolve().parents[1]
        preflight = run_path(str(project / "packaging" / "workspace_status.py"))["status"]
        self.assertEqual(preflight(self.directory)["active"]["active_editor"], 1)
        with self.assertRaises(DomainError) as failure:
            self.store.prepare_native_handoff()
        self.assertEqual(failure.exception.code, "workspace_busy")
        self.assertEqual(self.task(waiting), before)
        with self.store.write() as db:
            db.execute("UPDATE publication_checkpoints SET page_closed=1 WHERE checkpoint_id=?", (claim["checkpoint"]["id"],))
        self.assertEqual(preflight(self.directory)["active"]["active_editor"], 0)
        self.assertGreaterEqual(self.store.prepare_native_handoff(), 1)
        self.assertEqual(self.task(waiting)["execution_authorized"], 0)

    def test_dead_pre_submit_owner_is_recovered_and_old_grants_are_disarmed(self):
        interrupted = self.plan("提交前中断")
        claim = self.store.claim_execution()
        waiting = self.plan("等待交接")

        with patch("workbench.store.process_alive", return_value=False):
            self.assertEqual(self.store.prepare_native_handoff(), 2)

        self.assertEqual(self.task(interrupted)["status"], "paused")
        self.assertEqual(self.task(interrupted)["execution_authorized"], 0)
        self.assertEqual(self.task(waiting)["execution_authorized"], 0)
        attempt, checkpoint = self.execution(claim)
        self.assertEqual(attempt["status"], "interrupted")
        self.assertIsNone(attempt["submit_intent_at"])
        self.assertIsNone(checkpoint["lease_id"])
        self.assertIsNone(self.store.claim_execution())

    def test_dead_submit_owner_stays_uncertain_and_keeps_the_original_fence(self):
        interrupted = self.plan("提交后中断")
        claim = self.store.claim_execution()
        self.store.advance_execution(interrupted, claim["attempt_id"], "submitting")
        original_attempt, original_checkpoint = self.execution(claim)
        waiting = self.plan("等待交接")

        with patch("workbench.store.process_alive", return_value=False):
            self.assertEqual(self.store.prepare_native_handoff(), 1)

        self.assertEqual(self.task(interrupted)["status"], "unknown")
        self.assertEqual(self.task(waiting)["execution_authorized"], 0)
        attempt, checkpoint = self.execution(claim)
        self.assertEqual(attempt["status"], "interrupted")
        self.assertEqual(attempt["submit_intent_at"], original_attempt["submit_intent_at"])
        self.assertEqual(checkpoint["state"], "fenced")
        self.assertEqual(checkpoint["page_closed"], original_checkpoint["page_closed"])
        with self.assertRaises(DomainError):
            self.store.start_plan(interrupted, {"expected_revision": self.task(interrupted)["control_revision"]})
        self.assertIsNone(self.store.claim_execution())

    def test_live_owner_can_neither_be_recovered_nor_cut_over(self):
        active = self.plan("正由其他进程处理")
        claim = self.store.claim_execution()
        waiting = self.plan("等待交接")
        original_execution = self.execution(claim)
        original_tasks = self.task(active), self.task(waiting)

        with patch("workbench.store.process_alive", return_value=True):
            with self.assertRaises(DomainError) as failure:
                self.store.prepare_native_handoff()

        self.assertEqual(failure.exception.code, "workspace_busy")
        self.assertEqual(self.execution(claim), original_execution)
        self.assertEqual((self.task(active), self.task(waiting)), original_tasks)

    def test_cutover_releases_dead_local_receipt_owners_and_preserves_remote_status(self):
        receipt = self.interrupted_receipt_jobs()
        _, previous_notification = self.receipt_jobs(receipt)
        waiting = self.plan("旧计划等待")

        with (patch("workbench.store.process_alive", return_value=False),
              patch("workbench.integration.process_alive", return_value=False)):
            self.assertEqual(self.store.prepare_native_handoff(), 1)

        capture, notification = self.receipt_jobs(receipt)
        self.assertEqual(capture["state"], "retry")
        self.assertIsNone(capture["lease_id"])
        self.assertEqual(notification, {**previous_notification, "sending_pid": None})
        self.assertEqual(self.task(waiting)["execution_authorized"], 0)

    def test_live_local_receipt_owners_still_block_cutover(self):
        receipt = self.interrupted_receipt_jobs()
        original_jobs = self.receipt_jobs(receipt)
        waiting = self.plan("旧计划等待")

        with (patch("workbench.store.process_alive", return_value=True),
              patch("workbench.integration.process_alive", return_value=True)):
            with self.assertRaises(DomainError) as failure:
                self.store.prepare_native_handoff()

        self.assertEqual(failure.exception.code, "workspace_busy")
        self.assertEqual(self.receipt_jobs(receipt), original_jobs)
        self.assertEqual(self.task(waiting)["execution_authorized"], 1)

    def test_later_catalog_generation_checks_its_own_grants(self):
        first = self.store.path.parent.name
        waiting = self.plan("等待交接")
        self.assertEqual(self.store.prepare_native_handoff(), 1)
        with patch("workbench.workspace.SCHEMA", SCHEMA + 1):
            self.store = self.open_store()
            self.assertNotEqual(self.store.path.parent.name, first)
            self.store.start_plan(waiting, {"expected_revision": self.task(waiting)["control_revision"]})
            self.assertEqual(self.store.prepare_native_handoff(), 1)
            self.assertEqual(self.task(waiting)["execution_authorized"], 0)

    def test_blocked_native_upgrade_keeps_schema_seven_catalog_and_can_be_retried(self):
        self.directory /= "schema-seven"
        with patch("workbench.workspace.SCHEMA", 7):
            self.initialize_workspace()
        active = self.plan("旧版仍有编辑页")
        claim = self.store.claim_execution()
        waiting = self.plan("旧版待发布")
        with self.store.write() as db:
            db.execute("UPDATE execution_attempts SET status='interrupted' WHERE id=?", (claim["attempt_id"],))
            db.execute("UPDATE tasks SET status='paused' WHERE id=?", (active,))
            db.execute("""UPDATE publication_checkpoints SET state='invalid',page_closed=0,owner_pid=NULL,
                lease_id=NULL,lease_attempt_id=NULL WHERE checkpoint_id=?""", (claim["checkpoint"]["id"],))
        previous = inspect_workspace(self.directory)
        original_pointer = (self.directory / ENTRY).read_bytes()
        old_profile = self.directory / "profiles" / self.account
        old_profile.mkdir(parents=True)
        marker = old_profile / "fixture.txt"
        marker.write_text("fictional profile remains owned by the original account", encoding="utf-8")
        args = launcher.arguments(["--native-desktop", sys.executable, "--data-dir", str(self.directory), "--port", "0"])

        def server_factory(address, directory, **options):
            return WorkbenchServer(address, directory, credentials=DisabledCredentials(), **options)

        with (patch("launcher._configured_data_directory", return_value=None), patch("launcher.InstallationGuard"),
              patch("launcher.emit"), patch("server.WorkbenchServer", side_effect=server_factory),
              patch("workbench.native_desktop.run_native_desktop") as desktop):
            with self.assertRaises(DataDirectoryError) as failure:
                launcher.run_application(args)
            self.assertEqual(failure.exception.code, "workspace_busy")
            desktop.assert_not_called()
            self.assertEqual((self.directory / ENTRY).read_bytes(), original_pointer)
            self.assertEqual(inspect_workspace(self.directory), previous)
            self.assertEqual(self.task(waiting)["execution_authorized"], 1)
            self.assertFalse(self.execution(claim)[1]["page_closed"])
            with patch("workbench.workspace.SCHEMA", 7):
                self.assertEqual(self.open_store().path, previous["path"])

            with self.store.write() as db:
                db.execute("UPDATE publication_checkpoints SET page_closed=1 WHERE checkpoint_id=?", (claim["checkpoint"]["id"],))
            self.assertEqual(launcher.run_application(args), 0)
            desktop.assert_called_once()
        self.store = self.open_store()
        current = inspect_workspace(self.directory)
        self.assertEqual((current["id"], current["version"]), (previous["id"], SCHEMA))
        self.assertEqual(self.task(waiting)["execution_authorized"], 0)
        self.assertEqual(marker.read_text(encoding="utf-8"), "fictional profile remains owned by the original account")

    def test_upgrade_handoff_recovers_dead_submit_before_setting_rollback_baseline(self):
        self.directory /= "schema-seven"
        with patch("workbench.workspace.SCHEMA", 7):
            self.initialize_workspace()
        interrupted = self.plan("旧程序提交时停止")
        claim = self.store.claim_execution()
        self.store.advance_execution(interrupted, claim["attempt_id"], "submitting")
        original, _ = self.execution(claim)

        with patch("workbench.store.process_alive", return_value=False):
            self.store = self.open_store(native_handoff=True)

        recovered, checkpoint = self.execution(claim)
        self.assertEqual(recovered["submit_intent_at"], original["submit_intent_at"])
        self.assertEqual((self.task(interrupted)["status"], recovered["status"], checkpoint["state"]),
                         ("unknown", "interrupted", "fenced"))
        self.assertEqual(rollback_report(self.directory)["post_upgrade_activity"], 0)


if __name__ == "__main__":
    unittest.main()
