"""Public account presentation follows the observed Douyin identity."""

from copy import deepcopy
import base64
import json
from pathlib import Path
import tempfile
import unittest

from workbench.errors import DomainError
from workbench.media import Media
from workbench.store import Store


class AccountMetadataStoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output/tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="account-metadata-", dir=root)
        self.addCleanup(self.temporary.cleanup)
        self.store = Store(Path(self.temporary.name))
        self.account_id = self.store.add_account({"name": "旧本机名称", "handle": "fixture_handle"})
        self.identity = {"handle": "fixture_handle", "sec_uid": "fixture_uid", "nickname": "平台昵称",
                         "avatar_url": "https://p3.douyinpic.com/avatar/original.jpg", "source": "browser_login"}
        with self.store.write() as db:
            db.execute("UPDATE account_links SET content=? WHERE account_id=?", (json.dumps(self.identity), self.account_id))

    def account(self):
        return next(item for item in self.store.state()["accounts"] if item["id"] == self.account_id)

    def test_display_uses_douyin_nickname_and_name_is_not_a_mutable_field(self):
        account = self.account()
        self.assertEqual(account["name"], "平台昵称")
        with self.assertRaises(DomainError) as caught:
            self.store.update_account(self.account_id, {"expected_revision": account["revision"], "name": "自行改名"})
        self.assertEqual(caught.exception.code, "account_name_readonly")
        self.store.update_account(self.account_id, {"expected_revision": account["revision"], "note": "本机备注"})
        self.assertEqual(self.account()["note"], "本机备注")
        self.assertEqual(self.account()["name"], "平台昵称")

    def test_matching_login_updates_only_public_metadata(self):
        image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        root = Path(__file__).resolve().parents[1]
        asset = Media(self.store.directory, root / "web").save("fixture.png", image)
        self.store.register_assets([asset])
        work = self.store.create_work({"title": "已有计划的作品", "kind": "image", "account_id": self.account_id, "asset_ids": [asset["id"]]})
        self.store.create_plan({"work_id": work["id"], "expected_revision": work["revision"], "idempotency_key": "metadata-plan"})
        with self.store.connect() as db:
            plans_before = [row[0] for row in db.execute("SELECT snapshot FROM tasks")]
        identity = {**self.identity, "nickname": "更新后的抖音昵称",
                    "avatar_url": "https://p11.douyinpic.com/avatar/new.jpg?from=public"}
        self.assertTrue(self.store.refresh_account_metadata(self.account_id, identity)["updated"])
        account = self.account()
        self.assertEqual(account["name"], identity["nickname"])
        self.assertEqual(account["avatar_url"], "https://p11.douyinpic.com/avatar/new.jpg")
        self.assertEqual(account["identity"]["handle"], self.identity["handle"])
        self.assertEqual(account["identity"]["sec_uid"], self.identity["sec_uid"])
        revision = account["revision"]
        self.assertFalse(self.store.refresh_account_metadata(self.account_id, identity)["updated"])
        self.assertEqual(self.account()["revision"], revision)
        with self.store.connect() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT snapshot FROM tasks")], plans_before)

    def test_other_handle_or_known_uid_cannot_replace_presentation(self):
        before = deepcopy(self.account())
        for changes in ({"handle": "other_handle"}, {"sec_uid": "other_uid"}, {"sec_uid": ""}):
            with self.subTest(changes=changes), self.assertRaises(DomainError):
                self.store.refresh_account_metadata(self.account_id, {**self.identity, **changes, "nickname": "其他账号"})
            self.assertEqual(self.account(), before)

    def test_same_nickname_for_different_douyin_handles_stays_distinct(self):
        other_id = self.store.add_account({"name": "平台昵称", "handle": "different_handle"})
        other = {**self.identity, "handle": "different_handle", "sec_uid": "different_uid"}
        with self.store.write() as db:
            db.execute("UPDATE account_links SET content=? WHERE account_id=?", (json.dumps(other), other_id))
        accounts = self.store.state()["accounts"]
        self.assertEqual(len(accounts), 2)
        self.assertEqual({item["name"] for item in accounts}, {"平台昵称"})
        self.assertEqual(len({item["identity"]["handle"] for item in accounts}), 2)


if __name__ == "__main__":
    unittest.main()
