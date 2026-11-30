"""Music selection resets a reused search field through mock controls only."""

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from workbench.douyin import DouyinPublisher


class MusicSearchResumeTests(unittest.TestCase):
    def setUp(self):
        self.publisher = DouyinPublisher(Path(__file__).resolve().parents[1] / "output/tests/unused-music-profile")
        self.page = Mock()
        self.opener = Mock()
        self.dialog = Mock()
        self.dialog.is_visible.return_value = False
        self.search = Mock()
        self.row = Mock()
        self.apply = Mock()
        self.selected = Mock()
        self.category = Mock()
        self.publisher._pause = Mock()
        self.publisher._select_music_category = Mock(return_value=self.category)
        self.publisher._music_category_is_selected = Mock(return_value=True)
        self.publisher._observed_music_rows = Mock()
        controls = {"选择音乐按钮": self.opener, "音乐选择窗口": self.dialog,
                    "音乐搜索框": self.search, "所选音乐": self.row,
                    "使用音乐按钮": self.apply, "已选音乐": self.selected}
        self.publisher._one = Mock(side_effect=lambda page, choices, label, **options: controls[label])

    def choose(self, query, category="卡点"):
        self.search.input_value.return_value = query
        selected_name = "生成随机曲"
        candidates = [(self.row, selected_name)]
        self.publisher._available_music_rows = Mock(return_value=candidates)
        self.selected.inner_text.return_value = selected_name
        with patch("workbench.douyin.random.choice", return_value=candidates[0]) as choose:
            result = self.publisher._music(self.page, category)
        self.assertEqual(result, {"name": selected_name, "category": category})
        self.opener.click.assert_called_once_with()
        self.publisher._select_music_category.assert_called_once_with(self.page, self.dialog, category)
        self.row.hover.assert_called_once_with()
        self.apply.click.assert_called_once_with()
        self.dialog.wait_for.assert_called_once_with(state="hidden", timeout=self.publisher.timeout_ms)
        self.assertEqual(choose.call_count, 1)

    def test_random_selection_clears_a_previous_named_search(self):
        self.choose("上次未找到的指定曲")
        self.search.fill.assert_called_once_with("")
        self.search.press.assert_called_once_with("Enter")

    def test_alternate_category_also_draws_randomly_after_clearing_search(self):
        self.choose("旧指定曲", category="推荐")
        self.search.fill.assert_called_once_with("")
        self.search.press.assert_called_once_with("Enter")

    def test_random_selection_with_an_empty_search_does_not_type(self):
        self.choose("")
        self.search.fill.assert_not_called()
        self.search.press.assert_not_called()


if __name__ == "__main__":
    unittest.main()
