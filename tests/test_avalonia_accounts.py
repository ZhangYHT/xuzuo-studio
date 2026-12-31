"""Native account-management acceptance with a real catalog and fictional browser."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from server import WorkbenchServer
from avalonia_fixture import fixture_command
from test_account_login import FakeBrowsers, ForbiddenCredentials, IDENTITY, PublicProbe
from test_import_http import png


ROOT = Path(__file__).resolve().parents[1]


def account_fixture():
    return fixture_command(os.environ.get("XUZUO_AVALONIA_SMOKE") or os.environ.get("XUZUO_AVALONIA_ACCOUNT_SMOKE"))


class NativeAccountManagementTests(unittest.TestCase):
    def test_fresh_native_workspace_reports_missing_chrome_and_retries_after_installation(self):
        command = account_fixture()
        fixtures = ROOT / "output" / "tests"
        fixtures.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="avalonia-first-run-", dir=fixtures) as path:
            directory = Path(path)
            marker = directory / "fixture-chrome-installed"
            with WorkbenchServer(("127.0.0.1", 0), directory / "workspace", credentials=ForbiddenCredentials(),
                                 start_workers=False) as server, \
                    patch.object(server.browsers, "_installed_executable",
                                 side_effect=lambda _: str(marker) if marker.exists() else None), \
                    patch.object(server.browsers, "execution_endpoint", return_value=None), \
                    patch.object(server.browsers, "_profile_has_owner", return_value=False), \
                    patch.object(server.browsers, "_launch") as launch:
                self.assertEqual(server.account_logins.state(), [])
                self.assertEqual(server.store.overview_counts()["works"], 0)
                self.assertEqual(server.store.overview_counts()["accounts"], 0)
                thread = Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                    result = subprocess.run([*command, "--fresh-workspace-smoke",
                        f"http://127.0.0.1:{server.server_port}", str(marker)], capture_output=True, encoding="utf-8",
                        creationflags=flags, timeout=40,
                        env={**os.environ, "XUZUO_WORKSPACE_TOKEN": server.workspace_token})
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    launch.assert_called_once()
                    self.assertEqual(server.store.state()["accounts"], [])
                finally:
                    server.shutdown()
                    thread.join(timeout=5)

    def test_native_account_management_against_mocked_browser_and_local_catalog(self):
        command = account_fixture()
        fixtures = ROOT / "output" / "tests"
        fixtures.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="avalonia-accounts-", dir=fixtures) as path:
            probe, browser = PublicProbe(), FakeBrowsers()
            with WorkbenchServer(("127.0.0.1", 0), Path(path), credentials=ForbiddenCredentials(),
                                 login_probe_factory=lambda: probe, start_workers=False) as server:
                server.account_logins.browsers = browser
                active = server.account_logins.create({"idempotency_key": uuid4().hex})["id"]
                probe.result = {"status": "authenticated", "identity": {
                    **IDENTITY, "avatar_url": "https://p3.douyinpic.com/fixture.png",
                }}
                server.account_logins.tick()
                server.account_logins.tick()
                self.assertEqual(server.account_logins.get(active)["status"], "saved")
                with server.store.write() as db:
                    config = server.store.integration.config(db)
                    config.update(credential_saved=True, checked_at="2031-02-03T12:00:00+08:00", accounts=[
                        {"id": "matched-sync", "sec_uid": IDENTITY["sec_uid"], "handle": "cached_old_handle",
                         "nickname": "同一个虚构采集账号", "enabled": False},
                        {"id": "different-sync", "sec_uid": "different_fixture_uid", "handle": IDENTITY["handle"],
                         "nickname": "不可绑定的虚构账号", "enabled": True},
                    ])
                    db.execute("UPDATE collection_config SET content=? WHERE id=1", (json.dumps(config),))
                # The account is open, but the current login has not been observed
                # in this launcher session. Its prior verified time is still saved.
                server.account_logins.observed_activity.clear()
                other = server.store.add_account({"name": "可回收虚构账号"})
                server.account_logins.create({"idempotency_key": uuid4().hex})

                read_state = server.state
                activity_cursors = []

                def account_read(resource=None, item_id=None):
                    response = read_state(resource, item_id)
                    if resource == "accounts" and item_id is None and open_browser.called and not activity_cursors:
                        # The first read after opening Chrome is still unverified.
                        # Reproduce a new passive observation without a DB write.
                        before = server.state_cursor()
                        server.account_logins._next_metadata_refresh = 0
                        server.account_logins.refresh_metadata()
                        activity_cursors.append((before, server.state_cursor()))
                    return response

                with patch.object(server.browsers, "executable", return_value="fixture-chrome.exe"), \
                        patch.object(server.browsers, "open", return_value="已打开测试页") as open_browser, \
                        patch.object(server.browsers, "open_homepage", return_value="已打开测试页") as homepage, \
                        patch.object(server.browsers, "open_creator", return_value="已打开测试页") as creator, \
                        patch.object(server.browsers, "is_running", side_effect=browser.is_running), \
                        patch.object(server, "state", side_effect=account_read), \
                        patch("server.avatar_bytes", return_value=(png(12), "image/png")):
                    thread = Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                        completed = subprocess.run([*command, "--account-smoke",
                            f"http://127.0.0.1:{server.server_port}"], capture_output=True, encoding="utf-8",
                            creationflags=flags, timeout=40,
                            env={**os.environ, "XUZUO_WORKSPACE_TOKEN": server.workspace_token})
                        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                        self.assertEqual(len(activity_cursors), 1)
                        self.assertEqual(*activity_cursors[0])
                        self.assertEqual([operation.call_args.args[0] for operation in [open_browser, homepage, creator]], [active] * 3)
                        visible = server.store.state()["accounts"]
                        self.assertEqual([account["id"] for account in visible], [active])
                        identity = visible[0]["identity"]
                        self.assertEqual(identity["central_account_id"], None)
                        for key in ("nickname", "handle", "sec_uid"):
                            self.assertEqual(identity[key], IDENTITY[key])
                        self.assertEqual(identity["source"], "browser_login")
                        self.assertEqual([account["id"] for account in server.store.state()["trash"]["accounts"]], [other])
                    finally:
                        server.shutdown()
                        thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
