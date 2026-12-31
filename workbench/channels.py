"""Built-in publication channel contracts. The registry belongs to one workspace."""

import json
from datetime import datetime

from workbench.content_text import publication_copy, work_platform_fields
from workbench.errors import DomainError
from workbench.evidence_queue import POST_ID, capture_target


# A visible success notice, or the creator management page the editor returns to.
SUCCESS_EVIDENCE = frozenset({"success_toast", "editor_returned"})


def initialize_channel_accounts(db):
    db.execute("CREATE TABLE IF NOT EXISTS account_links(account_id TEXT PRIMARY KEY,content TEXT NOT NULL,updated_at TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS historical_account_identities(
        account_id TEXT PRIMARY KEY,identity TEXT NOT NULL,account_name TEXT NOT NULL,deleted_at TEXT NOT NULL)""")


def account_identity(db, account_id):
    for table, column in (("account_links", "content"), ("historical_account_identities", "identity")):
        row = db.execute(f"SELECT {column} FROM {table} WHERE account_id=?", (account_id,)).fetchone()
        if row:
            return json.loads(row[0])
    return {}


class PublicationChannel:
    platform_id = ""
    name = ""
    version = 1
    platform_scheduling = False
    browser_login = False
    account_setup = None
    collection = False
    capture = False
    media_kinds = ("image", "video")
    title = True
    music = False

    def capabilities(self):
        return {key: getattr(self, key) for key in (
            "platform_scheduling", "browser_login", "collection", "capture", "media_kinds", "title", "music", "version")}

    def normalize_identity(self, data):
        subject = data.get("subject")
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 256:
            raise DomainError("请提供渠道账号的公开身份标识", field="subject")
        return {"subject": subject.strip()}

    def require_identity(self, identity):
        self.normalize_identity(identity)

    def validate_snapshot(self, snapshot):
        if snapshot.get("kind", "image") not in self.media_kinds:
            raise DomainError(f"{self.name}不支持这类素材", "channel_media_unsupported", 409)
        if snapshot.get("platform_title") and not self.title:
            raise DomainError(f"{self.name}不支持独立标题，请先检查稿件", "channel_title_unsupported", 409)

    def freeze_content(self, snapshot):
        snapshot["platform_title"] = snapshot.get("title", "")
        snapshot["description_body"] = snapshot.get("body", "")
        self.validate_snapshot(snapshot)

    def scheduled_minute(self, intent, current):
        raise DomainError(f"{self.name}不支持平台预约", "channel_schedule_unavailable", 409)

    def check_selected_minute(self, value, current):
        if datetime.fromisoformat(value) <= current:
            raise DomainError("平台预约时间已过，请重新确认", "schedule_expired", 409)

    def publisher(self, store, browsers, plan, should_cancel):
        raise NotImplementedError

    def accepted_evidence(self, result):
        raise NotImplementedError

    def post_id(self, content):
        raise NotImplementedError


class DouyinChannel(PublicationChannel):
    platform_id = "douyin"
    name = "抖音"
    account_setup = "douyin_login"
    platform_scheduling = browser_login = collection = capture = music = True

    def freeze_content(self, snapshot):
        try:
            snapshot["platform_title"], snapshot["description_body"] = work_platform_fields(snapshot["title"], snapshot.get("body", ""))
            publication_copy(snapshot["description_body"], snapshot.get("tags", []), snapshot["platform_title"])
        except DomainError:
            raise
        except ValueError as exc:
            raise DomainError(str(exc), "content_too_long", field="body") from None
        self.validate_snapshot(snapshot)

    def require_identity(self, identity):
        if not (identity.get("handle") or identity.get("sec_uid")):
            raise DomainError("请先在账号详情绑定抖音身份，再开始自动发布", "identity_missing", 409)

    def scheduled_minute(self, intent, current):
        from workbench.publication import resolve_platform_time
        return resolve_platform_time(intent, current=current)

    def check_selected_minute(self, value, current):
        from workbench.publication import platform_minute_allowed
        try:
            valid = platform_minute_allowed(datetime.fromisoformat(value), current, previously_selected=True)
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise DomainError("平台预约时间已过或超出可选范围，请重新确认", "schedule_expired", 409)

    def publisher(self, store, browsers, plan, should_cancel):
        from workbench.douyin import DouyinPublisher
        try:
            endpoint = browsers.ensure_execution_browser(plan["account_id"], should_cancel=should_cancel)
        except ValueError as exc:
            raise DomainError(str(exc), "browser_unavailable", 409) from None
        options = plan["execution_options"]
        return DouyinPublisher(store.directory / "profiles", channel="chrome", cdp_endpoint=endpoint,
                               action_delay_min_ms=options["action_delay_min_ms"],
                               action_delay_max_ms=options["action_delay_max_ms"])

    def accepted_evidence(self, result):
        evidence = result.get("evidence")
        if not isinstance(evidence, dict) or evidence.get("kind") not in SUCCESS_EVIDENCE:
            raise DomainError("没有明确的平台提交成功证据", "submission_uncertain", 409)
        text = evidence.get("text")
        if not isinstance(text, str) or not text.strip():
            raise DomainError("没有明确的平台提交成功证据", "submission_uncertain", 409)
        return {"kind": evidence["kind"], "text": text.strip(), "observed_at": evidence.get("observed_at")}

    def post_id(self, content):
        identifier = str(content.get("platform_post_id") or "")
        if POST_ID.fullmatch(identifier):
            return identifier
        for kind in ("image", "video"):
            try:
                return capture_target({**content, "snapshot": {"kind": kind}, "platform_post_id": ""})["platform_post_id"]
            except DomainError:
                continue
        return ""


class ChannelRegistry:
    def __init__(self, channels=None):
        channels = (DouyinChannel(),) if channels is None else channels
        self._channels = {channel.platform_id: channel for channel in channels}

    def require(self, platform_id):
        channel = self.find(platform_id)
        if channel is None:
            raise DomainError("目标渠道未安装或无法识别，请重新选择账号", "unknown_platform", 422, "platform_id")
        return channel

    def find(self, platform_id):
        return self._channels.get(platform_id) if isinstance(platform_id, str) else None

    def runnable(self, browser_available):
        return [channel.platform_id for channel in self._channels.values() if browser_available or not channel.browser_login]

    def descriptions(self):
        return {key: {"platform_id": key, "name": channel.name, "account_setup": channel.account_setup,
                      "capabilities": channel.capabilities()} for key, channel in self._channels.items()}
