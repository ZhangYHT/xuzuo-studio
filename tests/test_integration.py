"""Exercise collection integration with owned data and in-memory credentials."""

import base64
import copy
from contextlib import contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

from server import WorkbenchServer
from workbench.errors import DomainError
from workbench.integration import CollectionSync, endpoint_url, request_bridge
from workbench.media import Media
from workbench.publication import LOCAL_TIMEZONE
from workbench.store import Store


FIXTURE_TOKEN = "fixture-only-memory-credential-never-a-real-secret"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
POST_ID = "7700000000000000001"
CENTRAL_ACCOUNT = {"id": "fixture-central-account", "sec_uid": "fixture-sec-uid", "handle": "fixture-handle", "nickname": "自造中央账号", "enabled": True}


class MemoryCredentials:
    def __init__(self):
        self.values = {}

    def put(self, target, value):
        if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 2400:
            raise DomainError("测试凭据格式有误", field="token")
        self.values[target] = value

    def get(self, target):
        return self.values.get(target)


class FakeBridge:
    def __init__(self):
        self.calls = []
        self.accounts = [dict(CENTRAL_ACCOUNT)]
        self.events = {}
        self.evidence = {}
        self.lose_first_response = False
        self.lose_evidence_response = False
        self.response_extras = {}
        self.poll_status = "checked"
        self.on_accounts = None

    def __call__(self, endpoint, token, path, payload=None):
        if token != FIXTURE_TOKEN:
            raise AssertionError("unexpected fixture credential")
        self.calls.append({"endpoint": endpoint, "path": path, "payload": copy.deepcopy(payload)})
        if path == "/v1/accounts":
            if self.on_accounts:
                self.on_accounts()
            return {"accounts": copy.deepcopy(self.accounts)}
        if path.endswith("/evidence"):
            event_id = path.split("/")[-2]
            original = self.events.get(event_id)
            if original is None:
                raise DomainError("fixture event missing", "bridge_http_error", 404)
            revision = payload["receipt_revision"]
            ids = sorted(payload["publication_ids"])
            revisions = self.evidence.setdefault(event_id, {})
            if revision in revisions and revisions[revision] != ids:
                raise DomainError("fixture evidence conflict", "bridge_http_error", 409)
            revisions[revision] = copy.deepcopy(ids)
            if self.lose_evidence_response:
                self.lose_evidence_response = False
                raise DomainError("fixture evidence response lost", "bridge_unavailable", 503)
            current = max(revisions)
            return {"event_id": event_id, "status": self.poll_status,
                    "job_ids": ["fixture-sync-job"], "accepted_receipt_revision": revision,
                    "evidence_revision": current, "publication_ids": copy.deepcopy(revisions[current]),
                    **self.response_extras}
        if payload is not None:
            previous = self.events.get(payload["event_id"])
            if previous is not None and previous != payload:
                raise DomainError("fixture event conflict", "bridge_http_error", 409)
            self.events[payload["event_id"]] = copy.deepcopy(payload)
            if self.lose_first_response:
                self.lose_first_response = False
                raise DomainError("fixture response lost", "bridge_unavailable", 503)
            return {"event_id": payload["event_id"], "status": "accepted", "job_ids": ["fixture-sync-job"], **self.response_extras}
        event_id = path.rsplit("/", 1)[-1]
        revisions = self.evidence.get(event_id, {})
        current = max(revisions, default=0)
        ids = revisions[current] if current else self.events[event_id]["publication_ids"]
        return {"event_id": event_id, "status": self.poll_status,
                "job_ids": ["fixture-sync-job"], "message": "fixture collection result",
                "evidence_revision": current, "publication_ids": copy.deepcopy(ids), **self.response_extras}


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        temporary_root = root / "output" / "tests"
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=temporary_root)
        self.directory = Path(self.temporary.name)
        self.vault_guard = patch("workbench.credentials.WindowsCredentials._api", side_effect=AssertionError("tests must never access Windows Vault"))
        self.vault_guard.start()
        self.addCleanup(self.vault_guard.stop)
        self.credentials = MemoryCredentials()
        self.bridge = FakeBridge()
        self.store = Store(self.directory, credentials=self.credentials, bridge_transport=self.bridge)
        self.account_id = self.store.add_account({"name": "自造本地账号"})
        self.asset = Media(self.directory, root / "web").save("fixture.png", PNG)
        self.store.register_assets([self.asset])

    def tearDown(self):
        self.temporary.cleanup()

    def configure(self, **changes):
        return self.store.integration.configure({"endpoint": "https://sync.fixture.invalid", "device_id": "fixture-device", "enabled": True, "token": FIXTURE_TOKEN, **changes})

    def local_account(self):
        return next(item for item in self.store.state()["accounts"] if item["id"] == self.account_id)

    def bind(self, *, sec_uid=CENTRAL_ACCOUNT["sec_uid"]):
        return self.store.integration.bind_account(self.account_id, {"expected_revision": self.local_account()["revision"], "handle": CENTRAL_ACCOUNT["handle"], "sec_uid": sec_uid})

    def connect_and_bind(self):
        self.configure()
        self.store.integration.refresh_accounts()
        self.bind()

    def work(self, title="测试作品", **changes):
        return self.store.create_work({"title": title, "body": "测试文案", "kind": "image", "account_id": self.account_id, "asset_ids": [self.asset["id"]], **changes})

    def plan(self, **changes):
        work = self.work(**changes)
        return self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"], "idempotency_key": "fixture-plan-" + work["id"]})

    def manual_receipt(self, plan):
        return self.store.save_receipt({"task_id": plan["id"], "submitted_at": datetime.now(LOCAL_TIMEZONE).isoformat(timespec="seconds"), "status": "submitted"})

    def outbox(self):
        with self.store.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM collection_outbox ORDER BY created_at,id")]

    def due(self, event_id):
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE id=?", (event_id,))

    def test_failed_schema_upgrade_rolls_back_earlier_ddl(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE collection_outbox(id TEXT PRIMARY KEY)")

        @contextmanager
        def write():
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

        store = MagicMock()
        store.write = write
        with self.assertRaises(sqlite3.OperationalError):
            CollectionSync(store, credentials=self.credentials)
        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='collection_config'").fetchone())

    def test_reused_pid_reclaims_same_event_and_fences_its_old_result_and_failure(self):
        self.connect_and_bind()
        self.manual_receipt(self.plan())
        sync = self.store.integration
        with self.store.write() as db:
            old = sync._claim(db)
            self.assertTrue(sync.active_collections(db))
            db.execute("UPDATE collection_outbox SET sending_started_us=1 WHERE id=?", (old["id"],))
            self.assertFalse(sync.active_collections(db))
            current = sync._claim(db)
            self.assertEqual(current["id"], old["id"])
            self.assertNotEqual(current["sending_lease"], old["sending_lease"])
            sync._save_result(db, old, {"status": "checked"}, 1)
            sync._save_failure(db, old, DomainError("fixture stale result", "bridge_http_error", 422), None)
            preserved = db.execute("SELECT state,attempts,sending_lease FROM collection_outbox WHERE id=?", (old["id"],)).fetchone()
            self.assertEqual(tuple(preserved), ("pending", 0, current["sending_lease"]))
        self.assertEqual(len(self.outbox()), 1)

    def test_late_transport_reply_cannot_clear_a_new_send_lease(self):
        self.connect_and_bind()
        self.manual_receipt(self.plan())
        sync = self.store.integration

        def delayed_reply(endpoint, token, path, payload):
            with self.store.write() as db:
                db.execute("UPDATE collection_outbox SET sending_started_us=1 WHERE id=?", (payload["event_id"],))
                self.assertIsNotNone(sync._claim(db))
            return self.bridge(endpoint, token, path, payload)

        with patch.object(sync, "transport", side_effect=delayed_reply):
            self.assertTrue(sync.tick())
        event = self.outbox()[0]
        self.assertTrue(event["sending_lease"])
        self.assertEqual((event["state"], event["attempts"]), ("pending", 0))
        self.assertEqual(list(self.bridge.events), [event["id"]])

    def test_legacy_pid_only_send_waits_for_grace_then_reuses_original_event_id(self):
        self.connect_and_bind()
        self.manual_receipt(self.plan())
        event_id = self.outbox()[0]["id"]
        with self.store.write() as db:
            db.execute("UPDATE collection_outbox SET sending_pid=?,sending_at=? WHERE id=?",
                       (os.getpid(), datetime.now(LOCAL_TIMEZONE).isoformat(), event_id))
            self.assertIsNone(self.store.integration._claim(db))
            past = datetime.now(LOCAL_TIMEZONE) - timedelta(minutes=3)
            db.execute("UPDATE collection_outbox SET sending_at=? WHERE id=?", (past.isoformat(), event_id))
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(list(self.bridge.events), [event_id])

    def test_recycled_sources_explain_blocked_retries_and_restore_the_original_event(self):
        plan = self.plan()
        receipt = self.manual_receipt(plan)
        event_id = self.outbox()[0]["id"]
        state = self.store.state()
        for resource, item, revision, noun in (
            ("works", state["drafts"][0]["id"], "revision", "作品"),
            ("publication-plans", plan["id"], "control_revision", "发布计划"),
            ("accounts", self.account_id, "revision", "账号"),
            ("receipts", receipt["id"], "revision", "回执"),
        ):
            key = {"works": "drafts", "publication-plans": "tasks"}.get(resource, resource)
            source = next(row for row in self.store.state()[key] if row["id"] == item)
            self.store.recycle(resource, item, {"expected_revision": source[revision]})
            recycled = self.store.state()
            event = recycled["integration"]["events"][0]
            self.assertIn(noun, event["retry_block_reason"])
            before = self.outbox()
            with self.assertRaises(DomainError) as rejected:
                self.store.integration.retry(event_id)
            self.assertEqual(rejected.exception.code, "collection_source_recycled")
            self.assertEqual(self.outbox(), before)
            trashed = next(row for row in recycled["trash"][key] if row["id"] == item)
            self.store.recycle(resource, item, {"expected_revision": trashed[revision]}, restore=True)
            self.assertFalse(self.store.state()["integration"]["events"][0]["retry_block_reason"])
            self.assertEqual(self.store.integration.retry(event_id)["id"], event_id)

    def no_persisted_credential(self):
        self.assertFalse(FIXTURE_TOKEN in json.dumps(self.store.state(), ensure_ascii=False), "fixture credential reached API state")
        for path in self.store.path.parent.glob("workbench.sqlite3*"):
            if path.is_file():
                data = path.read_bytes()
                self.assertFalse(FIXTURE_TOKEN.encode() in data or FIXTURE_TOKEN.encode("utf-16-le") in data, "fixture credential reached SQLite or WAL")

    def test_new_devices_default_to_company_bridge_and_enroll_on_first_connection(self):
        config = self.store.state()["integration"]
        self.assertEqual(config["endpoint"], "https://collector.example.invalid:18768")
        self.assertTrue(config["enabled"])
        self.assertFalse(config["credential_saved"])
        self.assertEqual(config["accounts"], [])
        issued = {"endpoint": "https://collector.example.invalid:18768", "device_id": "enrolled-fixture-device-0001",
                  "credential": "fixture-enrolled-only-never-real"}
        with patch("workbench.integration.request_enrollment", return_value=(issued, "b" * 64)) as enroll:
            enrolled_config, token = self.store.integration.connection()
        self.assertEqual(token, issued["credential"])
        self.assertEqual(enrolled_config["device_id"], issued["device_id"])
        self.assertTrue(enrolled_config["credential_saved"])
        self.assertIn("enrolled_at", enrolled_config)
        saved = self.store.state()["integration"]
        self.assertTrue(saved["credential_saved"])
        self.assertEqual(saved["device_id"], issued["device_id"])
        self.assertEqual(len(enroll.call_args_list), 1)
        self.assertEqual(saved["tls_pin"], "b" * 64)
        self.assertFalse(self.bridge.calls)
        self.no_persisted_credential()

    def test_manual_device_credentials_skip_auto_enrollment(self):
        self.configure()
        with patch("workbench.integration.request_enrollment", side_effect=AssertionError("manual credentials must not enroll")):
            config, token = self.store.integration.connection()
        self.assertEqual(config["device_id"], "fixture-device")
        self.assertEqual(token, FIXTURE_TOKEN)

    def test_enrollment_denied_explains_administrator_action(self):
        from workbench.integration import request_enrollment as _request_enrollment  # noqa: F401
        with patch("workbench.integration.request_enrollment",
                   side_effect=DomainError("采集服务未开启设备自动登记，请由管理员配置设备凭据", "enrollment_failed", 404)):
            with self.assertRaises(DomainError) as denied:
                self.store.integration.connection()
        self.assertEqual(denied.exception.code, "enrollment_failed")
        self.assertFalse(self.store.state()["integration"]["credential_saved"])

    def test_only_untouched_blank_legacy_config_receives_company_defaults(self):
        original = {"endpoint": "", "device_id": "fixture-legacy-device", "enabled": False,
                    "credential_saved": False, "accounts": []}
        cases = [
            (original, True),
            ({**original, "revision": 1}, False),
            ({**original, "endpoint": "https://custom.fixture.invalid"}, False),
            ({**original, "credential_saved": True}, False),
            ({**original, "credential_id": "previous-credential"}, False),
            ({**original, "accounts": [CENTRAL_ACCOUNT]}, False),
        ]
        for legacy, migrate in cases:
            with self.subTest(config=legacy):
                with self.store.write() as db:
                    db.execute("UPDATE collection_config SET content=? WHERE id=1", (json.dumps(legacy),))
                self.store = Store(self.directory, credentials=self.credentials, bridge_transport=self.bridge)
                with self.store.connect() as db:
                    actual = self.store.integration.config(db)
                expected = {**legacy, "endpoint": "https://collector.example.invalid:18768", "enabled": True} if migrate else legacy
                self.assertEqual(actual, expected)

    def test_explicit_disabled_default_endpoint_survives_reopening(self):
        self.store.integration.configure({"enabled": False})
        self.store = Store(self.directory, credentials=self.credentials, bridge_transport=self.bridge)
        self.assertFalse(self.store.state()["integration"]["enabled"])

    def test_verified_collection_mapping_can_attach_during_unknown_task_without_changing_task(self):
        self.configure()
        self.store.integration.refresh_accounts()
        observed = {"handle": CENTRAL_ACCOUNT["handle"], "sec_uid": CENTRAL_ACCOUNT["sec_uid"],
                    "source": "browser_login", "nickname": "已核验账号"}
        with self.store.write() as db:
            db.execute("INSERT INTO account_links VALUES(?,?,?)", (self.account_id, json.dumps(observed), "fixture"))
        plan = self.plan()
        with self.store.write() as db:
            db.execute("UPDATE tasks SET status='unknown' WHERE id=?", (plan["id"],))
        before = self.store.state()["tasks"]
        self.store.integration.bind_account(self.account_id, {
            "expected_revision": self.local_account()["revision"], "collection_sec_uid": CENTRAL_ACCOUNT["sec_uid"]})
        identity = self.local_account()["identity"]
        self.assertEqual(identity["central_account_id"], CENTRAL_ACCOUNT["id"])
        for name, value in observed.items():
            self.assertEqual(identity[name], value)
        self.assertEqual(self.store.state()["tasks"], before)
        self.assertIsNone(self.store.claim_execution())
        for changes in ({"collection_sec_uid": ""}, {"collection_sec_uid": "different-sec-uid"},
                        {"sec_uid": CENTRAL_ACCOUNT["sec_uid"]},
                        {"collection_sec_uid": CENTRAL_ACCOUNT["sec_uid"], "handle": "changed-handle"}):
            with self.subTest(changes=changes), self.assertRaises(DomainError) as locked:
                self.store.integration.bind_account(self.account_id, {
                    "expected_revision": self.local_account()["revision"], **changes})
            self.assertEqual(locked.exception.code, "account_locked")

    def test_verified_collection_mapping_keeps_running_execution_lock(self):
        self.connect_and_bind()
        identity = self.local_account()["identity"]
        identity.update(source="browser_login", central_account_id=None)
        with self.store.write() as db:
            db.execute("UPDATE account_links SET content=? WHERE account_id=?", (json.dumps(identity), self.account_id))
        work = self.work()
        self.store.create_batch({"items": [{"id": work["id"], "expected_revision": work["revision"]}],
                                 "idempotency_key": "fixture-running-mapping"})
        execution = self.store.claim_execution()
        self.assertIsNotNone(execution)
        with self.assertRaises(DomainError) as locked:
            self.store.integration.bind_account(self.account_id, {
                "expected_revision": self.local_account()["revision"], "collection_sec_uid": CENTRAL_ACCOUNT["sec_uid"]})
        self.assertEqual(locked.exception.code, "account_locked")
        self.assertIsNone(self.local_account()["identity"]["central_account_id"])

    def test_configured_ca_bypasses_proxy_only_when_company_ca_is_set(self):
        endpoints = ["https://sync.example.invalid:18768", "https://192.0.2.20:18769",
                     "https://custom.fixture.invalid", "http://127.0.0.1:18768"]
        context = ssl.create_default_context()
        for endpoint in endpoints:
            with self.subTest(endpoint=endpoint, configured=True):
                opener = MagicMock()
                opener.open.return_value.__enter__.return_value.read.return_value = b'{"accounts":[]}'
                with patch.dict(os.environ, {"XUZUO_COLLECTION_CA": "fixture-ca.pem"}), \
                        patch("workbench.integration.ssl.create_default_context", return_value=context) as create, \
                        patch("workbench.integration.urllib.request.build_opener", return_value=opener) as build:
                    result = request_bridge(endpoint, FIXTURE_TOKEN, "/v1/accounts")
                self.assertEqual(result, {"accounts": []})
                create.assert_called_once_with(cafile="fixture-ca.pem")
                handlers = build.call_args.args
                proxy = [handler for handler in handlers if isinstance(handler, urllib.request.ProxyHandler)]
                https = [handler for handler in handlers if isinstance(handler, urllib.request.HTTPSHandler)]
                self.assertEqual(len(proxy), 1)
                self.assertEqual(proxy[0].proxies, {})
                self.assertEqual(len(https), 1)
                self.assertEqual(https[0]._context, context)
        for endpoint in endpoints:
            with self.subTest(endpoint=endpoint, configured=False):
                opener = MagicMock()
                opener.open.return_value.__enter__.return_value.read.return_value = b'{"accounts":[]}'
                with patch.dict(os.environ, {"XUZUO_COLLECTION_CA": ""}), \
                        patch("workbench.integration._peer_certificate_fingerprint", return_value="a" * 64), \
                        patch("workbench.integration.urllib.request.build_opener", return_value=opener) as build:
                    self.assertEqual(request_bridge(endpoint, FIXTURE_TOKEN, "/v1/accounts"), {"accounts": []})
                handlers = build.call_args.args
                proxy = [handler for handler in handlers if isinstance(handler, urllib.request.ProxyHandler)]
                https = [handler for handler in handlers if isinstance(handler, urllib.request.HTTPSHandler)]
                self.assertEqual(len(proxy), 1)
                self.assertEqual(proxy[0].proxies, {})
                self.assertEqual(len(https), 1)
                if endpoint.startswith("https://"):
                    self.assertTrue(https[0]._context.check_hostname)
                    self.assertEqual(https[0]._context.verify_mode, ssl.CERT_REQUIRED)

    def test_configuration_keeps_credential_in_memory_outside_sqlite_wal_and_state(self):
        # Pin a read snapshot so the writer's pages remain in WAL during inspection.
        with self.store.connect() as observer:
            observer.execute("BEGIN")
            observer.execute("SELECT content FROM collection_config WHERE id=1").fetchone()
            self.configure()
            self.assertTrue(Path(str(self.store.path) + "-wal").is_file())
            self.assertTrue(self.credentials.values)
            config = self.store.state()["integration"]
            self.assertTrue(config["credential_saved"])
            self.assertNotIn("token", config)
            self.no_persisted_credential()

    def test_endpoint_validation_supports_https_and_explicit_loopback_testing(self):
        for value in ["https://sync.fixture.invalid/", "http://127.0.0.1:18768", "http://localhost:18768", "http://[::1]:18768"]:
            self.assertEqual(endpoint_url(value), value.rstrip("/"))
        for value in ["", "http://sync.fixture.invalid", "file:///tmp/bridge", "https://user:pass@sync.fixture.invalid", "https://sync.fixture.invalid?token=x", "https://sync.fixture.invalid#fragment", "https://sync.fixture.invalid:bad", "https://sync.fixture.invalid:70000"]:
            with self.subTest(value=value):
                with self.assertRaises(DomainError):
                    endpoint_url(value)

    def test_nested_account_fields_are_rejected_before_persistence(self):
        self.configure()
        for field in ("id", "sec_uid", "handle", "nickname", "enabled"):
            with self.subTest(field=field):
                self.bridge.accounts = [{**CENTRAL_ACCOUNT, field: {"unexpected": FIXTURE_TOKEN}}]
                with self.assertRaises(DomainError) as failed:
                    self.store.integration.refresh_accounts()
                self.assertEqual(failed.exception.code, "bridge_response_invalid")
                self.assertEqual(self.store.state()["integration"]["accounts"], [])
                self.no_persisted_credential()

    def test_accounts_refresh_whitelists_fields_and_binding_checks_revision_scope_and_plan_lock(self):
        self.configure()
        self.bridge.accounts[0]["token"] = FIXTURE_TOKEN
        listed = self.store.integration.refresh_accounts()["accounts"]
        self.assertEqual(set(listed[0]), {"id", "sec_uid", "handle", "nickname", "enabled"})
        revision = self.local_account()["revision"]
        result = self.bind()
        self.assertEqual(result["revision"], revision + 1)
        self.assertEqual(self.local_account()["identity"]["central_account_id"], CENTRAL_ACCOUNT["id"])
        with self.assertRaises(DomainError) as stale:
            self.store.integration.bind_account(self.account_id, {"expected_revision": revision, "sec_uid": CENTRAL_ACCOUNT["sec_uid"]})
        self.assertEqual(stale.exception.code, "revision_conflict")
        with self.assertRaises(DomainError):
            self.bind(sec_uid="not-authorized-by-central-service")
        plan = self.plan()
        with self.assertRaises(DomainError) as locked:
            self.bind()
        self.assertEqual(locked.exception.code, "account_locked")
        self.store.cancel_task(plan["id"])
        self.bind()
        self.no_persisted_credential()

    def test_refresh_cannot_write_a_response_after_endpoint_changes(self):
        self.configure()
        self.bridge.on_accounts = lambda: self.configure(endpoint="https://other.fixture.invalid")
        with self.assertRaises(DomainError) as changed:
            self.store.integration.refresh_accounts()
        self.assertEqual(changed.exception.code, "revision_conflict")
        self.assertEqual(self.store.state()["integration"]["accounts"], [])

    def test_refresh_cannot_install_old_scope_after_credential_rotation_on_same_endpoint(self):
        self.configure()
        self.bridge.on_accounts = lambda: self.configure(token="fixture-only-rotated-credential")
        with self.assertRaises(DomainError) as changed:
            self.store.integration.refresh_accounts()
        self.assertEqual(changed.exception.code, "revision_conflict")
        self.assertEqual(self.store.state()["integration"]["accounts"], [])

    def test_verified_receipt_link_supplies_its_publication_id_to_collection(self):
        self.connect_and_bind()
        plan = self.plan()
        self.store.save_receipt({"task_id": plan["id"], "submitted_at": datetime.now(LOCAL_TIMEZONE).isoformat(),
                                 "status": "public", "url": "https://www.douyin.com/note/" + POST_ID})
        self.assertTrue(self.store.integration.tick())
        payload = next(call["payload"] for call in self.bridge.calls if call["payload"])
        self.assertEqual(payload["publication_ids"], [POST_ID])

    def test_manual_and_platform_receipts_each_create_one_outbox_and_share_one_run_batch(self):
        self.connect_and_bind()
        works = [self.work("手动测试"), self.work("平台测试")]
        batch = self.store.create_batch({"items": [{"id": item["id"], "expected_revision": item["revision"]} for item in works], "idempotency_key": "fixture-run"})
        plans = [item["task_id"] for item in batch["items"]]
        manual = self.manual_receipt({"id": plans[0]})
        self.store.save_receipt({"task_id": plans[0], "expected_revision": manual["revision"], "note": "修改回执文字"})
        execution = self.store.claim_execution()
        self.assertEqual(execution["id"], plans[1])
        self.store.advance_execution(execution["id"], execution["attempt_id"], "submitting")
        evidence = {"evidence": {"kind": "success_toast", "text": "投稿成功"}, "platform_post_id": POST_ID}
        receipt = self.store.complete_execution(execution["id"], execution["attempt_id"], evidence)
        next_start = self.store.state()["executor"]["next_start_at"]
        original_outbox = self.outbox()
        replayed = self.store.complete_execution(execution["id"], execution["attempt_id"], evidence)
        self.assertEqual(replayed, receipt)
        self.assertEqual(self.store.state()["executor"]["next_start_at"], next_start)
        rows = self.outbox()
        self.assertEqual(rows, original_outbox)
        self.assertEqual(len(rows), 2)
        self.assertEqual({item["batch_id"] for item in rows}, {batch["batch_id"]})
        self.assertEqual(len({item["receipt_id"] for item in rows}), 2)
        for _ in rows:
            self.store.integration.tick()
        sent = [call["payload"] for call in self.bridge.calls if call["payload"] is not None]
        self.assertEqual({item["source"] for item in sent}, {"manual", "platform"})
        self.assertEqual({item["batch_id"] for item in sent}, {batch["batch_id"]})
        self.assertTrue(all(item["accepted_count"] == 1 for item in sent))
        platform = next(item for item in sent if item["source"] == "platform")
        self.assertEqual(platform["publication_ids"], [POST_ID])

    def test_receipt_and_outbox_are_rolled_back_together_for_manual_and_platform_paths(self):
        self.connect_and_bind()
        manual_plan = self.plan()
        with patch.object(self.store.integration, "record_submission", side_effect=DomainError("fixture outbox failure")):
            with self.assertRaises(DomainError):
                self.manual_receipt(manual_plan)
        self.assertEqual(self.store.state()["receipts"], [])
        self.assertEqual(self.outbox(), [])
        self.assertEqual(self.store.state()["tasks"][0]["status"], "ready")
        self.manual_receipt(manual_plan)
        work = self.work("平台回滚测试")
        self.store.create_batch({"items": [{"id": work["id"], "expected_revision": work["revision"]}], "idempotency_key": "rollback-run"})
        execution = self.store.claim_execution()
        self.store.advance_execution(execution["id"], execution["attempt_id"], "submitting")
        result = {"evidence": {"kind": "success_toast", "text": "发布成功"}}
        with patch.object(self.store.integration, "record_submission", side_effect=DomainError("fixture outbox failure")):
            with self.assertRaises(DomainError):
                self.store.complete_execution(execution["id"], execution["attempt_id"], result)
        self.assertEqual(len(self.store.state()["receipts"]), 1)
        self.assertEqual(len(self.outbox()), 1)
        failed_task = next(item for item in self.store.state()["tasks"] if item["id"] == execution["id"])
        self.assertEqual(failed_task["status"], "submitting")
        self.store.complete_execution(execution["id"], execution["attempt_id"], result)
        self.assertEqual(len(self.outbox()), 2)

    def test_lost_response_retries_same_event_payload_then_only_polls_until_terminal(self):
        for terminal in ["checked", "synced"]:
            with self.subTest(terminal=terminal):
                self.connect_and_bind()
                plan = self.plan(title="重试测试 " + terminal)
                self.manual_receipt(plan)
                event_id = next(item["id"] for item in self.outbox() if item["batch_id"] == plan["id"])
                self.bridge.lose_first_response = True
                before = len(self.bridge.calls)
                self.store.integration.tick()
                frozen = next(item for item in self.outbox() if item["id"] == event_id)["payload"]
                self.assertIsNotNone(frozen)
                self.store = Store(self.directory, credentials=self.credentials, bridge_transport=self.bridge)
                self.due(event_id)
                self.store.integration.tick()
                posts = [call for call in self.bridge.calls[before:] if call["payload"] is not None]
                self.assertEqual(len(posts), 2)
                self.assertEqual(posts[0]["payload"], posts[1]["payload"])
                self.assertEqual(posts[0]["payload"]["event_id"], event_id)
                self.bridge.poll_status = terminal
                self.due(event_id)
                self.store.integration.tick()
                calls = self.bridge.calls[before:]
                self.assertIsNone(calls[-1]["payload"])
                self.assertEqual(calls[-1]["path"], "/v1/publication-events/" + event_id)
                self.assertEqual(next(item for item in self.outbox() if item["id"] == event_id)["state"], terminal)
                self.due(event_id)
                self.assertFalse(self.store.integration.tick())
                self.assertEqual(next(item for item in self.outbox() if item["id"] == event_id)["payload"], frozen)

    def test_remote_login_wait_is_polled_until_it_recovers_without_resending(self):
        self.connect_and_bind()
        self.manual_receipt(self.plan())
        self.store.integration.tick()
        event_id = self.outbox()[0]["id"]
        self.bridge.poll_status = "needs_attention"
        self.due(event_id)
        self.store.integration.tick()
        self.assertEqual(self.outbox()[0]["state"], "needs_attention")
        self.bridge.poll_status = "synced"
        self.due(event_id)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["state"], "synced")
        self.assertEqual(sum(call["payload"] is not None for call in self.bridge.calls), 1)

    def test_remote_wait_resumes_polling_after_transient_failure_and_restart(self):
        self.connect_and_bind()
        self.manual_receipt(self.plan())
        self.assertTrue(self.store.integration.tick())
        event_id = self.outbox()[0]["id"]
        event_path = "/v1/publication-events/" + event_id
        self.bridge.poll_status = "needs_attention"
        self.due(event_id)
        self.assertTrue(self.store.integration.tick())
        acknowledged = self.outbox()[0]
        self.assertEqual(acknowledged["state"], "needs_attention")
        self.assertIsNone(acknowledged["error"])

        def temporarily_unavailable(endpoint, token, path, payload=None):
            self.assertEqual(path, event_path)
            self.assertIsNone(payload)
            raise DomainError("fixture sync service temporarily unavailable", "bridge_unavailable", 503)

        self.store.integration.transport = temporarily_unavailable
        self.due(event_id)
        self.assertTrue(self.store.integration.tick())
        backed_off = self.outbox()[0]
        self.assertEqual(backed_off["error"], "fixture sync service temporarily unavailable")
        self.assertEqual(backed_off["remote"], acknowledged["remote"])
        self.assertEqual(backed_off["payload"], acknowledged["payload"])
        self.assertEqual(backed_off["attempts"], acknowledged["attempts"] + 1)

        self.bridge.poll_status = "synced"
        self.store = Store(self.directory, credentials=self.credentials, bridge_transport=self.bridge)
        self.assertFalse(self.store.integration.tick())  # Restart preserves the retry delay.
        self.due(event_id)
        self.assertTrue(self.store.integration.tick())
        self.assertEqual(self.outbox()[0]["state"], "synced")
        self.assertIsNone(self.outbox()[0]["error"])
        self.assertEqual(self.bridge.calls[-1]["path"], event_path)
        self.assertIsNone(self.bridge.calls[-1]["payload"])
        self.assertEqual(sum(call["payload"] is not None for call in self.bridge.calls), 1)

    def test_legacy_transport_errors_resume_acknowledged_events(self):
        self.connect_and_bind()
        for message in ("采集服务暂时不可用", "未能连接采集服务，将保留记录等待重试"):
            with self.subTest(message=message):
                self.bridge.poll_status = "needs_attention"
                self.manual_receipt(self.plan())
                self.assertTrue(self.store.integration.tick())
                posted = next(call for call in reversed(self.bridge.calls) if call["payload"] is not None)
                event_id = posted["payload"]["event_id"]
                self.due(event_id)
                self.assertTrue(self.store.integration.tick())
                # Version 0.6.13 kept the remote state and wrote the transport error over it.
                with self.store.write() as db:
                    db.execute("UPDATE collection_outbox SET error=?,attempts=attempts+1 WHERE id=? AND state='needs_attention'",
                               (message, event_id))
                self.bridge.poll_status = "synced"
                self.store = Store(self.directory, credentials=self.credentials, bridge_transport=self.bridge)
                self.assertFalse(self.store.integration.tick())
                self.due(event_id)
                self.assertTrue(self.store.integration.tick())
                self.assertEqual(self.bridge.calls[-1]["path"], "/v1/publication-events/" + event_id)
                self.assertIsNone(self.bridge.calls[-1]["payload"])
                resolved = next(row for row in self.outbox() if row["id"] == event_id)
                self.assertEqual(resolved["state"], "synced")
                self.assertIsNone(resolved["error"])

    def test_remote_wait_local_configuration_errors_require_explicit_retry(self):
        self.connect_and_bind()
        for status in (401, 409):
            with self.subTest(status=status):
                self.bridge.poll_status = "needs_attention"
                self.manual_receipt(self.plan())
                self.assertTrue(self.store.integration.tick())
                posted = next(call for call in reversed(self.bridge.calls) if call["payload"] is not None)
                event_id = posted["payload"]["event_id"]
                event_path = "/v1/publication-events/" + event_id
                self.due(event_id)
                self.assertTrue(self.store.integration.tick())

                def blocked(endpoint, token, path, payload=None):
                    self.assertEqual(path, event_path)
                    self.assertIsNone(payload)
                    raise DomainError("fixture authorization or configuration error", "bridge_http_error", status)

                self.store.integration.transport = blocked
                self.due(event_id)
                self.assertTrue(self.store.integration.tick())
                failed = next(row for row in self.outbox() if row["id"] == event_id)
                self.assertEqual(failed["state"], "needs_attention")
                self.assertIsNotNone(failed["remote"])
                self.assertEqual(failed["error"], "fixture authorization or configuration error")

                self.bridge.poll_status = "synced"
                self.store = Store(self.directory, credentials=self.credentials, bridge_transport=self.bridge)
                self.due(event_id)
                before = len(self.bridge.calls)
                self.assertFalse(self.store.integration.tick())
                self.assertEqual(len(self.bridge.calls), before)
                self.store.integration.retry(event_id)
                self.assertTrue(self.store.integration.tick())
                self.assertEqual(self.bridge.calls[-1]["path"], event_path)
                self.assertIsNone(self.bridge.calls[-1]["payload"])
                resolved = next(row for row in self.outbox() if row["id"] == event_id)
                self.assertEqual(resolved["state"], "synced")

    def test_account_binding_labels_use_the_last_authorization_for_this_device(self):
        self.connect_and_bind()
        self.assertEqual(self.local_account()["collection_binding"], "已绑定")
        self.bridge.accounts[0]["enabled"] = False
        self.store.integration.refresh_accounts()
        self.assertEqual(self.local_account()["collection_binding"], "已绑定 · 监控暂停")
        self.bridge.accounts.clear()
        self.store.integration.refresh_accounts()
        self.assertEqual(self.local_account()["collection_binding"], "已绑定 · 授权名单未匹配")
        self.configure()
        self.assertEqual(self.local_account()["collection_binding"], "已绑定 · 待核对授权")
        self.store.integration.configure({"enabled": False})
        self.assertEqual(self.local_account()["collection_binding"], "已绑定 · 通知停用")

    def test_each_receipt_exposes_only_its_own_collection_progress(self):
        self.connect_and_bind()
        first_id = self.manual_receipt(self.plan())["id"]
        self.store.integration.tick()
        second_id = self.manual_receipt(self.plan())["id"]
        receipts = {item["id"]: item for item in self.store.state()["receipts"]}
        self.assertEqual(receipts[first_id]["collection"]["state"], "accepted")
        self.assertEqual(receipts[first_id]["collection"]["state_label"], "已受理")
        self.assertEqual(receipts[second_id]["collection"], {"state": "pending", "state_label": "待通知", "message": ""})

    def test_handle_only_snapshot_can_be_explicitly_bound_after_submission_and_retried(self):
        self.configure()
        self.store.integration.refresh_accounts()
        self.bind(sec_uid="")
        plan = self.plan()
        self.manual_receipt(plan)
        event_id = self.outbox()[0]["id"]
        self.store.integration.tick()
        self.assertEqual(self.outbox()[0]["state"], "needs_attention")
        self.assertIsNone(self.outbox()[0]["payload"])
        self.bind()
        self.store.integration.retry(event_id)
        self.store.integration.tick()
        posts = [call for call in self.bridge.calls if call["payload"] is not None]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["payload"]["account_sec_uid"], CENTRAL_ACCOUNT["sec_uid"])
        self.assertEqual(self.outbox()[0]["id"], event_id)
        self.assertEqual(len(self.outbox()), 1)

    def test_scheduled_platform_time_survives_event_creation_and_retries(self):
        self.connect_and_bind()
        day = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=3)).date().isoformat()
        work = self.work(publication={"mode": "platform_scheduled", "date": day})
        batch = self.store.create_batch({"items": [{"id": work["id"], "expected_revision": work["revision"]}], "idempotency_key": "scheduled-run"})
        execution = self.store.claim_execution()
        chosen = execution["platform_publish_at"]
        self.assertEqual(chosen[:10], day)
        self.store.advance_execution(execution["id"], execution["attempt_id"], "submitting")
        self.store.complete_execution(execution["id"], execution["attempt_id"], {"evidence": {"kind": "success_toast", "text": "提交成功"}})
        self.store.integration.tick()
        payload = next(call["payload"] for call in self.bridge.calls if call["payload"] is not None)
        self.assertEqual(payload["expected_publish_at"], chosen)
        self.assertEqual(payload["batch_id"], batch["batch_id"])

    def test_success_response_extra_credentials_never_reach_state_or_database(self):
        self.connect_and_bind()
        self.manual_receipt(self.plan())
        self.bridge.response_extras = {"token": FIXTURE_TOKEN, "authorization": "Bearer " + FIXTURE_TOKEN, "message": "credential echo " + FIXTURE_TOKEN}
        self.store.integration.tick()
        self.no_persisted_credential()

    def test_request_bridge_refuses_redirect_without_forwarding_credential_to_target(self):
        visits = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                visits.append(self.path)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/target")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{}')

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with self.assertRaises(DomainError) as blocked:
                request_bridge(f"http://127.0.0.1:{server.server_port}", FIXTURE_TOKEN, "/redirect")
            self.assertEqual(blocked.exception.code, "redirect_refused")
            self.assertEqual(blocked.exception.status, 409)
            self.assertEqual(visits, ["/redirect"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_http_configuration_and_state_never_return_device_credential(self):
        server = WorkbenchServer(("127.0.0.1", 0), self.directory, credentials=self.credentials, bridge_transport=self.bridge, start_workers=False)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"

        def request(path, data=None, expected=200):
            headers = {"X-Workspace-Token": server.workspace_token}
            if data is not None:
                headers["Content-Type"] = "application/json"
            item = urllib.request.Request(base + path, None if data is None else json.dumps(data).encode(), headers, method="GET" if data is None else "POST")
            try:
                response = urllib.request.urlopen(item)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                body = response.read()
                self.assertEqual(response.status, expected)
                self.assertFalse(FIXTURE_TOKEN.encode() in body, "fixture credential reached HTTP response")
                return json.loads(body)

        try:
            result = request("/api/v2/integration/config", {"endpoint": "https://sync.fixture.invalid", "device_id": "fixture-device", "enabled": True, "token": FIXTURE_TOKEN})
            self.assertTrue(result["configured"])
            request("/api/v2/integration/accounts", {})
            state = request("/api/state")
            self.assertTrue(state["integration"]["credential_saved"])
            request("/api/v2/integration/config", {"endpoint": "https://user:pass@sync.fixture.invalid"}, expected=422)
            self.no_persisted_credential()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
