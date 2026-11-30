"""Versioned receipt evidence against isolated stores and an in-memory bridge."""

import copy
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
import threading
import unittest
import urllib.request
from unittest.mock import patch
from uuid import uuid4

import test_integration as fixtures
from server import WorkbenchServer
from workbench.errors import DomainError
from workbench.store import Store


SECOND_ID = "7700000000000000002"


class CollectionEvidenceTests(unittest.TestCase):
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
    due = fixtures.IntegrationTests.due

    def accepted_receipt(self):
        self.connect_and_bind()
        self.task = self.plan()
        self.receipt_id = self.manual_receipt(self.task)["id"]
        self.assertTrue(self.store.integration.tick())
        self.event_id = self.outbox()[0]["id"]
        self.frozen_payload = self.outbox()[0]["payload"]
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 1)
        return self.outbox()[0]

    def change_link(self, identifier):
        receipt = self.store.receipt_by_task(self.task["id"])
        url = "https://www.douyin.com/note/" + identifier if identifier else ""
        return self.store.update_receipt(receipt["id"], {
            "expected_revision": receipt["revision"], "url": url,
            "idempotency_key": uuid4().hex})["revision"]

    def change_metadata(self):
        receipt = self.store.receipt_by_task(self.task["id"])
        return self.store.update_receipt(receipt["id"], {
            "expected_revision": receipt["revision"], "note": "生成回执修订 " + uuid4().hex,
            "idempotency_key": uuid4().hex})["revision"]

    def evidence_calls(self):
        return [call for call in self.bridge.calls if call["path"].endswith("/evidence")]

    def assert_immediately_pending(self, revision):
        event = self.outbox()[0]
        self.assertEqual(event["state"], "accepted")
        self.assertIsNone(event["error"])
        self.assertLess(event["evidence_ack_revision"], revision)
        self.assertLessEqual(datetime.fromisoformat(event["next_attempt_at"]), datetime.now(timezone.utc))

    def reopen(self):
        self.store = Store(self.directory, credentials=self.credentials, bridge_transport=self.bridge)

    def purge(self, resource, item_id):
        table = "accounts" if resource == "accounts" else "receipts"
        with self.store.connect() as db:
            revision = db.execute(f"SELECT revision FROM {table} WHERE id=?", (item_id,)).fetchone()[0]
        self.store.recycle(resource, item_id, {"expected_revision": revision})
        preview = self.store.deletions.preview(resource, item_id)
        self.assertTrue(preview["can_delete"], preview["blockers"])
        self.store.deletions.purge(resource, item_id, {
            "confirmed": True, "expected_revision": preview["expected_revision"],
            "preview_token": preview["preview_token"], "idempotency_key": uuid4().hex})

    def test_known_target_rejects_rebinding_while_metadata_revisions_keep_one_frozen_submission(self):
        self.accepted_receipt()
        revisions = [self.change_link(fixtures.POST_ID)]
        for identifier in (SECOND_ID, ""):
            with self.subTest(identifier=identifier), self.assertRaises(DomainError) as blocked:
                self.change_link(identifier)
            self.assertEqual((blocked.exception.code, blocked.exception.status), ("receipt_target_readonly", 409))
        for index in range(3):
            revision = revisions[0] if index == 0 else self.change_metadata()
            if index:
                revisions.append(revision)
            self.bridge.poll_status = "synced"
            self.assertTrue(self.store.integration.tick())
            event = self.outbox()[0]
            remote = json.loads(event["remote"])
            self.assertEqual(event["payload"], self.frozen_payload)
            self.assertEqual(event["evidence_ack_revision"], revision)
            self.assertEqual(remote["evidence_revision"], revision)
            self.assertEqual(remote["publication_ids"], [fixtures.POST_ID])
        self.assertEqual(revisions, [2, 3, 4])
        self.assertEqual(len(self.bridge.events), 1)
        self.assertEqual(len(self.outbox()), 1)
        self.assertEqual(len(self.evidence_calls()), 3)
        self.assertEqual(sum(call["path"] == "/v1/publication-events" for call in self.bridge.calls), 1)
        calls = len(self.bridge.calls)
        self.reopen()
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 4)
        self.assertFalse(self.store.integration.tick())
        self.assertEqual(len(self.bridge.calls), calls)

    def test_lost_metadata_response_still_sends_a_newer_receipt_revision(self):
        self.accepted_receipt()
        self.change_link(fixtures.POST_ID)
        self.assertTrue(self.store.integration.tick())
        self.change_metadata()
        self.bridge.lose_evidence_response = True
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 2)
        self.assertEqual(self.bridge.evidence[self.event_id][3], [fixtures.POST_ID])
        revision = self.change_metadata()
        self.reopen()
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], revision)
        self.assertEqual([call["payload"]["receipt_revision"] for call in self.evidence_calls()], [2, 3, 4])
        self.assertEqual(self.bridge.evidence[self.event_id][4], [fixtures.POST_ID])
        self.assertEqual(self.outbox()[0]["payload"], self.frozen_payload)

    def test_lost_original_response_replays_revision_one_payload_before_sending_revision_two(self):
        self.connect_and_bind()
        self.task = self.plan()
        self.receipt_id = self.manual_receipt(self.task)["id"]
        self.bridge.lose_first_response = True
        self.assertTrue(self.store.integration.tick())
        original = self.outbox()[0]
        self.assertEqual(original["payload_receipt_revision"], 1)
        self.assertEqual(original["evidence_ack_revision"], 0)
        self.change_link(fixtures.POST_ID)
        self.reopen()
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["payload"], original["payload"])
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 1)
        self.assert_immediately_pending(2)
        self.assertTrue(self.store.integration.tick())
        posts = [call["payload"] for call in self.bridge.calls if call["path"] == "/v1/publication-events"]
        self.assertEqual(posts, [json.loads(original["payload"])] * 2)
        self.assertEqual(posts[0]["publication_ids"], [])
        self.assertEqual(len(self.bridge.events), 1)
        self.assertEqual(self.evidence_calls()[0]["payload"]["receipt_revision"], 2)
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 2)

    def exercise_edit_during_request(self, *, evidence, failure):
        self.accepted_receipt()
        if evidence:
            self.change_link(fixtures.POST_ID)
        else:
            self.due(self.event_id)
        transport = self.store.integration.transport
        edited = []

        def interleave(endpoint, token, path, payload=None):
            self.assertEqual(path.endswith("/evidence"), evidence)
            result = transport(endpoint, token, path, payload)
            edited.append(self.change_metadata() if evidence else self.change_link(fixtures.POST_ID))
            if failure:
                raise DomainError("fixture old request rejected", "bridge_http_error", 422)
            return result

        self.store.integration.transport = interleave
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(len(edited), 1)
        self.assert_immediately_pending(edited[0])
        self.store.integration.transport = transport
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], edited[0])
        self.assertEqual(self.evidence_calls()[-1]["payload"]["publication_ids"], [fixtures.POST_ID])

    def test_old_get_success_cannot_complete_a_new_receipt_revision(self):
        self.exercise_edit_during_request(evidence=False, failure=False)

    def test_old_get_terminal_failure_cannot_stop_a_new_receipt_revision(self):
        self.exercise_edit_during_request(evidence=False, failure=True)

    def test_old_evidence_success_cannot_complete_a_new_receipt_revision(self):
        self.exercise_edit_during_request(evidence=True, failure=False)

    def test_old_evidence_terminal_failure_cannot_stop_a_new_receipt_revision(self):
        self.exercise_edit_during_request(evidence=True, failure=True)

    def exercise_corrected_terminal_error(self, status):
        self.accepted_receipt()
        self.change_link(fixtures.POST_ID)
        transport = self.store.integration.transport

        def reject_evidence(*args):
            raise DomainError("fixture rejected prior evidence", "bridge_http_error", status)

        self.store.integration.transport = reject_evidence
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["state"], "needs_attention")
        self.assertIsNotNone(self.outbox()[0]["error"])
        revision = self.change_metadata()
        self.assert_immediately_pending(revision)
        self.store.integration.transport = transport
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], revision)

    def test_new_receipt_revision_releases_prior_409_without_manual_retry(self):
        self.exercise_corrected_terminal_error(409)

    def test_new_receipt_revision_releases_prior_422_without_manual_retry(self):
        self.exercise_corrected_terminal_error(422)

    def exercise_legacy_completed_event(self, state):
        self.accepted_receipt()
        revision = self.change_link(fixtures.POST_ID)
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET state=?,remote=? WHERE id=?", (
                state, json.dumps({"event_id": self.event_id, "status": state}), self.event_id))
            db.execute("ALTER TABLE collection_outbox DROP COLUMN payload_receipt_revision")
            db.execute("ALTER TABLE collection_outbox DROP COLUMN evidence_ack_revision")
        self.reopen()
        self.assert_immediately_pending(revision)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], revision)
        self.assertEqual(self.outbox()[0]["payload"], self.frozen_payload)
        self.assertEqual(len(self.evidence_calls()), 1)
        self.reopen()
        self.assertFalse(self.store.integration.tick())
        self.assertEqual(len(self.evidence_calls()), 1)

    def test_legacy_checked_with_saved_link_sends_evidence_once_on_upgrade(self):
        self.exercise_legacy_completed_event("checked")

    def test_legacy_synced_with_saved_link_sends_evidence_once_on_upgrade(self):
        self.exercise_legacy_completed_event("synced")

    def test_removed_account_history_allows_unfrozen_submission_and_later_evidence(self):
        self.configure()
        self.store.integration.refresh_accounts()
        self.bind(sec_uid="")
        self.task = self.plan()
        self.receipt_id = self.manual_receipt(self.task)["id"]
        self.bind()
        self.purge("accounts", self.account_id)
        with self.store.connect() as db:
            self.assertIsNone(db.execute("SELECT id FROM accounts WHERE id=?", (self.account_id,)).fetchone())
            history = db.execute("SELECT identity FROM historical_account_identities WHERE account_id=?", (self.account_id,)).fetchone()
            self.assertEqual(json.loads(history[0])["sec_uid"], fixtures.CENTRAL_ACCOUNT["sec_uid"])
        self.assertTrue(self.store.integration.tick())
        payload = json.loads(self.outbox()[0]["payload"])
        self.assertEqual(payload["account_sec_uid"], fixtures.CENTRAL_ACCOUNT["sec_uid"])
        revision = self.change_link(fixtures.POST_ID)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], revision)
        self.assertEqual(len(self.bridge.events), 1)

    def test_purged_receipt_ignores_late_success_and_failure_without_recreating_outbox(self):
        self.accepted_receipt()
        with self.store.connect() as db:
            sent = dict(db.execute("SELECT o.*,r.revision receipt_revision FROM collection_outbox o JOIN receipts r ON r.id=o.receipt_id").fetchone())
        self.purge("receipts", self.receipt_id)
        with self.store.write() as db:
            self.store.integration._save_result(db, sent, {"event_id": self.event_id, "status": "checked"}, 1)
            self.store.integration._save_failure(db, sent, DomainError("fixture late failure", "bridge_http_error", 422), None)
        self.assertEqual(self.outbox(), [])
        self.assertFalse(self.store.integration.tick())

    def test_evidence_response_requires_exact_sent_revision_and_matching_current_ids(self):
        self.accepted_receipt()
        revision = self.change_link(fixtures.POST_ID)
        invalid = [
            {"accepted_receipt_revision": None},
            {"accepted_receipt_revision": True},
            {"accepted_receipt_revision": revision - 1},
            {"accepted_receipt_revision": revision + 1},
            {"evidence_revision": revision - 1},
            {"publication_ids": [SECOND_ID]},
        ]
        for response in invalid:
            with self.subTest(response=response):
                self.bridge.response_extras = response
                self.due(self.event_id)
                self.assertTrue(self.store.integration.tick())
                self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 1)
                self.assertEqual(self.outbox()[0]["state"], "accepted")
                self.assertIsNotNone(self.outbox()[0]["error"])
        self.bridge.response_extras = {}
        self.due(self.event_id)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], revision)
        self.assertEqual(len(self.bridge.evidence[self.event_id]), 1)

    def test_server_higher_floor_cannot_ack_a_newer_local_revision(self):
        self.accepted_receipt()
        self.change_link(fixtures.POST_ID)
        transport = self.store.integration.transport

        def higher_floor(endpoint, token, path, payload=None):
            result = transport(endpoint, token, path, payload)
            latest = self.change_metadata()
            return {**result, "evidence_revision": latest, "publication_ids": [fixtures.POST_ID]}

        self.store.integration.transport = higher_floor
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 2)
        self.assert_immediately_pending(3)
        self.store.integration.transport = transport
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.evidence_calls()[-1]["payload"]["receipt_revision"], 3)
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 3)

    def test_remote_revision_beyond_local_receipt_stops_for_review_without_acknowledging_it(self):
        self.accepted_receipt()
        self.change_link(fixtures.POST_ID)
        self.bridge.response_extras = {"evidence_revision": 3, "publication_ids": [SECOND_ID]}
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 1)
        self.assertEqual(self.outbox()[0]["state"], "needs_attention")
        self.assertIsNotNone(self.outbox()[0]["error"])

    def test_known_platform_id_conflicting_link_is_rejected_before_outbox_wakeup(self):
        self.connect_and_bind()
        work = self.work()
        batch = self.store.create_batch({"items": [{"id": work["id"], "expected_revision": work["revision"]}],
                                         "idempotency_key": uuid4().hex})
        self.task = {"id": batch["items"][0]["task_id"]}
        execution = self.store.claim_execution()
        self.assertIsNotNone(execution)
        self.store.advance_execution(execution["id"], execution["attempt_id"], "submitting")
        self.store.complete_execution(execution["id"], execution["attempt_id"], {
            "evidence": {"kind": "success_toast", "text": "投稿成功"}, "platform_post_id": fixtures.POST_ID})
        self.assertTrue(self.store.integration.tick())
        before = copy.deepcopy(self.outbox()[0])
        with self.assertRaises(DomainError) as blocked:
            self.change_link(SECOND_ID)
        self.assertEqual((blocked.exception.code, blocked.exception.status), ("receipt_target_readonly", 409))
        self.assertEqual(self.outbox()[0], before)
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 1)
        self.assertEqual(self.evidence_calls(), [])
        revision = self.change_link(fixtures.POST_ID)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], revision)
        self.assertEqual(self.evidence_calls()[0]["payload"]["publication_ids"], [fixtures.POST_ID])

    def test_metadata_update_repairs_an_invalid_legacy_id_from_its_fixed_url_and_acknowledges_it(self):
        self.accepted_receipt()
        self.change_link(fixtures.POST_ID)
        self.assertTrue(self.store.integration.tick())
        receipt = self.store.receipt_by_task(self.task["id"])
        legacy = copy.deepcopy(receipt["content"])
        legacy["platform_post_id"] = "legacy-invalid-id"
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=? WHERE id=?", (json.dumps(legacy), receipt["id"]))
        revision = self.change_metadata()
        current = self.store.receipt_by_task(self.task["id"])
        self.assertEqual(current["content"]["platform_post_id"], fixtures.POST_ID)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], revision)
        self.assertEqual(self.evidence_calls()[-1]["payload"]["publication_ids"], [fixtures.POST_ID])
        self.assertEqual(len(self.bridge.events), 1)
        self.assertEqual(self.outbox()[0]["payload"], self.frozen_payload)

    def test_first_legal_link_fill_repairs_an_invalid_legacy_id_before_sending_evidence(self):
        self.accepted_receipt()
        receipt = self.store.receipt_by_task(self.task["id"])
        legacy = copy.deepcopy(receipt["content"])
        legacy["platform_post_id"] = "legacy-invalid-id"
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=? WHERE id=?", (json.dumps(legacy), receipt["id"]))
        revision = self.change_link(fixtures.POST_ID)
        self.assertEqual(self.store.receipt_by_task(self.task["id"])["content"]["platform_post_id"], fixtures.POST_ID)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], revision)
        self.assertEqual(self.evidence_calls()[-1]["payload"]["publication_ids"], [fixtures.POST_ID])

    def test_receipt_and_outbox_wakeup_roll_back_together_when_hook_fails(self):
        self.accepted_receipt()
        before = copy.deepcopy(self.outbox()[0])
        with patch.object(self.store.integration, "receipt_changed", side_effect=DomainError("fixture hook failed")):
            with self.assertRaises(DomainError):
                self.change_link(fixtures.POST_ID)
        receipt = self.store.receipt_by_task(self.task["id"])
        self.assertEqual(receipt["revision"], 1)
        self.assertEqual(receipt["content"]["url"], "")
        self.assertEqual(self.outbox()[0], before)

    def test_receipt_patch_api_wakes_terminal_event_and_sends_current_evidence(self):
        self.accepted_receipt()
        self.due(self.event_id)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["state"], "checked")
        server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=self.credentials,
                                 bridge_transport=self.bridge, start_workers=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/api/v2/receipts/{self.receipt_id}"
            request = urllib.request.Request(url, json.dumps({
                "expected_revision": 1, "url": "https://www.douyin.com/note/" + fixtures.POST_ID,
                "idempotency_key": uuid4().hex}).encode(), method="PATCH", headers={
                    "X-Workspace-Token": server.workspace_token, "Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=5) as response:
                saved = json.loads(response.read())
                self.assertEqual(response.status, 200)
            self.assertEqual(saved["revision"], 2)
            self.assert_immediately_pending(2)
            self.assertTrue(server.store.integration.tick())
            self.assertEqual(self.evidence_calls()[-1]["payload"]["receipt_revision"], 2)
            self.assertEqual(self.outbox()[0]["evidence_ack_revision"], 2)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_native_supply_link_wakes_existing_capture_and_collection_without_rewriting_evidence(self):
        self.connect_and_bind()
        asset = uuid4().hex
        self.store.register_assets([{"id": asset, "name": "fixture.mp4", "mime": "video/mp4",
                                     "file": f"{asset}.mp4", "url": f"/media/{asset}.mp4"}])
        work = self.store.create_work({"title": "隔离缺链接回执", "kind": "video", "account_id": self.account_id,
                                      "asset_ids": [asset]})
        batch = self.store.create_batch({"items": [{"id": work["id"], "expected_revision": work["revision"]}],
                                         "idempotency_key": uuid4().hex})
        task_id = batch["items"][0]["task_id"]
        execution = self.store.claim_execution(browser_available=True)
        self.assertEqual(execution["id"], task_id)
        self.store.advance_execution(task_id, execution["attempt_id"], "submitting")
        receipt_before = self.store.complete_execution(task_id, execution["attempt_id"], {
            "evidence": {"kind": "success_toast", "text": "投稿成功", "observed_at": "2026-11-20T12:01:00+08:00"},
            "submitted_at": "2026-11-20T12:00:00+08:00"})
        receipt_id = receipt_before["id"]
        before = self.store.receipt_by_task(task_id)["content"]
        self.assertTrue(self.store.integration.tick())
        event_id = self.outbox()[0]["id"]
        self.due(event_id)
        self.assertTrue(self.store.integration.tick())
        original_event = self.outbox()[0]
        self.assertEqual(original_event["state"], "checked")

        server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=self.credentials,
                                 bridge_transport=self.bridge, start_workers=False, native_host=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def request(path, method="GET", data=None, expected=200):
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
                try:
                    connection.request(method, path, json.dumps(data) if data is not None else None,
                                       {"X-Workspace-Token": server.workspace_token, "Content-Type": "application/json"})
                    response = connection.getresponse()
                    result = json.loads(response.read())
                    self.assertEqual(response.status, expected, result)
                    return result
                finally:
                    connection.close()

            detail = f"/api/v2/receipts/{receipt_id}"
            supply = f"/api/v4/receipts/{receipt_id}/supply-link"
            first = request(detail)
            self.assertIn("supply-link", first["allowed_actions"])
            self.assertEqual(first["capture"]["state"], "waiting_link")
            link = "https://www.douyin.com/video/" + fixtures.POST_ID
            data = {"url": link, "expected_revision": first["revision"], "idempotency_key": uuid4().hex}
            self.assertEqual(request(supply, "PATCH", data, 405)["code"], "method_not_allowed")
            stale = request(supply, "POST", {**data, "expected_revision": first["revision"] + 1}, 409)
            self.assertEqual(stale["code"], "revision_conflict")
            for invalid in (link.replace("/video/", "/note/"), link.replace("www.douyin.com", "www.douyin.com.invalid"), link + "?x=1"):
                refused = request(supply, "POST", {**data, "url": invalid}, 409)
                self.assertEqual(refused["field"], "url")
            self.assertEqual(self.outbox()[0], original_event)

            saved = request(supply, "POST", data)
            self.assertEqual(saved, request(supply, "POST", data))
            self.assertEqual(saved["revision"], first["revision"] + 1)
            self.assertEqual(saved["attachments_revision"], first["attachments_revision"])
            self.assertEqual(self.store.receipt_by_task(task_id)["content"], {**before, "url": link})
            current = request(detail)
            self.assertNotIn("supply-link", current["allowed_actions"])
            self.assertTrue(current["accepted"])
            self.assertEqual(current["capture"]["state"], "queued")
            self.assertEqual(current["collection"]["state"], "accepted")
            known = request(supply, "POST", {"url": link.replace(fixtures.POST_ID, SECOND_ID),
                                             "expected_revision": saved["revision"], "idempotency_key": uuid4().hex}, 409)
            self.assertEqual(known["code"], "receipt_target_readonly")
            conflicts = request(supply, "POST", {**data, "url": link.replace(fixtures.POST_ID, SECOND_ID)}, 409)
            self.assertEqual(conflicts["code"], "idempotency_conflict")
            self.assertEqual(self.store.publication_queue("completed")["items"][0]["moderation_status"], "unknown")
            self.assertTrue(server.store.integration.tick())
            self.assertEqual(self.evidence_calls()[0]["payload"], {
                "schema_version": 1, "receipt_revision": saved["revision"], "publication_ids": [fixtures.POST_ID]})
            sent = self.outbox()[0]
            self.assertEqual((sent["id"], sent["payload"]), (event_id, original_event["payload"]))
            self.assertEqual(sent["evidence_ack_revision"], saved["revision"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_native_supply_link_is_hidden_and_rejected_for_known_or_ineligible_receipts(self):
        self.connect_and_bind()
        link = "https://www.douyin.com/note/" + fixtures.POST_ID
        for scenario, changes, command, expected_code in (
            ("known_id", {"platform_post_id": SECOND_ID}, None, "receipt_target_readonly"),
            ("known_url", {"url": link}, None, "receipt_target_readonly"),
            ("old_other_url", {"url": "https://fixture.invalid/old"}, None, "receipt_target_readonly"),
            ("unverified", {"status": "failed"}, None, "receipt_link_unavailable"),
            ("other_channel", {"platform_id": "fixture-other-platform"}, None, "receipt_link_unavailable"),
            ("cancelled", {}, "UPDATE tasks SET status='cancelled' WHERE id=?", "receipt_link_unavailable"),
            ("recycled", {}, "UPDATE receipts SET trashed_at='2026-11-20T11:00:00+08:00' WHERE task_id=?", "not_found"),
        ):
            with self.subTest(scenario=scenario):
                plan = self.plan(title=scenario)
                receipt = self.manual_receipt(plan)
                with self.store.write() as db:
                    db.execute("UPDATE receipts SET content=json_patch(content,?) WHERE id=?", (json.dumps(changes), receipt["id"]))
                    if command:
                        db.execute(command, (plan["id"],))
                state = self.store.state("receipts", receipt["id"])
                projected, = state["receipts"] + state["trash"]["receipts"]
                self.assertNotIn("supply-link", projected["allowed_actions"])
                with self.assertRaises(DomainError) as refused:
                    self.store.supply_receipt_link(receipt["id"], {"url": link, "expected_revision": receipt["revision"],
                                                                    "idempotency_key": uuid4().hex})
                self.assertEqual(refused.exception.code, expected_code)

    def test_native_first_link_repairs_only_a_malformed_legacy_id(self):
        self.accepted_receipt()
        with self.store.write() as db:
            db.execute("UPDATE receipts SET content=json_set(content,'$.platform_post_id','legacy-invalid-id') WHERE id=?",
                       (self.receipt_id,))
        old, = self.store.state("receipts", self.receipt_id)["receipts"]
        self.assertIn("supply-link", old["allowed_actions"])
        job = self.store.captures.schedule(self.receipt_id)
        self.assertEqual((job["state"], job["error_code"]), ("needs_attention", "capture_target_invalid"))
        url = "https://www.douyin.com/note/" + fixtures.POST_ID
        saved = self.store.supply_receipt_link(self.receipt_id, {
            "url": url, "expected_revision": old["revision"], "idempotency_key": uuid4().hex})
        current, = self.store.state("receipts", self.receipt_id)["receipts"]
        self.assertEqual((current["url"], current["platform_post_id"], current["capture"]["state"]),
                         (url, fixtures.POST_ID, "queued"))
        self.assertNotIn("supply-link", current["allowed_actions"])
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["evidence_ack_revision"], saved["revision"])
        self.assertEqual(self.evidence_calls()[0]["payload"]["publication_ids"], [fixtures.POST_ID])


if __name__ == "__main__":
    unittest.main()
