"""Read whitelisted public identity from the creator current-user endpoint."""

import json
from urllib.parse import urlsplit

from workbench.account_avatar import AVATAR_HOSTS, normalize_avatar_url


CREATOR_ORIGIN = "https://creator.douyin.com"
CURRENT_USER_SCRIPT = """async ({origin}) => {
    if (location.origin !== origin) return {ok: false};
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 3000);
    try {
        const endpoint = new URL('/web/api/media/user/info/?aid=1128', origin);
        const response = await fetch(endpoint.href, {
            method: 'GET', credentials: 'same-origin', redirect: 'error',
            cache: 'no-store', headers: {Accept: 'application/json'},
            signal: controller.signal
        });
        if (!response.ok || response.redirected || new URL(response.url).origin !== origin) {
            return {ok: false};
        }
        const payload = await response.json();
        if (location.origin !== origin || !payload || typeof payload !== 'object' ||
            Array.isArray(payload)) return {ok: false};
        if (payload.status_code === 8 && payload.status_msg === '用户未登录') {
            return {ok: false, login_required: true};
        }
        if (payload.status_code !== 0) return {ok: false};
        const users = [];
        const avatarHosts = new Set(AVATAR_HOSTS);
        for (const key of ['user_info', 'user']) {
            const user = payload[key];
            if (user == null) continue;
            if (typeof user !== 'object' || Array.isArray(user)) return {ok: false};
            const fields = {};
            for (const name of ['sec_uid', 'nickname', 'unique_id', 'short_id']) {
                const value = user[name];
                if (value == null) continue;
                if (typeof value !== 'string' && !(name === 'short_id' &&
                    Number.isSafeInteger(value) && value >= 0)) return {ok: false};
                fields[name] = value;
            }
            for (const name of ['avatar_thumb', 'avatar_medium', 'avatar_larger']) {
                const candidates = user[name]?.url_list;
                if (!Array.isArray(candidates)) continue;
                for (const candidate of candidates.slice(0, 5)) {
                    if (typeof candidate !== 'string' || candidate.length > 2048 || /\\s/.test(candidate)) continue;
                    try {
                        const address = new URL(candidate);
                        if (address.protocol !== 'https:' || !avatarHosts.has(address.hostname) ||
                            address.username || address.password || address.port && address.port !== '443' ||
                            candidate.includes('\\\\')) continue;
                        address.search = '';
                        address.hash = '';
                        fields.avatar_url = address.href;
                        break;
                    } catch {}
                }
                if (fields.avatar_url) break;
            }
            if (!Object.keys(fields).length) return {ok: false};
            users.push(fields);
        }
        return users.length ? {ok: true, users} : {ok: false};
    } catch {
        return {ok: false};
    } finally {
        clearTimeout(timeout);
    }
}""".replace("AVATAR_HOSTS", json.dumps(sorted(AVATAR_HOSTS)))


def _origin(url):
    parsed = urlsplit(url)
    if parsed.username or parsed.password:
        raise ValueError("账号核验入口不能包含认证信息")
    host = parsed.hostname
    port = parsed.port
    if host == "::1":
        host = "[::1]"
    suffix = f":{port}" if port and (parsed.scheme, port) not in {("http", 80), ("https", 443)} else ""
    return f"{parsed.scheme}://{host}{suffix}"


def _empty_identity():
    return {"handle": set(), "sec_uid": set(), "nickname": set(), "avatar_url": set(), "ambiguous": False}


def _public_identity(result):
    if isinstance(result, dict) and result.get("ok") is False and result.get("login_required") is True:
        return {**_empty_identity(), "login_required": True}
    if not isinstance(result, dict) or result.get("ok") is not True:
        return _empty_identity()
    users = result.get("users")
    if not isinstance(users, list) or not 1 <= len(users) <= 2:
        return _empty_identity()
    fields = {name: set() for name in ("sec_uid", "nickname", "unique_id", "short_id")}
    avatars = set()
    normalized_users = []
    for user in users:
        if not isinstance(user, dict):
            return _empty_identity()
        normalized = {}
        for name in fields:
            value = user.get(name)
            if value is None:
                value = ""
            if name == "short_id" and isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2**53 - 1:
                value = str(value)
            if not isinstance(value, str):
                return _empty_identity()
            value = value.strip()
            if name == "short_id" and value == "0":
                value = ""
            if name == "nickname":
                value = value[:200]
            elif len(value) > (256 if name == "sec_uid" else 64) or any(char.isspace() or char in "/?#" for char in value):
                return _empty_identity()
            normalized[name] = value
            if value:
                existing = fields[name]
                if name not in {"unique_id", "short_id"} or not any(item.casefold() == value.casefold() for item in existing):
                    existing.add(value)
        if not any(normalized[name] for name in ("sec_uid", "unique_id", "short_id")):
            return _empty_identity()
        normalized_users.append(normalized)
        avatar = normalize_avatar_url(user.get("avatar_url"))
        if avatar:
            avatars.add(avatar)
    ambiguous = any(len(values) > 1 for values in fields.values())
    if len(normalized_users) == 2:
        left, right = normalized_users
        left_handle = left["unique_id"] or left["short_id"]
        right_handle = right["unique_id"] or right["short_id"]
        shared_uid = left["sec_uid"] and left["sec_uid"] == right["sec_uid"]
        shared_handle = left_handle and left_handle.casefold() == right_handle.casefold()
        ambiguous = ambiguous or not (shared_uid or shared_handle)
    return {"handle": fields["unique_id"] or fields["short_id"], "sec_uid": fields["sec_uid"],
            "nickname": fields["nickname"], "avatar_url": avatars, "ambiguous": ambiguous}


def read_current_account_identity(page, *, base_url=CREATOR_ORIGIN):
    """Use the signed-in page's fixed same-origin endpoint and public fields."""
    configured = urlsplit(base_url)
    if base_url.rstrip("/") != CREATOR_ORIGIN and not (
        configured.scheme == "http" and configured.hostname in {"127.0.0.1", "localhost", "::1"}
        and not configured.username and not configured.password
    ):
        raise ValueError("账号核验只允许抖音创作者中心或本机测试页面")
    origin = _origin(base_url)
    if _origin(page.url) != origin:
        return _empty_identity()
    result = page.evaluate(CURRENT_USER_SCRIPT, {"origin": origin})
    return _public_identity(result)
