import io
import base64
import json
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from workbench.media import Media, validate_media
from workbench.tabular import read_title_mapping


def png(red=7):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, red, 0, 0]))) + chunk(b"IEND", b""))


def xlsx(sheet, extra=None):
    output = io.BytesIO()
    files = {
        "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="映射" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>' + sheet + '</sheetData></worksheet>',
        **(extra or {}),
    }
    with zipfile.ZipFile(output, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return output.getvalue()


def inline_row(index, values):
    from xml.sax.saxutils import escape
    return '<row r="%d">' % index + ''.join('<c r="%s%d" t="inlineStr"><is><t>%s</t></is></c>' % (chr(65 + column), index, escape(value)) for column, value in enumerate(values)) + '</row>'


class MediaTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        temporary_root = root / "output" / "tests"
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=temporary_root)
        self.directory = Path(self.temporary.name)
        self.media = Media(self.directory, root / "web")

    def tearDown(self):
        self.temporary.cleanup()

    def test_png_structure_rejects_mislabeled_truncated_and_corrupt_files(self):
        self.assertEqual(validate_media("real.png", png())["width"], 1)
        for body in [b"image-bytes", png()[:-4], png()[:45] + b"x" + png()[46:]]:
            with self.assertRaises(ValueError):
                self.media.save("bad.png", body)
        self.assertEqual(list(self.media.directory.iterdir()), [])

    def test_real_gif_and_webp_headers_are_accepted_and_truncation_rejected(self):
        fixtures = {
            "one.gif": "R0lGODdhAQABAIEAABEeKgAAAAAAAAAAACwAAAAAAQABAAAIBAABBAQAOw==",
            "one.webp": "UklGRi4AAABXRUJQVlA4ICIAAABwAQCdASoBAAEAAUAmJZQCdAFAAAD++3sUq9XmU22KtTAA",
        }
        for name, encoded in fixtures.items():
            body = base64.b64decode(encoded)
            self.assertEqual(self.media.save(name, body)["kind"], "image")
            with self.assertRaises(ValueError):
                self.media.save(name, body[:-1])

    def test_preview_reorder_split_omit_survives_restart(self):
        preview = self.media.preview_import([("group/10.png", png(10)), ("group/2.png", png(2)), ("group/3.png", png(3))])
        self.assertEqual([item["name"] for item in preview["files"]], ["2.png", "3.png", "10.png"])
        self.assertEqual(list(self.media.directory.iterdir()), [])
        restarted = Media(self.directory, self.media.web_directory)
        ids = [item["id"] for item in restarted.get_preview(preview["id"])["files"]]
        drafts = restarted.commit_import(preview["id"], [{"title": "拆分 A", "kind": "image", "file_ids": [ids[2]]}, {"title": "拆分 B", "kind": "image", "file_ids": [ids[0]]}])
        self.assertEqual([draft["assets"][0]["name"] for draft in drafts], ["10.png", "2.png"])
        self.assertEqual(len(list(self.media.directory.iterdir())), 2)
        self.assertFalse((self.media.staging / preview["id"]).exists())

    def test_preview_does_not_read_an_asset_marked_as_a_junction(self):
        preview = self.media.preview_import([("cover.png", png())])
        item = preview["files"][0]
        asset = self.media.staging / preview["id"] / item["file"]
        original = Path.is_junction
        with patch.object(Path, "is_junction", lambda path: path == asset or original(path)):
            with self.assertRaisesRegex(ValueError, "位置异常"):
                self.media.read_preview_file(preview["id"], item["id"])
        self.assertEqual(self.media.read_preview_file(preview["id"], item["id"])[0], png())

    def test_duplicate_preview_group_is_rejected_without_partial_commit(self):
        preview = self.media.preview_import([("one.png", png())])
        group = preview["groups"][0]
        with self.assertRaisesRegex(ValueError, "重复"):
            self.media.commit_import(preview["id"], [group, group])
        self.assertEqual(list(self.media.directory.iterdir()), [])
        self.assertEqual(self.media.get_preview(preview["id"])["id"], preview["id"])

    def test_catalog_failure_rolls_back_new_files_and_preserves_preview_and_existing_media(self):
        existing = self.media.save("old.png", png())
        preview = self.media.preview_import([("new.png", png(8))])
        with self.assertRaisesRegex(ValueError, "catalog conflict"):
            with self.media.transaction():
                self.media.commit_import(preview["id"])
                raise ValueError("catalog conflict")
        self.assertEqual([path.name for path in self.media.directory.iterdir()], [existing["file"]])
        self.assertEqual(self.media.get_preview(preview["id"])["id"], preview["id"])

    def test_asset_replace_retains_old_files_for_history_and_rolls_back_invalid_order(self):
        old = self.media.save("old.png", png())
        result = self.media.edit_assets([old], uploads=[("new.png", png(8))], remove_ids=[old["id"]])
        self.assertEqual([item["name"] for item in result], ["new.png"])
        self.assertTrue((self.media.directory / old["file"]).exists())
        before = set(self.media.directory.iterdir())
        with self.assertRaisesRegex(ValueError, "顺序"):
            self.media.edit_assets(result, uploads=[("third.png", png(9))], order_ids=[])
        self.assertEqual(set(self.media.directory.iterdir()), before)

    def test_staging_budget_and_discard(self):
        with patch("workbench.media.MAX_STAGING", len(png()) - 1):
            with self.assertRaisesRegex(ValueError, "暂存区"):
                self.media.preview_import([("one.png", png())])
        self.assertEqual(list(self.media.staging.iterdir()), [])
        preview = self.media.preview_import([("one.png", png())])
        self.media.discard_import(preview["id"])
        self.assertEqual(list(self.media.staging.iterdir()), [])

    def test_zip_traversal_and_symlink_rejected_before_staging(self):
        for name, symlink in [("../escape.png", False), ("link.png", True)]:
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w") as archive:
                info = zipfile.ZipInfo(name)
                if symlink:
                    info.create_system = 3
                    info.external_attr = 0o120777 << 16
                archive.writestr(info, png())
            with self.assertRaises(ValueError):
                self.media.preview_import([("invalid.zip", output.getvalue())])
        self.assertEqual(list(self.media.directory.iterdir()), [])
        self.assertEqual(list(self.media.staging.iterdir()), [])

    def receipts(self):
        asset = self.media.save("one.png", png())
        receipt = {"id": "receipt-one", "account_id": "account", "account_name": "历史账号", "source": "manual", "status": "public", "published_at": "2026-11-06T11:00:00+08:00", "url": "https://www.douyin.com/video/123", "screenshots": [], "snapshot": {"title": "一号作品", "body": "正文", "tags": ["标签"], "kind": "image", "assets": [asset]}}
        other = {**receipt, "id": "receipt-two", "snapshot": {**receipt["snapshot"], "title": "二号作品"}}
        return {"accounts": [{"id": "account", "name": "新账号名"}], "receipts": [receipt, other]}, asset

    def test_export_selected_receipt_preserves_evidence_and_historical_name(self):
        state, asset = self.receipts()
        exported = self.media.export_receipts(state, ["receipt-two"])
        with zipfile.ZipFile(io.BytesIO(exported)) as archive:
            records = json.loads(archive.read("记录.json"))
            self.assertEqual([item["id"] for item in records], ["receipt-two"])
            self.assertEqual(archive.read("001/media/01.png"), png())
            html = archive.read("发布回执.html").decode()
            self.assertIn("历史账号", html)
            self.assertIn("#标签", html)
            self.assertIn('<a href="https://www.douyin.com/video/123">查看作品</a>', html)
            self.assertNotIn("一号作品", html)

    def test_submitted_receipt_without_link_has_no_dead_link(self):
        state, _ = self.receipts()
        for value in ("", None, " "):
            with self.subTest(url=value):
                state["receipts"][0].update(status="submitted", url=value)
                data = self.media.export_receipts(state, ["receipt-one"])
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    document = archive.read("发布回执.html").decode()
                    self.assertIn("作品链接待补", document)
                    self.assertNotIn("<a href=", document)

    def test_missing_evidence_blocks_export_unless_explicitly_accepted(self):
        state, asset = self.receipts()
        (self.media.directory / asset["file"]).unlink()
        preview = self.media.preview_export(state, ["receipt-one"])
        self.assertEqual(len(preview["missing"]), 1)
        with self.assertRaisesRegex(ValueError, "证据缺失"):
            self.media.export_receipts(state, ["receipt-one"])
        with zipfile.ZipFile(io.BytesIO(self.media.export_receipts(state, ["receipt-one"], allow_missing=True))) as archive:
            self.assertIn("证据缺项.json", archive.namelist())
            self.assertIn("证据未齐", archive.read("发布回执.html").decode())

    def test_reviewing_is_not_a_public_visibility_gate(self):
        state, _ = self.receipts()
        state["receipts"][0]["status"] = "reviewing"
        self.assertTrue(self.media.preview_export(state, ["receipt-one"])["evidence_complete"])
        with zipfile.ZipFile(io.BytesIO(self.media.export_receipts(state, ["receipt-one"]))) as archive:
            self.assertIn("审核中", archive.read("发布回执.html").decode())
            self.assertNotIn("待完成事项.json", archive.namelist())

    def test_missing_metadata_is_separate_from_missing_files(self):
        state, _ = self.receipts()
        state["receipts"][0]["snapshot"]["title"] = ""
        preview = self.media.preview_export(state, ["receipt-one"])
        self.assertFalse(preview["evidence_complete"])
        self.assertEqual(preview["missing"], [])
        self.assertEqual(preview["pending"][0]["code"], "title_missing")
        with self.assertRaisesRegex(ValueError, "交付完成"):
            self.media.export_receipts(state, ["receipt-one"])


class TabularTests(unittest.TestCase):
    def test_one_editable_column_is_enough_without_a_caption(self):
        for header, value, field, expected in (
            ("发布标题", "这是作品标题", "title", "这是作品标题"),
            ("话题标签", "#甲#乙", "tags", ["甲", "乙"]),
            ("话题", "", "tags", []),
            ("音乐分类", "卡点", "music_category", "卡点"),
        ):
            columns, values = ["文件名", header], ["1.png", value]
            for extension, data in (
                ("csv", (",".join(columns) + "\n" + ",".join(values) + "\n").encode()),
                ("xlsx", xlsx(inline_row(1, columns) + inline_row(4, values))),
            ):
                with self.subTest(header=header, extension=extension):
                    row, = read_title_mapping("sparse." + extension, data)
                    self.assertEqual(row, {"source": "1.png", field: expected,
                                           "row_number": 2 if extension == "csv" else 4})

    def test_reference_and_unknown_columns_alone_cannot_form_an_update(self):
        for header in ["文件名", "文件名,账号", "文件名,备注", "文件名,指定曲目", "账号,话题"]:
            with self.subTest(header=header), self.assertRaises(ValueError):
                read_title_mapping("invalid.csv", (header + "\n1.png,文字\n").encode())

    def test_legacy_song_column_never_becomes_a_category_or_replaces_the_caption(self):
        columns, values = ["文件名", "指定曲目", "音乐分类", "文案"], ["图.png", "旧曲目", "推荐", "有效文案"]
        for extension, data in (("csv", (",".join(columns) + "\n" + ",".join(values)).encode()),
                                ("xlsx", xlsx(inline_row(1, columns) + inline_row(2, values)))):
            row, = read_title_mapping("表." + extension, data)
            self.assertEqual((row["music_category"], row["body"]), ("推荐", "有效文案"))
            self.assertNotIn("music_name", row)

    def test_explicit_local_name_and_english_filename_aliases_are_supported(self):
        row = read_title_mapping("mapping.csv", "filename,本地名称,caption\n素材.jpg,仅用于管理,实际描述#话题\n".encode())[0]
        self.assertEqual(row["source"], "素材.jpg")
        self.assertEqual(row["title"], "仅用于管理")
        self.assertEqual(row["body"], "实际描述")
        self.assertNotIn("platform_title", row)

    def test_caption_only_csv_keeps_local_name_absent_and_infers_adjacent_topics(self):
        text = "文件名,文案\n素材.jpg,十四锻光芒石#梦幻西游＃互通版\n"
        row = read_title_mapping("mapping.csv", text.encode())[0]
        self.assertNotIn("title", row)
        self.assertNotIn("platform_title", row)
        self.assertEqual(row["body"], "十四锻光芒石")
        self.assertEqual(row["tags"], ["梦幻西游", "互通版"])
        self.assertEqual(row["raw_text"], "十四锻光芒石#梦幻西游＃互通版")
        self.assertEqual(row["suggested_name"], "十四锻光芒石")

    def test_explicit_empty_topics_clear_and_missing_topics_do_not_clear(self):
        clear = read_title_mapping("mapping.csv", "文件名,文案,标签\n素材.jpg,文案#旧话题,\n".encode())[0]
        self.assertEqual(clear["tags"], [])
        self.assertEqual(clear["body"], "文案")
        self.assertTrue(clear["warnings"])
        keep = read_title_mapping("mapping.csv", "文件名,文案\n素材.jpg,普通文案\n".encode())[0]
        self.assertNotIn("tags", keep)
        empty = read_title_mapping("mapping.csv", "文件名,文案\n素材.jpg,\n".encode())[0]
        self.assertEqual(empty["body"], "")
        self.assertNotIn("tags", empty)

    def test_old_title_columns_feed_one_title_and_report_conflicts_per_row(self):
        headers = ["文件名", "本地名称", "发布标题", "话题"]
        cells = [
            ["1.png", "第一个", "", "一"],
            ["2.png", "", "第二个", "二"],
            ["3.png", "相同", "相同", "三"],
            ["4.png", "甲", "乙", "不得写入"],
            ["5.png", "", "", "可保存"],
            ["6.png", "最后一行", "", "六"],
        ]
        for extension, data in (
            ("csv", "\n".join(",".join(row) for row in [headers, *cells]).encode()),
            ("xlsx", xlsx(inline_row(1, headers) + "".join(inline_row(i, row) for i, row in enumerate(cells, 2)))),
        ):
            with self.subTest(extension=extension):
                rows = read_title_mapping("mixed." + extension, data)
                self.assertEqual([row["title"] for row in rows if not row.get("error")],
                                 ["第一个", "第二个", "相同", "", "最后一行"])
                self.assertFalse(any("platform_title" in row for row in rows))
                self.assertEqual(set(rows[3]), {"source", "row_number", "error"})
                self.assertEqual(rows[3]["row_number"], 5)
                self.assertIn("第 5 行", rows[3]["error"])
                self.assertIn("不同", rows[3]["error"])
                self.assertEqual(rows[4]["tags"], ["可保存"])

    def test_explicit_empty_title_is_a_clear_and_omitting_the_column_keeps_the_title(self):
        for header in ["作品标题", "本地名称", "平台标题", "platform_title"]:
            with self.subTest(header=header):
                row, = read_title_mapping("empty.csv", f"文件名,{header}\n1.png,\n".encode())
                self.assertEqual(row["source"], "1.png")
                self.assertEqual(row["title"], "")
                self.assertNotIn("error", row)
        untouched, = read_title_mapping("omitted.csv", "文件名,话题\n1.png,#新话题\n".encode())
        self.assertNotIn("title", untouched)

    def test_titles_for_the_description_are_saved_intact_within_the_work_limit(self):
        rows = read_title_mapping("length.csv", ("文件名,作品标题\n1.png," + "🌟" * 10 +
                                  "\n2.png," + "🌟" * 11 + "\n3.png," + "甲" * 201).encode())
        self.assertNotIn("warnings", rows[0])
        self.assertEqual(rows[1]["title"], "🌟" * 11)
        self.assertNotIn("warnings", rows[1])
        self.assertIn("第 4 行", rows[2]["error"])
        self.assertNotIn("title", rows[2])

    def test_platform_length_warning_checks_only_a_short_title_that_will_be_used(self):
        title = "🌟" * 11
        rows = read_title_mapping("actual-fields.csv", (
            f"文件名,作品标题,文案\n1.png,{title},{title}\n2.png,{title},内文\n3.png,{title},\n4.png,,{title}"
        ).encode())
        self.assertEqual([bool(row.get("warnings")) for row in rows], [False, True, True, False])
        self.assertIn("短标题框", rows[1]["warnings"][0])

    def test_caption_original_whitespace_and_optional_xlsx_fields_survive(self):
        raw = "  第一行\n第二行 #话题  "
        body = xlsx(inline_row(1, ["文件名", "caption", "发布标题"]) +
                    inline_row(2, ["素材.jpg", raw, "平台短标题"]))
        row = read_title_mapping("mapping.xlsx", body)[0]
        self.assertEqual(row["raw_text"], raw)
        self.assertEqual(row["body"], "第一行\n第二行")
        self.assertEqual(row["title"], "平台短标题")
        self.assertNotIn("platform_title", row)
        self.assertEqual(row["tags"], ["话题"])

    def test_csv_preserves_literal_prefixes_and_optional_column_semantics(self):
        body = "素材路径,标题,标签\n@品牌/1.png,- 今天,#日常 #品牌\n".encode("utf-8-sig")
        rows = read_title_mapping("titles.csv", body)
        self.assertEqual(rows, [{"source": "@品牌/1.png", "title": "- 今天", "tags": ["日常", "品牌"], "row_number": 2}])
        self.assertNotIn("body", rows[0])

    def test_xlsx_first_sheet_and_inline_text(self):
        body = xlsx(inline_row(1, ["文件名", "标题", "正文"]) + inline_row(2, ["2.png", "@品牌 日常", "正文"]), {"xl/worksheets/sheet2.xml": "ignored"})
        self.assertEqual(read_title_mapping("titles.xlsx", body)[0]["title"], "@品牌 日常")

    def test_xlsx_formula_external_relationship_and_entity_are_rejected(self):
        headers = inline_row(1, ["文件名", "标题"])
        formula = xlsx(headers + '<row r="2"><c r="A2" t="inlineStr"><is><t>2.png</t></is></c><c r="B2"><f>HYPERLINK("x")</f><v>2</v></c></row>')
        external = xlsx(headers, {"xl/_rels/sheet.xml.rels": '<Relationships><Relationship Id="external" TargetMode="External" Target="https://example.com"/></Relationships>'})
        entity = xlsx(headers, {"xl/_rels/sheet.xml.rels": '<!DOCTYPE x [<!ENTITY x "boom">]><Relationships/>'})
        for body in [formula, external, entity]:
            with self.assertRaises(ValueError):
                read_title_mapping("invalid.xlsx", body)

    def test_same_source_text_keeps_both_rows_for_work_selection(self):
        rows = read_title_mapping("names.csv", "文件名,标题\n2.png,作品\n2.png,另一个\n".encode())
        self.assertEqual([(row["row_number"], row["title"]) for row in rows], [(2, "作品"), (3, "另一个")])
        with self.assertRaises(ValueError):
            read_title_mapping("invalid.csv", "标题\n作品\n".encode())

    def test_mapping_row_numbers_preserve_blank_csv_rows_and_xlsx_row_references(self):
        csv_rows = read_title_mapping("mapping.csv", "文件名,标题\n\n2.png,作品\n".encode())
        self.assertEqual(csv_rows[0]["row_number"], 3)
        xml_rows = read_title_mapping("mapping.xlsx", xlsx(inline_row(1, ["文件名", "标题"]) + inline_row(5, ["2.png", "作品"])))
        self.assertEqual(xml_rows[0]["row_number"], 5)


if __name__ == "__main__":
    unittest.main()
