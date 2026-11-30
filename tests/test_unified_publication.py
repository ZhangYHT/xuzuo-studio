"""One publication intent for new plans and traceable conversion of old queues."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_publication as fixtures
from workbench.errors import DomainError
from workbench.publication import LOCAL_TIMEZONE
from workbench.store import Store


class UnifiedPublicationTests(unittest.TestCase):
    tearDown = fixtures.PublicationStoreTests.tearDown
    work = fixtures.PublicationStoreTests.work

    def setUp(self):
        fixtures.PublicationStoreTests.setUp(self)
        self.directory = Path(self.temp.name)
        self.store.integration.bind_account(self.account, {"expected_revision": 1, "handle": "fixture_unified_day"})

    def plan(self, **changes):
        work = self.work(**changes)
        return self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                       "idempotency_key": uuid4().hex})

    def rows(self):
        with self.store.connect() as db:
            return {row["id"]: dict(row) for row in db.execute("SELECT * FROM tasks")}

    def migrations(self):
        with self.store.connect() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT content FROM changes WHERE entity='plan'")
                    if json.loads(row[0]).get("action") == "migrate_platform_publication"]

    def reopen(self):
        self.store = Store(self.directory)

    def test_all_creation_shapes_reject_nonempty_local_time_before_writing(self):
        work = self.work()
        planned = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).isoformat()
        single = {"work_id": work["id"], "expected_revision": 1, "planned_at": planned}
        item = {"id": work["id"], "expected_revision": 1}
        target = {"work_id": work["id"], "account_id": self.account, "expected_revision": 1}
        commands = [
            lambda: self.store.create_plan({**single, "idempotency_key": uuid4().hex}),
            lambda: self.store.save_and_queue(work["id"], {
                "expected_revision": 1, "changes": {"title": "不能保存的本机排期"},
                "planned_at": planned, "start": True, "idempotency_key": uuid4().hex}),
            lambda: self.store.create_batch({"items": [item], "planned_at": planned, "idempotency_key": uuid4().hex}),
            lambda: self.store.create_batch({"items": [{**item, "planned_at": planned}], "idempotency_key": uuid4().hex}),
            lambda: self.store.create_batch({"targets": [target], "planned_at": planned, "idempotency_key": uuid4().hex}),
            lambda: self.store.create_batch({"targets": [{**target, "planned_at": planned}], "idempotency_key": uuid4().hex}),
        ]
        for command in commands:
            with self.assertRaises(DomainError) as caught:
                command()
            self.assertEqual(caught.exception.code, "local_schedule_removed")
            self.assertEqual(caught.exception.status, 410)
        self.assertEqual(self.rows(), {})
        state = self.store.state()
        self.assertEqual(state["drafts"][0]["title"], "仅本地名称")
        self.assertEqual(state["drafts"][0]["revision"], 1)
        self.assertFalse(state["executor"]["enabled"])
        self.assertEqual(state["batches"], [])

    def test_immediate_and_platform_day_both_create_without_a_local_schedule(self):
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).date().isoformat()
        immediate = self.plan()
        scheduled = self.plan(publication={"mode": "platform_scheduled", "date": day})
        rows = self.rows()
        self.assertIsNone(rows[immediate["id"]]["planned_at"])
        self.assertEqual(json.loads(rows[immediate["id"]]["snapshot"])["publication"], {"mode": "immediate"})
        self.assertIsNone(rows[scheduled["id"]]["planned_at"])
        self.assertEqual(json.loads(rows[scheduled["id"]]["snapshot"])["publication"], {"mode": "platform_scheduled", "date": day})

    def test_legacy_unsubmitted_states_convert_once_with_beijing_date_and_full_audit(self):
        identifiers = [self.plan()["id"] for _ in range(3)]
        planned = (datetime.now(timezone.utc) + timedelta(days=2)).replace(hour=23, minute=30, second=0, microsecond=0)
        expected_day = planned.astimezone(LOCAL_TIMEZONE).date().isoformat()
        with self.store.write() as db:
            for identifier, status in zip(identifiers, ("ready", "paused", "expired")):
                db.execute("UPDATE tasks SET status=?,planned_at=?,execution_authorized=1,control_revision=7,phase='filling',last_error='旧暂停原因' WHERE id=?",
                           (status, planned.isoformat(), identifier))
            db.execute("INSERT INTO execution_attempts(id,task_id,account_id,status,phase,owner_pid,heartbeat_at,started_at) VALUES(?,?,?,'stopped','checking_identity',1,?,?)",
                       (uuid4().hex, identifiers[1], self.account, planned.isoformat(), planned.isoformat()))
        before = self.rows()
        self.reopen()
        after = self.rows()
        for identifier in identifiers:
            self.assertEqual(after[identifier]["status"], before[identifier]["status"])
            self.assertEqual(after[identifier]["control_revision"], 8)
            self.assertEqual(after[identifier]["execution_authorized"], 0)
            self.assertIsNone(after[identifier]["planned_at"])
            self.assertEqual(after[identifier]["phase"], before[identifier]["phase"])
            self.assertEqual(after[identifier]["last_error"], before[identifier]["last_error"])
            expected_snapshot = json.loads(before[identifier]["snapshot"])
            expected_snapshot["publication"] = {"mode": "platform_scheduled", "date": expected_day}
            self.assertEqual(json.loads(after[identifier]["snapshot"]), expected_snapshot)
        audits = self.migrations()
        self.assertEqual(len(audits), 3)
        for audit in audits:
            identifier = audit["before"]["id"]
            self.assertEqual(audit["before"], before[identifier])
            self.assertEqual(audit["after"], after[identifier])
        self.reopen()
        self.assertEqual(self.rows(), after)
        self.assertEqual(self.migrations(), audits)
        self.assertIsNone(self.store.claim_execution())

    def test_existing_platform_day_wins_over_old_upload_time(self):
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).date().isoformat()
        identifier = self.plan(publication={"mode": "platform_scheduled", "date": day})["id"]
        planned = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=5)).isoformat()
        with self.store.write() as db:
            db.execute("UPDATE tasks SET planned_at=?,execution_authorized=1 WHERE id=?", (planned, identifier))
        self.reopen()
        row = self.rows()[identifier]
        self.assertEqual(json.loads(row["snapshot"])["publication"], {"mode": "platform_scheduled", "date": day})
        self.assertEqual(row["execution_authorized"], 0)
        self.assertIsNone(row["planned_at"])
        self.assertEqual(row["control_revision"], 2)

    def test_terminal_uncertain_executing_and_submitted_history_is_unchanged(self):
        states = ("cancelled", "recorded", "running", "submitting", "unknown", "reconciling", "cancelling", "paused", "ready")
        identifiers = [self.plan()["id"] for _ in states]
        planned = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).isoformat()
        with self.store.write() as db:
            for identifier, status in zip(identifiers, states):
                db.execute("UPDATE tasks SET status=?,planned_at=?,execution_authorized=1 WHERE id=?", (status, planned, identifier))
            for identifier, state, intent in ((identifiers[-2], "stopped", planned), (identifiers[-1], "running", None)):
                db.execute("INSERT INTO execution_attempts(id,task_id,account_id,status,phase,owner_pid,heartbeat_at,started_at,submit_intent_at) VALUES(?,?,?,?,'filling',1,?,?,?)",
                           (uuid4().hex, identifier, self.account, state, planned, planned, intent))
        before = self.rows()
        self.reopen()
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.migrations(), [])

    def test_retained_legacy_submit_history_cannot_be_reauthorized_as_a_local_job(self):
        identifier = self.plan()["id"]
        planned = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).isoformat()
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='paused',planned_at=?,execution_authorized=1 WHERE id=?", (planned, identifier))
            db.execute("INSERT INTO execution_attempts(id,task_id,account_id,status,phase,owner_pid,heartbeat_at,started_at,submit_intent_at) VALUES(?,?,?,'stopped','submitting',1,?,?,?)",
                       (uuid4().hex, identifier, self.account, planned, planned, planned))
        self.reopen()
        with self.assertRaises(DomainError) as caught:
            self.store.task_action(identifier, "resume", {"expected_revision": 1})
        self.assertEqual(caught.exception.code, "local_schedule_removed")
        self.assertEqual(self.rows()[identifier]["planned_at"], planned)
        self.assertEqual(self.migrations(), [])

    def test_changing_a_day_requires_cancel_edit_and_rebuild_preserving_the_old_snapshot(self):
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).date().isoformat()
        later = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).date().isoformat()
        work = self.work(publication={"mode": "platform_scheduled", "date": day})
        original = self.store.create_plan({"work_id": work["id"], "expected_revision": 1, "idempotency_key": uuid4().hex})
        snapshot = self.rows()[original["id"]]["snapshot"]
        with self.assertRaises(DomainError):
            self.store.update_draft(work["id"], {"expected_revision": 1, "publication": {"mode": "platform_scheduled", "date": later}})
        with self.assertRaises(DomainError) as caught:
            self.store.task_action(original["id"], "reschedule", {"expected_revision": 1, "planned_at": later})
        self.assertEqual(caught.exception.status, 410)
        self.store.cancel_task(original["id"], {"expected_revision": 1})
        edited = self.store.update_draft(work["id"], {"expected_revision": 1, "publication": {"mode": "platform_scheduled", "date": later}})
        rebuilt = self.store.create_plan({"work_id": work["id"], "expected_revision": edited["revision"], "idempotency_key": uuid4().hex})
        rows = self.rows()
        self.assertNotEqual(original["id"], rebuilt["id"])
        self.assertEqual(rows[original["id"]]["snapshot"], snapshot)
        self.assertEqual(rows[original["id"]]["status"], "cancelled")
        self.assertEqual(json.loads(rows[rebuilt["id"]]["snapshot"])["publication"]["date"], later)

    def test_requested_day_is_frozen_while_the_editor_minute_is_recomputed_after_upload(self):
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=2)).date().isoformat()
        identifier = self.plan(publication={"mode": "platform_scheduled", "date": day})["id"]
        self.store.start_plan(identifier, {"expected_revision": 1})
        first, later = day + "T12:00:00+08:00", day + "T13:00:00+08:00"
        with patch("workbench.publication.resolve_platform_time", return_value=first):
            attempt = self.store.claim_execution()
        self.assertEqual(attempt["platform_publish_at"], first)
        with patch("workbench.publication.resolve_platform_time", return_value=later):
            update = self.store.advance_execution(identifier, attempt["attempt_id"], "scheduling")
        self.assertEqual(update["platform_publish_at"], later)
        with self.store.connect() as db:
            chosen = db.execute("SELECT platform_publish_at FROM execution_attempts WHERE id=?", (attempt["attempt_id"],)).fetchone()[0]
        self.assertEqual(chosen, later)
        self.assertEqual(json.loads(self.rows()[identifier]["snapshot"])["publication"]["date"], day)


if __name__ == "__main__":
    unittest.main()
