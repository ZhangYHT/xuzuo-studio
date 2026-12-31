"""Keep an old recommendation list out of the newly selected music category."""

from pathlib import Path
import unittest
from unittest.mock import Mock

from workbench.douyin import DouyinPublisher
from workbench.publisher_types import PublicationPaused


class MusicSelectionBoundaryUnitTests(unittest.TestCase):
    def harness(self):
        publisher = DouyinPublisher(Path.cwd() / "output/tests/unlaunched-music-boundary", timeout_ms=5)
        publisher._pause = Mock()
        publisher._wait = Mock()
        page, dialog, control = Mock(), Mock(), Mock()
        publisher._visible_category = Mock(return_value=control)
        publisher._music_category_is_selected = Mock(side_effect=[False, True])
        handles = [Mock(), Mock()]
        rows = Mock()
        rows.count.return_value = len(handles)
        rows.element_handles.return_value = handles
        row_locators = [Mock(), Mock()]
        for row, handle in zip(row_locators, handles):
            row.element_handle.return_value = handle
        rows.all.return_value = row_locators
        rows.first = row_locators[0]
        publisher._observed_music_rows = Mock(return_value=rows)
        return publisher, page, dialog, control, handles

    def test_detached_first_row_does_not_admit_a_still_visible_old_sibling(self):
        publisher, page, dialog, control, handles = self.harness()
        handles[0].evaluate.return_value = False
        handles[1].evaluate.return_value = True
        with self.assertRaises(PublicationPaused) as caught:
            publisher._select_music_category(page, dialog, "卡点")
        self.assertEqual(caught.exception.code, "music_category_unconfirmed")
        handles[1].evaluate.assert_called()
        for handle in handles:
            handle.dispose.assert_called_once()

    def test_category_transition_finishes_only_after_the_old_sibling_leaves(self):
        publisher, page, dialog, control, handles = self.harness()
        publisher.timeout_ms = 100
        handles[0].evaluate.return_value = False
        handles[1].evaluate.side_effect = [True, False]
        self.assertIs(publisher._select_music_category(page, dialog, "卡点"), control)
        self.assertEqual(handles[1].evaluate.call_count, 2)
        publisher._wait.assert_called_once_with(page, 100)
        for handle in handles:
            handle.dispose.assert_called_once()

    def test_all_old_rows_hidden_allows_selection_without_waiting_for_an_infinite_spinner(self):
        publisher, page, dialog, control, handles = self.harness()
        for handle in handles:
            handle.evaluate.return_value = False
        self.assertIs(publisher._select_music_category(page, dialog, "卡点"), control)
        publisher._wait.assert_not_called()
        for handle in handles:
            handle.dispose.assert_called_once()


if __name__ == "__main__":
    unittest.main()
