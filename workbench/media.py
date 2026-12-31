import csv
import hashlib
import html
import io
import json
import math
import os
import re
import shutil
import stat
import struct
import threading
import tempfile
import time
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from workbench.content_text import asset_source_reference, normalize_tags, parse_filename, snapshot_titles, work_title
from workbench.publication import DEFAULT_MUSIC_CATEGORY, current_music_settings, music_category
from workbench.organization import (ImportFolderPlacement, ImportRoot, natural_path_key, normalize_category_path,
                                    plan_import_roots, reserve_import_name)
from workbench.tabular import read_title_mapping
from workbench.runtime import DataDirectoryError, _write_json
from workbench.process_owner import owns_process, process_started_us
from workbench.workspace import checked_path


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm"}
MEDIA_MIME_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                    ".webp": "image/webp", ".gif": "image/gif", ".avif": "image/avif",
                    ".mp4": "video/mp4", ".mov": "video/quicktime", ".m4v": "video/x-m4v", ".webm": "video/webm"}
MAX_UPLOAD = 250 * 1024 * 1024
MAX_FILES = 500
MAX_STAGING = 500 * 1024 * 1024
PREVIEW_TTL = 24 * 60 * 60


class UnsupportedMediaFormat(ValueError):
    pass


def safe_member_name(name):
    if not isinstance(name, str) or not name or len(name) > 1024:
        raise ValueError("素材文件名无效或过长")
    name = name.replace("\\", "/")
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or ":" in name or "\x00" in name:
        raise ValueError("压缩包包含无效路径，请重新整理素材")
    return path


def upload_reference(name, origin):
    path = PurePosixPath(name)
    if origin and len(path.parts) == 1:
        folder = PurePosixPath(origin).parent.name
        if folder and ":" not in folder:
            return PurePosixPath(folder, path)
    return path


def _source_id(kind, path):
    return hashlib.sha256((kind + ":" + str(path).casefold()).encode()).hexdigest()


def _import_source_root(path, origin, is_archive, parent):
    if not origin:
        return None
    absolute = PurePosixPath(origin)
    if len(path.parts) > 1:
        # The upload's relative name must actually describe the source suffix.
        # A manually assigned category string cannot claim an unrelated root.
        suffix = absolute.parts[-len(path.parts):]
        if len(absolute.parts) <= len(path.parts) or str(PurePosixPath(*suffix)).casefold() != str(path).casefold():
            return None
        physical, name, kind = PurePosixPath(*absolute.parts[:1 - len(path.parts)]), parent[0], "folder"
    elif is_archive:
        physical, name, kind = absolute, path.stem, "archive"
    elif parent:
        physical, name, kind = absolute.parent, parent[0], "folder"
    else:
        return None
    if not name.strip():
        return None
    return _source_id(kind, physical), ImportRoot(name.strip())


def _ftyp_brands(data):
    if len(data) < 8:
        return []
    return list(dict.fromkeys([data[:4]] + [data[index:index + 4] for index in range(8, len(data) - 3, 4)]))


def _detected_extension(name, body):
    extension = PurePosixPath(name).suffix.lower()
    if body.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return ".zip"
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if body.startswith(b"\xff\xd8"):
        return extension if extension in {".jpg", ".jpeg"} else ".jpg"
    if body[:6] in {b"GIF87a", b"GIF89a"}:
        return ".gif"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return ".webp"
    if body.startswith(b"\x1aE\xdf\xa3"):
        if b"matroska" in body[:4096]:
            return ".mkv"
        return ".webm"
    if len(body) >= 12 and body[4:8] in {b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"}:
        offset = 0
        while offset + 8 <= len(body):
            size, box = int.from_bytes(body[offset:offset + 4], "big"), body[offset + 4:offset + 8]
            header = 8
            if size == 1:
                size, header = int.from_bytes(body[offset + 8:offset + 16], "big"), 16
            elif size == 0:
                size = len(body) - offset
            if size < header or offset + size > len(body):
                break
            if box == b"ftyp":
                brands = body[offset + header:offset + min(size, header + 64)]
                if any(brand in {b"avif", b"avis"} for brand in _ftyp_brands(brands)):
                    return ".avif"
                if any(brand in {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs"} for brand in _ftyp_brands(brands)):
                    return ".heic"
                if brands[:4] == b"qt  ":
                    return ".mov"
                if brands[:4] in {b"M4V ", b"M4VH", b"M4VP"}:
                    return ".m4v"
                return ".mp4"
            offset += size
        return ".mov"
    return extension


def _static_avif_png(body):
    try:
        from PIL import AvifImagePlugin, Image, ImageOps
    except ImportError as exc:
        raise UnsupportedMediaFormat("当前安装缺少 AVIF 解码组件，请安装完整版序作。") from exc

    if not AvifImagePlugin.SUPPORTED:
        raise UnsupportedMediaFormat("当前安装缺少 AVIF 解码组件，请安装完整版序作。")
    try:
        with Image.open(io.BytesIO(body), formats=["AVIF"]) as image:
            if image.n_frames != 1:
                raise UnsupportedMediaFormat("动态 AVIF 包含多帧，请导出为视频或选择一张静态图片。")
            width, height = image.size
            if min(width, height) < 1 or max(width, height) > 50000 or width * height * 4 > MAX_UPLOAD:
                raise ValueError("AVIF 图片尺寸过大，无法在导入容量限制内生成同尺寸 PNG。")
            color_profile = image.info.get("icc_profile")
            ImageOps.exif_transpose(image, in_place=True)
            # Orientation is now in the pixels. Keep the color profile, without
            # copying source EXIF (which can include private location data).
            image.info.clear()
            with io.BytesIO() as output:
                image.save(output, format="PNG", icc_profile=color_profile)
                if output.tell() > MAX_UPLOAD:
                    raise ValueError("转换后的 PNG 超过 250 MB，请调整素材后重新导入。")
                return output.getvalue(), image.size
    except (OSError, SyntaxError, RuntimeError, Image.DecompressionBombError) as exc:
        raise ValueError("AVIF 图片无法解码，请检查原文件是否完整。") from exc


def _decoded_image_metadata(body):
    """Decode the pixel stream with Pillow so a broken image is rejected during import review."""
    try:
        from PIL import Image
    except ImportError:
        return {}

    try:
        with Image.open(io.BytesIO(body)) as image:
            width, height = image.size
            if min(width, height) < 1 or max(width, height) > 50000 or width * height > 200000000:
                raise ValueError("图片尺寸超出可处理范围，请调整后重新导入")
            # JPEG draft decodes at a reduced scale while still verifying the pixel stream.
            image.draft("RGB", (2048, 2048))
            image.load()
            return {"width": width, "height": height, "validation": "decoded"}
    except ValueError:
        raise
    except (OSError, SyntaxError, RuntimeError, Image.DecompressionBombError) as exc:
        raise ValueError("图片无法完整解码，请检查原文件是否损坏或尺寸过大") from exc


def _decoded_video_metadata(body, extension):
    return _decoded_video_metadata_stream(io.BytesIO(body), extension)


def _decoded_video_metadata_stream(source, extension):
    def metadata(frame, stream, container, time_base):
        duration = float(stream.duration * stream.time_base) if stream.duration is not None and stream.time_base else None
        if duration is None and container.duration is not None:
            duration = float(container.duration / time_base)
        if duration is not None and (not math.isfinite(duration) or duration < 0):
            duration = None
        rate = float(stream.average_rate) if stream.average_rate else None
        if rate is not None and (not math.isfinite(rate) or rate <= 0):
            rate = None
        return {"width": frame.width, "height": frame.height, "codec": stream.codec_context.name,
                "duration_seconds": duration, "frame_rate": rate, "container_format": container.format.name,
                "validation": "decoded_first_frame"}

    return _read_video_frame(source, extension, metadata)


def video_thumbnail(source, extension, bound):
    def thumbnail(frame, *_):
        scale = min(1, bound / max(frame.width, frame.height))
        return frame.reformat(width=max(1, round(frame.width * scale)),
                              height=max(1, round(frame.height * scale)), format="rgb24").to_image()

    return _read_video_frame(source, extension, thumbnail)


def _read_video_frame(source, extension, result):
    """Read the first display frame from a single bounded local stream."""
    try:
        import av
    except ImportError:
        raise UnsupportedMediaFormat("缺少视频解码组件，请使用包含视频组件的完整安装包。") from None

    def deny_external_io(*_):
        raise OSError("素材验证只读取当前文件，不能引用其他文件或网络地址")

    options = {"protocol_whitelist": "pipe", "enable_drefs": "0", "use_absolute_path": "0",
               "probesize": "5000000", "analyzeduration": "3000000", "max_pixels": "200000000", "threads": "1"}
    demuxer = "matroska" if extension == ".webm" else "mov"
    deadline = time.monotonic() + 5
    try:
        with av.open(source, mode="r", format=demuxer, options=options,
                     timeout=(3, 3), io_open=deny_external_io) as container:
            streams = [stream for stream in container.streams.video if not (stream.disposition & stream.disposition.attached_pic)]
            if not streams:
                raise ValueError("文件中没有可发布的视频画面流，请检查是否为音频或封面文件。")
            stream = streams[0]
            width, height = stream.codec_context.width, stream.codec_context.height
            if width > 50000 or height > 50000 or width * height > 200000000:
                raise ValueError("视频画面尺寸超出可处理范围，请调整后重新导入。")
            stream.codec_context.thread_count = 1
            stream.codec_context.options = {**stream.codec_context.options, "max_pixels": "200000000"}
            for packet in container.demux(stream):
                if time.monotonic() > deadline:
                    raise ValueError("视频首帧解析超时，请检查原文件或重新导出后导入。")
                frames = packet.decode()
                if not frames:
                    continue
                frame = frames[0]
                if min(frame.width, frame.height) < 1 or max(frame.width, frame.height) > 50000 or frame.width * frame.height > 200000000:
                    raise ValueError("视频画面尺寸超出可处理范围，请调整后重新导入。")
                return result(frame, stream, container, av.time_base)
            raise ValueError("视频没有可解码的画面，请检查文件是否完整。")
    except (av.FFmpegError, OSError):
        raise ValueError("视频无法解析或解码首帧，请检查文件是否完整，或重新导出为 MP4、MOV、M4V、WebM。") from None


def _zip_member_path(member):
    safe_member_name(member.orig_filename)
    name = member.filename
    warning = None
    unicode_name = False
    if not member.flag_bits & 0x800:
        raw = member.orig_filename.encode("cp437")
        extra, offset = member.extra, 0
        while offset + 4 <= len(extra):
            identifier, length = struct.unpack("<HH", extra[offset:offset + 4])
            value = extra[offset + 4:offset + 4 + length]
            offset += 4 + length
            if identifier == 0x7075 and len(value) >= 5 and value[0] == 1 and zlib.crc32(raw) & 0xffffffff == int.from_bytes(value[1:5], "little"):
                try:
                    name = value[5:].decode("utf-8")
                    warning = "已采用压缩包中的 Unicode 文件名。"
                    unicode_name = True
                except UnicodeDecodeError:
                    pass
                break
        if not unicode_name:
            for encoding in ("utf-8", "gb18030"):
                try:
                    decoded = raw.decode(encoding)
                except UnicodeDecodeError:
                    continue
                if decoded != name and (encoding == "utf-8" or any("\u3400" <= char <= "\u9fff" for char in decoded)):
                    name = decoded
                    warning = "已还原压缩包中的中文文件名编码。"
                    break
    return safe_member_name(name), warning


def _zip_file_entries(archive, *, bounded=True):
    members = archive.infolist()
    if bounded and sum(not member.is_dir() for member in members) > MAX_FILES:
        raise ValueError("一个压缩包最多包含 500 个文件")
    entries = []
    for member in members:
        path, warning = _zip_member_path(member)
        if stat.S_ISLNK(member.external_attr >> 16):
            raise ValueError("压缩包包含链接文件，请先整理为普通文件")
        if member.is_dir() or "__MACOSX" in path.parts or path.name.startswith("."):
            continue
        entries.append((member, path, warning))

    # Reserve literal names even when their entries follow a duplicate.
    reserved = {str(path).casefold() for _, path, _ in entries}
    next_number = {}
    for member, path, warning in entries:
        number = next_number.get(path, 1)
        name, original = path, None
        if number > 1:
            original = str(path)
            while True:
                name = path.with_name(f"{path.stem}（{number}）{path.suffix}")
                key = str(name).casefold()
                if key not in reserved:
                    reserved.add(key)
                    break
                number += 1
        next_number[path] = number + 1
        yield member, name, warning, original


def _prepare_media(name, body, *, limit=MAX_UPLOAD):
    """Return the bytes used for preview, posting and receipts, and their metadata."""
    declared_extension = safe_member_name(name).suffix.lower()
    if not isinstance(body, bytes) or not body or limit is not None and len(body) > limit:
        detail = "文件为空" if limit is None else "文件为空或超过 250 MB"
        raise ValueError(f"{detail}，请检查 {PurePosixPath(name).name}")
    extension = _detected_extension(name, body)
    if extension not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS:
        raise ValueError("请使用支持的图片或视频文件")
    dimensions = None
    container_brands = []
    valid = False
    try:
        if extension == ".png" and body.startswith(b"\x89PNG\r\n\x1a\n"):
            offset, chunks, has_data = 8, 0, False
            while offset + 12 <= len(body):
                size = int.from_bytes(body[offset:offset + 4], "big")
                kind = body[offset + 4:offset + 8]
                end = offset + 12 + size
                if end > len(body):
                    break
                data = body[offset + 8:offset + 8 + size]
                checksum = int.from_bytes(body[offset + 8 + size:end], "big")
                if zlib.crc32(kind + data) & 0xffffffff != checksum:
                    break
                if chunks == 0:
                    if kind != b"IHDR" or size != 13:
                        break
                    dimensions = struct.unpack(">II", data[:8])
                has_data |= kind == b"IDAT" and size > 0
                if kind == b"IEND":
                    valid = size == 0 and has_data and end == len(body)
                    break
                chunks += 1
                offset = end
        elif extension in {".jpg", ".jpeg"} and body.startswith(b"\xff\xd8"):
            offset = 2
            while offset + 4 <= len(body):
                if body[offset] != 0xff:
                    break
                while offset < len(body) and body[offset] == 0xff:
                    offset += 1
                marker = body[offset]
                offset += 1
                size = int.from_bytes(body[offset:offset + 2], "big")
                if size < 2 or offset + size > len(body):
                    break
                if marker in {0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf} and size >= 8:
                    height, width = struct.unpack(">HH", body[offset + 3:offset + 7])
                    dimensions = (width, height)
                if marker == 0xda:
                    valid = dimensions is not None and b"\xff\xd9" in body[offset + size:]
                    break
                offset += size
        elif extension == ".gif":
            valid = len(body) >= 14 and body[:6] in {b"GIF87a", b"GIF89a"} and body.endswith(b";") and b"," in body[13:]
            if valid:
                dimensions = struct.unpack("<HH", body[6:10])
        elif extension == ".webp":
            valid = len(body) >= 20 and body[:4] == b"RIFF" and body[8:12] == b"WEBP" and int.from_bytes(body[4:8], "little") + 8 == len(body)
            if valid:
                valid = body[12:16] in {b"VP8 ", b"VP8L", b"VP8X"}
        elif extension in {".mp4", ".mov", ".m4v", ".avif"}:
            offset, boxes, brands = 0, set(), b""
            while offset + 8 <= len(body):
                size = int.from_bytes(body[offset:offset + 4], "big")
                box = body[offset + 4:offset + 8]
                header = 8
                if size == 1:
                    size = int.from_bytes(body[offset + 8:offset + 16], "big")
                    header = 16
                elif size == 0:
                    size = len(body) - offset
                if size < header or offset + size > len(body):
                    break
                boxes.add(box)
                if box == b"ftyp":
                    brands = body[offset + header:offset + min(size, header + 64)]
                offset += size
            if extension == ".avif":
                valid = offset == len(body) and any(brand in {b"avif", b"avis"} for brand in _ftyp_brands(brands)) and b"meta" in boxes
            else:
                valid = offset == len(body) and {b"moov", b"mdat"}.issubset(boxes) and (bool(_ftyp_brands(brands)) or extension == ".mov")
            container_brands = [brand.decode("ascii", errors="replace") for brand in _ftyp_brands(brands)]
        elif extension == ".webm":
            valid = body.startswith(b"\x1aE\xdf\xa3") and b"webm" in body[:4096] and b"\x18\x53\x80\x67" in body
    except (IndexError, struct.error, OverflowError):
        valid = False
    if dimensions and (min(dimensions) < 1 or max(dimensions) > 50000 or dimensions[0] * dimensions[1] > 200000000):
        valid = False
    if not valid:
        raise ValueError(f"无法识别素材或文件已损坏：{PurePosixPath(name).name}；请检查扩展名和原文件")
    warnings = []
    if declared_extension != extension:
        warnings.append(f"文件扩展名与实际格式不符，已按 {extension[1:].upper()} 识别，原文件名保留。")
    result = {"kind": "video" if extension in VIDEO_EXTENSIONS else "image",
              "validation": "container" if extension in VIDEO_EXTENSIONS else "structure",
              "detected_extension": extension, "detected_format": "jpeg" if extension in {".jpg", ".jpeg"} else extension[1:],
              "format_warnings": warnings,
              "mime": MEDIA_MIME_TYPES[extension]}
    if dimensions:
        result.update(width=dimensions[0], height=dimensions[1])
    if container_brands:
        result["container_brands"] = container_brands
    if extension == ".avif":
        body, (width, height) = _static_avif_png(body)
        result.pop("container_brands", None)
        result.update(source_format="avif", detected_extension=".png", detected_format="png",
                      mime="image/png", width=width, height=height, validation="decoded")
        warnings.append("静态 AVIF 已转为同尺寸 PNG，投稿和回执使用 PNG。")
    elif result["kind"] == "image":
        result.update(_decoded_image_metadata(body))
    else:
        result.update(_decoded_video_metadata(body, extension))
    return body, result


def validate_media(name, body):
    return _prepare_media(name, body)[1]


def _upload_is_path(body):
    return isinstance(body, (str, os.PathLike))


def _upload_head(body, size=64 * 1024):
    if isinstance(body, bytes):
        return body[:size]
    if not _upload_is_path(body):
        raise ValueError("每批素材格式有误")
    with Path(body).open("rb") as source:
        return source.read(size)


def _upload_size(body):
    if isinstance(body, bytes):
        return len(body)
    if _upload_is_path(body):
        return Path(body).stat().st_size
    raise ValueError("每批素材格式有误")


def _copy_and_hash(source, target, *, on_progress=None, should_cancel=None):
    """Copy one local file into staging without loading it into memory."""
    digest = hashlib.sha256()
    size = 0
    with Path(source).open("rb") as incoming, target.open("xb") as outgoing:
        while block := incoming.read(1024 * 1024):
            if should_cancel is not None and should_cancel():
                raise ValueError("导入已取消")
            outgoing.write(block)
            digest.update(block)
            size += len(block)
            if on_progress is not None:
                on_progress(len(block))
    return size, digest.hexdigest()


def _prepare_video_path(name, path):
    """Validate one local video without loading the whole file into memory."""
    declared_extension = safe_member_name(name).suffix.lower()
    path = Path(path)
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"文件为空或超过 250 MB，请检查 {PurePosixPath(name).name}")
    head = _upload_head(path, 1024 * 1024)
    extension = _detected_extension(name, head)
    if extension not in VIDEO_EXTENSIONS:
        raise ValueError("请使用支持的图片或视频文件")
    warnings = []
    container_brands = []
    if extension in {".mp4", ".mov", ".m4v"}:
        offset, boxes, brands = 0, set(), b""
        with path.open("rb") as stream:
            while offset + 8 <= size:
                stream.seek(offset)
                header = stream.read(16)
                if len(header) < 8:
                    break
                box_size = int.from_bytes(header[:4], "big")
                box = header[4:8]
                header_size = 8
                if box_size == 1:
                    if len(header) < 16:
                        break
                    box_size = int.from_bytes(header[8:16], "big")
                    header_size = 16
                elif box_size == 0:
                    box_size = size - offset
                if box_size < header_size or offset + box_size > size:
                    break
                boxes.add(box)
                if box == b"ftyp":
                    stream.seek(offset + header_size)
                    brands = stream.read(min(box_size - header_size, 64))
                offset += box_size
        valid = offset == size and {b"moov", b"mdat"}.issubset(boxes) and (bool(_ftyp_brands(brands)) or extension == ".mov")
        container_brands = [brand.decode("ascii", errors="replace") for brand in _ftyp_brands(brands)]
    else:
        valid = head.startswith(b"\x1aE\xdf\xa3") and b"webm" in head[:4096] and b"\x18\x53\x80\x67" in head
    if not valid:
        raise ValueError(f"无法识别素材或文件已损坏：{PurePosixPath(name).name}；请检查扩展名和原文件")
    if declared_extension != extension:
        warnings.append(f"文件扩展名与实际格式不符，已按 {extension[1:].upper()} 识别，原文件名保留。")
    result = {"kind": "video", "validation": "decoded_first_frame", "detected_extension": extension,
              "detected_format": extension[1:], "format_warnings": warnings, "mime": MEDIA_MIME_TYPES[extension]}
    if container_brands:
        result["container_brands"] = container_brands
    with path.open("rb") as stream:
        result.update(_decoded_video_metadata_stream(stream, extension))
    return result


def recover_interrupted_imports(store, process_alive):
    staging = checked_path(store.directory / "staging", store.directory)
    if not staging.exists():
        return
    for marker in staging.glob("*/commit-*.json"):
        if not re.fullmatch("[a-f0-9]{32}", marker.parent.name) or not re.fullmatch(r"commit-[a-f0-9]{32}\.json", marker.name):
            continue
        checked_path(marker, store.directory)
        try:
            info = marker.stat()
            if info.st_size > 65536:
                raise ValueError("暂存提交清单异常")
            journal = json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue  # The live importer finished while we inspected the marker.
        written_at = datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat()
        if owns_process(journal["pid"], journal.get("owner_started_us"), written_at, alive=process_alive):
            continue
        with store.write() as db:
            for filename in journal["files"]:
                if not re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", filename):
                    raise ValueError("暂存媒体编号异常")
                target = checked_path(store.directory / "media" / filename, store.directory)
                if not db.execute("SELECT 1 FROM media_assets WHERE id=?", (target.stem,)).fetchone():
                    target.unlink(missing_ok=True)
                (marker.parent / ("prepared-" + filename)).unlink(missing_ok=True)
            marker.unlink(missing_ok=True)


def safe_media_path(path, workspace):
    try:
        return checked_path(path, workspace)
    except (DataDirectoryError, OSError, RuntimeError, ValueError):
        raise ValueError("素材文件位置异常，请重新选择素材") from None


class Media:
    def __init__(self, data_directory, web_directory):
        self.directory = data_directory / "media"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.web_directory = web_directory
        self.staging = data_directory / "staging"
        self.staging.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.local = threading.local()

    @contextmanager
    def transaction(self):
        """Roll back only files created in this thread when its catalog write fails."""
        previous = getattr(self.local, "created", None)
        previous_callbacks = getattr(self.local, "callbacks", None)
        created = []
        self.local.created = created
        self.local.callbacks = []
        def discard_created():
            for filename in created:
                if re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", filename):
                    (self.directory / filename).unlink(missing_ok=True)
            created.clear()

        try:
            yield discard_created
        except BaseException:
            discard_created()
            raise
        else:
            if previous is not None:
                previous.extend(created)
                previous_callbacks.extend(self.local.callbacks)
            else:
                for callback in self.local.callbacks:
                    callback()
        finally:
            self.local.created = previous
            self.local.callbacks = previous_callbacks

    def save(self, name, body):
        body, metadata = _prepare_media(name, body)
        original = safe_member_name(name)
        extension = metadata["detected_extension"]
        asset_id = uuid4().hex
        filename = asset_id + extension
        target = self.directory / filename
        created = False
        try:
            with target.open("xb") as output:
                created = True
                output.write(body)
        except BaseException:
            if created:
                target.unlink(missing_ok=True)
            raise
        if getattr(self.local, "created", None) is not None:
            self.local.created.append(filename)
        return {"id": asset_id, "name": original.name, "file": filename,
                "url": "/media/" + filename, "size": len(body), **metadata}

    def _unpack(self, uploads, origins, directory, staged_bytes, resolve_folders, *, bounded=True,
                progress=None, should_cancel=None):
        if not isinstance(uploads, list) or bounded and len(uploads) > MAX_FILES:
            raise ValueError("每批最多选择 500 个文件")
        files, sources, issues = [], [], []
        total = 0
        prepared_bytes = 0
        upload_bytes = 0
        source_roots = set()
        source_specs = {}
        entries = []
        portable_paths = [upload_reference(safe_member_name(name), origins[i] if origins else "")
                          for i, (name, _) in enumerate(uploads)]
        # Two file pickers can both supply only the basename. Retain enough of
        # their known paths to distinguish similarly named parent directories.
        origins_by_reference = {}
        for i, reference in enumerate(portable_paths):
            if origins and origins[i]:
                origins_by_reference.setdefault(str(reference).casefold(), set()).add(origins[i].casefold())
        seen_origins = set()
        for i, (name, body) in enumerate(uploads):
            if should_cancel is not None and should_cancel():
                raise ValueError("导入已取消")
            path = safe_member_name(name)
            size = _upload_size(body)
            if bounded and size + upload_bytes > MAX_UPLOAD:
                raise ValueError("每批素材大小请控制在 250 MB 以内")
            upload_bytes += size
            is_archive = _detected_extension(name, _upload_head(body)) == ".zip"
            origin = origins[i] if origins else ""
            reference = portable_paths[i]
            if origin and len(origins_by_reference[str(reference).casefold()]) > 1:
                candidates = origins_by_reference[str(reference).casefold()]
                parts = PurePosixPath(origin).parts
                for depth in range(len(reference.parts) + 1, len(parts) + 1):
                    suffix = "/".join(parts[-depth:]).casefold()
                    if sum(other == suffix or other.endswith("/" + suffix) for other in candidates) == 1:
                        reference = PurePosixPath(*(part.rstrip(":") for part in parts[-depth:] if part.strip("/")))
                        break
            if origin and origin.casefold() in seen_origins:
                issues.append({"source": i, "source_name": str(path), "source_path": origin,
                               "code": "duplicate_selection", "message": "同一路径在本次选择中出现多次，已保留一份。"})
                continue
            seen_origins.add(origin.casefold())
            # The multipart name conveys a selected folder's relative path.
            # For individual selections, an archive supplies its own root and
            # a loose file uses at most its containing folder's name. Absolute
            # and disambiguated source paths stay in the provenance fields.
            logical_parent = list(path.parent.parts)
            if not logical_parent and not is_archive:
                logical_parent = list(portable_paths[i].parent.parts)
            binding = _import_source_root(path, origin, is_archive, logical_parent)
            source_id = binding[0] if binding else None
            if binding:
                source_specs.setdefault(*binding)
            entries.append((i, path, body, is_archive, origin, reference, logical_parent, source_id))

        # Catalog destinations are tied to physical directories and archives,
        # even when a loose folder and a ZIP have matching display names.
        placed_entries = []
        for *upload, origin, reference, parent, source in entries:
            if source and len(parent) > 1:
                parts = PurePosixPath(origin).parent.parts
                for depth, name in enumerate(parent[1:], 1):
                    physical = PurePosixPath(*parts[:len(parts) - (len(parent) - 1 - depth)])
                    child = _source_id("folder", physical)
                    source_specs.setdefault(child, ImportRoot(name.strip(), source))
                    source = child
            placed_entries.append((*upload, origin, reference, parent, source))
        entries = placed_entries
        nested_sources = {}
        for index, path, _, is_archive, origin, _, parent, source in entries:
            if is_archive and source and parent:
                archive_source = _source_id("archive", PurePosixPath(origin))
                source_specs[archive_source] = ImportRoot(path.stem.strip(), source)
                nested_sources[index] = archive_source

        unbound = {parent[0].strip().casefold(): parent[0].strip()
                   for *_, parent, source in entries if parent and source is None}
        if resolve_folders is None:
            paths = plan_import_roots(source_specs, reserved_paths=((name,) for name in unbound.values()))
        else:
            paths = resolve_folders(source_specs)
        bound_names = {path[0].casefold() for path in paths.values()}
        reserved = bound_names | set(unbound)
        aliases = {key: reserve_import_name(name, reserved) for key, name in unbound.items() if key in bound_names}

        def destination(parent, source):
            if source is not None:
                return paths[source]
            if parent and (alias := aliases.get(parent[0].strip().casefold())):
                return [alias] + parent[1:]
            return parent

        folder_roots = {source: {**asdict(spec), "path": paths[source]} for source, spec in source_specs.items()}
        for *_, parent, source_id in entries:
            path = destination(parent, source_id)
            for length in range(1, len(path) + 1):
                source_roots.add(tuple(part.strip().casefold() for part in path[:length]))
        source_roots.update(tuple(part.strip().casefold() for part in path) for path in paths.values())

        def add_file(source, label, name, body, filename_warning=None, archive_category=None, original_member=None):
            nonlocal prepared_bytes
            if should_cancel is not None and should_cancel():
                raise ValueError("导入已取消")
            source_path = Path(body) if _upload_is_path(body) else None
            raw = None
            head = b""
            try:
                if source_path is not None:
                    head = _upload_head(source_path, 1024 * 1024)
                    if _detected_extension(original_member or name, head) in VIDEO_EXTENSIONS:
                        details = _prepare_video_path(original_member or name, source_path)
                        size = source_path.stat().st_size
                    else:
                        raw = source_path.read_bytes()
                        raw, details = _prepare_media(original_member or name, raw, limit=None)
                        size = len(raw)
                else:
                    head = body
                    raw, details = _prepare_media(original_member or name, body, limit=None if not bounded else MAX_UPLOAD)
                    size = len(raw)
            except (ValueError, OSError) as error:
                try:
                    extension = _detected_extension(name, head or _upload_head(body))
                except (OSError, ValueError):
                    extension = PurePosixPath(name).suffix.lower()
                issues.append({"source": source, "source_name": label, "source_path": name,
                               "code": "unsupported_file" if isinstance(error, UnsupportedMediaFormat) or extension not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS else "invalid_media",
                               "message": str(error)})
                return
            prepared_bytes += size
            if bounded and prepared_bytes + staged_bytes > MAX_STAGING:
                raise ValueError("暂存区已达到 500 MB，请确认或取消已有导入预览后分批导入。")
            if filename_warning:
                details["format_warnings"].append(filename_warning)
            provenance = {"source_reference": str(portable_origin / name) if source >= 0 else str(portable_origin)}
            if original_member is not None:
                provenance["original_archive_member"] = original_member
                details["format_warnings"].append(f"压缩包内路径重复，已区分为「{PurePosixPath(name).name}」。")
            if source_id:
                provenance["import_root"] = source_id
            if local_origin:
                provenance["local_source_path"] = local_origin + "/" + name if source >= 0 else local_origin
            if source < 0:
                provenance["source_category"] = logical_parent
            file_id = uuid4().hex
            filename = file_id + details["detected_extension"]
            target = directory / filename
            if source_path is not None and details.get("kind") == "video":
                size, digest = _copy_and_hash(
                    source_path, target,
                    on_progress=(lambda count: progress(0, count)) if progress is not None else None,
                    should_cancel=should_cancel)
            else:
                target.write_bytes(raw)
                digest = hashlib.sha256(raw).hexdigest()
            files.append({"source": source, "source_label": label, "archive_category": archive_category, "source_relative_path": name,
                          **provenance, "id": file_id, "file": filename, "size": size,
                          "sha256": digest, "name": name, "details": details})
            if progress is not None:
                progress(1, 0)

        for upload_index, upload_path, body, is_archive, local_origin, portable_origin, logical_parent, source_id in entries:
            archive_source = nested_sources.get(upload_index) or (source_id if is_archive and not logical_parent else None)
            logical_parent = destination(logical_parent, source_id)
            if is_archive:
                if archive_source:
                    source_id = archive_source
                    archive_category = paths[archive_source]
                    source_root = archive_category[-1]
                else:
                    source_root, occurrence = upload_path.stem.strip(), 1
                    parent_key = tuple(part.strip().casefold() for part in logical_parent)
                    while (*parent_key, source_root.casefold()) in source_roots:
                        occurrence += 1
                        source_root = f"{upload_path.stem.strip()} ({occurrence})"
                    source_roots.add((*parent_key, source_root.casefold()))
                    archive_category = [*logical_parent, source_root]
                label = source_root + upload_path.suffix
                sources.append({"id": upload_index, "index": upload_index, "name": upload_path.name, "label": label,
                                "kind": "zip", "category_path": archive_category})
                try:
                    archive_source = io.BytesIO(body) if isinstance(body, bytes) else body
                    with zipfile.ZipFile(archive_source) as archive:
                        before = len(files) + len(issues)
                        members = set(archive.namelist())
                        if "[Content_Types].xml" in members and (members.intersection(
                                {"xl/workbook.xml", "xl/workbook.bin", "word/document.xml", "ppt/presentation.xml"}) or "_rels/.rels" in members):
                            issues.append({"source": upload_index, "source_name": label, "source_path": upload_path.name,
                                           "code": "unsupported_file", "message": "这是 Office 文档。批量导入表格文案请使用“批量编辑”。"})
                            continue
                        if "mimetype" in members and members.intersection({"META-INF/container.xml", "META-INF/manifest.xml"}):
                            issues.append({"source": upload_index, "source_name": label, "source_path": upload_path.name,
                                           "code": "unsupported_file", "message": "这是封装成文档的文件。请将所需图片单独导入。"})
                            continue
                        for member, path, filename_warning, original_member in _zip_file_entries(archive, bounded=bounded):
                            if should_cancel is not None and should_cancel():
                                raise ValueError("导入已取消")
                            if bounded:
                                total += member.file_size
                                if total > MAX_UPLOAD:
                                    raise ValueError("解压后的素材总大小请控制在 250 MB 以内")
                                if len(files) + len(issues) >= MAX_FILES:
                                    raise ValueError("每批最多导入 500 个文件")
                            temporary_member = directory / (uuid4().hex + ".member")
                            try:
                                with archive.open(member) as source, temporary_member.open("xb") as output:
                                    while block := source.read(1024 * 1024):
                                        if should_cancel is not None and should_cancel():
                                            raise ValueError("导入已取消")
                                        output.write(block)
                                add_file(upload_index, label, str(path), temporary_member,
                                         filename_warning, archive_category, original_member)
                            except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
                                issues.append({"source": upload_index, "source_name": label, "source_path": str(path),
                                               "code": "archive_member_unreadable", "message": "该文件无法从压缩包读取，请检查压缩或加密方式后重新导入。"})
                            finally:
                                temporary_member.unlink(missing_ok=True)
                        if before == len(files) + len(issues):
                            issues.append({"source": upload_index, "source_name": label, "source_path": upload_path.name,
                                           "code": "archive_empty", "message": "压缩包中没有可导入的素材文件。"})
                except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
                    issues.append({"source": upload_index, "source_name": label, "source_path": upload_path.name,
                                   "code": "archive_unreadable", "message": "压缩包无法读取，请使用完整、未加密的 ZIP 文件。"})
            else:
                if not any(source["id"] == -1 for source in sources):
                    sources.append({"id": -1, "index": None, "name": "本机文件", "label": "本机文件", "kind": "file"})
                if bounded:
                    total += _upload_size(body)
                label = upload_path.parts[0] if len(upload_path.parts) > 1 else "本机文件"
                add_file(-1, label, str(upload_path), body)
            if bounded and (total > MAX_UPLOAD or len(files) + len(issues) > MAX_FILES):
                raise ValueError("每批最多导入 500 个文件，总大小不超过 250 MB")
        if not files and not issues:
            raise ValueError("没有找到支持的图片或视频，请选择素材文件夹或 ZIP")
        return sorted(files, key=lambda item: (item["source"], natural_path_key(PurePosixPath(item["name"]).parts))), sources, issues, folder_roots

    def _preview_directory(self, preview_id):
        if not isinstance(preview_id, str) or not re.fullmatch(r"[a-f0-9]{32}", preview_id):
            raise ValueError("导入预览不存在或已过期，请重新导入")
        return safe_media_path(self.staging / preview_id, self.staging.parent)

    def _manifest(self, preview_id):
        directory = self._preview_directory(preview_id)
        try:
            manifest_path = safe_media_path(directory / "manifest.json", self.staging.parent)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if time.time() - manifest["created_at"] > PREVIEW_TTL:
                raise ValueError("导入预览已过期，请重新导入")
            # Staged manifests contain the original server proposals. User edits arrive at commit.
            manifest["groups"] = [current_music_settings(group) for group in manifest["groups"]]
            for group in manifest["groups"]:
                if "platform_title" in group or group.get("title"):
                    name = group.get("title", "")
                    group["title"] = group.pop("platform_title", "") or ""
                    if name and name != group["title"]:
                        group.setdefault("warnings", []).append(f"旧预览的原作品名称为「{name}」，可按需填写作品标题。")
            return manifest
        except (FileNotFoundError, KeyError, json.JSONDecodeError) as exc:
            raise ValueError("导入预览不存在或已过期，请重新导入") from exc

    def _purge_expired(self):
        for directory in self.staging.iterdir():
            if directory.is_dir() and re.fullmatch(r"[a-f0-9]{32}", directory.name):
                if time.time() - directory.stat().st_mtime > PREVIEW_TTL:
                    self._cleanup_unused_preview(directory.name)

    @staticmethod
    def _source_category(file):
        member_parent = list(PurePosixPath(file["source_path"]).parent.parts)
        if file.get("source", -1) >= 0 and file.get("source_label"):
            return (file.get("archive_category") or [PurePosixPath(file["source_label"]).stem]) + member_parent
        return list(file.get("source_category", member_parent))

    @staticmethod
    def source_roots(manifest):
        return {source: ImportRoot(root["name"], root.get("parent"))
                for source, root in manifest.get("folder_roots", {}).items()}

    def source_placements(self, manifest, groups):
        """Resolve a confirmed destination against the saved preview hierarchy."""
        roots = manifest.get("folder_roots", {})
        if not roots:
            return [None] * len(groups)
        by_path = {tuple(part.strip().casefold() for part in root["path"]): (source, tuple(root["path"]))
                   for source, root in roots.items()}
        files = {file["id"]: file for file in manifest["files"]}
        placements = []
        for group in groups:
            path = group.get("category_path")
            if path is None:
                path = self._source_category(files[group["file_ids"][0]])
            if not isinstance(path, list) or not all(isinstance(part, str) for part in path):
                placements.append(None)
                continue
            names = tuple(part.strip() for part in path)
            folded = tuple(name.casefold() for name in names)
            for depth in range(len(names), 0, -1):
                if (found := by_path.get(folded[:depth])) is not None:
                    source, prefix = found
                    placements.append(ImportFolderPlacement(source, prefix, names[depth:]))
                    break
            else:
                placements.append(None)
        return placements

    def _group_description(self, files, title=""):
        parsed = [item.get("parsed") or parse_filename(item["source_path"]) for item in files]
        source_names = [item["source_path"] for item in files]
        warnings = list(dict.fromkeys(warning for item in parsed for warning in item["warnings"]))
        warnings.extend(warning for item in files for warning in item.get("format_warnings", []) if warning not in warnings)
        same_text = all((item["body"], item["tags"]) == (parsed[0]["body"], parsed[0]["tags"]) for item in parsed)
        if len(files) == 1 or same_text:
            body, tags = parsed[0]["body"], parsed[0]["tags"]
            combined = dict(parsed[0])
        else:
            body, tags, combined = "", [], None
            warnings.append("同组文件名包含不同文案或话题，未自动合并；请选择文案来源或手动编辑。")
        single = len(files) == 1
        raw_text = parsed[0]["raw_text"] if single else [item["raw_text"] for item in parsed]
        return {"title": title, "kind": files[0]["kind"], "file_ids": [item["id"] for item in files],
                "category_path": self._source_category(files[0]), "music_category": DEFAULT_MUSIC_CATEGORY,
                "body": body, "tags": list(tags), "raw_text": raw_text,
                "source_name": source_names[0] if single else str(PurePosixPath(source_names[0]).parent),
                "original_name": files[0]["name"] if single else PurePosixPath(source_names[0]).parent.name,
                "source_names": source_names, "parsed": combined, "warnings": warnings}

    def preview_import(self, uploads, grouping="folder", *, origins=None, resolve_folders=None, bounded=True,
                       progress=None, should_cancel=None):
        """Stage an import; editable groups reference opaque file IDs.

        The preview survives a server restart for 24 hours. No permanent media
        exists until commit. A group can omit files, but cannot repeat a file or
        mix image/video types; video groups contain exactly one video. Folder
        grouping preserves image sets; file grouping creates one work per file.
        Parsed filename text is a proposal retained alongside the original name.
        """
        if grouping not in {"folder", "file"}:
            raise ValueError("请选择按文件夹或按单个文件创建作品")
        with self.lock:
            self._purge_expired()
            staged_bytes = sum(path.stat().st_size for path in self.staging.rglob("*") if path.is_file())
            preview_id = uuid4().hex
            directory = self._preview_directory(preview_id)
            directory.mkdir()
            groups, metadata = {}, []
            try:
                files, sources, issues, folder_roots = self._unpack(
                    uploads, origins, directory, staged_bytes, resolve_folders, bounded=bounded,
                    progress=progress, should_cancel=should_cancel)
                for index, item in enumerate(files):
                    source, name = item["source"], item["name"]
                    path = PurePosixPath(name)
                    original_member = item.get("original_archive_member")
                    details = item["details"]
                    kind = details["kind"]
                    file_id = item["id"]
                    metadata.append({"id": file_id, "name": path.name, "source_path": name, "source": source,
                                     "source_label": item["source_label"], "archive_category": item["archive_category"],
                                     **({"source_category": item["source_category"]} if "source_category" in item else {}),
                                     **({"import_root": item["import_root"]} if "import_root" in item else {}),
                                     "source_relative_path": item["source_relative_path"],
                                     "source_reference": item["source_reference"],
                                     **({"local_source_path": item["local_source_path"]} if "local_source_path" in item else {}),
                                     **({"original_archive_member": original_member} if original_member is not None else {}),
                                     "source_name": name, "original_name": path.name,
                                     "parsed": parse_filename(original_member or name, extra_extensions=(".zip",)),
                                     "file": item["file"], "size": item["size"], "sha256": item["sha256"],
                                     "preview_url": f"/api/imports/{preview_id}/files/{file_id}", **details})
                    if kind == "video" or grouping == "file":
                        group = index
                    else:
                        # The same visible folder name can refer to different
                        # directories on disk. Keep their image groups separate.
                        origin = item.get("local_source_path") if source < 0 else None
                        group = (str(path.parent), str(PurePosixPath(origin).parent).casefold() if origin else "")
                    key = (kind, source, group)
                    groups.setdefault(key, []).append(file_id)
                by_id = {item["id"]: item for item in metadata}
                descriptions = []
                category_names = {}
                for file_ids in groups.values():
                    members = [by_id[file_id] for file_id in file_ids]
                    description = self._group_description(members)
                    category_path = []
                    for component in description["category_path"]:
                        name = component.strip()
                        key = tuple(part.casefold() for part in category_path + [name])
                        category_path.append(category_names.setdefault(key, name))
                    description["category_path"] = category_path
                    descriptions.append(description)
                warnings = ["已完成格式基础检查；视频编解码、时长及平台限制仍需发布前核对。"] if any(item["kind"] == "video" for item in metadata) else []
                warnings.extend(dict.fromkeys(warning for group in descriptions for warning in group["warnings"]))
                if issues:
                    warnings.append(f"有 {len(issues)} 项未导入，请查看问题列表；其余有效素材可以继续整理。")
                manifest = {"id": preview_id, "created_at": time.time(), "grouping": grouping,
                            "groups": descriptions, "files": metadata, "sources": sources, "issues": issues,
                            "warnings": warnings, "folder_roots": folder_roots}
                (directory / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
                return manifest
            except BaseException:
                shutil.rmtree(directory)
                raise

    def get_preview(self, preview_id):
        with self.lock:
            return self._manifest(preview_id)

    def read_preview_file(self, preview_id, file_id):
        with self.lock:
            manifest = self._manifest(preview_id)
            item = next((item for item in manifest["files"] if item["id"] == file_id), None)
            if item is None:
                raise ValueError("预览素材不存在")
            filename = item.get("file")
            if not isinstance(filename, str) or not re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", filename):
                raise ValueError("预览素材位置无效")
            target = safe_media_path(self._preview_directory(preview_id) / filename, self.staging.parent)
            return target.read_bytes(), item["mime"]

    def discard_import(self, preview_id):
        with self.lock:
            directory = self._preview_directory(preview_id)
            if directory.exists():
                shutil.rmtree(directory)

    def _cleanup_unused_preview(self, preview_id):
        try:
            self.discard_import(preview_id)
        except OSError as exc:
            # Windows readers outside this process may still hold a file.
            # The expiry scan will retry removing the remaining staging files.
            if getattr(exc, "winerror", None) not in (32, 33):
                raise

    def commit_selection(self, preview_id, groups):
        if groups:
            return self.commit_import(preview_id, groups)
        # Only the catalog transaction knows when an all-skipped import is final.
        self.local.callbacks.append(lambda: self._cleanup_unused_preview(preview_id))
        return []

    @contextmanager
    def preparing(self, preview_id):
        self.local.prepared = []
        self.local.commit_marker = None
        try:
            yield
        finally:
            for staged, _ in self.local.prepared:
                staged.unlink(missing_ok=True)
            self.local.prepared = None
            if self.local.commit_marker is not None:
                self.local.commit_marker.unlink(missing_ok=True)
                self.local.commit_marker = None

    def journal_prepared(self, preview_id):
        prepared = self.local.prepared
        if prepared:
            # A process that dies between a rename and SQLite commit leaves enough
            # information to remove only files without a committed registration.
            directory = self._preview_directory(preview_id)
            marker = directory / ("commit-" + prepared[0][1].stem + ".json")
            pid = os.getpid()
            _write_json(marker, {"pid": pid, "owner_started_us": process_started_us(pid),
                                 "files": [target.name for _, target in prepared]})
            self.local.commit_marker = marker

    def promote_prepared(self):
        for staged, target in self.local.prepared:
            staged.replace(target)
            self.local.created.append(target.name)

    def _save_preview_asset(self, preview_id, item):
        directory = self._preview_directory(preview_id)
        filename = item["file"]
        if not isinstance(filename, str) or not re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", filename):
            raise ValueError("暂存的素材位置异常，请重新导入。")
        source = safe_media_path(directory / filename, self.staging.parent)
        if "sha256" not in item:  # Stage saved by 0.4; validate it before registration.
            saved = self.save(item["name"], source.read_bytes())
            if item.get("source_format") == "avif":
                if saved["detected_format"] != "png":
                    raise ValueError("暂存的 AVIF 转换结果已改变，请重新导入。")
                saved.update(source_format="avif", format_warnings=item["format_warnings"])
            prepared = getattr(self.local, "prepared", None)
            if prepared is not None:
                target = self.directory / saved["file"]
                staged = directory / ("prepared-" + saved["file"])
                target.replace(staged)
                self.local.created.remove(saved["file"])
                prepared.append((staged, target))
            return saved
        extension = item["detected_extension"]
        if extension not in MEDIA_MIME_TYPES or source.suffix != extension or source.stat().st_size != item["size"]:
            raise ValueError("暂存的素材已改变，请重新导入。")
        asset_id = uuid4().hex
        name = asset_id + extension
        prepared = getattr(self.local, "prepared", None)
        target = self.directory / name
        staged = target if prepared is None else directory / ("prepared-" + name)
        try:
            # Staging and media live on the same volume. Keep one inode and let
            # the preview cleanup remove only its own hard link, so a large
            # video is not copied and hashed a second time during commit.
            os.link(source, staged)
            if prepared is None:
                self.local.created.append(name)
            else:
                prepared.append((staged, target))
        except OSError:
            digest = hashlib.sha256()
            with source.open("rb") as incoming, staged.open("xb") as outgoing:
                if prepared is None:
                    self.local.created.append(name)
                else:
                    prepared.append((staged, target))
                while block := incoming.read(1024 * 1024):
                    outgoing.write(block)
                    digest.update(block)
            if digest.hexdigest() != item["sha256"]:
                raise ValueError("暂存的素材已改变，请重新导入。")
        fields = ("kind", "mime", "validation", "detected_extension", "detected_format", "source_format",
                  "format_warnings", "width", "height", "container_brands", "size", "duration_seconds",
                  "codec", "frame_rate", "container_format")
        return {**{key: item[key] for key in fields if key in item},
                "id": asset_id, "file": name, "url": "/media/" + name, "name": item["name"]}

    def commit_import(self, preview_id, groups=None):
        with self.lock, self.transaction():
            manifest = self._manifest(preview_id)
            groups = manifest["groups"] if groups is None else groups
            if not isinstance(groups, list) or not groups:
                raise ValueError("至少保留一组作品")
            files = {item["id"]: item for item in manifest["files"]}
            selected = set()
            drafts = []
            for group in groups:
                if not isinstance(group, dict):
                    raise ValueError("作品分组格式有误")
                title = work_title(group)
                kind, file_ids = group.get("kind"), group.get("file_ids")
                if kind not in {"image", "video"} or not isinstance(file_ids, list) or not file_ids:
                    raise ValueError("每组作品需要同类型的素材")
                if kind == "video" and len(file_ids) != 1:
                    raise ValueError("每条视频作品需要且只能包含一个视频")
                if any(not isinstance(file_id, str) or file_id not in files or file_id in selected or files[file_id]["kind"] != kind for file_id in file_ids) or len(set(file_ids)) != len(file_ids):
                    raise ValueError("分组中有重复、缺失或类型不一致的素材")
                selected.update(file_ids)
                description = self._group_description([files[file_id] for file_id in file_ids], title)
                category_path = normalize_category_path(group.get("category_path", description["category_path"]))
                if "grouping" not in manifest:
                    description.update(body="", tags=[])
                    description["warnings"].append("旧导入预览未自动采用文件名文案，请重新预览或手动确认文案。")
                if "body" in group:
                    if not isinstance(group["body"], str):
                        raise ValueError("确认分组的文案需要为文本")
                    description["body"] = group["body"]
                if "tags" in group:
                    description["tags"] = normalize_tags(group["tags"])
                assets = []
                for file_id in file_ids:
                    item = files[file_id]
                    saved = self._save_preview_asset(preview_id, item)
                    assets.append({**saved, "source_path": item["source_path"],
                                   "source_reference": asset_source_reference(item),
                                   **({"local_source_path": item["local_source_path"]} if "local_source_path" in item else {}),
                                   **({"original_archive_member": item["original_archive_member"]} if "original_archive_member" in item else {}),
                                   **({"archive_member": item["source_relative_path"]} if item.get("source", -1) >= 0 else {}),
                                   "source_label": item.get("source_label", ""),
                                   "source_relative_path": item.get("source_relative_path", item["source_path"]),
                                   "source_name": item["source_path"], "original_name": item["name"]})
                drafts.append({"title": title, "kind": kind,
                               "category_path": category_path,
                               "body": description["body"], "tags": description["tags"],
                               "source_name": description["source_name"], "original_name": description["original_name"],
                               "source_names": description["source_names"], "raw_text": description["raw_text"],
                               "filename_warnings": description["warnings"], "account_id": None,
                               "music_category": music_category(group.get("music_category", "")),
                               "is_demo": False, "assets": assets,
                               "source_path": files[file_ids[0]]["source_path"] if len(file_ids) == 1 else str(PurePosixPath(files[file_ids[0]]["source_path"]).parent)})
            self.local.callbacks.append(lambda: self._cleanup_unused_preview(preview_id))
            return drafts

    def import_files(self, uploads, grouping="folder"):
        preview = self.preview_import(uploads, grouping=grouping)
        try:
            return self.commit_import(preview["id"])
        except BaseException:
            self.discard_import(preview["id"])
            raise

    def edit_assets(self, existing_assets, uploads=None, remove_ids=None, order_ids=None):
        """Return a revised sequence; removed/replaced files remain for history.

        Wrap this operation and the owning catalog write in transaction() so a
        rejected catalog update also removes newly created files.
        """
        existing = {asset["id"]: asset for asset in existing_assets}
        remove_ids = set(remove_ids or [])
        if not remove_ids.issubset(existing):
            raise ValueError("要移除的素材不属于当前作品")
        uploads = uploads or []
        if len(existing_assets) + len(uploads) > MAX_FILES or sum(len(body) for _, body in uploads) > MAX_UPLOAD:
            raise ValueError("每次最多操作 500 个文件，新增素材不超过 250 MB")
        with self.transaction():
            assets = [asset for asset in existing_assets if asset["id"] not in remove_ids]
            assets.extend(self.save(name, body) for name, body in uploads)
            if order_ids is not None:
                if not isinstance(order_ids, list) or len(order_ids) != len(assets) or set(order_ids) != {asset["id"] for asset in assets}:
                    raise ValueError("素材顺序必须包含每份保留或新增素材且不能重复")
                by_id = {asset["id"]: asset for asset in assets}
                assets = [by_id[asset_id] for asset_id in order_ids]
            kinds = {asset.get("kind") or ("video" if PurePosixPath(asset["name"]).suffix.lower() in VIDEO_EXTENSIONS else "image") for asset in assets}
            if len(kinds) > 1 or (kinds == {"video"} and len(assets) != 1):
                raise ValueError("一条作品只能包含一组图片或一个视频")
            return assets

    @staticmethod
    def read_title_mapping(name, body):
        return read_title_mapping(name, body)

    def examples(self):
        examples = [
            ("把日常，留给热爱", "STILL LIFE", "still-life", ["生活记录", "日常美学"]),
            ("城市里的片刻留白", "URBAN NOTES", "urban-notes", ["城市漫步", "光影"]),
            ("好设计，让生活慢下来", "SLOW LIVING", "slow-living", ["设计灵感", "生活方式"]),
        ]
        return [{"title": title, "kind": "image", "body": f"{subtitle}\n记录值得停留的日常。这里是可编辑的示例内容。",
                 "tags": tags, "account_id": None, "music_category": DEFAULT_MUSIC_CATEGORY, "is_demo": True,
                 "assets": [{"id": slug, "name": slug + ".svg", "file": slug + ".svg",
                             "url": f"/assets/{slug}.svg", "size": 0, "mime": "image/svg+xml", "demo": True}]}
                for title, subtitle, slug, tags in examples]

    @staticmethod
    def _receipt_dates(receipt):
        submitted = receipt.get("submitted_at") or receipt.get("published_at") or ""
        origin = "submitted_at" if receipt.get("submitted_at") else "published_at" if receipt.get("published_at") else ""
        if receipt.get("submitted_at_source") == "published_at" and submitted == receipt.get("published_at"):
            origin = "published_at"
        if receipt.get("submitted_at_source") == "submit_intent_at" and submitted:
            origin = "submit_intent_at"
        return {"submitted_at": submitted, "submitted_at_source": origin,
                "requested_publish_date": receipt.get("requested_publish_date") or "",
                "platform_publish_at": receipt.get("platform_publish_at") or ""}

    def _export_evidence(self, state, receipt_ids):
        receipts = state["receipts"]
        if receipt_ids is not None:
            if not isinstance(receipt_ids, list) or any(not isinstance(value, str) for value in receipt_ids):
                raise ValueError("请选择要导出的回执")
            ids = set(receipt_ids)
            known = {item["id"] for item in receipts}
            if not ids or not ids.issubset(known):
                raise ValueError("选中的回执不存在或已被移除")
            receipts = [receipt for receipt in receipts if receipt["id"] in ids]
        if not receipts:
            raise ValueError("没有可导出的回执")
        missing, pending, evidence = [], [], {}
        for receipt in receipts:
            snapshot = receipt["snapshot"]
            title, former_name = snapshot_titles(snapshot)
            base = {"receipt_id": receipt["id"], "title": title}
            if former_name:
                base["previous_local_title"] = former_name
            if not title.strip() and not former_name.strip():
                pending.append({**base, "code": "title_missing", "reason": "作品标题未填写"})
            if not str(self._receipt_dates(receipt)["submitted_at"]).strip():
                pending.append({**base, "code": "submitted_at_missing", "reason": "投稿提交时间未填写"})
            if snapshot.get("kind") not in {"image", "video"}:
                pending.append({**base, "code": "type_missing", "reason": "作品类型未填写"})
            assets = list(receipt.get("screenshots", []))
            if snapshot.get("kind") == "image":
                assets = list(snapshot.get("assets", [])) + assets
                if not snapshot.get("assets"):
                    missing.append({**base, "file": "", "reason": "图文原图未添加"})
            elif not assets:
                missing.append({**base, "file": "", "reason": "视频页面截图未添加"})
            found = []
            for asset in assets:
                filename = asset.get("file", "")
                path = None
                if isinstance(filename, str) and re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", filename):
                    try:
                        path = safe_media_path(self.directory / filename, self.directory.parent)
                    except ValueError:
                        pass  # Report this attachment as missing while preserving the rest of the receipt.
                if path is None or not path.is_file():
                    missing.append({**base, "file": asset.get("name", filename), "reason": "素材文件不存在或路径无效"})
                else:
                    found.append((asset, path))
            evidence[receipt["id"]] = found
        return receipts, evidence, missing, pending

    def preview_export(self, state, receipt_ids=None):
        receipts, _, missing, pending = self._export_evidence(state, receipt_ids)
        incomplete_ids = {item["receipt_id"] for item in missing + pending}
        return {"receipt_ids": [receipt["id"] for receipt in receipts], "missing": missing, "pending": pending,
                "count": len(receipts), "ready_count": len(receipts) - len(incomplete_ids),
                "evidence_complete": not incomplete_ids, "delivery_ready": not incomplete_ids}

    def export_receipts(self, state, receipt_ids=None, allow_missing=False):
        """Compatibility helper for callers that explicitly request bytes."""
        with self.receipt_archive(state, receipt_ids, allow_missing) as archive:
            return archive.read()

    @contextmanager
    def receipt_archive(self, state, receipt_ids=None, allow_missing=False):
        with tempfile.TemporaryFile(mode="w+b") as archive:
            self._write_receipts(archive, state, receipt_ids, allow_missing)
            archive.seek(0)
            yield archive

    def _write_receipts(self, archive_buffer, state, receipt_ids=None, allow_missing=False):
        """Export selected evidence, rejecting missing files unless explicitly allowed.

        With allow_missing, the HTML and a machine-readable missing-file list
        identify every omission. No output silently claims the absent evidence.
        """
        receipts, evidence, missing, pending = self._export_evidence(state, receipt_ids)
        if missing and not allow_missing:
            descriptions = "；".join(f"{item['title']}：{item['file'] or item['reason']}" for item in missing[:5])
            raise ValueError(f"回执有 {len(missing)} 项证据缺失，请先补齐，或明确选择附缺项清单导出。{descriptions}")
        if pending and not allow_missing:
            descriptions = "；".join(f"{item['title'] or '未填写标题'}：{item['reason']}" for item in pending[:5])
            raise ValueError(f"回执尚未达到交付完成条件，请补齐或明确选择导出未完成记录。{descriptions}")
        accounts = {account["id"]: account["name"] for account in state["accounts"]}
        csv_buffer = io.StringIO(newline="")
        writer = csv.writer(csv_buffer)
        writer.writerow(["账号", "标题", "正文", "标签", "类型", "登记时间", "作品状态", "作品链接", "证据来源", "已附截图数量", "证据缺项数量", "待完成事项数量",
                         "提交时间", "请求公开日期", "实际平台预约时间", "提交时间字段来源", "实际音乐", "实际音乐分类", "原作品名称", "抖音短标题"])
        statuses = {"submitted": "已提交", "reviewing": "审核中", "public": "公开", "rejected": "审核未通过", "unavailable": "不可见", "failed": "失败", "unknown": "待核实"}
        cards = []
        records = []
        with zipfile.ZipFile(archive_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for index, receipt in enumerate(receipts, 1):
                snapshot = receipt["snapshot"]
                title, former_name = snapshot_titles(snapshot)
                description = snapshot.get("description_body", snapshot.get("body", ""))
                short_title = snapshot.get("platform_title") or ""
                account = receipt.get("account_name") or snapshot.get("account_name") or accounts.get(receipt["account_id"], "未命名账号")
                source = "手动登记" if receipt.get("source", "manual") == "manual" else "平台观察"
                submission_evidence = receipt.get("submission_evidence")
                if not isinstance(submission_evidence, dict):
                    submission_evidence = {}
                if submission_evidence.get("kind") == "creator_center_user_confirmation":
                    source = "创作者后台人工核对"
                kind = {"image": "图文", "video": "视频"}.get(snapshot.get("kind"), "类型待补")
                status = statuses.get(receipt.get("status"), str(receipt.get("status", "待核实")))
                omissions = [item for item in missing if item["receipt_id"] == receipt["id"]]
                waiting = [item for item in pending if item["receipt_id"] == receipt["id"]]
                included_ids = {asset["id"] for asset, _ in evidence[receipt["id"]]}
                screenshot_count = sum(asset["id"] in included_ids for asset in receipt.get("screenshots", []))
                dates = self._receipt_dates(receipt)
                music = receipt.get("actual_music") or {}
                # The shared receipt keeps portable references. The workstation
                # path is available inside the local workbench.
                def portable_assets(assets):
                    return [{k: v for k, v in asset.items() if k != "local_source_path"} for asset in assets]
                record = {**receipt, **dates, "snapshot": dict(snapshot)}
                if "assets" in snapshot:
                    record["snapshot"]["assets"] = portable_assets(snapshot["assets"])
                if "screenshots" in receipt:
                    record["screenshots"] = portable_assets(receipt["screenshots"])
                records.append(record)
                time_source = {"submitted_at": "submitted_at", "published_at": "旧字段 published_at（历史投稿时间）",
                               "submit_intent_at": "本机记录的提交动作时间"}.get(dates["submitted_at_source"], "未填写")
                row = [account, title, description, " ".join(snapshot.get("tags", [])), kind,
                       receipt.get("published_at") or dates["submitted_at"], status, receipt.get("url", ""), source, screenshot_count, len(omissions), len(waiting),
                       dates["submitted_at"], dates["requested_publish_date"], dates["platform_publish_at"], time_source, music.get("name", ""), music.get("category", ""), former_name, short_title]
                writer.writerow(["'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value for value in row])
                images = []
                for asset_index, (asset, path) in enumerate(evidence[receipt["id"]], 1):
                    archive_name = f"{index:03d}/media/{asset_index:02d}{path.suffix}"
                    archive.write(safe_media_path(path, self.directory.parent), archive_name)
                    images.append(f'<img src="{archive_name}" alt="作品资料 {asset_index}">')
                missing_notice = ('<p class="missing">证据未齐：' + html.escape("；".join(item["file"] or item["reason"] for item in omissions)) + '</p>') if omissions else ''
                waiting_notice = ('<p class="missing">交付待完成：' + html.escape("；".join(item["reason"] for item in waiting)) + '</p>') if waiting else ''
                appointment_label = "提交时选定的预约时间" if receipt.get("platform_publish_at_source") == "submission_attempt" else "实际平台预约时间"
                date_text = (f'<p>投稿提交时间：{html.escape(dates["submitted_at"] or "待补")} · {source}<br>'
                             f'请求公开日期：{html.escape(dates["requested_publish_date"] or "未指定")}<br>'
                             f'{appointment_label}：{html.escape(dates["platform_publish_at"] or "未记录")}</p>')
                if dates["submitted_at_source"] == "published_at":
                    date_text += '<p>提交时间兼容旧字段 published_at，按历史投稿时间记录。</p>'
                elif dates["submitted_at_source"] == "submit_intent_at":
                    date_text += f'<p>提交时间取本机提交动作，人工核对时间为 {html.escape(submission_evidence.get("observed_at") or "未记录")}。</p>'
                url = (receipt.get("url") or "").strip()
                link = f'<a href="{html.escape(url, quote=True)}">查看作品</a>' if url else '<p>作品链接待补</p>'
                former_name_text = f'<p>原作品名称：{html.escape(former_name)}</p>' if former_name else ""
                visible_body = description
                if "description_body" in snapshot and title and description.lstrip().startswith(title):
                    # The heading already renders the first line of the submitted description.
                    tail = description.lstrip()[len(title):]
                    first_line, _, remainder = tail.partition("\n")
                    if not first_line.strip():
                        visible_body = remainder
                body_text = f"<p>{html.escape(visible_body)}</p>" if visible_body else ""
                fields = ""
                if "description_body" in snapshot:
                    fields = " · 已填写抖音短标题" if short_title else " · 仅发布作品描述"
                cards.append(f'<article><small>{html.escape(account)} · {html.escape(kind)} · {html.escape(status)}{fields}</small>'
                             f'<h2>{html.escape(title) or "当时未填写投稿标题"}</h2>{former_name_text}{body_text}'
                             f'<p>{html.escape(" ".join("#" + tag for tag in snapshot.get("tags", [])))}</p>'
                             f'{date_text}<p>实际音乐：{html.escape(music.get("name") or "未记录")} · {html.escape(music.get("category") or "未记录")}</p>{missing_notice}{waiting_notice}'
                             f'{link}<div>{"".join(images)}</div></article>')
            archive.writestr("发布清单.csv", "\ufeff" + csv_buffer.getvalue())
            archive.writestr("记录.json", json.dumps(records, ensure_ascii=False, indent=2))
            archive.writestr("字段说明.txt", "新记录的标题列用于识别作品，未手填时取正文首行或素材名。抖音短标题和正文分别记录当时确认的两个平台字段，话题单列。原稿中的手填标题保存在记录.json的快照中。旧记录的标题列按当时的投稿标题导出，原作品名称列保留与其不同的旧名称。\n"
                             "提交时间使用 submitted_at；旧记录缺失时兼容 published_at，并标记字段来源。\n"
                             "旧 published_at 和兼容列“登记时间”表示历史投稿时间。\n"
                             "请求公开日期是用户希望公开的日期；实际平台预约时间是另行记录的平台预约时间。\n"
                             "请求公开日期与平台预约时间属于计划信息，公开情况以作品状态及证据来源为准。\n")
            if missing:
                archive.writestr("证据缺项.json", json.dumps(missing, ensure_ascii=False, indent=2))
            if pending:
                archive.writestr("待完成事项.json", json.dumps(pending, ensure_ascii=False, indent=2))
            document = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>发布回执</title>'
                        '<style>body{font:16px/1.8 system-ui;background:#f4f1e9;color:#252822;max-width:1000px;margin:40px auto;padding:20px}'
                        'article{background:white;padding:32px;margin:24px 0;border:1px solid #ddd}p{white-space:pre-wrap}'
                         'img{max-width:280px;max-height:400px;object-fit:contain;margin:8px}small{color:#666}a{color:#244bc6}.missing{color:#a23022;font-weight:bold}</style>'
                         '<h1>发布回执</h1><p>状态及时间按各条证据来源记录，截图和原图附于对应作品。请求公开日期和平台预约时间属于计划信息，公开情况按作品状态展示。</p>' + "".join(cards) + '</html>')
            archive.writestr("发布回执.html", document)
