import io
import json
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4
from unittest.mock import patch

from server import WorkbenchServer


def png(red):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, red, 0, 0]))) + chunk(b"IEND", b""))


class ImportHTTPTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "output" / "tests"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=root)
        self.directory = Path(self.temporary.name)
        self.start()

    def start(self):
        self.server = WorkbenchServer(("127.0.0.1", 0), self.directory)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def tearDown(self):
        self.stop()
        self.temporary.cleanup()

    def post(self, path, data, content_type="application/json"):
        body = json.dumps(data).encode() if isinstance(data, dict) else data
        request = urllib.request.Request(self.base + path, body, {"Content-Type": content_type, "X-Workspace-Token": self.server.workspace_token}, method="POST")
        with urllib.request.urlopen(request) as response:
            return json.load(response)

    def upload(self, path, name, body, *, origin=""):
        boundary = "test-import-boundary"
        source_header = f"X-Source-Path: {quote(origin, safe='')}\r\n" if origin else ""
        payload = (f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
                   f'{source_header}Content-Type: application/octet-stream\r\n\r\n'.encode()
                   + body + f'\r\n--{boundary}--\r\n'.encode())
        return self.post(path, payload, f"multipart/form-data; boundary={boundary}")

    def organize(self, operation, **fields):
        return self.post("/api/v2/library/organize", {
            "operation": operation, "expected_revision": self.server.store.state()["library"]["revision"],
            "idempotency_key": uuid4().hex, **fields,
        })

    def commit(self, preview, **fields):
        return self.post(f'/api/v2/imports/{preview["id"]}/commit', {
            "groups": preview["groups"], "categories": [group["category_path"] for group in preview["groups"]],
            **fields,
        })

    def test_import_places_loose_files_folders_and_archives_relative_to_selection(self):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("images/one.png", png(3))
        cases = [
            ("loose.png", "D:/Users/editor/weekly/loose.png", png(1), ["weekly"], ""),
            ("selection/followup/cover.png", "D:/Users/editor/selection/followup/cover.png", png(2),
             ["selection", "followup"], ""),
            ("bundle.zip", "D:/Users/editor/weekly/bundle.zip", output.getvalue(), ["bundle", "images"], "/images/one.png"),
            ("selection/nested/bundle.zip", "D:/Users/editor/selection/nested/bundle.zip", output.getvalue(),
             ["selection", "nested", "bundle", "images"], "/images/one.png"),
            ("drive-root.png", "X:/drive-root.png", png(4), [], ""),
        ]
        committed = []
        for name, origin, body, expected, member in cases:
            with self.subTest(name=name):
                preview = self.upload("/api/v2/imports", name, body, origin=origin)
                group, = preview["groups"]
                self.assertEqual(group["category_path"], expected)
                self.assertEqual(preview["files"][0]["local_source_path"], origin + member)
                result = self.post(f'/api/v2/imports/{preview["id"]}/commit', {"groups": [group]})
                committed.append((result["ids"][0], expected, origin + member))
        self.stop()
        self.start()
        works = {work["id"]: work for work in self.server.store.state()["drafts"]}
        for work_id, expected, origin in committed:
            self.assertEqual(works[work_id]["category_path"], expected)
            self.assertEqual(works[work_id]["assets"][0]["local_source_path"], origin)

    def test_new_imported_siblings_keep_preview_number_order_without_rearranging_existing_folders(self):
        names = [f"素材/目录{folder}/图{image}.png" for folder, image in ((10, 10), (2, 10), (2, 2), (10, 2))]
        preview = self.server.media.preview_import(
            [(name, png(1)) for name in names], grouping="file", origins=["D:/验收/" + name for name in names],
            resolve_folders=self.server.store.preview_import_roots,
        )
        self.assertEqual([(item["category_path"][-1], item["original_name"]) for item in preview["groups"]],
                         [("目录2", "图2.png"), ("目录2", "图10.png"), ("目录10", "图2.png"), ("目录10", "图10.png")])
        selected = []
        for first, second in zip(preview["groups"][::2], preview["groups"][1::2]):
            selected.append({**first, "file_ids": first["file_ids"] + second["file_ids"]})
        result = self.post(f'/api/v2/imports/{preview["id"]}/commit', {"groups": selected})
        self.assertEqual(result["created"], 2)

        def saved_siblings():
            request = urllib.request.Request(self.base + "/api/v2/library-folders",
                                             headers={"X-Workspace-Token": self.server.workspace_token})
            with urllib.request.urlopen(request) as response:
                folders = json.load(response)["items"]
            root = next(item["id"] for item in folders if item["name"] == "素材" and item["parent_id"] is None)
            siblings = sorted((item for item in folders if item["parent_id"] == root), key=lambda item: item["position"])
            return root, {item["name"]: item["id"] for item in siblings}

        root, siblings = saved_siblings()
        self.assertEqual(list(siblings), ["目录2", "目录10"])
        works = {work["category_path"][-1]: work for work in self.server.store.state()["drafts"]}
        for name, folder_id in siblings.items():
            self.assertEqual(works[name]["folder_id"], folder_id)
            self.assertEqual([asset["local_source_path"] for asset in works[name]["assets"]],
                             [f"D:/验收/素材/{name}/图2.png", f"D:/验收/素材/{name}/图10.png"])

        self.organize("move_folders", ids=[siblings["目录10"]], parent_id=root, before_id=siblings["目录2"])
        followup = self.upload("/api/v2/imports", "素材/目录3/新素材.png", png(1), origin="D:/验收/素材/目录3/新素材.png")
        self.assertEqual(self.commit(followup)["created"], 1)
        _, after = saved_siblings()
        self.assertIn("目录3", after)
        self.assertEqual([name for name in after if name in siblings], ["目录10", "目录2"])
        self.assertEqual({name: after[name] for name in siblings}, siblings)

    def test_same_named_sources_stay_distinct_if_previews_commit_together(self):
        manual = self.organize("create_folder", name="guides")["id"]
        origins = ["C:/art/guides/cover.png", "D:/news/guides/cover.png"]
        previews = [self.upload("/api/v2/imports", "guides/cover.png", png(4), origin=origin) for origin in origins]
        self.assertEqual([preview["groups"][0]["category_path"] for preview in previews],
                         [["guides（2）"], ["guides（2）"]])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.commit, previews))
        state = self.server.store.state()
        works = {work["id"]: work for work in state["drafts"]}
        saved = [works[result["ids"][0]] for result in results]
        self.assertEqual({tuple(work["category_path"]) for work in saved}, {("guides（2）",), ("guides（3）",)})
        self.assertEqual([work["assets"][0]["local_source_path"] for work in saved], origins)
        self.assertEqual({folder["name"]: folder["id"] for folder in state["library"]["folders"]}["guides"], manual)
        for origin, work in zip(origins, saved):
            sibling = origin.replace("cover.png", "next.png")
            retry = self.upload("/api/v2/imports", "guides/next.png", png(5), origin=sibling)
            self.assertEqual(retry["groups"][0]["category_path"], work["category_path"])

    def test_repeated_zip_member_paths_get_ordered_aliases_and_independent_replacements(self):
        origin = "D:/验收/重复路径.zip"
        members = (("图文/封面.png", 1), ("图文/./封面.png", 2), ("图文/封面（2）.png", 3),
                   ("图文\\封面.png", 4), ("另一目录/封面.png", 5))
        expected = {"图文/封面.png": 1, "图文/封面（2）.png": 3, "图文/封面（3）.png": 2,
                    "图文/封面（4）.png": 4, "另一目录/封面.png": 5}

        def upload_zip(offset):
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w") as archive:
                for member, color in members:
                    entry = zipfile.ZipInfo(member)
                    # Keep the backslash spelling in the test archive on Windows too.
                    entry.filename = member
                    archive.writestr(entry, png(color + offset))
            return self.upload("/api/v2/imports", "重复路径.zip", output.getvalue(), origin=origin)

        def saved_assets():
            return {work["assets"][0]["archive_member"]: (work["id"], work["assets"][0])
                    for work in self.server.store.state()["drafts"]}

        first = upload_zip(0)
        self.assertEqual([file["source_relative_path"] for file in first["files"] if file["source_path"].startswith("图文/")],
                         list(expected)[:-1])
        self.assertEqual([(group["original_name"], group["body"]) for group in first["groups"]
                          if group["original_name"] in ("封面（3）.png", "封面（4）.png")],
                         [("封面（3）.png", "封面"), ("封面（4）.png", "封面")])
        self.assertEqual(self.commit(first)["created"], len(expected))
        originals = saved_assets()
        self.assertEqual(set(originals), set(expected))
        self.assertEqual(len({asset["source_reference"] for _, asset in originals.values()}), len(expected))
        for member, color in expected.items():
            _, asset = originals[member]
            self.assertEqual(asset["local_source_path"], f"{origin}/{member}")
            self.assertEqual((self.server.media.directory / asset["file"]).read_bytes(), png(color))
        self.assertEqual([originals[path][1].get("original_archive_member") for path in list(expected)[1:4]],
                         [None, "图文/封面.png", "图文/封面.png"])

        reimport = upload_zip(10)
        with self.assertRaises(urllib.error.HTTPError) as overwrite:
            self.commit(reimport)
        self.assertEqual(overwrite.exception.code, 409)
        conflicts = json.load(overwrite.exception)["details"]["conflicts"]
        self.assertEqual({item["source"]: item["id"] for item in conflicts.values()},
                         {f"{origin}/{member}": work_id for member, (work_id, _) in originals.items()})
        target = "图文/封面（3）.png"
        choices = {key: {"id": item["id"], "revision": item["revision"],
                         "action": "media" if item["source"] == f"{origin}/{target}" else "skip"}
                   for key, item in conflicts.items()}
        result = self.commit(reimport, choices=choices)
        self.assertEqual((result["created"], result["replaced"], result["skipped"], result["ids"]), (0, 1, 4, [originals[target][0]]))
        after = saved_assets()
        self.assertEqual({member: item for member, item in after.items() if member != target},
                         {member: item for member, item in originals.items() if member != target})
        self.assertEqual(after[target][0], originals[target][0])
        self.assertEqual((self.server.media.directory / after[target][1]["file"]).read_bytes(), png(expected[target] + 10))

    def test_nested_archive_and_same_named_loose_folder_keep_distinct_destinations(self):
        def bundle(member, color):
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w") as archive:
                archive.writestr(member, png(color))
            return output.getvalue()

        for first in ("folder", "archive", "together"):
            root = "选区-" + first
            loose = (f"{root}/日更/封面.png", png(1))
            packed = (f"{root}/日更.data", bundle("封面.png", 2))
            archive_origin = "D:/验收/" + packed[0]
            if first == "together":
                preview = self.server.media.preview_import([packed, loose], grouping="file",
                    origins=[archive_origin, "D:/验收/" + loose[0]], resolve_folders=self.server.store.preview_import_roots)
                self.commit(preview)
                zip_path = [root, "日更（2）"]
            else:
                for name, body in ((packed, loose) if first == "archive" else (loose, packed)):
                    self.commit(self.upload("/api/v2/imports", name, body, origin="D:/验收/" + name))
                zip_path = [root, "日更" if first == "archive" else "日更（2）"]
            for name in (packed[0], "日更.data"):
                preview = self.upload("/api/v2/imports", name, bundle("续篇.png", 3), origin=archive_origin)
                self.assertEqual(preview["groups"][0]["category_path"], zip_path)
                self.post(f'/api/v2/imports/{preview["id"]}/discard', {})
            works = [item for item in self.server.store.state()["drafts"] if item["category_path"][0] == root]
            self.assertEqual({tuple(item["category_path"]) for item in works}, {(root, "日更"), (root, "日更（2）")})

    def test_moved_import_binds_excluded_target_and_keeps_original_file_provenance(self):
        original = "D:/验收/来源/原稿.png"
        target_source = "E:/验收/目标/不导入.png"
        preview = self.server.media.preview_import(
            [("来源/原稿.png", png(1)), ("目标/不导入.png", png(2))],
            grouping="file", origins=[original, target_source], resolve_folders=self.server.store.preview_import_roots,
        )
        selected = next(group for group in preview["groups"] if group["original_name"] == "原稿.png")
        target = next(group for group in preview["groups"] if group["original_name"] == "不导入.png")
        self.assertEqual(target["category_path"], ["目标"])
        manual = self.organize("create_folder", name="目标")["id"]
        result = self.post(f'/api/v2/imports/{preview["id"]}/commit', {
            "groups": [{**selected, "category_path": target["category_path"]}],
        })
        work = self.server.store.state()["drafts"][0]
        self.assertEqual((result["created"], work["id"], work["category_path"]), (1, result["ids"][0], ["目标（2）"]))
        self.assertNotEqual(work["folder_id"], manual)
        self.assertEqual([asset["local_source_path"] for asset in work["assets"]], [original])

        followup = self.upload("/api/v2/imports", "后续.png", png(3), origin="E:/验收/目标/后续.png")
        self.assertEqual(followup["groups"][0]["category_path"], work["category_path"])
        retry = self.upload("/api/v2/imports", "原稿.png", png(4), origin=original)
        self.assertEqual(retry["groups"][0]["category_path"], ["来源"])
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.commit(retry)
        self.assertEqual(error.exception.code, 409)
        self.commit(retry, choices={"0": {"id": work["id"], "revision": work["revision"], "action": "media"}})
        replaced = self.server.store.state()["drafts"][0]
        self.assertEqual(replaced["category_path"], work["category_path"])
        self.assertEqual(replaced["assets"][0]["local_source_path"], original)

    def test_single_work_import_uses_stable_folder_and_idempotent_group(self):
        folder = self.organize("create_folder", name="新建目录")["id"]
        other = self.organize("create_folder", name="其他目录")["id"]
        origins = ["D:/临时素材/一.png", "D:/另一个来源/二.dat"]
        preview = self.server.media.preview_import(
            [("一.png", png(1)), ("二.dat", png(2))], grouping="file", origins=origins,
            resolve_folders=self.server.store.preview_import_roots,
        )
        path = f'/api/v2/imports/{preview["id"]}/commit'
        self.assertEqual(self.server.store.state()["drafts"], [])
        with self.assertRaises(urllib.error.HTTPError):
            self.post(path, {"groups": preview["groups"], "folder_id": folder})
        self.assertEqual(list(self.server.media.directory.iterdir()), [])
        self.organize("rename_folder", id=folder, name="预览期间已改名")
        file_ids = [item["id"] for item in reversed(preview["files"])]
        payload = {"groups": [{**preview["groups"][0], "file_ids": file_ids}], "folder_id": folder}
        saved = self.post(path, payload)
        self.assertEqual(self.post(path, payload), saved)
        with self.assertRaises(urllib.error.HTTPError) as replay:
            self.post(path, {**payload, "folder_id": other})
        self.assertEqual(replay.exception.code, 409)
        state = self.server.store.state()
        work, = state["drafts"]
        self.assertEqual((work["id"], work["folder_id"], work["category_path"]),
                         (saved["ids"][0], folder, ["预览期间已改名"]))
        self.assertEqual([asset["local_source_path"] for asset in work["assets"]],
                         [item["local_source_path"] for item in reversed(preview["files"])])
        self.assertSetEqual({entry["id"] for entry in state["library"]["folders"]}, {folder, other})

    def test_single_work_destination_does_not_move_replacement_and_can_choose_root_after_removal(self):
        original = self.organize("create_folder", name="原目录")["id"]
        target = self.organize("create_folder", name="拟定目录")["id"]
        origin = "D:/源文件/原稿.png"

        def confirm(preview, folder, **extra):
            return self.post(f'/api/v2/imports/{preview["id"]}/commit', {
                "groups": preview["groups"], "folder_id": folder, **extra,
            })

        first = self.upload("/api/v2/imports", "原稿.png", png(1), origin=origin)
        created, = confirm(first, original)["ids"]
        also = self.upload("/api/v2/imports", "原稿.png", png(2), origin=origin)
        with self.assertRaises(urllib.error.HTTPError) as conflict:
            confirm(also, target)
        self.assertEqual(conflict.exception.code, 409)
        self.assertEqual(confirm(also, target, choices={"0": {"id": created, "revision": 1, "action": "media"}})["replaced"], 1)
        self.assertEqual(self.server.store.state()["drafts"][0]["folder_id"], original)

        another = self.upload("/api/v2/imports", "另一稿.png", png(3), origin="D:/源文件/另一稿.png")
        self.organize("remove_folder", id=target)
        before = set(self.server.media.directory.iterdir())
        with self.assertRaises(urllib.error.HTTPError) as invalid:
            confirm(another, target)
        self.assertEqual(invalid.exception.code, 404)
        self.assertEqual(set(self.server.media.directory.iterdir()), before)
        unfiled, = confirm(another, None)["ids"]
        work = next(item for item in self.server.store.state()["drafts"] if item["id"] == unfiled)
        self.assertIsNone(work["folder_id"])
        self.assertEqual(work["category_path"], [])

    def test_reimport_follows_renamed_source_folder_and_respects_manual_work_move(self):
        origin = "D:/incoming/guides/cover.png"
        original_preview = self.upload("/api/v2/imports", "guides/cover.png", png(1), origin=origin)
        original_id = self.commit(original_preview)["ids"][0]
        original, = self.server.store.state()["drafts"]
        archive = self.organize("create_folder", name="archive")["id"]
        self.organize("rename_folder", id=original["folder_id"], name="reference")
        self.organize("move", node_type="folder", id=original["folder_id"], parent_id=archive)
        self.organize("move", node_type="work", id=original_id, parent_id=archive)
        self.stop()
        self.start()

        new_preview = self.upload("/api/v2/imports", "guides/nested/other.png", png(2),
                                  origin="D:/incoming/guides/nested/other.png")
        expected = ["archive", "reference", "nested"]
        self.assertEqual(new_preview["groups"][0]["category_path"], expected)
        new_id = self.commit(new_preview)["ids"][0]
        replacement = self.upload("/api/v2/imports", "cover.png", png(3), origin=origin)
        with self.assertRaises(urllib.error.HTTPError) as conflict:
            self.commit(replacement)
        self.assertEqual(conflict.exception.code, 409)
        result = self.commit(replacement, choices={"0": {"id": original_id, "revision": original["revision"],
                                                        "action": "media"}})
        state = self.server.store.state()
        works = {work["id"]: work for work in state["drafts"]}
        self.assertEqual((result["replaced"], result["ids"]), (1, [original_id]))
        self.assertEqual(works[original_id]["category_path"], ["archive"])
        self.assertEqual(works[original_id]["assets"][0]["local_source_path"], origin)
        self.assertEqual(works[new_id]["category_path"], expected)
        self.assertEqual({folder["name"] for folder in state["library"]["folders"]}, {"archive", "reference", "nested"})

    def test_commit_retry_after_response_loss_and_restart_does_not_duplicate_work(self):
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr("post/10.png", png(10))
            archive.writestr("post/2.png", png(2))
        preview = self.upload("/api/v2/imports", "materials.zip", output.getvalue())
        files = preview["files"]
        request = urllib.request.Request(self.base + files[0]["preview_url"],
                                         headers={"X-Workspace-Token": self.server.workspace_token})
        with urllib.request.urlopen(request) as response:
            self.assertEqual(response.read(), png(2))
        groups = [{"title": "确认作品", "kind": "image", "file_ids": [item["id"] for item in reversed(files)]}]
        path = f'/api/v2/imports/{preview["id"]}/commit'
        first = self.post(path, {"groups": groups})
        self.assertEqual(self.post(path, {"groups": groups}), first)
        self.assertEqual(len(self.server.store.state()["drafts"]), 1)
        self.assertEqual(len(list(self.server.media.directory.iterdir())), 2)
        self.assertFalse((self.server.media.staging / preview["id"]).exists())
        self.stop()
        self.start()
        self.assertEqual(self.post(path, {"groups": groups}), first)
        self.assertEqual(len(self.server.store.state()["drafts"]), 1)
        changed = [{**groups[0], "title": "另一个标题"}]
        with self.assertRaises(urllib.error.HTTPError) as conflict:
            self.post(path, {"groups": changed})
        self.assertEqual(conflict.exception.code, 409)
        saved = self.server.store.state()["drafts"][0]
        self.assertEqual(saved["title"], "确认作品")
        self.assertEqual([asset["name"] for asset in saved["assets"]], ["10.png", "2.png"])

    def test_csv_mapping_http_returns_literal_rows_without_saving_works(self):
        rows = self.upload("/api/v2/title-mappings", "mapping.csv", "素材路径,标题,标签\n@brand/1.png,- 日常,#生活 #设计\n".encode())
        self.assertEqual(rows["rows"], [{"source": "@brand/1.png", "title": "- 日常", "tags": ["生活", "设计"], "row_number": 2}])
        self.assertEqual(self.server.store.state()["drafts"], [])

    def test_missing_export_requires_boolean_acceptance(self):
        account_id = self.server.store.add_account({"name": "测试账号"})
        contents = self.server.media.import_files([("one.png", png(2))])
        contents[0]["account_id"] = account_id
        work_id = self.server.store.add_drafts(contents)[0]
        task_id = self.server.store.queue(work_id)
        receipt = self.server.store.save_receipt({"task_id": task_id, "url": "https://www.douyin.com/video/123", "published_at": "2026-11-06T11:00:00+08:00", "status": "reviewing"})
        (self.server.media.directory / contents[0]["assets"][0]["file"]).unlink()
        selection = {"receipt_ids": [receipt["id"]]}
        self.assertEqual(len(self.post("/api/v2/exports/preview", selection)["missing"]), 1)
        for value, expected_status in [("false", 422), (False, 409)]:
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                self.post("/api/v2/exports", {**selection, "allow_missing": value})
            self.assertEqual(rejected.exception.code, expected_status)
        request = urllib.request.Request(self.base + "/api/v2/exports", json.dumps({**selection, "allow_missing": True}).encode(), {"Content-Type": "application/json", "X-Workspace-Token": self.server.workspace_token}, method="POST")
        with urllib.request.urlopen(request) as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                self.assertIn("证据缺项.json", archive.namelist())
                self.assertIn("审核中", archive.read("发布回执.html").decode())

    def test_export_selection_preserves_explicit_empty_and_invalid_values(self):
        account_id = self.server.store.add_account({"name": "生成导出账号"})
        contents = self.server.media.import_files([("one.png", png(2)), ("two.png", png(4))], grouping="file")
        receipts = []
        for content in contents:
            content["account_id"] = account_id
            work_id = self.server.store.add_drafts([content])[0]
            task_id = self.server.store.queue(work_id)
            receipts.append(self.server.store.save_receipt({
                "task_id": task_id, "status": "submitted", "published_at": "2026-11-14T02:00:00+08:00",
            }))

        for path in ("/api/v2/exports/preview", "/api/v2/exports"):
            for selection in ([], "", False, 0, {}, [None], ["missing-receipt"]):
                with self.subTest(path=path, selection=selection):
                    with self.assertRaises(urllib.error.HTTPError) as rejected:
                        self.post(path, {"receipt_ids": selection, "allow_missing": True})
                    self.assertEqual(rejected.exception.code, 400)

        for data in ({}, {"receipt_ids": None}):
            preview = self.post("/api/v2/exports/preview", data)
            self.assertEqual(set(preview["receipt_ids"]), {receipt["id"] for receipt in receipts})

        selected = [receipts[1]["id"]]
        preview = self.post("/api/v2/exports/preview", {"receipt_ids": selected})
        self.assertEqual(preview["receipt_ids"], selected)
        request = urllib.request.Request(
            self.base + "/api/v2/exports", json.dumps({"receipt_ids": selected}).encode(),
            {"Content-Type": "application/json", "X-Workspace-Token": self.server.workspace_token}, method="POST")
        with urllib.request.urlopen(request) as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                self.assertEqual([receipt["id"] for receipt in json.loads(archive.read("记录.json"))], selected)

    def test_local_path_import_supports_video_beyond_legacy_upload_limits(self):
        source = self.directory / "local-source" / "导入目录" / "大视频.mp4"
        source.parent.mkdir(parents=True)
        source.write_bytes((Path(__file__).resolve().parent / "fixtures" / "native-preview.mp4").read_bytes())
        with patch("workbench.media.MAX_UPLOAD", 32), patch("workbench.media.MAX_STAGING", 32):
            preview = self.post("/api/v2/imports/local", {"files": [
                {"name": "导入目录/大视频.mp4", "path": str(source)}]})
            self.assertEqual(preview["groups"][0]["kind"], "video")
            self.assertEqual(preview["files"][0]["local_source_path"], str(source).replace("\\", "/"))
            result = self.post(f'/api/v2/imports/{preview["id"]}/commit', {"groups": preview["groups"]})
        self.assertEqual(result["created"], 1)
        work = next(work for work in self.server.store.state()["drafts"] if work["id"] == result["ids"][0])
        self.assertEqual(work["kind"], "video")


if __name__ == "__main__":
    unittest.main()
