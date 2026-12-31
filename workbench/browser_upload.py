"""File assignment for the local Chrome upload input.

Playwright/Patchright's ``set_input_files`` refuses files over 50 MiB when the
browser is reached through ``connect_over_cdp``. The workbench browser is
local, so this small adapter talks to Chrome's own DOM agent instead of
copying the file bytes through the automation driver.
"""

import json
from pathlib import Path

from workbench.publisher_types import PublicationPaused


def set_upload_files_with_cdp(page, selector, files):
    session = page.context.new_cdp_session(page)
    try:
        result = session.send("Runtime.evaluate", {
            "expression": f"document.querySelector({json.dumps(selector)})",
            "returnByValue": False,
        })
        remote = result.get("result") if isinstance(result, dict) else None
        object_id = remote.get("objectId") if isinstance(remote, dict) else None
        if not object_id:
            raise PublicationPaused("upload_control_missing", "未找到素材上传控件，请人工核对当前平台页面")
        session.send("DOM.setFileInputFiles", {
            "files": [str(Path(file)) for file in files],
            "objectId": object_id,
        })
    finally:
        try:
            session.detach()
        except Exception:
            pass
