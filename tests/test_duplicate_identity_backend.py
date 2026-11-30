"""Douyin identities belong to one local account, including recycled records."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import unittest

from workbench.errors import DomainError
from workbench.store import Store


class DuplicateIdentityBackendTests(unittest.TestCase):
    def setUp(self):
        directory = Path(__file__).resolve().parents[1] / "output/tests"
        directory.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="duplicate-identity-backend-", dir=directory)
        self.store = Store(Path(self.temporary.name))

    def tearDown(self):
        self.temporary.cleanup()

    def account(self, name="虚构本地名称", handle=None):
        data = {"name": name}
        if handle is not None:
            data["handle"] = handle
        return self.store.add_account(data)

    def bind(self, account_id, handle, **extra):
        revision = self.store.get_account(account_id)["revision"]
        return self.store.integration.bind_account(account_id, {"expected_revision": revision, "handle": handle, **extra})

    def authorize(self, handle="", sec_uid="fixture-sec-uid"):
        with self.store.write() as db:
            config = self.store.integration.config(db)
            config["accounts"] = [{"id": "fixture-central", "handle": handle, "sec_uid": sec_uid,
                                   "nickname": "虚构采集账号", "enabled": True}]
            db.execute("UPDATE collection_config SET content=? WHERE id=1", (json.dumps(config),))

    def assert_duplicate(self, operation, existing_id, *, trashed=False, field="handle"):
        with self.assertRaises(DomainError) as caught:
            operation()
        error = caught.exception
        self.assertEqual((error.code, error.status, error.field), ("duplicate_account", 409, field))
        self.assertEqual(error.details["existing_account_id"], existing_id)
        self.assertEqual(error.details["existing_account_trashed"], trashed)
        state = self.store.state()
        existing = next(account for account in state["accounts"] + state["trash"]["accounts"] if account["id"] == existing_id)
        self.assertEqual(error.details["existing_account_name"], existing["name"])
        return error

    def test_trim_casefold_binding_is_unique_and_self_save_is_allowed(self):
        original = self.account()
        self.bind(original, "  Fixture_Douyin_号  ")
        self.assertEqual(self.store.state()["accounts"][0]["identity"]["handle"], "Fixture_Douyin_号")
        self.bind(original, "fixture_douyin_号")
        other = self.account("另一虚构本地名称")
        self.assert_duplicate(lambda: self.bind(other, " FIXTURE_DOUYIN_号 "), original)
        other_state = next(account for account in self.store.state()["accounts"] if account["id"] == other)
        self.assertNotIn("handle", other_state["identity"])
        self.bind(other, "different_fixture_号")

    def test_disabled_and_recycled_account_keep_identity_and_recycled_message_is_actionable(self):
        original = self.account()
        self.bind(original, "reserved_fixture")
        revision = self.store.get_account(original)["revision"]
        disabled = self.store.update_account(original, {"expected_revision": revision, "status": "disabled"})
        other = self.account("另一虚构本地名称")
        self.assert_duplicate(lambda: self.bind(other, "reserved_fixture"), original)
        self.store.recycle("accounts", original, {"expected_revision": disabled["revision"]})
        error = self.assert_duplicate(lambda: self.bind(other, "reserved_fixture"), original, trashed=True)
        self.assertIn("回收站", str(error))
        self.assertIn("恢复", str(error))

    def test_central_identity_is_checked_after_authorized_handle_resolution(self):
        original = self.account()
        self.bind(original, "fixture_canonical")
        other = self.account("另一虚构本地名称")
        self.authorize(" FIXTURE_CANONICAL ")
        self.assert_duplicate(lambda: self.bind(other, "different_typed_handle", sec_uid="fixture-sec-uid"), original)

    def test_nonempty_sec_uid_blocks_duplicates_even_if_typed_handles_differ(self):
        self.authorize()
        original = self.account()
        self.bind(original, "first_fixture_handle", sec_uid="fixture-sec-uid")
        other = self.account("另一虚构本地名称")
        self.assert_duplicate(lambda: self.bind(other, "different_fixture_handle", sec_uid="fixture-sec-uid"), original, field="sec_uid")

    def test_identity_creation_is_atomic_and_idempotent_with_optional_blank_compatibility(self):
        data = {"name": "虚构本地名称", "handle": " fixture_atomic ", "idempotency_key": "fixture-identity-create"}
        original = self.store.add_account(data)
        self.assertEqual(self.store.add_account(data), original)
        self.assertEqual(self.store.state()["accounts"][0]["identity"]["handle"], "fixture_atomic")
        self.assert_duplicate(lambda: self.store.add_account({"name": "无须保留的新行", "handle": "FIXTURE_ATOMIC"}), original)
        self.assertEqual(len(self.store.state()["accounts"]), 1)
        # A display name is not a verified platform identity.
        self.account("虚构本地名称")
        self.account("虚构本地名称", "   ")
        self.assertEqual(len(self.store.state()["accounts"]), 3)

    def test_invalid_identity_creation_rolls_back_new_account(self):
        with self.assertRaises(DomainError):
            self.store.add_account({"name": "不会保留", "handle": "invalid fixture"})
        with self.assertRaises(DomainError):
            self.store.add_account({"name": "不会保留", "handle": None})
        self.assertEqual(self.store.state()["accounts"], [])

    def test_concurrent_bindings_and_creations_have_only_one_winner(self):
        first, second = self.account("并发虚构一"), self.account("并发虚构二")
        competing_store = Store(Path(self.temporary.name))
        barrier = threading.Barrier(2)

        def bind_one(target):
            store, account_id = target
            barrier.wait()
            try:
                store.integration.bind_account(account_id, {"expected_revision": 1, "handle": "concurrent_fixture"})
                return "saved"
            except DomainError as error:
                return error.code

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(bind_one, [(self.store, first), (competing_store, second)]))
        self.assertCountEqual(results, ["saved", "duplicate_account"])
        barrier = threading.Barrier(2)

        def create_one(index):
            barrier.wait()
            try:
                self.store.add_account({"name": f"并发新建{index}", "handle": "create_fixture"})
                return "saved"
            except DomainError as error:
                return error.code

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(create_one, [1, 2]))
        self.assertCountEqual(results, ["saved", "duplicate_account"])
        self.assertEqual(len(self.store.state()["accounts"]), 3)

    def test_legacy_duplicate_cannot_be_restored_but_record_is_not_modified(self):
        original, old_duplicate = self.account(), self.account("旧虚构重复账号")
        self.bind(original, "legacy_fixture")
        self.store.recycle("accounts", old_duplicate, {"expected_revision": 1})
        with self.store.write() as db:
            db.execute("INSERT INTO account_links VALUES(?,?,?)", (old_duplicate, json.dumps({"handle": "LEGACY_FIXTURE", "sec_uid": ""}), "2026-11-11T10:00:00+08:00"))
        self.assert_duplicate(lambda: self.store.recycle("accounts", old_duplicate, {"expected_revision": 2}, restore=True), original)
        restored_state = self.store.state()
        self.assertEqual(len(restored_state["trash"]["accounts"]), 1)
        self.assertEqual(restored_state["trash"]["accounts"][0]["revision"], 2)

    def test_same_identity_binding_idempotency_result_can_replay_after_other_changes(self):
        original = self.account()
        payload = {"expected_revision": 1, "handle": "replay_fixture", "idempotency_key": "fixture-bind-intent"}
        result = self.store.integration.bind_account(original, payload)
        self.store.update_account(original, {"expected_revision": result["revision"], "note": "后来的备注"})
        self.assertEqual(self.store.integration.bind_account(original, payload), result)
        self.assertEqual(self.store.get_account(original)["note"], "后来的备注")

    def test_two_recycled_legacy_duplicates_can_restore_one_without_a_mutual_dead_end(self):
        first, second = self.account(), self.account("旧虚构重复账号")
        self.bind(first, "recycled_legacy_fixture")
        self.store.recycle("accounts", first, {"expected_revision": 2})
        self.store.recycle("accounts", second, {"expected_revision": 1})
        with self.store.write() as db:
            db.execute("INSERT INTO account_links VALUES(?,?,?)", (second, json.dumps({"handle": "RECYCLED_LEGACY_FIXTURE"}), "2026-11-11T10:00:00+08:00"))
        payload = {"expected_revision": 2, "idempotency_key": "fixture-restore-legacy-one"}
        restored = self.store.recycle("accounts", second, payload, restore=True)
        self.assertEqual(self.store.recycle("accounts", second, payload, restore=True), restored)
        self.assert_duplicate(lambda: self.store.recycle("accounts", first, {"expected_revision": 3}, restore=True), second)
        self.assertEqual([account["id"] for account in self.store.state()["accounts"]], [second])

    def test_enabling_legacy_duplicate_checks_active_identity_but_metadata_remains_editable(self):
        original, duplicate = self.account(), self.account("旧停用重复账号")
        self.bind(original, "legacy_enable_fixture")
        self.store.update_account(duplicate, {"expected_revision": 1, "status": "disabled"})
        with self.store.write() as db:
            db.execute("INSERT INTO account_links VALUES(?,?,?)", (duplicate, json.dumps({"handle": "LEGACY_ENABLE_FIXTURE"}), "2026-11-11T10:00:00+08:00"))
        updated = self.store.update_account(duplicate, {"expected_revision": 2, "note": "仍可整理备注"})
        self.assert_duplicate(lambda: self.store.update_account(duplicate, {"expected_revision": updated["revision"], "status": "active"}), original)
        self.assertEqual(self.store.get_account(duplicate)["status"], "disabled")
        self.store.recycle("accounts", original, {"expected_revision": 2})
        enabled = self.store.update_account(duplicate, {"expected_revision": updated["revision"], "status": "active"})
        self.assertEqual(self.store.get_account(duplicate)["status"], "active")
        self.assert_duplicate(lambda: self.store.recycle("accounts", original, {"expected_revision": 3}, restore=True), duplicate)
