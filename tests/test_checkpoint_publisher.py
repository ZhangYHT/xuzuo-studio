"""Reuse owned localhost editors in one generated Chrome profile, serially."""

import base64
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import traceback
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from tests.test_douyin import FIXTURE, HAS_PLAYWRIGHT, Handler
from workbench.browser import BrowserManager
from workbench.douyin import DouyinPublisher
from workbench.execution import ExecutionWorker
from workbench.publication_editor import PublicationEditor
from workbench.publisher_types import PublicationPaused, SubmissionUncertain
from workbench.store import Store


ROOT = Path(__file__).resolve().parents[1]
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jWmcAAAAASUVORK5CYII=")

EXTENSION = """<script>
(() => {
    const musicDialog = document.querySelector('#music-dialog');
    musicDialog.style.position = 'fixed';
    musicDialog.style.top = '100px';
    musicDialog.style.left = '100px';
    musicDialog.style.zIndex = '100';
    const backdrop = document.createElement('div');
    backdrop.hidden = true;
    backdrop.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.12);z-index:90';
    document.body.append(backdrop);
    new MutationObserver(() => backdrop.hidden = musicDialog.hidden)
        .observe(musicDialog, {attributes: true, attributeFilter: ['hidden']});
    const closeMusic = document.createElement('button');
    closeMusic.textContent = '关闭';
    closeMusic.setAttribute('aria-label', '关闭');
    closeMusic.onclick = () => musicDialog.hidden = true;
    musicDialog.prepend(closeMusic);
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape') musicDialog.hidden = true;
    });
    const searchMusic = musicDialog.querySelector('input[type=search]');
    const renderTracks = tracks;
    tracks = () => {
        renderTracks();
        const query = searchMusic.value.trim().toLocaleLowerCase();
        for (const row of musicDialog.querySelectorAll('[data-testid=music-track]')) {
            const title = row.querySelector('[data-testid=music-title]').textContent.toLocaleLowerCase();
            row.hidden = Boolean(query && !title.includes(query));
        }
    };
    searchMusic.addEventListener('keydown', event => {
        if (event.key === 'Enter') tracks();
    });
    const fileInput = document.querySelector('#upload');
    fileInput.addEventListener('change', () => {
        document.querySelectorAll('[data-testid=uploaded-media]').forEach(node => node.remove());
        const files = [...fileInput.files];
        for (const file of files) {
            const media = document.createElement('div');
            media.dataset.testid = 'uploaded-media';
            media.dataset.mediaId = 'fixture.' + file.name;
            media.textContent = file.name;
            document.querySelector('main').append(media);
        }
        if (location.pathname.startsWith('/slow-upload/')) {
            document.querySelector('#image-completion').hidden = true;
            setTimeout(() => document.querySelector('#image-completion').hidden = false, 60000);
        }
        fetch('/checkpoint-uploads', {method: 'POST', body: JSON.stringify({
            files: files.map(file => file.name),
            media_ids: files.map(file => 'fixture.' + file.name)
        })});
    });
})();
</script>"""


class CheckpointHandler(Handler):
    def do_GET(self):
        if urlsplit(self.path).path == "/web/api/media/user/info/":
            return super().do_GET()
        body = FIXTURE.read_text(encoding="utf-8").replace("</html>", EXTENSION + "</html>").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if urlsplit(self.path).path == "/checkpoint-uploads":
            event = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.uploads.append(event)
            self.send_response(204)
            self.end_headers()
            return
        return super().do_POST()


class NoCredentials:
    def get(self, target):
        return None


@unittest.skipUnless(HAS_PLAYWRIGHT, "Install the project's Playwright publishing dependency to run browser fixtures")
class CheckpointPublisherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        directory = ROOT / "output/tests"
        directory.mkdir(parents=True, exist_ok=True)
        cls.temporary = tempfile.TemporaryDirectory(prefix="checkpoint-publisher-", dir=directory)
        cls.root = Path(cls.temporary.name).resolve()
        cls.run_id = uuid4().hex[:8]
        if cls.root.parent != directory.resolve():
            raise AssertionError("Generated Chrome must remain in output/tests")
        cls.store_directory = cls.root / "store"
        store = Store(cls.store_directory, credentials=NoCredentials())
        cls.account_id = store.add_account({"name": "虚构断点投稿账号"})
        store.integration.bind_account(cls.account_id, {"expected_revision": 1,
            "handle": "fixture_handle"})
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), CheckpointHandler)
        cls.http.events, cls.http.uploads = [], []
        cls.http_thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.http_thread.start()
        cls.process = None
        cls.endpoint = None
        cls.manager = BrowserManager(cls.root)
        cls.addClassCleanup(cls.shutdown_fixture)
        profile = cls.root / "profiles" / cls.account_id
        profile.mkdir(parents=True, exist_ok=True)
        original_popen = subprocess.Popen
        launches = []

        def guarded_launch(command, **options):
            # WINDOWS ACCOUNT-LOCKOUT GUARD: verify the normal launcher before the sole generated-profile launch.
            if "--disable-features=AutofillAiWalletPrivatePasses" not in command:
                raise AssertionError("The exact Windows account-lockout guard is required")
            required = {"--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
                        "--disable-renderer-backgrounding", f"--user-data-dir={profile.resolve()}"}
            if not required.issubset(command):
                raise AssertionError("The normal background launcher flags and generated profile are required")
            launches.append(True)
            return original_popen(command, **options)

        try:
            with patch("workbench.browser.subprocess.Popen", side_effect=guarded_launch):
                cls.endpoint = cls.manager.ensure_execution_browser(cls.account_id, timeout=15)
        finally:
            cls.process = cls.manager.processes.get(cls.account_id)
        if len(launches) != 1:
            raise AssertionError("This class must launch exactly one generated Chrome profile")
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(cls.endpoint)
            cls.bootstrap_id = PublicationEditor(browser.contexts[0]).target_id(browser.contexts[0].pages[0])

    @classmethod
    def shutdown_fixture(cls):
        if cls.endpoint is None:
            try:
                cls.endpoint = cls.manager.endpoint(cls.account_id)
            except Exception:
                pass
        if cls.endpoint:
            from playwright.sync_api import sync_playwright
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.connect_over_cdp(cls.endpoint, timeout=2000)
                    session = browser.new_browser_cdp_session()
                    try:
                        session.send("Browser.close", timeout=2000)
                    finally:
                        try:
                            session.detach()
                        except Exception:
                            pass
            except Exception:
                pass
        if cls.process is not None:
            try:
                cls.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.process.terminate()
                cls.process.wait(timeout=5)
        cls.http.shutdown()
        cls.http.server_close()
        cls.http_thread.join(3)
        cls.temporary.cleanup()

    def setUp(self):
        self.directory = self.store_directory
        self.store = Store(self.directory, credentials=NoCredentials())
        self.store.configure_execution({"post_delay_min_seconds": 0, "post_delay_max_seconds": 0})
        self.account = self.account_id
        self.assets = []
        media = self.directory / "media"
        media.mkdir(exist_ok=True)
        for index in range(2):
            asset_id = uuid4().hex
            filename = asset_id + ".png"
            (media / filename).write_bytes(PNG)
            self.assets.append({"id": asset_id, "file": filename, "name": f"生成图片{index + 1}.png", "mime": "image/png"})
        self.store.register_assets(self.assets)
        self.http.events.clear()
        self.http.uploads.clear()
        self.claimed = []
        self.outcomes = []
        self.publisher_errors = []
        self.rounds = []
        self.stage_hook = None
        self.checkpoint_hook = None
        self.scenario = "success"
        self.worker = ExecutionWorker(self.store, SimpleNamespace(), publisher_factory=self.factory)
        self.addCleanup(self.close_generated_pages)

    def close_generated_pages(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(self.endpoint, timeout=3000)
            context = browser.contexts[0]
            editor = PublicationEditor(context)
            for page in list(context.pages):
                if not page.is_closed() and editor.target_id(page) != self.bootstrap_id:
                    page.close()

    def factory(self, plan):
        self.claimed.append(plan)
        publisher = DouyinPublisher(self.root / "profiles", cdp_endpoint=self.endpoint,
            timeout_ms=5000, base_url=f"http://127.0.0.1:{self.http.server_port}/{self.scenario}")

        def publish(snapshot, **callbacks):
            original_stage = callbacks["on_stage"]

            def checkpoint(event, data):
                previous = plan["checkpoint"]
                updated = self.store.checkpoint_update(previous["id"], previous["lease_id"], event, data)
                plan["checkpoint"] = updated
                if self.checkpoint_hook:
                    self.checkpoint_hook(event, plan, updated)
                return updated

            def stage(phase):
                result = original_stage(phase)
                if self.stage_hook:
                    self.stage_hook(phase, plan)
                return result

            callbacks["on_stage"] = stage
            try:
                result = publisher.publish(snapshot, **callbacks,
                    checkpoint=plan["checkpoint"], on_checkpoint=checkpoint)
            except (PublicationPaused, SubmissionUncertain) as exc:
                error = {"code": getattr(exc, "code", "submission_uncertain"), "message": str(exc)}
                # This fixture owns every page and contains generated data only.
                # Preserve its native locator trace without changing production diagnostics.
                cause = exc.__context__
                if cause is not None:
                    error["context_message"] = str(cause)
                    error["traceback"] = "".join(traceback.format_exception(type(cause), cause, cause.__traceback__))
                try:
                    def inspect_music(page):
                        error["music_dom"] = page.evaluate("""() => {
                            const dialog = document.querySelector('#music-dialog');
                            const describe = element => {
                                const rect = element.getBoundingClientRect();
                                const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
                                return {text: element.innerText, role: element.getAttribute('role'),
                                    selected: element.getAttribute('aria-selected'), className: element.className,
                                    visible: Boolean(element.getClientRects().length && getComputedStyle(element).visibility !== 'hidden'),
                                    centerHit: hit ? {tag: hit.tagName, className: hit.className, text: hit.innerText} : null,
                                    rect: {x: rect.x, y: rect.y, width: rect.width, height: rect.height}};
                            };
                            return {dialog: describe(dialog), position: getComputedStyle(dialog).position,
                                zIndex: getComputedStyle(dialog).zIndex,
                                buttons: [...dialog.querySelectorAll('button')].map(describe),
                                search: dialog.querySelector('input').value,
                                rows: [...dialog.querySelectorAll('[data-testid=music-track]')].map(describe)};
                        }""")

                    self.inspect(plan["checkpoint"]["page"], inspect_music)
                except Exception as diagnostic:
                    error["diagnostic_error"] = type(diagnostic).__name__
                self.publisher_errors.append(error)
                raise
            self.outcomes.append(result)
            return result

        return SimpleNamespace(publish=publish)

    def work(self, *, category="空分类", body="生成断点正文"):
        return self.store.create_work({"title": "生成断点作品", "body": body, "tags": ["生成话题"],
            "account_id": self.account, "asset_ids": [asset["id"] for asset in self.assets],
            "music_category": category})

    def saved_work(self, work):
        return next(item for item in self.store.state()["drafts"] if item["id"] == work["id"])

    def task(self, task_id):
        return next(item for item in self.store.state()["tasks"] if item["id"] == task_id)

    def plan(self, work):
        plan = self.store.create_plan({"work_id": work["id"], "expected_revision": self.saved_work(work)["revision"],
                                       "idempotency_key": uuid4().hex})
        self.store.start_plan(plan["id"], {"expected_revision": 1})
        return plan

    def run_plan(self):
        self.assertTrue(self.worker.tick())
        plan = self.claimed[-1]
        task = self.task(plan["id"])
        checkpoint = self.store.checkpoint_status(plan["checkpoint"]["id"])
        self.rounds.append({"status": task["status"], "phase": task.get("phase"),
            "last_error": task.get("last_error"), "checkpoint_state": checkpoint["state"],
            "upload_pending": checkpoint["upload_pending"], "uploads": len(self.http.uploads),
            "submit_events": len(self.http.events),
            "publisher_error": self.publisher_errors[-1] if self.publisher_errors else None})
        report_name = f"checkpoint-publisher-{self.run_id}-{self._testMethodName[:48]}.json"
        report = ROOT / "output/verification/design-review" / report_name
        report.write_text(json.dumps(self.rounds, ensure_ascii=False, indent=2), encoding="utf-8")
        self.assertIsNone(self.worker._outcome, self.worker.last_error)
        self.assertIsNone(self.worker.active_attempt)
        return self.claimed[-1]

    def run_music_pause(self):
        plan = self.run_plan()
        self.assertEqual(self.task(plan["id"])["status"], "paused")
        self.assertEqual(self.publisher_errors[-1]["code"], "music_not_found", self.publisher_errors[-1]["message"])
        return plan

    def replace_plan(self, work, previous, **changes):
        self.store.task_action(previous["id"], "cancel", {"expected_revision": self.task(previous["id"])["control_revision"]})
        self.store.update_draft(work["id"], {"expected_revision": self.saved_work(work)["revision"], **changes})
        return self.plan(work)

    def inspect(self, descriptor, callback=None):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(self.endpoint, timeout=3000)
            found = PublicationEditor(browser.contexts[0]).lookup(descriptor)
            if callback:
                self.assertEqual(found.status, "owned")
                callback(found.page)
            return found.status

    def wait_uploads(self, count):
        deadline = time.monotonic() + 3
        while len(self.http.uploads) < count and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(self.http.uploads), count)

    def test_bgm_pause_then_cancel_edit_and_new_plan_reuses_the_same_uploaded_page(self):
        work = self.work()
        self.plan(work)
        first = self.run_music_pause()
        old = self.store.checkpoint_status(first["checkpoint"]["id"])
        self.assertEqual(self.task(first["id"])["status"], "paused")
        self.assertEqual(old["state"], "uploaded")
        self.assertFalse(old["upload_pending"])

        def assert_modal_is_clickable(page):
            close = page.get_by_test_id("music-dialog").get_by_role("button", name="关闭", exact=True)
            geometry = close.evaluate("""button => {
                const bounds = button.getBoundingClientRect();
                return {position: getComputedStyle(button.parentElement).position,
                    hit: document.elementFromPoint(bounds.x + bounds.width / 2,
                        bounds.y + bounds.height / 2) === button};
            }""")
            self.assertEqual(geometry, {"position": "fixed", "hit": True})

        self.assertEqual(self.inspect(old["page"], assert_modal_is_clickable), "owned")
        self.wait_uploads(1)
        self.replace_plan(work, first, music_category="卡点", body="重新整理后的生成正文")
        second = self.run_plan()
        self.wait_uploads(1)
        self.assertEqual(second["checkpoint"]["id"], old["id"])
        self.assertEqual(second["checkpoint"]["page"], old["page"])
        self.assertEqual(self.task(second["id"])["status"], "recorded", self.task(second["id"]).get("last_error"))
        self.assertEqual(len(self.http.events), 1)
        self.assertEqual(self.http.events[0]["caption"], "重新整理后的生成正文\n#生成话题")
        self.assertEqual((self.http.events[0]["category"], self.http.events[0]["music"]), ("卡点", "Fixture Beat"))
        self.assertEqual(self.http.events[0]["clicks"], 1)

    def test_multiple_works_in_one_account_keep_independent_paused_editors(self):
        first_work = self.work(body="生成作品甲")
        self.plan(first_work)
        first = self.run_music_pause()
        first_checkpoint = self.store.checkpoint_status(first["checkpoint"]["id"])
        second_work = self.work(body="生成作品乙")
        self.plan(second_work)
        second = self.run_music_pause()
        second_checkpoint = self.store.checkpoint_status(second["checkpoint"]["id"])
        self.wait_uploads(2)
        self.assertNotEqual(first_checkpoint["page"]["target_id"], second_checkpoint["page"]["target_id"])
        self.assertEqual(self.inspect(first_checkpoint["page"]), "owned")
        self.assertEqual(self.inspect(second_checkpoint["page"]), "owned")
        self.replace_plan(first_work, first, music_category="卡点")
        restored = self.run_plan()
        self.wait_uploads(2)
        self.assertEqual(self.inspect(second_checkpoint["page"]), "owned")
        self.assertEqual(self.store.checkpoint_status(second_checkpoint["id"])["state"], "uploaded")
        self.assertEqual(self.task(restored["id"])["status"], "recorded", self.task(restored["id"]).get("last_error"))
        self.assertEqual(len(self.http.events), 1)

    def test_cancel_after_positive_upload_keeps_the_page_for_new_music_and_plan(self):
        work = self.work(category="推荐")
        self.plan(work)

        def cancel_after_positive_upload(event, plan, checkpoint):
            if event == "upload_complete":
                self.checkpoint_hook = None
                self.assertEqual(checkpoint["state"], "uploaded")
                self.store.task_action(plan["id"], "cancel", {
                    "expected_revision": self.task(plan["id"])["control_revision"]})
                # should_cancel polls the store at most twice a second, so the
                # next stage may observe the cancelled task first and report
                # execution_stopped. Stopping this tick makes the publisher
                # take its own cancellation path deterministically.
                self.worker.stop_event.set()

        self.checkpoint_hook = cancel_after_positive_upload
        first = self.run_plan()
        self.worker.stop_event.clear()
        checkpoint = self.store.checkpoint_status(first["checkpoint"]["id"])
        self.assertEqual(self.task(first["id"])["status"], "cancelled")
        self.assertEqual(self.publisher_errors[-1]["code"], "cancelled")
        self.assertEqual(checkpoint["state"], "uploaded")
        self.assertFalse(checkpoint["page_closed"])
        self.assertFalse(checkpoint["upload_pending"])
        self.assertEqual(self.inspect(checkpoint["page"]), "owned")
        self.wait_uploads(1)
        self.assertEqual(self.http.events, [])
        with self.store.connect() as db:
            intent = db.execute("SELECT submit_intent_at FROM execution_attempts WHERE id=?", (first["attempt_id"],)).fetchone()[0]
        self.assertIsNone(intent)
        self.store.update_draft(work["id"], {"expected_revision": self.saved_work(work)["revision"],
            "music_category": "卡点", "body": "取消后换曲并重新排队的生成正文"})
        self.plan(work)
        second = self.run_plan()
        self.wait_uploads(1)
        self.assertEqual(second["checkpoint"]["id"], checkpoint["id"])
        self.assertEqual(second["checkpoint"]["page"], checkpoint["page"])
        self.assertEqual(self.task(second["id"])["status"], "recorded", self.task(second["id"]).get("last_error"))
        self.assertEqual(len(self.http.events), 1)
        self.assertEqual(self.http.events[0]["music"], "Fixture Beat")
        self.assertEqual(self.http.events[0]["caption"], "取消后换曲并重新排队的生成正文\n#生成话题")

    def test_changed_image_order_closes_original_and_uploads_into_a_new_generation(self):
        work = self.work()
        self.plan(work)
        first = self.run_music_pause()
        old = self.store.checkpoint_status(first["checkpoint"]["id"])
        self.replace_plan(work, first, music_category="卡点",
                          asset_order=[asset["id"] for asset in reversed(self.assets)])
        second = self.run_plan()
        self.wait_uploads(2)
        self.assertNotEqual(second["checkpoint"]["id"], old["id"])
        self.assertNotEqual(second["checkpoint"]["page"]["target_id"], old["page"]["target_id"])
        self.assertEqual(self.inspect(old["page"]), "missing")
        self.assertEqual(self.http.uploads[1]["files"], [asset["file"] for asset in reversed(self.assets)])
        self.assertEqual(len(self.http.events), 1)

    def test_reloaded_document_loses_ownership_and_uploads_a_fresh_page(self):
        work = self.work()
        self.plan(work)
        first = self.run_music_pause()
        old = self.store.checkpoint_status(first["checkpoint"]["id"])
        self.inspect(old["page"], lambda page: page.reload(wait_until="domcontentloaded"))
        self.assertEqual(self.inspect(old["page"]), "replaced")
        self.replace_plan(work, first, music_category="卡点")
        second = self.run_plan()
        self.wait_uploads(2)
        self.assertNotEqual(second["checkpoint"]["id"], old["id"])
        self.assertEqual(self.inspect(old["page"]), "replaced", "The replacement document belongs to the user and must remain open")
        self.assertEqual(self.task(second["id"])["status"], "recorded")

    def test_production_media_parser_returns_only_ordered_object_ids(self):
        from playwright.sync_api import sync_playwright

        publisher = DouyinPublisher(self.root / "profiles", cdp_endpoint=self.endpoint)
        objects = [{"bucket": "tos-cn-i-dy", "id": "a" * 32},
                   {"bucket": "tos-cn-i-jm8ajry58r", "id": "a" * 32}]
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(self.endpoint, timeout=3000)
            page = PublicationEditor(browser.contexts[0]).new_page()
            page.route("https://**/*", lambda route: route.abort())
            page.goto(f"http://127.0.0.1:{self.http.server_port}/success", wait_until="domcontentloaded")
            page.evaluate("""objects => {
                document.body.innerHTML = '<div class="cover-fixture"></div>'
                    + '<section id="ordered-thumbs"></section>'
                    + '<div class="carousel-fixture"></div>'
                    + '<div class="phone-screen-fixture"></div>';
                globalThis.__fixture_create_image = object => {
                    const image = document.createElement('img');
                    Object.defineProperty(image, 'complete', {get: () => true});
                    Object.defineProperty(image, 'naturalWidth', {get: () => 1024, configurable: true});
                    image.src = 'https://p26-creator-media-private.douyin.com/'
                        + object.bucket + '/' + object.id + '~fixture.png?signed=generated-fixture-value';
                    return image;
                };
                for (const object of objects) {
                    document.querySelector('.carousel-fixture').append(__fixture_create_image(object));
                }
            }""", objects)
            expected = ["image." + item["bucket"] + "." + item["id"] for item in objects]
            self.assertNotEqual(expected[0], expected[1], "The storage bucket distinguishes otherwise identical object IDs")
            self.assertEqual(publisher._uploaded_media_ids(page, "image"), expected)
            self.assertNotIn("signed", json.dumps(publisher._uploaded_media_ids(page, "image")))
            page.evaluate("""objects => {
                const thumbs = document.querySelector('#ordered-thumbs');
                for (const object of objects) {
                    const container = document.createElement('div');
                    container.className = 'container-fixture';
                    const imageHost = document.createElement('div');
                    imageHost.className = 'img-fixture';
                    imageHost.append(__fixture_create_image(object));
                    container.append(imageHost);
                    // A sibling icon/image is outside the ordered media nodes.
                    container.append(__fixture_create_image(objects[1]));
                    thumbs.append(container);
                }
                document.querySelector('.cover-fixture').append(__fixture_create_image(objects[0]));
                document.querySelector('.phone-screen-fixture').append(__fixture_create_image(objects[1]));
                const carousel = document.querySelector('.carousel-fixture');
                carousel.replaceChildren(...[objects[1], objects[0], objects[1]].map(__fixture_create_image));
            }""", objects)
            self.assertEqual(publisher._uploaded_media_ids(page, "image"), expected,
                             "Ordered editor thumbnails take precedence over cover and repeated preview images")
            page.evaluate("""() => {
                const thumbs = document.querySelector('#ordered-thumbs');
                thumbs.prepend(thumbs.lastElementChild);
            }""")
            self.assertEqual(publisher._uploaded_media_ids(page, "image"), list(reversed(expected)))
            page.evaluate("""() => {
                document.querySelector('#ordered-thumbs .img-fixture > img').src =
                    'https://p26-creator-media-private.douyin.com.evil.invalid/tos-cn-i-jm8ajry58r/'
                    + 'a'.repeat(32) + '~fixture.png';
            }""")
            self.assertEqual(publisher._uploaded_media_ids(page, "image"), [])
            page.evaluate("""() => {
                const image = document.querySelector('#ordered-thumbs .img-fixture > img');
                image.src = 'https://p26-creator-media-private.douyin.com/tos-cn-i-jm8ajry58r/'
                    + 'a'.repeat(32) + '~fixture.png';
                Object.defineProperty(image, 'naturalWidth', {get: () => 0, configurable: true});
            }""")
            self.assertEqual(publisher._uploaded_media_ids(page, "image"), [])
            self.assertEqual(publisher._uploaded_media_ids(page, "video"), [])

    def test_uncertain_submit_keeps_its_fence_and_never_replays_the_local_post(self):
        self.scenario = "disconnected"
        self.plan(self.work(category="卡点"))
        first = self.run_plan()
        checkpoint = self.store.checkpoint_status(first["checkpoint"]["id"])
        self.assertEqual(self.task(first["id"])["status"], "unknown")
        self.assertEqual(checkpoint["state"], "fenced")
        self.assertEqual(len(self.http.events), 1)
        self.assertFalse(any(receipt["task_id"] == first["id"] for receipt in self.store.state()["receipts"]))
        self.assertFalse(self.worker.tick())
        self.assertEqual(len(self.http.events), 1)
        self.assertEqual(len(self.claimed), 1)

    def test_cancel_during_incomplete_upload_closes_it_before_starting_the_next_work(self):
        self.scenario = "slow-upload"
        first_work = self.work(category="卡点")
        self.plan(first_work)

        def cancel_after_upload(phase, plan):
            if phase == "filling":
                self.store.task_action(plan["id"], "cancel", {"expected_revision": self.task(plan["id"])["control_revision"]})

        self.stage_hook = cancel_after_upload
        first = self.run_plan()
        checkpoint = self.store.checkpoint_status(first["checkpoint"]["id"])
        self.assertEqual(self.task(first["id"])["status"], "cancelled")
        self.assertTrue(checkpoint["page_closed"])
        self.assertFalse(checkpoint["upload_pending"])
        self.assertEqual(self.http.events, [])
        self.stage_hook = None
        self.scenario = "success"
        self.plan(self.work(category="卡点"))
        second = self.run_plan()
        self.assertEqual(self.task(second["id"])["status"], "recorded")
        self.wait_uploads(2)
        self.assertEqual(len(self.http.events), 1)


if __name__ == "__main__":
    unittest.main()
