"""Page ownership contract exercised with protocol fakes and no browser launch."""

from contextlib import contextmanager
import re
import unittest
from unittest.mock import patch

from workbench.publication_editor import NONCE_PROPERTY, PublicationEditor
from workbench.publisher_types import PublicationPaused


NONCE = "a" * 32
OTHER_NONCE = "b" * 32


class FakePage:
    def __init__(self, target_id, *, nonce=None, context_id=None, target_url="https://unrelated.invalid/private?credential=do-not-return"):
        self.target = target_id
        self.nonce = nonce
        self.context_id = context_id
        self.writable = False
        self.configurable = False
        self.closed = False
        self.evaluations = []
        self.evaluate_error = False
        self.info_error = False
        self.target_url = target_url

    def is_closed(self):
        return self.closed

    @property
    def url(self):
        raise AssertionError("Ownership does not read page URLs")


class FakeSession:
    def __init__(self, context, page=None):
        self.context = context
        self.page = page
        self.detached = False

    def send(self, method, parameters=None, *, timeout=None):
        self.context.commands.append((method, parameters, timeout, self.page))
        if method == self.context.fail_command:
            raise RuntimeError("Untrusted protocol detail must not reach output")
        if method == "Target.getTargetInfo":
            page = self.page
            if page is None:
                page = self.context.targets.get(parameters["targetId"])
            if page is None or page.info_error:
                raise RuntimeError("Target metadata unavailable")
            if self.page is None and self.context.after_target_probe is not None:
                self.context.after_target_probe(page)
            info = {"targetId": page.target, "type": "page",
                    "url": page.target_url, "title": "Unrelated title"}
            if page.context_id:
                info["browserContextId"] = page.context_id
            return {"targetInfo": info}
        if method == "Target.getTargets":
            if self.context.close_countdown:
                self.context.close_countdown -= 1
                if self.context.close_countdown == 0:
                    self.context.targets.pop(self.context.closing_target, None)
            return {"targetInfos": [{"targetId": target_id} for target_id in self.context.targets]}
        if method == "Target.getBrowserContexts":
            return {"browserContextIds": self.context.context_ids}
        if method == "Target.createTarget":
            page = FakePage("new-generated-target", context_id=parameters.get("browserContextId"), target_url="about:blank")
            self.context.targets[page.target] = page
            if self.context.attach_new_page:
                self.context.pages.append(page)
            return {"targetId": page.target}
        if method == "Target.closeTarget":
            target_id = parameters["targetId"]
            self.context.close_calls.append(target_id)
            if not self.context.keep_target_after_close:
                self.context.targets.pop(target_id, None)
            if self.context.close_raises:
                raise RuntimeError("Lost close response")
            return {"success": True}
        if method == "Runtime.evaluate":
            self.page.evaluations.append(parameters)
            if self.page.evaluate_error:
                raise RuntimeError("Document unavailable")
            nonce = re.search(r'"([a-f0-9]{32})"', parameters["expression"]).group(1)
            if "Object.defineProperty" in parameters["expression"] and self.page.nonce is None:
                self.page.nonce = nonce
                self.page.writable = self.page.configurable = False
            matches = self.page.nonce == nonce and not self.page.writable and not self.page.configurable
            return {"result": {"type": "boolean", "value": matches}}
        raise AssertionError("Unexpected CDP command " + method)

    def detach(self):
        self.detached = True
        if self.context.detach_raises:
            raise RuntimeError("Session already detached")


class FakeBrowser:
    def __init__(self, context):
        self.context = context
        self.contexts = [context]

    def new_browser_cdp_session(self):
        return self.context.session()


class FakeContext:
    def __init__(self, pages):
        self.pages = pages
        self.targets = {page.target: page for page in pages}
        self.browser = FakeBrowser(self)
        self.sessions = []
        self.commands = []
        self.close_calls = []
        self.context_ids = []
        self.fail_command = None
        self.detach_raises = False
        self.attach_new_page = True
        self.after_target_probe = None
        self.keep_target_after_close = False
        self.close_raises = False
        self.close_countdown = 0
        self.closing_target = None

    def session(self, page=None):
        session = FakeSession(self, page)
        self.sessions.append(session)
        return session

    def new_cdp_session(self, page):
        return self.session(page)


class PublicationEditorTests(unittest.TestCase):
    def setUp(self):
        self.page = FakePage("generated-owned-target", nonce=NONCE)
        self.other = FakePage("user-login-tab", nonce=OTHER_NONCE)
        self.context = FakeContext([self.other, self.page])
        self.editor = PublicationEditor(self.context, timeout_ms=50)
        self.descriptor = {"target_id": self.page.target, "nonce": NONCE}
        self.addCleanup(self.assert_detached)

    def assert_detached(self):
        self.assertTrue(all(session.detached for session in self.context.sessions))

    def assert_paused(self, callback):
        with self.assertRaises(PublicationPaused) as paused:
            callback()
        self.assertNotIn("Untrusted", str(paused.exception))
        return paused.exception

    def test_target_id_returns_only_the_opaque_id_and_detaches_its_page_session(self):
        self.assertEqual(self.editor.target_id(self.page), self.page.target)
        self.assertEqual(self.context.commands[0][:2], ("Target.getTargetInfo", None))
        self.assert_detached()

    def test_new_page_uses_background_create_and_the_original_context(self):
        self.other.context_id = "generated-context"
        created = self.editor.new_page()
        request = next(command for command in self.context.commands if command[0] == "Target.createTarget")
        self.assertEqual(request[1], {"url": "about:blank", "background": True, "browserContextId": "generated-context"})
        self.assertEqual(created.target, "new-generated-target")
        self.assertEqual(created.context_id, "generated-context")
        self.assertEqual(created.evaluations, [])
        self.assertNotIn("Target.activateTarget", [command[0] for command in self.context.commands])

    def test_delayed_attachment_uses_the_exact_new_target_and_keeps_existing_tabs_untouched(self):
        self.context.attach_new_page = False
        human_tab = FakePage("another-new-tab")

        def announced(page):
            self.context.pages.extend([human_tab, page])
            self.context.after_target_probe = None

        self.context.after_target_probe = announced
        created = self.editor.new_page()
        self.assertEqual(created.target, "new-generated-target")
        self.assertEqual(self.context.close_calls, [])
        self.assertEqual(created.evaluations, [])
        self.assertEqual(human_tab.evaluations, [])
        self.assertEqual([command[3] for command in self.context.commands if command[3] is not None],
                         [self.other, human_tab, created])
        self.assertEqual(sum(session.page is None for session in self.context.sessions), 1)

    def test_attach_timeout_closes_only_the_exact_new_blank_target(self):
        self.context.attach_new_page = False
        with self.clock():
            stopped = self.assert_paused(self.editor.new_page)
        self.assertEqual(stopped.code, "editor_attach_timeout")
        self.assertEqual(self.context.close_calls, ["new-generated-target"])
        self.assertEqual(self.context.pages, [self.other, self.page])
        self.assertEqual(set(self.context.targets), {self.other.target, self.page.target})
        self.assertEqual(sum(session.page is None for session in self.context.sessions), 1)

    def test_attach_timeout_preserves_the_target_if_someone_navigated_it(self):
        self.context.attach_new_page = False

        def now_in_use(page):
            page.target_url = "https://creator.example.invalid/a-user-chosen-page"

        self.context.after_target_probe = now_in_use
        with self.clock():
            stopped = self.assert_paused(self.editor.new_page)
        self.assertEqual(stopped.code, "editor_attach_timeout")
        self.assertEqual(self.context.close_calls, [])
        self.assertIn("new-generated-target", self.context.targets)
        self.assertNotIn("example.invalid", stopped.message)

    def test_attached_new_target_already_in_use_is_not_returned_as_an_editor(self):
        self.context.attach_new_page = False

        def occupied(page):
            page.target_url = "https://creator.example.invalid/a-user-chosen-page"
            self.context.pages.append(page)
            self.context.after_target_probe = None

        self.context.after_target_probe = occupied
        with self.clock():
            stopped = self.assert_paused(self.editor.new_page)
        self.assertEqual(stopped.code, "editor_attach_replaced")
        self.assertEqual(self.context.close_calls, [])
        self.assertIn("new-generated-target", self.context.targets)

    @contextmanager
    def clock(self):
        current = 100.0

        def advance(seconds):
            nonlocal current
            current += seconds

        with patch("workbench.publication_editor.time.monotonic", side_effect=lambda: current), \
                patch("workbench.publication_editor.time.sleep", side_effect=advance):
            yield

    def test_empty_default_context_can_create_but_unknown_empty_context_is_rejected(self):
        self.context.pages = []
        self.context.targets = {}
        self.assertEqual(self.editor.new_page().target, "new-generated-target")
        self.context.pages = []
        self.context.context_ids = ["unverified-incognito-context"]
        before = len([command for command in self.context.commands if command[0] == "Target.createTarget"])
        self.assert_paused(self.editor.new_page)
        self.assertEqual(len([command for command in self.context.commands if command[0] == "Target.createTarget"]), before)

    def test_bind_sets_only_an_immutable_document_property(self):
        self.page.nonce = None
        descriptor = self.editor.bind(self.page, NONCE)
        self.assertEqual(descriptor, self.descriptor)
        request = self.page.evaluations[-1]
        self.assertFalse(request["awaitPromise"])
        self.assertTrue(request["returnByValue"])
        self.assertIn("Object.defineProperty", request["expression"])
        self.assertIn("writable: false", request["expression"])
        self.assertIn("configurable: false", request["expression"])
        self.assertIn(NONCE_PROPERTY, request["expression"])
        for unrelated in ("window.name", "localStorage", "sessionStorage", "document.cookie", "location"):
            self.assertNotIn(unrelated, request["expression"])

    def test_bind_refuses_an_existing_different_nonce_or_a_mutable_spoof(self):
        self.page.nonce = OTHER_NONCE
        self.assertEqual(self.assert_paused(lambda: self.editor.bind(self.page, NONCE)).code, "checkpoint_page_conflict")
        self.assertEqual(self.page.nonce, OTHER_NONCE)
        self.page.nonce = NONCE
        self.page.writable = True
        self.assert_paused(lambda: self.editor.bind(self.page, NONCE))
        self.assertTrue(self.page.writable)

    def test_lookup_reads_only_the_exact_target_document(self):
        found = self.editor.lookup(self.descriptor)
        self.assertEqual(found.status, "owned")
        self.assertIs(found.page, self.page)
        self.assertEqual(self.other.evaluations, [])
        self.assertEqual(len(self.page.evaluations), 1)

    def test_an_unrelated_tab_with_same_nonce_is_never_read_or_closed(self):
        self.other.nonce = NONCE
        self.assertEqual(self.editor.lookup(self.descriptor).status, "owned")
        self.assertTrue(self.editor.close_original(self.descriptor))
        self.assertEqual(self.context.close_calls, [self.page.target])
        self.assertEqual(self.other.evaluations, [])
        self.assertIn(self.other.target, self.context.targets)

    def test_reload_missing_nonce_ends_original_document_without_closing_new_document(self):
        self.page.nonce = None
        self.assertEqual(self.editor.lookup(self.descriptor).status, "replaced")
        self.assertTrue(self.editor.close_original(self.descriptor))
        self.assertEqual(self.context.close_calls, [])
        self.assertIn(self.page.target, self.context.targets)

    def test_changed_nonce_or_attribute_descriptor_is_a_replacement(self):
        self.page.nonce = OTHER_NONCE
        self.assertEqual(self.editor.lookup(self.descriptor).status, "replaced")
        self.assertTrue(self.editor.close_original(self.descriptor))
        self.page.nonce = NONCE
        self.page.configurable = True
        self.assertEqual(self.editor.lookup(self.descriptor).status, "replaced")
        self.assertEqual(self.context.close_calls, [])

    def test_protocol_read_failure_does_not_prove_page_or_upload_ended(self):
        self.page.evaluate_error = True
        self.assertEqual(self.editor.lookup(self.descriptor).status, "unreadable")
        self.assert_paused(lambda: self.editor.close_original(self.descriptor))
        self.assertEqual(self.context.close_calls, [])
        self.context.fail_command = "Target.getTargets"
        self.assertEqual(self.editor.lookup(self.descriptor).status, "unreadable")
        self.assert_paused(lambda: self.editor.close_original(self.descriptor))

    def test_a_missing_target_is_confirmed_from_browser_metadata(self):
        self.context.targets.pop(self.page.target)
        self.assertEqual(self.editor.lookup(self.descriptor).status, "missing")
        self.assertTrue(self.editor.close_original(self.descriptor))
        self.assertEqual(self.context.close_calls, [])
        self.assertEqual(self.page.evaluations, [])

    def test_existing_target_with_no_unique_page_is_unreadable(self):
        self.context.pages = [self.other]
        self.assertEqual(self.editor.lookup(self.descriptor).status, "unreadable")
        self.assert_paused(lambda: self.editor.close_original(self.descriptor))
        self.context.pages = [self.page, self.page]
        self.assertEqual(self.editor.lookup(self.descriptor).status, "unreadable")
        self.assertEqual(self.context.close_calls, [])

    def test_close_rechecks_ownership_then_confirms_target_disappearance(self):
        self.assertTrue(self.editor.close_original(self.descriptor))
        commands = [command[0] for command in self.context.commands]
        close = commands.index("Target.closeTarget")
        self.assertEqual(commands[close - 1], "Runtime.evaluate")
        self.assertEqual(commands[close + 1], "Target.getTargets")
        self.assertNotIn(self.page.target, self.context.targets)
        self.assertIn(self.other.target, self.context.targets)

    def test_reload_between_lookup_and_close_is_preserved(self):
        document = self.editor._document
        reads = 0

        def reload_on_second_read(*args, **kwargs):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.page.nonce = None
            return document(*args, **kwargs)

        with patch.object(self.editor, "_document", side_effect=reload_on_second_read):
            self.assertTrue(self.editor.close_original(self.descriptor))
        self.assertEqual(self.context.close_calls, [])

    def test_failed_close_requires_independent_absence_confirmation(self):
        self.context.close_raises = True
        self.assertTrue(self.editor.close_original(self.descriptor))
        self.context.targets[self.page.target] = self.page
        self.context.keep_target_after_close = True
        self.assert_paused(lambda: self.editor.close_original(self.descriptor))
        self.assertIn(self.page.target, self.context.targets)

    def test_close_response_alone_cannot_claim_upload_was_stopped(self):
        self.context.keep_target_after_close = True
        with patch("workbench.publication_editor.time.monotonic", side_effect=[0, 1]):
            self.assert_paused(lambda: self.editor.close_original(self.descriptor))
        self.assertIn(self.page.target, self.context.targets)

    def test_detach_failure_does_not_override_a_successful_ownership_read(self):
        self.context.detach_raises = True
        self.assertEqual(self.editor.lookup(self.descriptor).status, "owned")
        self.assert_detached()

    def test_invalid_descriptors_are_rejected_before_any_protocol_command(self):
        invalid = [
            {"target_id": self.page.target, "nonce": "invalid"},
            {"target_id": "https://example.invalid/?token=x", "nonce": NONCE},
            {**self.descriptor, "url": "https://example.invalid/"},
        ]
        for descriptor in invalid:
            with self.subTest(descriptor=descriptor):
                self.assert_paused(lambda: self.editor.lookup(descriptor))
        self.assertEqual(self.context.commands, [])


if __name__ == "__main__":
    unittest.main()
