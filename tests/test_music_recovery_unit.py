"""Bounded same-song recovery through music controls, without a browser."""

from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from workbench.browser_driver import Error, TimeoutError

from tests import test_music_search_resume as search_fixture
from workbench.douyin import DouyinPublisher
from workbench.publisher_types import PublicationPaused


class MusicRecoveryUnitTests(unittest.TestCase):
    def setUp(self):
        self.publisher = DouyinPublisher(Path.cwd() / "output/tests/unlaunched-music-recovery")
        self.page = Mock()
        self.publisher._wait = Mock()
        self.publisher._confirm_music_editor = Mock()

    def test_first_timeout_retries_once_with_the_frozen_target(self):
        observed = []

        def attempt(page, category, state):
            observed.append((state["retry_count"], state["selected_name"]))
            if len(observed) == 1:
                state.update(selected_name="生成同一首", operation="hover")
                raise TimeoutError("generated timeout")
            return {"name": state["selected_name"], "category": category}

        self.publisher._music_attempt = Mock(side_effect=attempt)
        self.assertEqual(self.publisher._music(self.page, "卡点"),
                         {"name": "生成同一首", "category": "卡点"})
        self.assertEqual(observed, [(0, ""), (1, "生成同一首")])
        self.publisher._confirm_music_editor.assert_called_once_with(self.page)

    def test_second_timeout_pauses_only_this_item_and_records_the_last_operation(self):
        def timeout(page, category, state):
            state.update(selected_name="生成同一首", operation="apply")
            raise TimeoutError("untrusted generated details")

        self.publisher._music_attempt = Mock(side_effect=timeout)
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._music(self.page, "卡点")
        failure = caught.exception
        self.assertEqual(failure.code, "music_interaction_timeout")
        self.assertEqual(self.publisher._music_attempt.call_count, 2)
        self.assertEqual(self.publisher._confirm_music_editor.call_count, 2)
        self.assertEqual(failure.diagnostic["operation"], "apply")
        self.assertEqual(failure.diagnostic["retry_count"], 1)
        self.assertEqual(failure.diagnostic["music_name"], "生成同一首")
        self.assertNotIn("untrusted", str(failure))

    def test_missing_control_retries_only_after_editor_confirmation(self):
        self.publisher._music_attempt = Mock(side_effect=[
            PublicationPaused("page_changed", "生成音乐控件暂未出现"), {"name": "生成指定曲", "category": "卡点"}])
        self.assertEqual(self.publisher._music(self.page, "卡点")["name"], "生成指定曲")
        self.publisher._confirm_music_editor.assert_called_once_with(self.page)

    def test_browser_interaction_failure_pauses_only_the_item_without_retry(self):
        self.publisher._music_attempt = Mock(side_effect=Error("generated browser disconnected"))
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._music(self.page, "卡点")
        self.assertEqual(caught.exception.code, "editor_action_failed")
        self.assertEqual(self.publisher._music_attempt.call_count, 1)
        self.publisher._confirm_music_editor.assert_not_called()

    def test_identity_failure_during_recovery_cannot_become_a_local_timeout(self):
        self.publisher._music_attempt = Mock(side_effect=TimeoutError("generated timeout"))
        self.publisher._confirm_music_editor.side_effect = PublicationPaused("identity_mismatch", "生成身份不符")
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._music(self.page, "卡点")
        self.assertEqual(caught.exception.code, "identity_mismatch")
        self.assertEqual(self.publisher._music_attempt.call_count, 1)

    def test_ambiguous_controls_and_explicitly_missing_songs_are_not_retried(self):
        for code in ("page_ambiguous", "music_not_found", "cancelled", "music_unconfirmed"):
            with self.subTest(code=code):
                self.publisher._confirm_music_editor.reset_mock()
                self.publisher._music_attempt = Mock(side_effect=PublicationPaused(code, "生成明确停止原因"))
                with self.assertRaises(PublicationPaused) as caught:
                    self.publisher._music(self.page, "卡点")
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.publisher._music_attempt.call_count, 1)
                self.publisher._confirm_music_editor.assert_not_called()

    def test_already_applied_song_is_read_back_before_another_use_click(self):
        state = {"retry_count": 1, "apply_attempted": True, "selected_name": "生成同一首"}
        self.publisher._read_selected_music = Mock(return_value=True)
        self.publisher._dismiss_music = Mock()
        self.publisher._one = Mock()
        result = self.publisher._music_attempt(self.page, "卡点", state)
        self.assertEqual(result, {"name": "生成同一首", "category": "卡点"})
        self.publisher._read_selected_music.assert_called_once_with(self.page, "生成同一首", optional=True)
        self.publisher._dismiss_music.assert_called_once_with(self.page)
        self.publisher._one.assert_not_called()


class MusicControlRecoveryUnitTests(unittest.TestCase):
    setUp = search_fixture.MusicSearchResumeTests.setUp

    def test_retry_does_not_draw_a_different_random_song(self):
        candidates = [(self.row, "生成同一首")]
        self.search.input_value.return_value = ""
        self.publisher._available_music_rows = Mock(return_value=candidates)
        self.publisher._confirm_music_editor = Mock()
        self.publisher._dismiss_music = Mock()
        self.publisher._wait = Mock()
        self.row.hover.side_effect = [TimeoutError("generated transient hover"), None]
        self.selected.inner_text.return_value = "生成同一首"
        with patch("workbench.douyin.random.choice", return_value=candidates[0]) as draw:
            result = self.publisher._music(self.page, "卡点")
        self.assertEqual(result["name"], "生成同一首")
        draw.assert_called_once()
        self.assertEqual(self.row.hover.call_count, 2)
        self.apply.click.assert_called_once_with()

    def test_reopened_random_selection_searches_for_the_frozen_song(self):
        state = {"retry_count": 1, "apply_attempted": False, "selected_name": "生成后段曲"}
        self.search.input_value.return_value = ""
        self.publisher._dismiss_music = Mock()
        self.publisher._available_music_rows = Mock(return_value=[(self.row, "生成后段曲")])
        self.selected.inner_text.return_value = "生成后段曲"
        result = self.publisher._music_attempt(self.page, "卡点", state)
        self.assertEqual(result["name"], "生成后段曲")
        self.search.fill.assert_called_once_with("生成后段曲")
        self.search.press.assert_called_once_with("Enter")

    def test_retry_never_accepts_a_different_candidate_name(self):
        state = {"retry_count": 1, "apply_attempted": False, "selected_name": "生成冻结曲"}
        self.publisher._dismiss_music = Mock()
        self.publisher._available_music_rows = Mock(return_value=[(self.row, "生成另一曲")])
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._music_attempt(self.page, "卡点", state)
        self.assertEqual(caught.exception.code, "music_unconfirmed")
        self.apply.click.assert_not_called()


class MusicEditorRecoveryUnitTests(unittest.TestCase):
    def setUp(self):
        self.publisher = DouyinPublisher(Path.cwd() / "output/tests/unlaunched-music-editor")
        self.page = Mock()
        self.page.is_closed.return_value = False
        self.page.url = "https://creator.douyin.com/creator-micro/content/post/image"
        self.publisher._music_expected_identity = {"handle": "generated-account"}
        self.publisher._check_identity = Mock()
        self.publisher._caption_editor = Mock()

    def test_recovery_checks_current_account_and_editor(self):
        self.publisher._confirm_music_editor(self.page)
        self.publisher._check_identity.assert_called_once_with(self.page, {"handle": "generated-account"})
        self.publisher._caption_editor.assert_called_once_with(self.page)

    def test_closed_or_foreign_origin_pages_cannot_be_music_retries(self):
        for closed, url in ((True, self.page.url), (False, "https://example.org/editor")):
            with self.subTest(closed=closed, url=url):
                self.page.is_closed.return_value = closed
                self.page.url = url
                with self.assertRaises(PublicationPaused) as caught:
                    self.publisher._confirm_music_editor(self.page)
                self.assertEqual(caught.exception.code, "editor_connection_interrupted")
        self.publisher._check_identity.assert_not_called()
        self.publisher._caption_editor.assert_not_called()

    def test_same_origin_replacement_document_cannot_resume_music(self):
        descriptor = {"target_id": "generated-target", "nonce": "a" * 32}
        self.publisher._owned_page = descriptor
        self.publisher._editor = Mock()
        self.publisher._editor.lookup.return_value = SimpleNamespace(status="replaced", page=None)
        self.publisher._music_attempt = Mock(side_effect=TimeoutError("generated transient wait"))
        with self.assertRaises(PublicationPaused) as caught:
            self.publisher._music(self.page, "卡点")
        self.assertEqual(caught.exception.code, "editor_connection_interrupted")
        self.assertEqual(self.publisher._music_attempt.call_count, 1)
        self.publisher._editor.lookup.assert_called_once_with(descriptor)
        self.publisher._check_identity.assert_not_called()
        self.publisher._caption_editor.assert_not_called()


if __name__ == "__main__":
    unittest.main()
