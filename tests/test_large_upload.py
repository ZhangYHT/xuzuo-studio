import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from workbench.douyin import DouyinPublisher
from workbench.publisher_types import PublicationPaused


class LargeLocalUploadTests(unittest.TestCase):
    def test_large_file_uses_chrome_local_path_not_playwright_transfer(self):
        with tempfile.TemporaryDirectory() as directory:
            publisher = DouyinPublisher(directory)
            video = Path(directory) / "video.mp4"
            video.write_bytes(b"x")
            page = MagicMock()
            specific = MagicMock()
            specific.count.return_value = 1
            page.locator.return_value = specific
            control = MagicMock()
            control.get_attribute.return_value = None
            publisher._one = MagicMock(return_value=control)
            publisher._pause = MagicMock()
            publisher._caption_editor = MagicMock()
            publisher._set_upload_files_with_cdp = MagicMock()
            with patch.object(Path, "stat", return_value=SimpleNamespace(st_size=54 * 1024 * 1024)):
                publisher._upload(page, [str(video)], "video")
            publisher._set_upload_files_with_cdp.assert_called_once_with(
                page, "input[type='file'][accept*='video']", [str(video)])
            control.set_input_files.assert_not_called()
            publisher._caption_editor.assert_called_once_with(page)

    def test_playwright_size_limit_error_falls_back_to_local_cdp(self):
        with tempfile.TemporaryDirectory() as directory:
            publisher = DouyinPublisher(directory)
            video = Path(directory) / "video.mp4"
            video.write_bytes(b"x")
            page = MagicMock()
            specific = MagicMock()
            specific.count.return_value = 1
            page.locator.return_value = specific
            control = MagicMock()
            control.get_attribute.return_value = None
            control.set_input_files.side_effect = RuntimeError(
                "Locator.set_input_files: Cannot transfer files larger than 50Mb to a browser not co-located with the server")
            publisher._one = MagicMock(return_value=control)
            publisher._pause = MagicMock()
            publisher._caption_editor = MagicMock()
            publisher._set_upload_files_with_cdp = MagicMock()
            publisher._upload(page, [str(video)], "video")
            publisher._set_upload_files_with_cdp.assert_called_once_with(
                page, "input[type='file'][accept*='video']", [str(video)])

    def test_cdp_helper_targets_the_upload_input_and_sets_local_files(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "video.mp4"
            video.write_bytes(b"x")
            calls = []

            class Session:
                def send(self, method, params):
                    calls.append((method, params))
                    if method == "Runtime.evaluate":
                        return {"result": {"objectId": "upload-node"}}
                    return {}

                def detach(self):
                    calls.append(("detach", {}))

            page = SimpleNamespace(context=SimpleNamespace(new_cdp_session=lambda target: Session()))
            DouyinPublisher._set_upload_files_with_cdp(
                page, "input[type='file'][accept*='video']", [str(video)])
            self.assertEqual(calls[0][0], "Runtime.evaluate")
            self.assertIn("querySelector", calls[0][1]["expression"])
            self.assertEqual(calls[1], ("DOM.setFileInputFiles", {
                "files": [str(video)], "objectId": "upload-node"}))
            self.assertEqual(calls[2], ("detach", {}))

    def test_cdp_helper_closes_the_upload_session_when_control_is_missing(self):
        class Session:
            def __init__(self):
                self.detached = False

            def send(self, method, params):
                return {"result": {}}

            def detach(self):
                self.detached = True

        session = Session()
        page = SimpleNamespace(context=SimpleNamespace(new_cdp_session=lambda target: session))
        with self.assertRaises(PublicationPaused) as failed:
            DouyinPublisher._set_upload_files_with_cdp(page, "input[type='file']", ["video.mp4"])
        self.assertEqual(failed.exception.code, "upload_control_missing")
        self.assertTrue(session.detached)


if __name__ == "__main__":
    unittest.main()
