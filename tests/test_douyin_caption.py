"""Exercise the observed creator editor structure on synthetic DOM only."""

import importlib.util
import json
from datetime import datetime, timedelta
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, call, patch

from workbench.douyin import DouyinPublisher
from workbench.publisher_types import PublicationPaused
from workbench.publication import LOCAL_TIMEZONE
from tests import driver_fixture


ROOT = Path(__file__).resolve().parents[1]
HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None
STYLE = "<style>[contenteditable]{min-height:40px;border:1px solid #777} [hidden]{display:none!important}</style>"


class ZoneCaptionSelectorTests(unittest.TestCase):
    def test_structural_zone_is_resolved_before_placeholder_candidates(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        page, zone = Mock(), Mock()
        page.locator.return_value = zone
        zone.filter.return_value = zone
        zone.count.return_value = 1
        self.assertIs(publisher._caption_editor(page), zone)
        self.assertEqual(page.locator.call_args_list[0].args[0], "div.zone-container[contenteditable='true']")

    def test_ambiguous_zones_are_rejected_before_a_named_fallback(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        page, zone = Mock(), Mock()
        page.locator.return_value = zone
        zone.filter.return_value = zone
        zone.count.return_value = 2
        page.get_by_test_id.return_value.filter.return_value.count.return_value = 1
        with self.assertRaises(PublicationPaused) as caught:
            publisher._caption_editor(page)
        self.assertEqual(caught.exception.code, "page_ambiguous")


class ZoneCaptionReadbackTests(unittest.TestCase):
    def read(self, value):
        editor = Mock()
        editor.evaluate.return_value = value
        return DouyinPublisher._caption_text(editor)

    def test_only_identified_platform_line_end_markers_are_omitted(self):
        reading = {"lines": [{"text": "生成正文\u200b", "terminal_enter": True},
                             {"text": "#生成话题\u200b", "terminal_enter": True}]}
        self.assertEqual(self.read(reading), "生成正文\n#生成话题")

    def test_user_zero_width_characters_and_empty_lines_are_preserved(self):
        reading = {"lines": [{"text": "用户\u200b正文\u200b\u200b", "terminal_enter": True},
                             {"text": "\u200b", "terminal_enter": True},
                             {"text": "末行\u200b", "terminal_enter": False}]}
        self.assertEqual(self.read(reading), "用户\u200b正文\u200b\n\n末行\u200b")

    def test_unrecognized_editor_or_marker_text_is_returned_unchanged(self):
        self.assertEqual(self.read({"value": "原始\u200b文本"}), "原始\u200b文本")
        self.assertEqual(self.read({"lines": [{"text": "正文\u200b其他", "terminal_enter": False}]}), "正文\u200b其他")

    def test_platform_padding_and_nbsp_separators_do_not_block_readback(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        publisher._one = Mock(return_value=None)
        publisher._confirm_caption_preview = Mock()
        editor = Mock()
        editor.evaluate.return_value = {"lines": [
            {"text": "正文\u200b", "terminal_enter": True},
            {"text": "#甲\u00a0#乙\u200b", "terminal_enter": True}]}
        publisher._caption_editor = Mock(return_value=editor)
        publisher._confirm_copy(Mock(), "正文\n#甲 #乙", "")
        publisher._confirm_caption_preview.assert_called_once()

    def test_mismatch_message_names_the_differing_line(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        publisher._one = Mock(return_value=None)
        editor = Mock()
        editor.evaluate.return_value = {"lines": [
            {"text": "正文\u200b", "terminal_enter": True},
            {"text": "#甲 平台补充\u200b", "terminal_enter": True}]}
        publisher._caption_editor = Mock(return_value=editor)
        with self.assertRaises(PublicationPaused) as caught:
            publisher._confirm_copy(Mock(), "正文\n#甲", "")
        self.assertIn("第 2 行", str(caught.exception))

    def test_actual_visible_text_change_still_rejects_submission(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        publisher._one = Mock(return_value=None)
        editor = Mock()
        editor.evaluate.return_value = {"lines": [{"text": "被修改的正文\u200b", "terminal_enter": True}]}
        publisher._caption_editor = Mock(return_value=editor)
        with self.assertRaises(PublicationPaused) as caught:
            publisher._confirm_copy(Mock(), "已确认的正文", "")
        self.assertEqual(caught.exception.code, "content_unconfirmed")


class ZoneCaptionInputTests(unittest.TestCase):
    def setUp(self):
        self.publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        self.publisher._one = Mock(return_value=None)
        self.publisher._pause = Mock()
        self.editor = Mock()
        self.publisher._caption_editor = Mock(return_value=self.editor)

    @staticmethod
    def typed_lines(editor):
        """Rebuild the text typed between paragraph keys.

        Typing happens in short human-like bursts, so the contract is the
        resulting text per paragraph rather than one call per line.
        """
        lines, current = [], []
        for name, args, _ in editor.method_calls:
            if name == "press_sequentially":
                current.append(args[0])
            elif name == "press" and args and args[0] == "Enter":
                lines.append("".join(current))
                current = []
        lines.append("".join(current))
        return lines

    def test_rich_text_uses_real_paragraph_keys_without_altering_user_text(self):
        self.editor.evaluate.return_value = True
        self.publisher._caption_readback = Mock(return_value=("正文*原文\n\n#话题* ", True, []))
        self.publisher._fill(Mock(), "正文*原文\n\n#话题*", "")
        self.assertEqual(self.typed_lines(self.editor), ["正文*原文", "", "#话题*"])
        self.assertEqual(self.editor.press.call_args_list, [
            call("ControlOrMeta+A"), call("Backspace"),
            call("Enter"), call("Enter"),
            call("Space"), call("Backspace"), call("Escape"),
        ])
        self.editor.fill.assert_not_called()

    def test_leading_trailing_empty_lines_and_crlf_are_preserved(self):
        self.editor.evaluate.return_value = True
        self.publisher._fill(Mock(), "\r\n正文\r\n", "")
        self.assertEqual(self.typed_lines(self.editor), ["", "正文", ""])
        self.assertEqual(self.editor.press.call_args_list, [
            call("ControlOrMeta+A"), call("Backspace"),
            call("Enter"), call("Enter"), call("Escape"),
        ])

    def test_empty_rich_text_clears_previous_content(self):
        self.editor.evaluate.return_value = True
        self.publisher._fill(Mock(), "", "")
        self.assertEqual(self.typed_lines(self.editor), [""])
        self.assertEqual(self.editor.press.call_args_list, [
            call("ControlOrMeta+A"), call("Backspace"), call("Escape"),
        ])

    def test_native_textarea_keeps_original_fill_contract(self):
        self.editor.evaluate.return_value = False
        self.publisher._fill(Mock(), "正文*\n\n#话题", "")
        self.editor.fill.assert_called_once_with("正文*\n\n#话题")
        self.editor.press.assert_not_called()
        self.editor.press_sequentially.assert_not_called()

    def test_existing_unspecified_mocks_keep_fill_contract(self):
        self.publisher._fill(Mock(), "生成正文\n#话题", "")
        self.editor.fill.assert_called_once_with("生成正文\n#话题")
        self.editor.press.assert_not_called()


class CaptionPreviewTests(unittest.TestCase):
    def setUp(self):
        self.publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile", timeout_ms=100)
        self.publisher._wait = Mock()
        self.page = Mock()
        self.screen = Mock()
        self.page.locator.return_value.filter.return_value.filter.return_value = self.screen
        self.screen.count.return_value = 1
        self.text = self.screen.locator.return_value
        self.text.count.return_value = 1

    def test_preview_preserves_real_stars_and_paragraphs(self):
        self.text.text_content.return_value = "正文*\n\n#话题"
        self.publisher._confirm_caption_preview(self.page, "正文*\n\n#话题", required=True)

    def test_waits_for_the_platform_preview_to_refresh(self):
        self.text.text_content.side_effect = ["正文 *#话题", "正文\n#话题"]
        self.publisher._confirm_caption_preview(self.page, "正文\n#话题", required=True)
        self.publisher._wait.assert_called_once_with(self.page, 100)

    def test_confirmed_paragraph_break_can_render_as_the_observed_separator(self):
        self.text.text_content.return_value = "正文 #话题"
        with patch("workbench.douyin.time.monotonic", side_effect=[0, 1]):
            self.publisher._confirm_caption_preview(self.page, "正文\n#话题", required=True)
        self.publisher._wait.assert_not_called()

    def test_preview_tolerates_platform_padding_and_widget_anchors(self):
        self.text.text_content.return_value = "正文\u00a0#话题\u200b"
        self.publisher._confirm_caption_preview(self.page, "正文\n#话题", required=True)

    def test_plain_image_caption_does_not_wait_for_absent_phone_preview(self):
        self.screen.count.return_value = 0
        editor = Mock()
        editor.evaluate.side_effect = [{"value": "正文", "zone": True}, True]
        self.publisher._short_title_field = Mock(return_value=None)
        self.publisher._caption_editor = Mock(return_value=editor)
        with patch("workbench.douyin.time.monotonic", side_effect=[0, 1]):
            self.publisher._confirm_copy(self.page, "正文", None, kind="image")
        editor.evaluate.assert_called_once()
        self.publisher._wait.assert_not_called()

    def test_publish_waits_for_image_upload_before_checking_the_preview(self):
        publisher = self.publisher
        caption = "生成正文\n#生成话题"
        snapshot = {"kind": "image", "assets": [{"id": "generated-image"}]}
        publisher._validate = Mock(return_value=(["generated.png"], caption, "", None))
        publisher._check_identity = Mock()
        publisher._upload = Mock()
        publisher._fill = Mock()
        publisher._music = Mock(return_value={"name": "生成曲目"})
        publisher._schedule = Mock()
        publisher._short_title_field = Mock(return_value=None)
        editor = Mock()
        editor.evaluate.return_value = {"value": caption, "zone": True}
        publisher._caption_editor = Mock(return_value=editor)

        self.screen.count.return_value = 0
        self.text.text_content.return_value = caption

        def complete_upload(page, count, **_):
            self.assertIs(page, self.page)
            self.assertEqual(count, 1)
            self.screen.count.return_value = 1

        publisher._wait_image_upload = Mock(side_effect=complete_upload)
        publisher._submit = Mock(return_value={"evidence": "fixture"})
        context = Mock(pages=[self.page])
        playwright = MagicMock()
        playwright.__enter__.return_value.chromium.launch_persistent_context.return_value = context
        fake_api = SimpleNamespace(Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=lambda: playwright)
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: fake_api}), \
                patch("workbench.douyin.time.monotonic", side_effect=[0, 1]):
            result = publisher.publish(snapshot, account_id="fixture", expected_identity={})

        self.assertEqual(result, {"evidence": "fixture"})
        publisher._wait_image_upload.assert_called_once()
        self.text.text_content.assert_called_once()
        publisher._submit.assert_called_once()

    def test_readback_difference_is_logged_instead_of_stopping_the_submission(self):
        publisher = self.publisher
        caption = "生成正文\n#生成话题"
        snapshot = {"kind": "image", "assets": [{"id": "generated-image"}]}
        publisher._validate = Mock(return_value=(["generated.png"], caption, "", None))
        publisher._check_identity = Mock()
        publisher._upload = Mock()
        publisher._fill = Mock()
        publisher._music = Mock(return_value={"name": "生成曲目"})
        publisher._schedule = Mock()
        publisher._confirm_upload = Mock()
        publisher._wait_image_upload = Mock()
        publisher._confirm_copy = Mock(side_effect=PublicationPaused(
            "content_unconfirmed", "发布文案读回与确认内容不一致"))
        publisher._submit = Mock(return_value={"evidence": "fixture"})
        context = Mock(pages=[self.page])
        playwright = MagicMock()
        playwright.__enter__.return_value.chromium.launch_persistent_context.return_value = context
        fake_api = SimpleNamespace(Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=lambda: playwright)
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: fake_api}), \
                patch("workbench.douyin.time.monotonic", side_effect=[0, 1]), \
                self.assertLogs("xuzuo.publisher", level="WARNING") as logs:
            result = publisher.publish(snapshot, account_id="fixture", expected_identity={})

        self.assertEqual(result, {"evidence": "fixture"})
        self.assertEqual(len(publisher.copy_warnings), 1)
        self.assertIn("content_unconfirmed", publisher.copy_warnings[0])
        self.assertIn("content_unconfirmed", logs.output[0])
        publisher._submit.assert_called_once()

    def test_extra_star_is_rejected(self):
        self.text.text_content.return_value = "正文 *#话题"
        with patch("workbench.douyin.time.monotonic", side_effect=[0, 1]):
            with self.assertRaises(PublicationPaused) as caught:
                self.publisher._confirm_caption_preview(self.page, "正文\n#话题", required=True)
        self.assertEqual(caught.exception.code, "content_unconfirmed")

    def test_empty_caption_accepts_empty_or_absent_caption_span(self):
        self.text.text_content.return_value = ""
        self.publisher._confirm_caption_preview(self.page, "", required=True)

    def test_short_title_is_prefixed_by_the_observed_platform_separator(self):
        self.text.text_content.return_value = "短标题。正文*\n#话题"
        self.publisher._confirm_caption_preview(self.page, "正文*\n#话题", title="短标题", required=True)
        self.text.text_content.return_value = "仅短标题。"
        self.publisher._confirm_caption_preview(self.page, "", title="仅短标题", required=True)
        self.text.text_content.return_value = "短标题。正文"
        self.publisher._confirm_caption_preview(self.page, "正文", title="短标题。", required=True)
        self.text.count.return_value = 0
        self.publisher._confirm_caption_preview(self.page, "", required=True)

    def test_missing_required_preview_is_rejected(self):
        self.screen.count.return_value = 0
        with patch("workbench.douyin.time.monotonic", side_effect=[0, 1]):
            with self.assertRaisesRegex(PublicationPaused, "预览尚未就绪"):
                self.publisher._confirm_caption_preview(self.page, "正文", required=True)

    def test_optional_unobserved_video_preview_keeps_editor_contract(self):
        self.screen.count.return_value = 0
        self.publisher._confirm_caption_preview(self.page, "正文", required=False)
        self.text.text_content.assert_not_called()

    def test_multiple_preview_captions_are_rejected(self):
        self.text.count.return_value = 2
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._confirm_caption_preview(self.page, "正文", required=True)
        self.assertEqual(caught.exception.code, "page_ambiguous")


class CreatorControlUnitTests(unittest.TestCase):
    def test_checked_mode_is_verified_without_toggling_the_checkbox(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-creator-profile")
        toggle = Mock()
        toggle.get_attribute.side_effect = lambda name: "checkbox" if name == "type" else None
        toggle.is_checked.return_value = False
        publisher._one = Mock(return_value=toggle)
        with patch("workbench.douyin.time.monotonic", side_effect=(0, 2)), self.assertRaises(PublicationPaused) as caught:
            publisher._schedule(Mock(), None)
        self.assertEqual(caught.exception.code, "schedule_unconfirmed")
        toggle.check.assert_called_once()
        toggle.click.assert_not_called()

    def test_checked_native_and_legacy_labels_do_not_trigger_another_click(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-creator-profile")
        for kind in ("radio", None):
            with self.subTest(kind=kind):
                toggle = Mock()
                toggle.get_attribute.side_effect = lambda name: kind if name == "type" else None
                toggle.is_checked.return_value = True
                toggle.evaluate.return_value = True
                publisher._one = Mock(return_value=toggle)
                publisher._schedule(Mock(), None)
                toggle.check.assert_not_called()
                toggle.click.assert_not_called()

    def test_legacy_label_confirms_the_control_after_an_async_selection(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-creator-profile")
        toggle, page = Mock(), Mock()
        toggle.get_attribute.return_value = None
        toggle.evaluate.side_effect = (False, False, True)
        publisher._one = Mock(return_value=toggle)
        publisher._schedule(page, None)
        toggle.click.assert_called_once()
        toggle.check.assert_not_called()
        self.assertEqual(toggle.evaluate.call_count, 3)
        page.wait_for_timeout.assert_called_once_with(100)

    def test_candidate_pool_excludes_disabled_and_empty_titles(self):
        publisher = DouyinPublisher(ROOT / "output/tests/unused-creator-profile")
        rows = Mock()
        candidates = [Mock(), Mock(), Mock()]
        rows.all.return_value = candidates
        titles = [Mock(), Mock(), Mock()]
        for title, text in zip(titles, ["生成可用曲", "生成禁用曲", " "]):
            title.inner_text.return_value = text
        buttons = [Mock(), Mock(), Mock()]
        for button, enabled in zip(buttons, [True, False, True]):
            button.is_enabled.return_value = enabled
        publisher._one = Mock(side_effect=[titles[0], buttons[0], titles[1], buttons[1], titles[2], buttons[2]])
        self.assertEqual(publisher._available_music_rows(Mock(), rows), [(candidates[0], "生成可用曲")])


class SchedulingBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.initial = datetime(2026, 11, 24, 18, 30, tzinfo=LOCAL_TIMEZONE)
        self.current = self.initial - timedelta(hours=2) + timedelta(seconds=1)
        self.publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        self.publisher._check_identity = Mock()
        self.publisher._upload = Mock()
        self.publisher._fill = Mock()
        self.publisher._music = Mock(return_value={"name": "生成曲目"})
        self.publisher._schedule = Mock()
        self.publisher._confirm_copy = Mock()
        self.publisher._confirm_upload = Mock(side_effect=self.upload_finishes)
        self.publisher._submit = Mock(return_value={"evidence": "fixture"})
        self.page = Mock()
        context = Mock(pages=[self.page])
        playwright = MagicMock()
        playwright.__enter__.return_value.chromium.launch_persistent_context.return_value = context
        self.api = SimpleNamespace(Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=lambda: playwright)

    def upload_finishes(self, page):
        self.current += timedelta(minutes=1)

    def publish(self, choices=None):
        fixture = self

        class Clock(datetime):
            @classmethod
            def now(cls, timezone=None):
                return fixture.current.astimezone(timezone)

        def stage(name):
            if name == "scheduling" and choices is not None:
                return {"platform_publish_at": next(choices).isoformat()}

        publication = {"mode": "immediate"} if choices is None else {"mode": "platform_scheduled", "date": self.initial.date().isoformat()}
        snapshot = {"kind": "image", "assets": [{"path": str(Path(__file__).resolve())}], "publication": publication}
        with patch.dict(sys.modules, {driver_fixture.SYNC_API: self.api}), patch("workbench.douyin.datetime", Clock):
            return self.publisher.publish(snapshot, account_id="fixture", expected_identity={"handle": "fixture"},
                                          platform_publish_at=self.initial.isoformat() if choices is not None else None, on_stage=stage)

    def test_stale_claim_and_late_upload_both_get_a_new_minute_on_the_same_day(self):
        first = self.initial + timedelta(minutes=1)
        final = self.initial + timedelta(minutes=2)
        self.assertEqual(self.publish(iter((first, final))), {"evidence": "fixture"})
        self.assertEqual(self.publisher._schedule.call_args_list, [call(self.page, first), call(self.page, final)])
        self.assertEqual(self.publisher._submit.call_args.args[2], final)
        self.publisher._submit.assert_called_once()

    def test_late_callback_cannot_switch_to_a_different_date(self):
        first = self.initial + timedelta(minutes=1)
        with self.assertRaises(PublicationPaused) as caught:
            self.publish(iter((first, first + timedelta(days=1))))
        self.assertEqual(caught.exception.code, "schedule_invalid")
        self.publisher._schedule.assert_called_once_with(self.page, first)
        self.publisher._submit.assert_not_called()

    def test_final_recovery_checks_copy_and_current_account_before_returning_the_minute(self):
        first = self.initial + timedelta(minutes=1)
        after_upload = self.initial + timedelta(minutes=2)
        final = self.initial + timedelta(minutes=3)
        self.publisher._check_identity.side_effect = (None, None, PublicationPaused("identity_mismatch", "生成的账号变更"))

        def submit(page, stage, selected, music, *, refresh_schedule):
            self.assertEqual(selected, after_upload)
            self.current += timedelta(minutes=1)
            return refresh_schedule(selected)

        self.publisher._submit.side_effect = submit
        with self.assertRaises(PublicationPaused) as caught:
            self.publish(iter((first, after_upload, final)))
        self.assertEqual(caught.exception.code, "identity_mismatch")
        self.assertEqual(self.publisher._schedule.call_args_list, [call(self.page, first), call(self.page, after_upload), call(self.page, final)])
        self.assertEqual(self.publisher._confirm_copy.call_count, 2)
        self.assertEqual(self.publisher._check_identity.call_count, 3)

    def test_existing_schedule_is_not_submitted_when_immediate_label_click_changes_nothing(self):
        mode = "定时发布"
        toggle = Mock()
        toggle.get_attribute.return_value = None
        toggle.evaluate.side_effect = lambda *args, **kwargs: mode == "立即发布"
        self.publisher._one = Mock(return_value=toggle)
        self.publisher._schedule = DouyinPublisher._schedule.__get__(self.publisher)
        with patch("workbench.douyin.time.monotonic", side_effect=(0, 2)), self.assertRaises(PublicationPaused) as caught:
            self.publish()
        self.assertEqual(caught.exception.code, "schedule_unconfirmed")
        toggle.click.assert_called_once()
        self.publisher._submit.assert_not_called()


@unittest.skipUnless(HAS_PLAYWRIGHT, "Install the project's Playwright dependency to run editor fixtures")
class ZoneCaptionBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        directory = ROOT / "output/tests"
        directory.mkdir(parents=True, exist_ok=True)
        cls.temporary = tempfile.TemporaryDirectory(prefix="caption-dom-", dir=directory)
        cls.playwright = sync_playwright().start()
        cls.context = None
        try:
            # WINDOWS ACCOUNT-LOCKOUT GUARD (Chromium 541310282): fresh Chrome/Edge profiles may lock the local Windows account. KEEP the disable-features flag.
            cls.context = cls.playwright.chromium.launch_persistent_context(
                str(Path(cls.temporary.name) / "generated-profile"), channel="msedge", headless=True,
                args=["--disable-features=AutofillAiWalletPrivatePasses"],
            )
            cls.page = cls.context.pages[0]
        except BaseException:
            if cls.context is not None:
                cls.context.close()
            cls.playwright.stop()
            cls.temporary.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.context.close()
        finally:
            cls.playwright.stop()
            cls.temporary.cleanup()

    def setUp(self):
        self.page.goto("about:blank")
        self.publisher = DouyinPublisher(Path(self.temporary.name) / "unused-profile-root", timeout_ms=200)
        self.caption = "生成测试正文\n#测试话题"

    def test_caption_readback_survives_removed_placeholder(self):
        self.page.set_content(STYLE + """
            <div class="zone-container" contenteditable="true" data-placeholder="添加作品描述..."></div>
            <script>document.querySelector('.zone-container').addEventListener('input', event => {
                event.currentTarget.removeAttribute('data-placeholder');
            });</script>
        """)
        self.publisher._fill(self.page, self.caption, "")
        editor = self.page.locator(".zone-container")
        self.assertIsNone(editor.get_attribute("data-placeholder"))
        self.assertEqual(editor.inner_text(), self.caption)
        self.publisher._confirm_copy(self.page, self.caption, "")

    def test_caption_readback_survives_replaced_editable_node(self):
        self.page.set_content(STYLE + """
            <div class="zone-container" contenteditable="true" data-placeholder="添加作品描述..."></div>
        """)
        previous = self.page.query_selector(".zone-container")
        self.publisher._fill(self.page, self.caption, "")
        # Rerender after entry, preserving the complete text while replacing
        # the old placeholder-bearing element that a stale locator could use.
        self.page.locator(".zone-container").evaluate("""element => {
            const replacement = element.cloneNode(true);
            replacement.removeAttribute('data-placeholder');
            replacement.dataset.replaced = 'yes';
            element.replaceWith(replacement);
        }""")
        self.assertFalse(previous.evaluate("element => element.isConnected"))
        self.assertEqual(self.page.locator(".zone-container").get_attribute("data-replaced"), "yes")
        self.assertEqual(self.page.locator(".zone-container").inner_text(), self.caption)
        self.publisher._confirm_copy(self.page, self.caption, "")

    def test_mid_typing_replacement_with_lost_focus_rejects_incomplete_copy(self):
        self.page.set_content(STYLE + """
            <div class="zone-container" contenteditable="true" data-placeholder="添加作品描述..."></div>
            <script>document.querySelector('.zone-container').addEventListener('input', event => {
                const replacement = event.currentTarget.cloneNode(true);
                replacement.removeAttribute('data-placeholder');
                replacement.dataset.replaced = 'yes';
                event.currentTarget.replaceWith(replacement);
            });</script>
        """)
        previous = self.page.query_selector(".zone-container")
        self.publisher._fill(self.page, self.caption, "")
        self.assertFalse(previous.evaluate("element => element.isConnected"))
        self.assertEqual(self.page.locator(".zone-container").get_attribute("data-replaced"), "yes")
        self.assertNotEqual(self.page.locator(".zone-container").inner_text(), self.caption)
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._confirm_copy(self.page, self.caption, "")
        self.assertEqual(caught.exception.code, "content_unconfirmed")

    def test_two_visible_zones_pause_even_when_one_has_a_named_fallback(self):
        self.page.set_content(STYLE + """
            <div class="zone-container" contenteditable="true" data-testid="caption" role="textbox" aria-label="作品描述">第一候选</div>
            <div class="zone-container" contenteditable="true">第二候选</div>
        """)
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._fill(self.page, self.caption, "")
        self.assertEqual(caught.exception.code, "page_ambiguous")
        self.assertEqual(self.page.locator(".zone-container").all_inner_texts(), ["第一候选", "第二候选"])

    def test_hidden_zone_does_not_steal_the_visible_description(self):
        self.page.set_content(STYLE + """
            <div class="zone-container" contenteditable="true" hidden>隐藏旧编辑器</div>
            <div class="zone-container" contenteditable="true"></div>
        """)
        self.publisher._fill(self.page, self.caption, "")
        self.assertEqual(self.page.locator(".zone-container").nth(1).inner_text(), self.caption)
        self.assertEqual(self.page.locator(".zone-container").first.text_content(), "隐藏旧编辑器")

    def test_unrelated_generic_editable_is_not_a_description_fallback(self):
        self.page.set_content(STYLE + '<div contenteditable="true">其他输入区</div>')
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._caption_editor(self.page)
        self.assertEqual(caught.exception.code, "page_changed")
        self.assertEqual(self.page.locator("[contenteditable]").inner_text(), "其他输入区")

    def test_changed_caption_still_fails_exact_readback(self):
        self.page.set_content(STYLE + '<div class="zone-container" contenteditable="true"></div>')
        self.publisher._fill(self.page, self.caption, "")
        self.page.locator(".zone-container").fill("平台上的其他文字")
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._confirm_copy(self.page, self.caption, "")
        self.assertEqual(caught.exception.code, "content_unconfirmed")

    def test_observed_ace_line_markers_preserve_user_zero_width_text(self):
        text = "用户\u200b正文\u200b"
        line = ('<div class="ace-line" data-node="true"><div data-line-wrapper="true">'
                '<span data-leaf="true"><span data-string="true">' + text + '</span></span>'
                '<span data-leaf="true"><span data-string="true" data-enter="true">\u200b</span></span>'
                '</div></div>')
        topic = ('<span data-leaf="true"><span data-rect-container="true">'
                 '<span data-zero-space="true">&#8203;</span><span contenteditable="false" data-fake-text=" ">'
                 '<div data-mention="#">&nbsp;<span>#生成话题</span>&nbsp;</div></span></span></span>')
        second = ('<div class="ace-line" data-node="true"><div data-line-wrapper="true">' + topic +
                  '<span data-leaf="true"><span data-string="true" data-enter="true">\u200b</span></span>'
                  '</div></div>')
        self.page.set_content(STYLE + '<style>[data-mention]{display:inline}</style>'
                              '<div class="zone-container" contenteditable="true">' + line + second + '</div>')
        expected = text + "\n#生成话题"
        self.publisher._confirm_copy(self.page, expected, "")
        self.assertEqual(self.page.locator("[data-enter]").count(), 2)
        self.assertEqual(self.page.locator("[data-enter]").all_text_contents(), ["\u200b", "\u200b"])
        with self.assertRaises(PublicationPaused):
            self.publisher._confirm_copy(self.page, expected.replace("\u200b", ""), "")

    def test_plain_text_final_topic_is_not_accepted_as_a_committed_widget(self):
        self.page.set_content(STYLE + '<div class="zone-container" contenteditable="true">'
            '<div class="ace-line" data-node="true"><div data-line-wrapper="true">'
            '<span data-leaf="true"><span data-string="true">正文 #末话题</span></span>'
            '<span data-leaf="true"><span data-string="true" data-enter="true">\u200b</span></span>'
            '</div></div></div>')
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._confirm_copy(self.page, "正文 #末话题", "", topics=["末话题"])
        self.assertEqual(caught.exception.code, "topic_uncommitted")

    def test_topic_widgets_preserve_exact_caption_and_independent_preview(self):
        topic = ('<span data-leaf="true"><span data-rect-container="true">'
                 '<span data-zero-space="true">&#8203;</span><span contenteditable="false" data-fake-text=" ">'
                 '<div data-mention="#">&nbsp;<span>#第一个话题</span>&nbsp;</div></span></span></span>')
        expected = "#第一个话题 #原文\u200b话题"
        self.page.set_content(STYLE + '<style>[data-mention]{display:inline}</style><div class="zone-container" contenteditable="true">'
            '<div class="ace-line" data-node="true"><div data-line-wrapper="true">' + topic +
            '<span data-leaf="true"><span data-string="true"> #原文&#8203;话题</span></span>'
            '<span data-leaf="true"><span data-string="true" data-enter="true">&#8203;</span></span>'
            '</div></div></div><div class="phone-screen-test"><span>预览图文</span>'
            '<div class="input-text-test"><span>' + expected + '</span></div></div>')
        self.publisher._confirm_copy(self.page, expected, "", kind="image")
        with self.assertRaises(PublicationPaused):
            self.publisher._confirm_copy(self.page, expected.replace("\u200b", ""), "", kind="image")
        self.page.locator('[data-mention] > span').evaluate("e => e.textContent='#其他话题'")
        with self.assertRaises(PublicationPaused):
            self.publisher._confirm_copy(self.page, expected, "", kind="image")

    def test_nonterminal_or_unrecognized_enter_content_is_never_removed(self):
        self.page.set_content(STYLE + '<div class="zone-container" contenteditable="true">'
            '<div class="ace-line" data-node="true"><div data-line-wrapper="true">'
            '<span data-leaf="true"><span data-string="true" data-enter="true">\u200b</span></span>'
            '<span data-leaf="true"><span data-string="true">正常正文</span></span>'
            '</div></div></div>')
        editor = self.page.locator(".zone-container")
        self.assertEqual(self.publisher._caption_text(editor), "\u200b正常正文")

    def music_page(self, *, switch="normal", wrong_readback=False, already_selected=False):
        options = json.dumps({"switch": switch, "wrong": wrong_readback, "selected": already_selected})
        self.page.set_content(STYLE + """
            <style>
              [class^=card-container-main] {padding:8px;border:1px solid #aaa}
              .apply-btn-generated {visibility:hidden}
              [class^=card-container-main]:hover .apply-btn-generated {visibility:visible}
              .semi-sidesheet-content {height:260px;overflow:auto}
            </style>
            <span class="title-content-generated" onclick="window.wrongHeaderClicks++">选择音乐</span>
            <div id="selected" class="container-generated"><span class="action-generated">选择音乐</span></div>
            <span class="sub-desc-title-unrelated">无关名称区</span>
            <div class="semi-sidesheet music-side-sheet-generated" hidden>
              <div class="semi-sidesheet-content">
                <div role="tab" aria-selected="true">推荐</div><div role="tab" aria-selected="false">卡点</div>
                <input class="semi-input" placeholder="搜索音乐">
                <div id="tracks"></div><div class="loading-container-generated" style="height:20px">持续显示的底部加载标志</div>
              </div>
            </div>
            <script>
              const options = __OPTIONS__;
              window.applied = []; window.wrongHeaderClicks = 0;
              const panel = document.querySelector('.semi-sidesheet');
              const tracks = document.querySelector('#tracks');
              function card(name, disabled=false, last=false) {
                return `<div class="card-container-main" data-name="${name}" style="${last?'margin-top:800px':''}">
                  <div class="card-wrapper-generated">
                    <div class="card-container-left-generated"><div class="song-info-generated"><div class="song-name-generated">${name}</div></div></div>
                    <div class="card-container-right-generated"><button class="semi-button apply-btn-generated" ${disabled?'disabled':''}><span>使用</span></button></div>
                  </div></div>`;
              }
              function paintTarget() {
                tracks.innerHTML = card('生成禁用曲', true) + card('生成第一首') + card('生成第二首') + card('生成末首', false, true);
              }
              if(options.selected) {
                for(const tab of document.querySelectorAll('[role=tab]')) tab.setAttribute('aria-selected', String(tab.textContent==='卡点'));
                paintTarget();
              } else tracks.innerHTML = card('旧推荐曲') + (options.switch==='partial-stale'?card('旧推荐残留曲'):'');
              document.addEventListener('click', event => {
                const action = event.target.closest('span.action-generated');
                if(action) { panel.hidden=false; return; }
                const tab = event.target.closest('[role=tab]');
                if(tab) {
                  if(options.switch==='denied') { tab.className='active'; return; }
                  const wasSelected = tab.getAttribute('aria-selected')==='true';
                  for(const item of document.querySelectorAll('[role=tab]')) item.setAttribute('aria-selected',String(item===tab));
                  if(!wasSelected && options.switch!=='stale') {
                    if(options.switch==='partial-stale') setTimeout(() => tracks.firstElementChild.remove(), 60);
                    else {
                      setTimeout(() => tracks.replaceChildren(), 60);
                      setTimeout(paintTarget, 130);
                    }
                  }
                  return;
                }
                const use = event.target.closest('button.apply-btn-generated');
                if(use) {
                  const name = use.closest('[data-name]').dataset.name;
                  window.applied.push(name);
                  const selected = document.querySelector('#selected');
                  selected.className='container-generated container-del-generated';
                  selected.innerHTML=`<div class="container-left-generated"><div class="desc-generated"><span class="sub-desc-title-generated">${options.wrong?'错误曲名':name}</span><span>01:57</span></div></div><span class="action-generated">修改音乐</span>`;
                  panel.hidden=true;
                }
              });
              document.querySelector('input[placeholder="搜索音乐"]').addEventListener('keydown', event => {
                if(event.key==='Enter') for(const card of tracks.children) card.hidden=card.dataset.name!==event.target.value;
              });
            </script>
        """.replace("__OPTIONS__", options))
        self.publisher.timeout_ms = 1200
        self.page.set_default_timeout(1200)

    def test_random_music_can_choose_second_eligible_row_without_nested_or_disabled_rows(self):
        self.music_page()
        with patch("workbench.douyin.random.choice", side_effect=lambda choices: choices[1]) as choose:
            result = self.publisher._music(self.page, "卡点")
        self.assertEqual(result, {"name": "生成第二首", "category": "卡点"})
        self.assertEqual([item[1] for item in choose.call_args.args[0]], ["生成第一首", "生成第二首", "生成末首"])
        self.assertEqual(self.page.evaluate("window.applied"), ["生成第二首"])
        self.assertEqual(self.page.evaluate("window.wrongHeaderClicks"), 0)

    def test_random_music_can_choose_last_loaded_offscreen_row(self):
        self.music_page(already_selected=True)
        with patch("workbench.douyin.random.choice", side_effect=lambda choices: choices[-1]):
            result = self.publisher._music(self.page, "卡点")
        self.assertEqual(result["name"], "生成末首")
        self.assertEqual(self.page.evaluate("window.applied"), ["生成末首"])

    def test_aria_selected_false_cannot_be_overridden_by_an_active_class(self):
        self.music_page(switch="denied")
        self.publisher.timeout_ms = 200
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._music(self.page, "卡点")
        self.assertEqual(caught.exception.code, "music_category_unconfirmed")
        self.assertEqual(self.page.evaluate("window.applied"), [])

    def test_old_recommendation_rows_must_leave_before_a_random_draw(self):
        self.music_page(switch="stale")
        self.publisher.timeout_ms = 200
        with patch("workbench.douyin.random.choice", side_effect=AssertionError("Old rows cannot enter the pool")):
            with self.assertRaises(PublicationPaused) as caught:
                self.publisher._music(self.page, "卡点")
        self.assertEqual(caught.exception.code, "music_category_unconfirmed")
        self.assertEqual(self.page.evaluate("window.applied"), [])

    def test_remaining_old_siblings_cannot_enter_the_random_pool_after_first_row_leaves(self):
        self.music_page(switch="partial-stale")
        self.publisher.timeout_ms = 250
        with patch("workbench.douyin.random.choice", side_effect=AssertionError("Old sibling cannot enter the pool")):
            with self.assertRaises(PublicationPaused) as caught:
                self.publisher._music(self.page, "卡点")
        self.assertEqual(caught.exception.code, "music_category_unconfirmed")
        self.assertEqual(self.page.evaluate("window.applied"), [])

    def test_music_readback_mismatch_does_not_draw_a_replacement(self):
        self.music_page(already_selected=True, wrong_readback=True)
        with patch("workbench.douyin.random.choice", side_effect=lambda choices: choices[0]) as choose:
            with self.assertRaises(PublicationPaused) as caught:
                self.publisher._music(self.page, "卡点")
        self.assertEqual(caught.exception.code, "music_unconfirmed")
        self.assertEqual(choose.call_count, 1)
        self.assertEqual(self.page.evaluate("window.applied"), ["生成第一首"])

    def schedule_page(self):
        self.page.set_content(STYLE + """
            <label><input type="checkbox" checked id="immediate">立即发布</label>
            <label><input type="checkbox" id="scheduled">定时发布</label>
            <div class="semi-datepicker-input" hidden><div class="semi-input-wrapper"><input type="text" placeholder="日期和时间"></div></div>
            <script>
              window.modeChanges=0;
              for(const input of document.querySelectorAll('input[type=checkbox]')) input.addEventListener('change', event => {
                window.modeChanges++;
                if(event.target.checked) for(const other of document.querySelectorAll('input[type=checkbox]')) if(other!==event.target) other.checked=false;
                document.querySelector('.semi-datepicker-input').hidden=!document.querySelector('#scheduled').checked;
              });
            </script>
        """)

    def test_immediate_checkbox_remains_checked_on_repeated_confirmation(self):
        self.schedule_page()
        self.publisher._schedule(self.page, None)
        self.publisher._schedule(self.page, None)
        self.assertTrue(self.page.locator("#immediate").is_checked())
        self.assertEqual(self.page.evaluate("window.modeChanges"), 0)

    def test_observed_semi_date_input_is_filled_and_immediate_can_be_restored(self):
        self.schedule_page()
        scheduled = (datetime.now(LOCAL_TIMEZONE) + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        self.publisher._schedule(self.page, scheduled)
        self.assertTrue(self.page.locator("#scheduled").is_checked())
        self.assertEqual(self.page.get_by_placeholder("日期和时间").input_value(), scheduled.strftime("%Y-%m-%d %H:%M"))
        self.publisher._schedule(self.page, None)
        self.assertTrue(self.page.locator("#immediate").is_checked())

    def test_caption_and_delayed_progress_do_not_complete_upload_until_exact_image_count(self):
        self.page.set_content(STYLE + """
            <div class="zone-container" contenteditable="true">提前出现的描述框</div>
            <div id="progress" hidden>0/1 <span>取消上传</span></div>
            <div class="info-generated" hidden>已添加1张图片<button>继续添加</button></div>
            <button onclick="window.submitClicks++">发布</button>
            <script>window.submitClicks=0;
              setTimeout(()=>document.querySelector('#progress').hidden=false,30);
              setTimeout(()=>{
                document.querySelector('#progress').hidden=true;
                document.querySelector('.info-generated').hidden=false;
              },150);
            </script>
        """)
        self.publisher._caption_editor(self.page)
        self.publisher._wait_image_upload(self.page, 1, timeout_ms=800)
        self.assertTrue(self.page.locator("#progress").is_hidden())
        self.assertTrue(self.page.locator(".info-generated").is_visible())
        self.assertEqual(self.page.evaluate("window.submitClicks"), 0)

    def test_zero_transfer_must_belong_to_this_image_upload(self):
        self.page.set_content(STYLE + '<div class="phone-screen-example"><div class="container-info-example">'
            '<span>0%</span><div>0/1 <span>取消上传</span></div></div></div>')
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_image_upload(self.page, 1, timeout_ms=1)
        self.assertEqual(caught.exception.code, "image_upload_stalled")
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_image_upload(self.page, 2, timeout_ms=1)
        self.assertEqual(caught.exception.code, "upload_timeout")

    def test_wrong_completed_count_pauses_before_any_submit_click(self):
        self.page.set_content(STYLE + """
            <div class="zone-container" contenteditable="true"></div>
            <div class="info-generated">已添加2张图片<button>继续添加</button></div>
            <button onclick="window.submitClicks++">发布</button><script>window.submitClicks=0;</script>
        """)
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_image_upload(self.page, 1, timeout_ms=160)
        self.assertEqual(caught.exception.code, "upload_timeout")
        self.assertEqual(self.page.evaluate("window.submitClicks"), 0)

    def test_upload_timeout_and_late_added_progress_remain_pre_submit(self):
        self.page.set_content(STYLE + """
            <div class="zone-container" contenteditable="true"></div>
            <div class="info-generated">已添加1张图片<button>继续添加</button></div>
            <span>取消上传</span><button onclick="window.submitClicks++">发布</button>
            <script>window.submitClicks=0;</script>
        """)
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._wait_image_upload(self.page, 1, timeout_ms=160)
        self.assertEqual(caught.exception.code, "upload_timeout")
        self.assertEqual(self.page.evaluate("window.submitClicks"), 0)


class TrailingTopicInputTests(unittest.TestCase):
    def setUp(self):
        self.publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        self.publisher._one = Mock(return_value=None)
        self.publisher._pause = Mock()
        self.editor = Mock()
        self.publisher._caption_editor = Mock(return_value=self.editor)

    def test_separator_left_visible_after_commit_is_removed(self):
        self.editor.evaluate.return_value = True
        caption = "生成正文\n#第一个 #末话题"
        self.publisher._caption_readback = Mock(return_value=(caption + " ", True, []))
        self.publisher._fill(Mock(), caption, "")
        self.assertEqual(self.editor.press.call_args_list[-3:],
                         [call("Space"), call("Backspace"), call("Escape")])

    def test_separator_consumed_by_the_widget_is_not_backspaced(self):
        self.editor.evaluate.return_value = True
        caption = "生成正文\n#第一个 #末话题"
        self.publisher._caption_readback = Mock(return_value=(caption, True, [(10, 14, "#末话题")]))
        self.publisher._fill(Mock(), caption, "")
        self.assertEqual(self.editor.press.call_args_list[-2:], [call("Space"), call("Escape")])

    def test_plain_ending_does_not_read_the_editor_back(self):
        self.editor.evaluate.return_value = True
        self.publisher._caption_readback = Mock()
        self.publisher._fill(Mock(), "生成正文\n#话题。", "")
        self.publisher._caption_readback.assert_not_called()
        self.assertEqual(self.editor.press.call_args_list[-1], call("Escape"))


class CaptionWidgetReadbackTests(unittest.TestCase):
    def test_committed_topic_offsets_are_reported_across_lines(self):
        editor = Mock()
        editor.evaluate.return_value = {"lines": [
            {"text": "正文\u200b", "terminal_enter": True, "widgets": []},
            {"text": "#甲 #乙\u200b", "terminal_enter": True,
             "widgets": [{"start": 0, "end": 2, "topic": "#甲"}, {"start": 3, "end": 5, "topic": "#乙"}]},
        ]}
        self.assertEqual(DouyinPublisher._caption_readback(editor),
                         ("正文\n#甲 #乙", True, [(3, 5, "#甲"), (6, 8, "#乙")]))

    def test_unrecognized_line_structure_reports_widgets_as_unknown(self):
        editor = Mock()
        editor.evaluate.return_value = {"lines": [{"text": "正文\u200b", "terminal_enter": True}]}
        self.assertEqual(DouyinPublisher._caption_readback(editor), ("正文", True, None))


class TrailingTopicConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.publisher = DouyinPublisher(ROOT / "output/tests/unused-caption-profile")
        self.publisher._one = Mock(return_value=None)
        self.publisher._confirm_caption_preview = Mock()
        self.editor = Mock()
        self.publisher._caption_editor = Mock(return_value=self.editor)
        self.caption = "生成正文\n#第一个 #末话题"

    def readback(self, widgets):
        self.editor.evaluate.return_value = {"lines": [
            {"text": "生成正文\u200b", "terminal_enter": True, "widgets": []},
            {"text": "#第一个 #末话题\u200b", "terminal_enter": True, "widgets": widgets},
        ]}

    def test_committed_widget_for_the_final_topic_passes(self):
        self.readback([{"start": 0, "end": 4, "topic": "#第一个"},
                       {"start": 5, "end": 9, "topic": "#末话题"}])
        self.publisher._confirm_copy(Mock(), self.caption, "", topics=["第一个", "末话题"])

    def test_plain_text_final_topic_pauses_with_a_specific_reason(self):
        self.readback([{"start": 0, "end": 4, "topic": "#第一个"}])
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._confirm_copy(Mock(), self.caption, "", topics=["第一个", "末话题"])
        self.assertEqual(caught.exception.code, "topic_uncommitted")
        self.assertIn("话题", caught.exception.message)

    def test_widget_with_another_label_does_not_cover_the_final_topic(self):
        self.readback([{"start": 0, "end": 9, "topic": "#第一个"}])
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._confirm_copy(Mock(), self.caption, "", topics=["第一个", "末话题"])
        self.assertEqual(caught.exception.code, "topic_uncommitted")

    def test_topic_followed_by_a_separator_is_still_required(self):
        self.editor.evaluate.return_value = {"lines": [
            {"text": "生成正文\u200b", "terminal_enter": True, "widgets": []},
            {"text": "#末话题 \u200b", "terminal_enter": True, "widgets": []},
        ]}
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._confirm_copy(Mock(), "生成正文\n#末话题", "", topics=["末话题"])
        self.assertEqual(caught.exception.code, "topic_uncommitted")

    def test_unstructured_readback_keeps_the_text_only_contract(self):
        self.editor.evaluate.return_value = {"value": self.caption, "zone": True}
        self.publisher._confirm_copy(Mock(), self.caption, "", topics=["第一个", "末话题"])


if __name__ == "__main__":
    unittest.main()
