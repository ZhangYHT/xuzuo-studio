"""Due collection notifications share one bounded polling loop fairly."""

from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

import test_integration as fixtures


class CollectionQueueFairnessTests(unittest.TestCase):
    setUp = fixtures.IntegrationTests.setUp
    tearDown = fixtures.IntegrationTests.tearDown
    configure = fixtures.IntegrationTests.configure
    local_account = fixtures.IntegrationTests.local_account
    bind = fixtures.IntegrationTests.bind
    connect_and_bind = fixtures.IntegrationTests.connect_and_bind
    work = fixtures.IntegrationTests.work
    plan = fixtures.IntegrationTests.plan
    manual_receipt = fixtures.IntegrationTests.manual_receipt
    outbox = fixtures.IntegrationTests.outbox

    def create_events(self, count):
        for index in range(count):
            self.manual_receipt(self.plan(title=f"Queue notice {index}"))
        return self.outbox()

    def fixed_clock(self, start):
        current = [start]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                value = current[0]
                return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

        return current, patch("workbench.integration.datetime", Clock)

    def test_fifteen_waiting_polls_cannot_starve_nine_overdue_new_notifications(self):
        self.connect_and_bind()
        events = self.create_events(24)
        old, pending = events[:15], events[15:]
        start = datetime(2026, 11, 14, 4, tzinfo=timezone.utc)
        clock, frozen = self.fixed_clock(start)
        with frozen:
            config, _ = self.store.integration.connection()
            with self.store.write() as db:
                for index, event in enumerate(old):
                    receipt = db.execute("SELECT content FROM receipts WHERE id=?", (event["receipt_id"],)).fetchone()
                    payload = self.store.integration._submission_payload(db, event, json.loads(receipt[0]), config)
                    self.bridge.events[event["id"]] = payload
                    db.execute("""UPDATE collection_outbox SET state='waiting_publication',attempts=?,
                        payload=?,endpoint=?,remote=?,payload_receipt_revision=1,evidence_ack_revision=1,
                        created_at=?,next_attempt_at=? WHERE id=?""", (
                        790 + index, json.dumps(payload), config["endpoint"],
                        json.dumps({"event_id": event["id"], "status": "waiting_publication"}),
                        (start - timedelta(hours=12) + timedelta(seconds=index)).isoformat(),
                        start.isoformat(), event["id"]))
                for index, event in enumerate(pending):
                    overdue = (start - timedelta(hours=8) + timedelta(seconds=index)).isoformat()
                    db.execute("UPDATE collection_outbox SET created_at=?,next_attempt_at=? WHERE id=?",
                               (overdue, overdue, event["id"]))
            original_payloads = {event["id"]: event["payload"] for event in self.outbox()[:15]}
            self.bridge.poll_status = "waiting_publication"
            sent_at = {}
            for tick in range(180):
                self.assertTrue(self.store.integration.tick())
                call = self.bridge.calls[-1]
                if call["path"] == "/v1/publication-events":
                    sent_at.setdefault(call["payload"]["event_id"], tick * 2)
                clock[0] += timedelta(seconds=2)

        pending_ids = {event["id"] for event in pending}
        print(f"Fair queue simulation: old_polls=15, pending=9, ticks=180, "
              f"seconds=360, initial_notifications_sent={len(pending_ids.intersection(sent_at))}", flush=True)
        self.assertEqual(set(sent_at), pending_ids, "Thirty-second polls monopolized the two-second notification loop")
        self.assertLessEqual(max(sent_at.values()), 16)
        submitted = [call["payload"]["event_id"] for call in self.bridge.calls if call["path"] == "/v1/publication-events"]
        self.assertEqual(len(submitted), len(set(submitted)))
        final = {event["id"]: event for event in self.outbox()}
        self.assertTrue(all(final[event["id"]]["attempts"] > 790 + index for index, event in enumerate(old)))
        self.assertTrue(all(final[event_id]["payload"] == payload for event_id, payload in original_payloads.items()))

    def test_equal_due_times_use_creation_then_event_id_as_stable_ties(self):
        self.connect_and_bind()
        events = self.create_events(3)
        start = datetime(2026, 11, 14, 4, tzinfo=timezone.utc)
        clock, frozen = self.fixed_clock(start)
        with frozen:
            with self.store.write() as db:
                db.execute("UPDATE collection_outbox SET next_attempt_at=?,created_at=?",
                           (start.isoformat(), start.isoformat()))
                db.execute("UPDATE collection_outbox SET created_at=? WHERE id=?",
                           ((start - timedelta(hours=1)).isoformat(), events[2]["id"]))
            for _ in events:
                self.assertTrue(self.store.integration.tick())
                clock[0] += timedelta(seconds=2)
        submitted = [call["payload"]["event_id"] for call in self.bridge.calls if call["path"] == "/v1/publication-events"]
        self.assertEqual(submitted, [events[2]["id"], *sorted(event["id"] for event in events[:2])])

    def test_disabled_future_and_terminal_events_keep_their_existing_rules(self):
        self.connect_and_bind()
        events = self.create_events(5)
        start = datetime(2026, 11, 14, 4, tzinfo=timezone.utc)
        clock, frozen = self.fixed_clock(start)
        with frozen:
            with self.store.write() as db:
                db.execute("UPDATE collection_outbox SET next_attempt_at=?", (start.isoformat(),))
                for event, state in zip(events[:3], ("synced", "checked", "needs_attention")):
                    db.execute("UPDATE collection_outbox SET state=?,error='Generated terminal result' WHERE id=?",
                               (state, event["id"]))
                db.execute("UPDATE collection_outbox SET next_attempt_at=? WHERE id=?",
                           ((start + timedelta(hours=1)).isoformat(), events[3]["id"]))
            self.store.integration.configure({"enabled": False})
            before = self.outbox()
            self.assertFalse(self.store.integration.tick())
            self.assertEqual(self.outbox(), before)
            self.store.integration.configure({"enabled": True})
            self.bridge.calls.clear()
            self.assertTrue(self.store.integration.tick())
            self.assertEqual(self.bridge.calls[0]["payload"]["event_id"], events[4]["id"])
            self.assertFalse(self.store.integration.tick())
            final = {event["id"]: event for event in self.outbox()}
            for event in before[:4]:
                self.assertEqual(final[event["id"]], event)


if __name__ == "__main__":
    unittest.main()
