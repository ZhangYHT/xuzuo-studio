"""Import actual formats, retain source names, and recover individual failures."""

import base64
import io
import json
import struct
import tempfile
import time
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch

from workbench.media import Media, validate_media
from workbench.organization import plan_import_roots


def png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, 7, 0, 0]))) + chunk(b"IEND", b""))


PNG = png()
WEBP = base64.b64decode("UklGRi4AAABXRUJQVlA4ICIAAABwAQCdASoBAAEAAUAmJZQCdAFAAAD++3sUq9XmU22KtTAA")


def archive(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as result:
        for name, body in entries:
            result.writestr(name, body)
    return output.getvalue()


def legacy_archive(name, body, extra=b""):
    filename = name.encode("gb18030")
    checksum = zlib.crc32(body) & 0xffffffff
    local = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, 0, 0, 0, 0, checksum, len(body), len(body), len(filename), len(extra))
    central = struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, 20, 20, 0, 0, 0, 0, checksum, len(body), len(body), len(filename), len(extra), 0, 0, 0, 0, 0)
    start = len(local) + len(filename) + len(extra) + len(body)
    record = central + filename + extra
    end = struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, 1, 1, len(record), start, 0)
    return local + filename + extra + body + record + end


class ImportFormatTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        temporary_root = self.root / "output/tests"
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="formats-", dir=temporary_root)
        self.directory = Path(self.temporary.name)
        self.media = Media(self.directory, self.root / "web")

    def tearDown(self):
        self.temporary.cleanup()

    def test_png_and_webp_misnamed_jpeg_are_stored_with_actual_extension(self):
        for original_name, body, extension, mime in [("文案#话题.jpg", PNG, ".png", "image/png"), ("另一张.jpg", WEBP, ".webp", "image/webp")]:
            asset = self.media.save(original_name, body)
            self.assertEqual(asset["name"], original_name)
            self.assertTrue(asset["file"].endswith(extension))
            self.assertEqual(asset["mime"], mime)
            self.assertEqual(asset["detected_extension"], extension)
            self.assertTrue(asset["format_warnings"])
            self.assertEqual((self.media.directory / asset["file"]).read_bytes(), body)

    def test_signature_without_complete_media_does_not_pass(self):
        for body in (b"\x89PNG\r\n\x1a\n", b"\xff\xd8", b"RIFF\x00\x00\x00\x00WEBP"):
            with self.assertRaises(ValueError):
                validate_media("bad.jpg", body)

    def test_valid_jpeg_with_trailing_vendor_data_is_decoded(self):
        from test_media_filename import JPEG
        details = validate_media("photo.jpg", JPEG + b"vendor-data" * 20)
        self.assertEqual((details["width"], details["height"]), (1, 1))
        self.assertEqual(details["mime"], "image/jpeg")

    def test_three_zip_sources_keep_identical_paths_and_original_names_distinct(self):
        zipped = archive([("相同目录/一张#话题.jpg", PNG)])
        preview = self.media.preview_import([("甲.zip", zipped), ("乙.zip", zipped), ("甲.zip", zipped)], grouping="file")
        self.assertEqual(len(preview["groups"]), 3)
        self.assertEqual([group["category_path"] for group in preview["groups"]], [["甲", "相同目录"], ["乙", "相同目录"], ["甲 (2)", "相同目录"]])
        self.assertEqual([item["source_label"] for item in preview["files"]], ["甲.zip", "乙.zip", "甲 (2).zip"])
        self.assertEqual(len({item["id"] for item in preview["files"]}), 3)
        drafts = self.media.commit_import(preview["id"])
        self.assertEqual([draft["category_path"] for draft in drafts], [["甲", "相同目录"], ["乙", "相同目录"], ["甲 (2)", "相同目录"]])
        self.assertTrue(all(draft["assets"][0]["file"].endswith(".png") for draft in drafts))
        self.assertTrue(all(draft["assets"][0]["original_name"] == "一张#话题.jpg" for draft in drafts))

    def test_source_root_allocation_is_casefold_unique_even_for_existing_suffixes(self):
        zipped = archive([("one.png", PNG)])
        preview = self.media.preview_import([(name, zipped) for name in ["A.zip", "a.ZIP", "A (2).zip", "A.zip"]], grouping="file")
        roots = [group["category_path"][0].casefold() for group in preview["groups"]]
        self.assertEqual(len(set(roots)), 4)

    def test_folder_grouping_keeps_same_named_physical_directories_separate(self):
        names = ["封面.png", "内页.png", "封面.png"]
        origins = ["D:/甲/周报/封面.png", "D:/甲/周报/内页.png", "D:/乙/周报/封面.png"]
        preview = self.media.preview_import([(name, PNG) for name in names], grouping="folder", origins=origins)
        self.assertEqual([group["category_path"] for group in preview["groups"]], [["周报"], ["周报（2）"]])
        self.assertEqual([len(group["file_ids"]) for group in preview["groups"]], [2, 1])
        by_id = {file["id"]: file["local_source_path"] for file in preview["files"]}
        self.assertEqual([{by_id[file_id] for file_id in group["file_ids"]} for group in preview["groups"]],
                         [set(origins[:2]), {origins[2]}])

    def test_numbered_zip_members_have_stable_order_and_allow_superscript_in_names(self):
        expected = ["²2.png", "批次1/图1.png", "批次2/图1.png", "批次2/图02.png",
                    "批次2/图2.png", "批次2/图10.png", "批次10/图1.png"]
        for members in (expected, reversed(expected)):
            zipped = archive([(name, PNG) for name in members])
            preview = self.media.preview_import([("稿件.zip", zipped)], grouping="folder")
            self.assertEqual([item["source_relative_path"] for item in preview["files"]], expected)
            works = self.media.commit_import(preview["id"])
            self.assertEqual([work["category_path"] for work in works],
                             [["稿件"], ["稿件", "批次1"], ["稿件", "批次2"], ["稿件", "批次10"]])
            self.assertEqual([item["source_relative_path"] for work in works for item in work["assets"]], expected)

    def test_repeated_member_gets_an_alias_without_changing_filename_copy(self):
        member = "图文/封面#活动.png"
        with self.assertWarns(UserWarning):
            zipped = archive([(member, PNG), (member, PNG)])
        preview = self.media.preview_import([("稿件.zip", zipped)], grouping="file")
        original, renamed = preview["files"]
        self.assertEqual(original["source_relative_path"], member)
        self.assertEqual(renamed["source_relative_path"], "图文/封面#活动（2）.png")
        self.assertEqual(renamed["original_archive_member"], member)
        self.assertEqual(preview["groups"][1]["original_name"], "封面#活动（2）.png")
        self.assertEqual([group["tags"] for group in preview["groups"]], [["活动"], ["活动"]])
        works = self.media.commit_import(preview["id"])
        self.assertEqual(works[1]["assets"][0]["original_archive_member"], member)

    def test_upload_without_origin_stays_separate_from_saved_source_folder(self):
        preview = self.media.preview_import([("周报/封面.png", PNG), ("周报/内页.png", PNG)], grouping="file",
                                            origins=["D:/甲/周报/封面.png", ""],
                                            resolve_folders=plan_import_roots)
        paths = {group["original_name"]: group["category_path"] for group in preview["groups"]}
        self.assertEqual(paths, {"封面.png": ["周报"], "内页.png": ["周报（2）"]})

    def test_internal_folder_case_uses_one_classification_without_changing_sources(self):
        zipped = archive([("Folder/one.png", PNG), ("folder/two.png", PNG)])
        preview = self.media.preview_import([("包.zip", zipped)], grouping="file")
        self.assertEqual([group["category_path"] for group in preview["groups"]], [["包", "Folder"], ["包", "Folder"]])
        self.assertEqual([item["source_path"] for item in preview["files"]], ["Folder/one.png", "folder/two.png"])

    def test_corrupt_avif_is_reported_without_losing_good_images(self):
        def box(kind, data):
            return struct.pack(">I", len(data) + 8) + kind + data
        avif = box(b"ftyp", b"avif\x00\x00\x00\x00avif") + box(b"meta", b"")
        preview = self.media.preview_import([("one.png", PNG), ("empty.avif", avif)], grouping="file")
        self.assertEqual(len(preview["files"]), 1)
        self.assertEqual(preview["issues"][0]["code"], "invalid_media")
        self.assertIn("AVIF", preview["issues"][0]["message"])

    def test_unavailable_avif_decoder_only_blocks_its_own_file(self):
        from PIL import Image
        with Image.new("RGB", (2, 3)) as sample, io.BytesIO() as stream:
            sample.save(stream, format="AVIF")
            with patch.dict("sys.modules", {"PIL": None}):
                preview = self.media.preview_import([("未解码.avif", stream.getvalue()), ("可用.png", PNG)])
        self.assertEqual([file["name"] for file in preview["files"]], ["可用.png"])
        self.assertEqual(preview["issues"][0]["code"], "unsupported_file")
        self.assertIn("解码组件", preview["issues"][0]["message"])

    def test_static_avif_has_one_png_for_preview_posting_and_receipt(self):
        from PIL import Image
        with Image.new("RGBA", (31, 17), (34, 91, 21, 180)) as image, io.BytesIO() as stream:
            image.putpixel((1, 2), (0, 12, 10, 0))
            image.save(stream, format="AVIF")
            encoded = stream.getvalue()
        name = "攻略#话题.jpg"
        preview = self.media.preview_import([("资料/分组.zip", archive([("图文/" + name, encoded)]))])
        file, = preview["files"]
        converted, mime = self.media.read_preview_file(preview["id"], file["id"])
        with Image.open(io.BytesIO(converted)) as decoded, Image.open(io.BytesIO(encoded)) as original:
            self.assertEqual((decoded.format, decoded.size, decoded.mode), ("PNG", (31, 17), "RGBA"))
            self.assertEqual(decoded.tobytes(), original.tobytes())
        self.assertEqual((mime, file["source_format"], file["detected_format"]), ("image/png", "avif", "png"))
        draft, = self.media.commit_import(preview["id"])
        asset, = draft["assets"]
        self.assertEqual((draft["category_path"], draft["body"], draft["tags"]), (["资料", "分组", "图文"], "攻略", ["话题"]))
        self.assertEqual((asset["original_name"], asset["source_path"]), (name, "图文/" + name))
        self.assertEqual((asset["source_format"], asset["format_warnings"]), ("avif", file["format_warnings"]))
        self.assertEqual((self.media.directory / asset["file"]).read_bytes(), converted)
        receipt = {"id": "receipt", "account_id": "acc", "submitted_at": "2026-11-20", "snapshot": {**draft, "title": "攻略"}}
        with zipfile.ZipFile(io.BytesIO(self.media.export_receipts({"accounts": [], "receipts": [receipt]}))) as result:
            self.assertEqual(result.read("001/media/01.png"), converted)
            self.assertEqual(json.loads(result.read("记录.json"))[0]["snapshot"]["assets"][0]["original_name"], name)
        direct = self.media.save(name, encoded)
        self.assertEqual((direct["source_format"], direct["name"]), ("avif", name))
        self.assertEqual((self.media.directory / direct["file"]).read_bytes(), converted)

    def test_avif_orientation_is_in_the_png_pixels_and_animation_is_reported(self):
        from PIL import Image, ImageOps
        with Image.new("RGB", (29, 13), "red") as first, Image.new("RGB", (29, 13), "blue") as second:
            exif = Image.Exif()
            exif[274] = 6
            with io.BytesIO() as still, io.BytesIO() as motion:
                first.save(still, format="AVIF", exif=exif)
                first.save(motion, format="AVIF", save_all=True, append_images=[second], duration=100)
                encoded = still.getvalue()
                preview = self.media.preview_import([("横图.avif", encoded), ("动图.avif", motion.getvalue())])
        self.assertEqual([issue["code"] for issue in preview["issues"]], ["unsupported_file"])
        self.assertIn("多帧", preview["issues"][0]["message"])
        file, = preview["files"]
        data, _ = self.media.read_preview_file(preview["id"], file["id"])
        with Image.open(io.BytesIO(encoded)) as original, Image.open(io.BytesIO(data)) as png:
            self.assertEqual((png.size, (file["width"], file["height"])), ((13, 29), (13, 29)))
            self.assertEqual(png.tobytes(), ImageOps.exif_transpose(original).tobytes())
            self.assertNotIn(274, png.getexif())

    def test_content_dispatches_mislabeled_media_and_zip_and_excludes_office_assets(self):
        package = archive([("图.png", PNG)])
        workbook = archive([("[Content_Types].xml", b"<Types/>"), ("xl/workbook.xml", b"<workbook/>"), ("xl/media/logo.png", PNG)])
        preview = self.media.preview_import([("照片#花.zip", PNG), ("图组.jpg", package), ("无扩展名", package),
                                             ("表格.xlsx", workbook)], grouping="file")
        self.assertEqual([g["category_path"] for g in preview["groups"]], [[], ["图组"], ["无扩展名"]])
        self.assertEqual((preview["groups"][0]["body"], preview["groups"][0]["tags"]), ("照片", ["花"]))
        self.assertEqual(preview["files"][0]["original_name"], "照片#花.zip")
        self.assertEqual([(i["source_path"], i["code"]) for i in preview["issues"]], [("表格.xlsx", "unsupported_file")])

    def test_crc_correct_png_with_invalid_pixel_stream_is_not_a_healthy_image(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
        invalid = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
                   + chunk(b"IDAT", b"invalid pixel stream") + chunk(b"IEND", b""))
        preview = self.media.preview_import([("bad.png", invalid)], grouping="file")
        self.assertEqual(preview["files"], [])
        self.assertEqual(preview["issues"][0]["code"], "invalid_media")

    def test_bad_items_are_reported_and_healthy_media_can_commit(self):
        zipped = archive([("健康.jpg", PNG), ("坏图.jpg", b"bad"), ("不支持.avi", b"RIFFAVI ")])
        preview = self.media.preview_import([("一包.zip", zipped), ("坏包.zip", b"not zip")], grouping="file")
        self.assertEqual(len(preview["files"]), 1)
        self.assertEqual({item["code"] for item in preview["issues"]}, {"invalid_media", "unsupported_file", "archive_unreadable"})
        self.assertEqual(len(self.media.commit_import(preview["id"])), 1)

    def test_no_valid_items_returns_reviewable_issues_and_cannot_commit(self):
        preview = self.media.preview_import([("空包.zip", archive([])), ("坏图.png", b"not image")], grouping="file")
        self.assertEqual(preview["files"], [])
        self.assertEqual(preview["groups"], [])
        self.assertEqual(len(preview["issues"]), 2)
        self.assertEqual(self.media.get_preview(preview["id"])["issues"], preview["issues"])
        with self.assertRaises(ValueError):
            self.media.commit_import(preview["id"])
        self.media.discard_import(preview["id"])

    def test_chinese_legacy_zip_filename_is_recovered_before_parsing(self):
        preview = self.media.preview_import([("中文包.zip", legacy_archive("目录/中文文案#话题.png", PNG))], grouping="file")
        self.assertEqual(preview["files"][0]["source_path"], "目录/中文文案#话题.png")
        self.assertEqual(preview["groups"][0]["body"], "中文文案")
        self.assertEqual(preview["groups"][0]["tags"], ["话题"])
        self.assertEqual(preview["groups"][0]["category_path"], ["中文包", "目录"])

    def test_unicode_path_extra_is_used_and_unsafe_decoded_path_is_rejected(self):
        original = "目录/旧名.png"
        def extra(path):
            data = bytes([1]) + struct.pack("<I", zlib.crc32(original.encode("gb18030")) & 0xffffffff) + path.encode("utf-8")
            return struct.pack("<HH", 0x7075, len(data)) + data
        preview = self.media.preview_import([("中文包.zip", legacy_archive(original, PNG, extra("目录/新名字.png")))])
        self.assertEqual(preview["files"][0]["name"], "新名字.png")
        with self.assertRaises(ValueError):
            self.media.preview_import([("不安全.zip", legacy_archive(original, PNG, extra("../越界.png")))])

    def test_utf8_zip_original_name_with_nul_cannot_be_hidden_by_zipfile_truncation(self):
        body = bytearray(legacy_archive("safe.png\x00../bad.png", PNG))
        struct.pack_into("<H", body, 6, 0x800)
        struct.pack_into("<H", body, body.index(b"PK\x01\x02") + 8, 0x800)
        with self.assertRaises(ValueError):
            self.media.preview_import([("invalid.zip", bytes(body))])

    def test_mixed_images_and_video_keep_separate_works_in_same_classification(self):
        video = (self.root / "tests/fixtures/native-preview.mp4").read_bytes()
        preview = self.media.preview_import([("混合.zip", archive([("目录/图.jpg", PNG), ("目录/视频.mp4", video)]))], grouping="folder")
        self.assertEqual({group["kind"] for group in preview["groups"]}, {"image", "video"})
        self.assertTrue(all(group["category_path"] == ["混合", "目录"] for group in preview["groups"]))
        self.assertEqual(preview["issues"], [])
        self.assertEqual(len(self.media.commit_import(preview["id"])), 2)

    def test_video_metadata_comes_from_decoded_content_even_when_named_jpeg(self):
        video = (self.root / "tests/fixtures/native-preview.mp4").read_bytes()
        details = validate_media("误命名.jpg", video)
        self.assertEqual(details["kind"], "video")
        self.assertEqual(details["detected_extension"], ".mp4")
        self.assertEqual((details["width"], details["height"]), (320, 180))
        self.assertEqual(details["codec"], "h264")
        self.assertEqual(details["duration_seconds"], 1)
        self.assertEqual(details["validation"], "decoded_first_frame")

    def test_quicktime_and_m4v_brands_select_actual_video_container(self):
        original = (self.root / "tests/fixtures/native-preview.mp4").read_bytes()
        offset = original.index(b"ftyp") + 4
        for brand, extension in [(b"qt  ", ".mov"), (b"M4V ", ".m4v")]:
            video = original[:offset] + brand + original[offset + 4:]
            details = validate_media("wrong.png", video)
            self.assertEqual(details["detected_extension"], extension)
            self.assertEqual(details["kind"], "video")
            self.assertEqual(details["validation"], "decoded_first_frame")
            self.assertEqual((details["width"], details["height"]), (320, 180))

    def test_real_webm_video_decodes_and_reports_codec_and_dimensions(self):
        import av
        original = (self.root / "tests/fixtures/native-preview.mp4").read_bytes()
        output = io.BytesIO()
        with av.open(io.BytesIO(original), format="mov") as source:
            frame = next(source.decode(video=0))
            frame.pts = 0
            with av.open(output, mode="w", format="webm") as container:
                stream = container.add_stream("libvpx", rate=10)
                stream.width, stream.height, stream.pix_fmt = frame.width, frame.height, "yuv420p"
                stream.options = {"deadline": "realtime", "cpu-used": "8", "threads": "1"}
                for packet in stream.encode(frame):
                    container.mux(packet)
                for packet in stream.encode(None):
                    container.mux(packet)
        details = validate_media("wrong.jpg", output.getvalue())
        self.assertEqual(details["detected_extension"], ".webm")
        self.assertEqual(details["codec"], "vp8")
        self.assertEqual((details["width"], details["height"]), (320, 180))
        self.assertEqual(details["validation"], "decoded_first_frame")

    def test_empty_movie_boxes_do_not_create_a_healthy_video(self):
        def box(kind, data):
            return struct.pack(">I", len(data) + 8) + kind + data
        empty = box(b"ftyp", b"isom\x00\x00\x00\x00isom") + box(b"moov", b"") + box(b"mdat", b"empty")
        preview = self.media.preview_import([("empty.mp4", empty), ("healthy.png", PNG)], grouping="file")
        self.assertEqual(len(preview["files"]), 1)
        self.assertEqual(preview["files"][0]["kind"], "image")
        self.assertEqual(preview["issues"][0]["code"], "invalid_media")

    def test_audio_only_mp4_is_not_classified_as_a_video(self):
        import av
        output = io.BytesIO()
        with av.open(output, mode="w", format="mp4") as container:
            stream = container.add_stream("aac", rate=8000)
            stream.layout = "mono"
            frame = av.AudioFrame(format="fltp", layout="mono", samples=1024)
            frame.sample_rate = 8000
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            for packet in stream.encode(frame):
                container.mux(packet)
            for packet in stream.encode(None):
                container.mux(packet)
        preview = self.media.preview_import([("sound.mp4", output.getvalue())], grouping="file")
        self.assertEqual(preview["files"], [])
        self.assertIn("没有可发布的视频", preview["issues"][0]["message"])

    def test_video_probe_denies_external_io_and_limits_protocols(self):
        import av
        video = (self.root / "tests/fixtures/native-preview.mp4").read_bytes()
        original = av.open
        calls = []
        def guarded(file, **kwargs):
            calls.append(kwargs)
            with self.assertRaises(OSError):
                kwargs["io_open"]("https://example.invalid/sidecar", 0, {})
            return original(file, **kwargs)
        with patch("av.open", side_effect=guarded):
            validate_media("clip.mp4", video)
        self.assertEqual(calls[0]["format"], "mov")
        self.assertEqual(calls[0]["options"]["protocol_whitelist"], "pipe")
        self.assertEqual(calls[0]["options"]["enable_drefs"], "0")
        self.assertEqual(calls[0]["timeout"], (3, 3))

    def test_video_probe_timeout_is_a_reviewable_file_issue(self):
        video = (self.root / "tests/fixtures/native-preview.mp4").read_bytes()
        with patch("workbench.media.time", wraps=time) as clock:
            clock.monotonic.side_effect = [0, 6]
            preview = self.media.preview_import([("clip.mp4", video)], grouping="file")
        self.assertEqual(preview["files"], [])
        self.assertIn("超时", preview["issues"][0]["message"])


if __name__ == "__main__":
    unittest.main()
