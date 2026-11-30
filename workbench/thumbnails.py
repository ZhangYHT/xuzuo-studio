"""Serve bounded, cached previews for images and the first frame of local videos."""

from collections import OrderedDict
from io import BytesIO
from threading import BoundedSemaphore, Lock

from PIL import Image, ImageOps

from workbench.errors import DomainError
from workbench.media import VIDEO_EXTENSIONS, safe_media_path, video_thumbnail


THUMBNAIL_BOUND = 320


class Thumbnails:
    def __init__(self, media_directory):
        self.directory = media_directory
        self.cache = OrderedDict()
        self.size = 0
        self.lock = Lock()
        self.decoders = BoundedSemaphore(2)

    def read(self, name):
        path = safe_media_path(self.directory / name, self.directory.parent)
        if path.is_symlink() or not path.is_file():
            raise DomainError("未找到原素材", "not_found", 404)
        stat = path.stat()
        key = (name, stat.st_size, stat.st_mtime_ns)
        with self.lock:
            cached = self.cache.get(key)
            if cached is not None:
                self.cache.move_to_end(key)
                return cached
        with self.decoders:
            try:
                if path.suffix in VIDEO_EXTENSIONS:
                    with path.open("rb") as source:
                        scaled = video_thumbnail(source, path.suffix, THUMBNAIL_BOUND)
                else:
                    with Image.open(path) as picture:
                        picture.thumbnail((THUMBNAIL_BOUND, THUMBNAIL_BOUND), reducing_gap=3)
                        scaled = ImageOps.exif_transpose(picture)
                encoded = BytesIO()
                scaled.convert("RGBA").save(encoded, "PNG", compress_level=2)
                data = encoded.getvalue()
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                raise DomainError("无法读取素材预览", "thumbnail_unavailable", 422) from exc
        with self.lock:
            if key not in self.cache:
                self.cache[key] = data
                self.size += len(data)
                while self.size > 12 * 1024 * 1024 or len(self.cache) > 256:
                    _, evicted = self.cache.popitem(last=False)
                    self.size -= len(evicted)
        return data
