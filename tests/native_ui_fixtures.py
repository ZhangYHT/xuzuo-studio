"""Owned browser and public-identity observations for native UI regression tests."""

from copy import deepcopy
from pathlib import Path
import re
import shutil
import threading


class NativeLoginFixture:
    def __init__(self, server):
        self.server = server
        self.directory = server.store.directory / "profiles"
        test_root = Path(__file__).resolve().parents[1] / "output" / "tests"
        if not self.directory.resolve().is_relative_to(test_root.resolve()):
            raise AssertionError("native browser fixture must stay beneath output/tests")
        self.lock = threading.RLock()
        self.running, self.opened = set(), []
        self.observation = {"status": "waiting_login", "message": "虚构账号等待扫码"}
        server.browsers = self
        server.account_logins.browsers = self
        server.account_logins.probe_factory = lambda: self

    def executable(self, channel="msedge"):
        return "fictional-native-browser"

    def open(self, identifier, channel="msedge", *, validate=None):
        if validate:
            validate()
        self._profile(identifier).mkdir(parents=True, exist_ok=True)
        self.running.add(identifier)
        self.opened.append(identifier)
        return "虚构账号登录窗口已打开"

    def _profile(self, identifier):
        target = self.directory / identifier
        if (not re.fullmatch(r"[a-f0-9]{32}", identifier) or target.is_symlink()
                or target.resolve().parent != self.directory.resolve()):
            raise AssertionError("native fixture profile escaped its owned directory")
        return target

    def endpoint(self, identifier):
        return "http://127.0.0.1:9" if self.is_running(identifier) else None

    def is_running(self, identifier):
        return identifier in self.running

    def has_exited(self, identifier):
        return identifier in self.opened and identifier not in self.running

    def status(self, identifier):
        return self.is_running(identifier)

    def close(self, identifier):
        self.running.discard(identifier)
        return True

    def discard_profile(self, identifier):
        target = self._profile(identifier)
        if self.is_running(identifier):
            raise AssertionError("native fixture browser must close before profile removal")
        if target.exists():
            shutil.rmtree(target)

    def inspect(self, endpoint):
        return deepcopy(self.observation)

    def authenticate(self, handle, nickname, sec_uid=""):
        self.observation = {"status": "authenticated", "identity": {
            "handle": handle, "nickname": nickname, "sec_uid": sec_uid}}
        self.server.account_logins.tick()
        self.server.account_logins.tick()
