"""Video upload completion requires positive evidence in the media panel."""

from pathlib import Path
import importlib.util
import tempfile
import unittest

from workbench.douyin import DouyinPublisher
from workbench.publisher_types import PublicationPaused


@unittest.skipUnless(importlib.util.find_spec("playwright"), "Install the project's Playwright publishing dependency to run browser fixtures")
class VideoUploadCompletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        output = Path(__file__).resolve().parents[1] / "output/tests"
        output.mkdir(parents=True, exist_ok=True)
        cls.temporary = tempfile.TemporaryDirectory(dir=output)
        cls.playwright = sync_playwright().start()
        # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
        cls.context = cls.playwright.chromium.launch_persistent_context(
            str(Path(cls.temporary.name) / "profile"), channel="chrome", headless=True,
            args=["--disable-features=AutofillAiWalletPrivatePasses"],
        )

    @classmethod
    def tearDownClass(cls):
        cls.context.close()
        cls.playwright.stop()
        cls.temporary.cleanup()

    def setUp(self):
        self.page = self.context.new_page()
        self.publisher = DouyinPublisher(Path(self.temporary.name) / "unused", timeout_ms=300)

    def tearDown(self):
        self.page.close()

    def test_missing_progress_bar_does_not_prove_upload_completed(self):
        self.page.set_content('<div class="long-card-fixture">视频上传中 0%</div>')
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_video_upload(self.page, timeout_ms=300)
        self.assertEqual(caught.exception.code, "upload_timeout")

    def test_hidden_old_progress_bar_does_not_prove_upload_completed(self):
        self.page.set_content('<div role="progressbar" hidden></div><div class="long-card-fixture">正在处理</div>')
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_video_upload(self.page, timeout_ms=300)
        self.assertEqual(caught.exception.code, "upload_timeout")

    def test_reupload_control_in_video_panel_proves_completion(self):
        self.page.set_content('<div class="long-card-fixture"><button>重新上传</button></div>')
        self.publisher._wait_video_upload(self.page, timeout_ms=300)

    def test_hidden_completion_control_is_not_ready(self):
        self.page.set_content('<div class="long-card-fixture"><button hidden>重新上传</button></div>')
        with self.assertRaises(PublicationPaused):
            self.publisher._wait_video_upload(self.page, timeout_ms=300)

    def test_unrelated_reupload_control_is_not_video_evidence(self):
        self.page.set_content('<div role="dialog"><button>重新上传</button></div><div class="long-card-fixture">0%</div>')
        with self.assertRaises(PublicationPaused):
            self.publisher._wait_video_upload(self.page, timeout_ms=300)

    def test_visible_progress_still_blocks_an_existing_reupload_control(self):
        self.page.set_content('<div class="long-card-fixture"><button>重新上传</button><div role="progressbar">30%</div></div>')
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_video_upload(self.page, timeout_ms=300)
        self.assertEqual(caught.exception.code, "upload_timeout")

    def test_completion_is_rechecked_after_progress_node_is_replaced(self):
        self.page.set_content('''
            <div class="long-card-fixture" id="media"><div role="progressbar">10%</div></div>
            <script>setTimeout(() => {
                document.querySelector('#media').innerHTML = '<span>正在处理</span>';
                setTimeout(() => {
                    document.querySelector('#media').innerHTML = '<button>重新上传</button>';
                }, 80);
            }, 50);</script>
        ''')
        self.publisher._wait_video_upload(self.page, timeout_ms=300)
        self.assertTrue(self.page.get_by_role("button", name="重新上传", exact=True).is_visible())

    def test_visible_failure_is_reported_before_submit(self):
        self.page.set_content('<div class="long-card-fixture"><div class="progress-div">上传失败</div></div>')
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_video_upload(self.page, timeout_ms=300)
        self.assertEqual(caught.exception.code, "upload_failed")

    def test_cancel_stops_even_when_upload_control_looks_ready(self):
        self.page.set_content('<div class="long-card-fixture"><button>重新上传</button></div>')
        self.publisher._should_cancel = lambda: True
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_video_upload(self.page, timeout_ms=300)
        self.assertEqual(caught.exception.code, "cancelled")

