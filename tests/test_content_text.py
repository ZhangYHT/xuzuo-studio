import unittest

from workbench.content_text import (comparable_copy, copy_matches, copy_mismatch_detail, normalize_tags,
                                     parse_caption, parse_filename, trailing_topic)


class ContentTextTests(unittest.TestCase):
    def test_recorded_filename_suggests_one_title_and_parses_copy_and_topics(self):
        name = "示例文案#示例话题.JPG"
        result = parse_filename(name)
        self.assertEqual(result["source_name"], name)
        self.assertEqual(result["raw_text"], name[:-4])
        self.assertEqual(result["body"], "示例文案")
        self.assertEqual(result["tags"], ["示例话题"])
        self.assertNotIn("platform_title", result)
        self.assertEqual(result["suggested_name"], result["body"])
        self.assertEqual(result["warnings"], [])

    def test_only_final_known_extension_is_removed_and_identifying_copy_survives(self):
        name = r"素材\001_2026-11-06 3.5版，不改标点.jpg.MP4"
        result = parse_filename(name)
        self.assertEqual(result["raw_text"], "001_2026-11-06 3.5版，不改标点.jpg")
        self.assertEqual(result["body"], result["raw_text"])
        self.assertEqual(result["source_name"], name)
        self.assertEqual(parse_filename("普通文案.backup")["body"], "普通文案.backup")

    def test_adjacent_fullwidth_and_separated_topics_keep_their_order(self):
        result = parse_caption("今天打卡#探店＃茶馆 #探店 #云南")
        self.assertEqual(result["body"], "今天打卡")
        self.assertEqual(result["tags"], ["探店", "茶馆", "云南"])
        self.assertEqual(result["raw_text"], "今天打卡#探店＃茶馆 #探店 #云南")
        self.assertEqual(parse_caption("#Game#游戏")["tags"], ["Game", "游戏"])

    def test_programming_hashes_remain_copy_and_are_flagged_for_preview(self):
        result = parse_caption("今天学 C#开发和F#，再看资料#技术")
        self.assertEqual(result["body"], "今天学 C#开发和F#，再看资料")
        self.assertEqual(result["tags"], ["技术"])
        self.assertTrue(result["warnings"])
        ambiguous = parse_caption("hello#world")
        self.assertEqual(ambiguous["body"], "hello#world")
        self.assertEqual(ambiguous["tags"], [])

    def test_explicit_empty_topics_override_inference_without_losing_original(self):
        result = parse_caption("文案#原话题", explicit_tags="")
        self.assertEqual(result["body"], "文案")
        self.assertEqual(result["tags"], [])
        self.assertEqual(result["raw_text"], "文案#原话题")
        self.assertTrue(result["warnings"])
        replacement = parse_caption("文案#原话题", explicit_tags=["#新话题"])
        self.assertEqual(replacement["tags"], ["新话题"])

    def test_original_spacing_and_punctuation_remain_available(self):
        text = "  第一行，\n 第二行。 #话题  "
        result = parse_caption(text)
        self.assertEqual(result["raw_text"], text)
        self.assertEqual(result["body"], "第一行，\n 第二行。")
        self.assertEqual(result["suggested_name"], "第一行，")
        dangling = parse_caption("文案 #")
        self.assertEqual(dangling["body"], "文案 #")
        self.assertTrue(dangling["warnings"])

    def test_long_copy_is_warned_about_but_never_truncated(self):
        text = "文" * 5001
        result = parse_caption(text)
        self.assertEqual(result["body"], text)
        self.assertEqual(result["raw_text"], text)
        self.assertEqual(result["suggested_name"], text)
        self.assertTrue(result["warnings"])

    def test_explicit_topic_normalization_keeps_canonical_list_names(self):
        self.assertEqual(normalize_tags("#探店＃茶馆,探店 话题"), ["探店", "茶馆", "话题"])
        self.assertEqual(normalize_tags([" 生活 方式 ", "#话题一#话题二", "C#开发"]),
                         ["生活 方式", "话题一", "话题二", "C#开发"])
        self.assertEqual(normalize_tags(""), [])
        with self.assertRaises(ValueError):
            normalize_tags(["话题", 42])

    def test_trailing_topic_marks_only_a_final_half_width_topic(self):
        self.assertEqual(trailing_topic("正文\n#甲 #末话题"), (6, "末话题"))
        self.assertEqual(trailing_topic("#甲#乙"), (2, "乙"))
        self.assertIsNone(trailing_topic("#话题。"))
        self.assertIsNone(trailing_topic("正文 #话题 "))
        self.assertIsNone(trailing_topic("正文\n＃全角话题"))
        self.assertIsNone(trailing_topic("今天学 C#开发"))
        self.assertIsNone(trailing_topic("正文"))
        self.assertIsNone(trailing_topic("#"))

    def test_readback_comparison_ignores_platform_separators_and_widget_anchors(self):
        self.assertTrue(copy_matches("正文\n#甲 #乙", "正文\n#甲\u00a0#乙"))
        self.assertTrue(copy_matches("正文\n#甲 #乙", "正文\n#甲#乙"))
        self.assertTrue(copy_matches("正文\n#甲", "正文\n#甲\u200b"))
        self.assertEqual(comparable_copy("  第一行  "), "第一行")

    def test_readback_comparison_still_rejects_visible_changes(self):
        self.assertFalse(copy_matches("正文\n#甲 #乙", "正文\n#甲"))
        self.assertFalse(copy_matches("正文\n#甲", "正文\n#乙"))
        self.assertFalse(copy_matches("正文", "正文 其他"))
        self.assertFalse(copy_matches("正文\n#甲", "正文\n#甲 其他"))
        self.assertFalse(copy_matches("用户\u200b正文", "用户正文"))

    def test_mismatch_detail_names_the_first_differing_line(self):
        detail = copy_mismatch_detail("正文\n#甲 #乙", "正文\n#甲 平台")
        self.assertIn("第 2 行", detail)
        self.assertIn("#甲", detail)


if __name__ == "__main__":
    unittest.main()
