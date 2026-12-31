"""Send the native pipe handshake after probing an isolated launcher service."""

from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sys
import time
import traceback
from urllib.parse import urlsplit


def run(address, mode, old_plan, selected_plan):
    url = urlsplit(address)
    assert url.scheme == "http" and url.hostname == "127.0.0.1" and url.port

    def request(path, data=None, credential=None):
        with closing(HTTPConnection(url.hostname, url.port, timeout=5)) as connection:
            headers = {"Content-Type": "application/json"}
            if credential:
                headers["X-Workspace-Token"] = credential
            connection.request("POST" if data is not None else "GET", path,
                               json.dumps(data) if data is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    def wait_for(path, matches, credential):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            status, data = request(path, credential=credential)
            if status == 200 and matches(data):
                return data
            time.sleep(0.04)
        raise AssertionError(f"Timed out waiting for {path}")

    credential = os.environ["XUZUO_WORKSPACE_TOKEN"]
    assert request("/api/v4/overview", credential=credential)[1]["cursor"]
    assert request("/api/v4/runtime-settings", credential=credential)[1]["dispatch_mode"] == "starting"
    processing = "/api/v4/publication-queue?section=processing"
    tasks = {task["id"]: task for task in request(processing, credential=credential)[1]["items"]}
    assert tasks[old_plan]["state"] == "awaiting_start" and not tasks[old_plan]["execution_authorized"]
    start = f"/api/v2/publication-plans/{selected_plan}/start"
    selected = {"expected_revision": tasks[selected_plan]["control_revision"], "idempotency_key": "fixture-explicit-start"}
    status, denied = request(start, selected, credential)
    assert status == 409 and denied["code"] == "dispatch_unavailable"

    if mode == "unavailable":
        print("unavailable", flush=True)
        assert sys.stdin.readline().strip() == "stop"
        return

    print("ready", flush=True)
    wait_for("/api/v4/runtime-settings", lambda reply: reply["dispatch_mode"] == "ready", credential)
    status, result = request(start, selected, credential)
    assert status == 200 and result["execution_authorized"]
    assert request(start, selected, credential) == (status, result)
    wait_for("/api/v4/publication-queue?section=completed",
             lambda reply: [row["id"] for row in reply["items"]] == [selected_plan], credential)
    remaining, = request(processing, credential=credential)[1]["items"]
    assert remaining["id"] == old_plan and not remaining["execution_authorized"]


if __name__ == "__main__":
    _, flag, address, supervised, mode, old_plan, selected_plan, error_log = sys.argv
    try:
        assert (flag, supervised) == ("--connect", "--supervised")
        run(address, mode, old_plan, selected_plan)
    except Exception:
        Path(error_log).write_text(traceback.format_exc(), encoding="utf-8")
        raise
