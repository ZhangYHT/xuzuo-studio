"""Serve bounded public avatars belonging to verified local account identities."""

from collections import OrderedDict
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import urllib.request

from workbench.errors import DomainError


# Public avatar hosts observed on the signed-in creator current-user response.
AVATAR_HOSTS = frozenset({"p3.douyinpic.com", "p11.douyinpic.com", "p26.douyinpic.com"})
MAX_AVATAR_BYTES = 512 * 1024
_CACHE_SECONDS = 300
_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()


def normalize_avatar_url(value):
    """Keep a public official-CDN URL while discarding all query parameters."""
    if not isinstance(value, str) or len(value) > 2048 or any(char.isspace() for char in value):
        return ""
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == "https" and parsed.hostname in AVATAR_HOSTS
                 and parsed.port in {None, 443} and not parsed.username and not parsed.password
                 and parsed.path.startswith("/") and not value.startswith("https:///")
                 and "\\" not in value)
    except ValueError:
        return ""
    return urlunsplit(("https", parsed.hostname, parsed.path, "", "")) if valid else ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        fp.close()
        raise DomainError("头像地址发生跳转，暂时使用默认头像", "avatar_unavailable", 404)


def _image_type(body):
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if body.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if body.startswith(b"RIFF") and body[8:12] == b"WEBP":
        return "image/webp"
    return ""


def avatar_bytes(store, account_id):
    """Fetch only the avatar saved on this server's verified account identity."""
    with store.connect() as db:
        store._row(db, "accounts", account_id)
        identity = store.integration.identity(db, account_id)
    address = normalize_avatar_url(identity.get("avatar_url"))
    if not address:
        raise DomainError("账号暂无可用头像，打开登录窗口后可自动更新", "avatar_unavailable", 404)
    with _CACHE_LOCK:
        cached = _CACHE.get(address)
        if cached and cached[0] > time.monotonic():
            _CACHE.move_to_end(address)
            return cached[1], cached[2]
        _CACHE.pop(address, None)
    request = urllib.request.Request(address, headers={"Accept": "image/png,image/jpeg,image/webp,image/gif"})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=5) as response:
            body = response.read(MAX_AVATAR_BYTES + 1)
            mime = _image_type(body)
            if len(body) > MAX_AVATAR_BYTES or not mime:
                raise DomainError("头像响应格式或大小异常，暂时使用默认头像", "avatar_unavailable", 404)
    except DomainError:
        raise
    except (OSError, ValueError):
        raise DomainError("暂时无法读取账号头像，稍后可自动重试", "avatar_unavailable", 404) from None
    with _CACHE_LOCK:
        _CACHE[address] = (time.monotonic() + _CACHE_SECONDS, body, mime)
        _CACHE.move_to_end(address)
        while len(_CACHE) > 32:
            _CACHE.popitem(last=False)
    return body, mime
