"""Exercise the native desktop against an isolated workspace with the real HTTP service."""

import argparse
from pathlib import Path
from io import BytesIO
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from types import SimpleNamespace
from uuid import uuid4
from PIL import Image


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from server import WorkbenchServer
from workbench.errors import DomainError
from avalonia_fixture import fixture_command


def seed(store, media_directory):
    account = store.add_account({"name": "隔离测试账号"})
    store.integration.bind_account(account, {"expected_revision": 1, "handle": "native_smoke_fixture"})
    asset = uuid4().hex
    store.register_assets([{
        "id": asset, "file": asset + ".png", "name": "测试图.png",
        "mime": "image/png", "url": "/media/" + asset + ".png",
        "source_path": "旧目录/旧名.png", "original_name": "原始封面.png",
    }])
    Image.new("RGB", (40, 40), (72, 97, 85)).save(media_directory / (asset + ".png"))
    store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})

    def make_plan(title, body="", tags=None, *, category_path=()):
        work = store.create_work({"title": title, "body": body, "tags": tags or [],
                                  "account_id": account, "asset_ids": [asset], "category_path": list(category_path)})
        return store.create_plan({"work_id": work["id"], "expected_revision": work["revision"],
                                  "idempotency_key": uuid4().hex})["id"]

    received = make_plan("隔离测试：投稿已接收", "第一行\n可搜索的第二行", ["可搜索话题"],
                         category_path=("投稿时目录", "首批"))
    store.start_plan(received, {"expected_revision": 1})
    attempt = store.claim_execution()["attempt_id"]
    store.advance_execution(received, attempt, "submitting")
    store.complete_execution(received, attempt, {"evidence": {"kind": "success_toast", "text": "发布成功"}})
    with store.write() as db:
        db.execute("UPDATE collection_outbox SET state='needs_attention', error=?, attempts=1",
                   ("隔离测试：采集服务暂不可用",))

    paused = make_plan("隔离测试：投稿暂停", "隔离测试：投稿暂停\n这是冻结正文", ["隔离话题"])
    store.start_plan(paused, {"expected_revision": 1})
    attempt = store.claim_execution()["attempt_id"]
    store.advance_execution(paused, attempt, "music")
    store.fail_execution(paused, attempt, "测试选曲失败", error_code="music_unavailable")

    cancelled = make_plan("隔离测试：投稿取消")
    store.cancel_task(cancelled, {"expected_revision": 1})
    return account, paused


def main(*, windows_layout=False, design=None, smoke=None):
    command = fixture_command(smoke)
    output = ROOT / "output" / "avalonia"
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="fixture-", dir=output) as workspace:
        fixture = Path(workspace)
        sample = fixture / "隔离素材" / "图文"
        sample.mkdir(parents=True)
        source = sample / "封面#隔离验收.png"
        Image.new("RGB", (40, 40), (41, 63, 180)).save(source)
        saved = {}

        def collection_service(endpoint, token, path):
            assert endpoint == "http://127.0.0.1:17" and token == "generated-test-value" and path == "/v1/accounts"
            time.sleep(float(os.environ.get("XUZUO_FIXTURE_COLLECTION_DELAY", "0")))
            return {"accounts": []}

        credentials = SimpleNamespace(get=saved.get, put=saved.__setitem__)
        with WorkbenchServer(("127.0.0.1", 0), fixture, publisher_factory=lambda plan: None, start_workers=False,
                             credentials=credentials, bridge_transport=collection_service) as server:
            server.browsers.executable = lambda: "fixture-chrome.exe"
            server.store.integration.configure({"endpoint": "http://127.0.0.1:17", "token": "generated-test-value"})
            account, paused = seed(server.store, server.media.directory)
            (server.media.directory / ("f" * 32 + ".mp4")).write_bytes(
                (ROOT / "tests" / "fixtures" / "native-preview.mp4").read_bytes())
            attempt = uuid4().hex
            monitor = server.worker.monitor
            monitor.begin({"id": paused, "attempt_id": attempt, "account_id": account,
                           "snapshot": {"title": "隔离预览"}})
            monitor.stage(attempt, "uploading")
            frame = BytesIO()
            Image.new("RGB", (120, 80), (41, 63, 180)).save(frame, format="JPEG")
            monitor.receive_preview(attempt, frame.getvalue())

            def open_rejected(account_id, identity, *, validate, before_launch):
                assert account_id == account and identity["handle"] == "native_smoke_fixture"
                validate()
                return "隔离测试：已筛选未通过"

            server.browsers.open_rejected = open_rejected
            state_cursor = server.state_cursor

            def fixture_cursor():
                if (sample / "offline.fixture").exists():
                    raise DomainError("隔离连接故障", status=503)
                return state_cursor()

            server.state_cursor = fixture_cursor
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                endpoint = f"http://127.0.0.1:{server.server_port}"
                if design:
                    args = ["--design-preview", endpoint, str(design)]
                elif windows_layout:
                    args = ["--windows-layout", endpoint]
                else:
                    args = [endpoint, str(fixture / "workbench.png"), str(source)]
                return subprocess.run([*command, *args], timeout=120, check=False,
                                      env={**os.environ, "XUZUO_WORKSPACE_TOKEN": server.workspace_token}).returncode
            finally:
                server.shutdown()
                worker.join(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", type=Path, help="Published smoke apphost or development DLL")
    parser.add_argument("--windows-layout", action="store_true")
    parser.add_argument("--design", type=Path, help="Directory that receives light/dark page renders.")
    sys.exit(main(**vars(parser.parse_args())))
