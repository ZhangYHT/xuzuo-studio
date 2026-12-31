"""Validate the requested Douyin publication day and choose its editor minute.

The recording's date window is checked when an intent changes and again when
queueing. A future adapter must verify the live platform window before submit.

An intent may carry an explicit `time` ("HH:MM"). It is then a fixed platform
minute: the same minute is reused by the queue and the adapter instead of the
day-only fallback (noon for future days, now+2h for the current day). The
two-hour lead belongs to the selection rule; the submit step only rechecks that
the stored minute is still valid (see DouyinChannel.check_selected_minute).
"""

from datetime import date, datetime, time, timedelta, timezone
import re

from workbench.errors import DomainError


PLATFORM_MINUTE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


LOCAL_TIMEZONE = timezone(timedelta(hours=8))
DEFAULT_MUSIC_CATEGORY = "卡点"
# Music library tabs offered by the creator panel, in panel order. The editor
# shows this list as a dropdown; a category the platform no longer has pauses
# the item with the tabs it actually found instead of guessing.
MUSIC_CATEGORIES = (
    # Tabs in the music panel's first row.
    "推荐", "热门榜", "收藏", "飙升榜", "原创榜",
    # Categories behind the "more" arrow at the right end of that row.
    "卡点", "纯音乐", "旅行", "DJ", "搞笑", "流行", "伤感",
)


def music_category(value=""):
    if not isinstance(value, str) or len(value) > 100:
        raise DomainError("音乐分类须为不超过 100 字符的文本", field="music_category")
    return value.strip() or DEFAULT_MUSIC_CATEGORY


def current_music_settings(content):
    """Use category-only selection for editable works and unsubmitted plans."""
    settings = dict(content)
    settings.pop("music_name", None)
    settings["music_category"] = music_category(settings.get("music_category", ""))
    return settings


def _window(current=None):
    current = (current or datetime.now(LOCAL_TIMEZONE)).astimezone(LOCAL_TIMEZONE)
    earliest = current + timedelta(hours=2)
    # The platform selects minutes; never round a minimum down or maximum up.
    minimum = earliest.replace(second=0, microsecond=0)
    if minimum < earliest:
        minimum += timedelta(minutes=1)
    maximum = (current + timedelta(days=14)).replace(second=0, microsecond=0)
    return current, minimum, maximum


def scheduling_window(current=None):
    current, minimum, maximum = _window(current)
    return {"timezone": "Asia/Shanghai", "now": current.isoformat(timespec="seconds"),
            "min_at": minimum.isoformat(timespec="seconds"),
            "max_at": maximum.isoformat(timespec="seconds"),
            "min_date": minimum.date().isoformat(), "max_date": maximum.date().isoformat()}


def platform_minute_allowed(minute, current, *, previously_selected=False):
    current, minimum, maximum = _window(current)
    if minute.tzinfo is None or minute.second or minute.microsecond:
        return False
    return (minute > current if previously_selected else minute >= minimum) and minute <= maximum


def _platform_minute(value):
    """Validate an optional fixed minute ("HH:MM"); a day-only intent keeps no time."""
    if value is None:
        return None
    if not isinstance(value, str) or PLATFORM_MINUTE.fullmatch(value) is None:
        raise ValueError("请选择有效的预约时刻（24 小时制，例如 20:00）")
    return value


def publication_intent(value, *, check_window=True, current=None):
    if not isinstance(value, dict):
        raise ValueError("请选择立即发布或平台预约日期")
    if value.get("mode") == "immediate":
        return {"mode": "immediate"}
    if value.get("mode") != "platform_scheduled":
        raise ValueError("发布方式有误")
    raw_date = value.get("date")
    try:
        day = date.fromisoformat(raw_date)
        if day.isoformat() != raw_date:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("请选择有效的预约日期") from None
    minute = _platform_minute(value.get("time"))
    intent = {"mode": "platform_scheduled", "date": raw_date}
    if minute is not None:
        intent["time"] = minute
    if check_window:
        resolve_platform_time(intent, current=current)
    return intent


def resolve_platform_time(intent, *, current=None):
    """Choose the platform minute for this intent without silently changing its day.

    A fixed `time` is returned exactly as requested (still validated against the
    selection window) so the queue and the adapter never move a user-chosen
    moment. A day-only intent keeps the automatic minute: noon for future days
    and the current selection floor when the day starts today.

    This is a calculation, not evidence that the platform accepted a schedule.
    The executor must persist its actual chosen minute before submitting.
    """
    _, minimum, maximum = _window(current)
    day = date.fromisoformat(intent["date"])
    start = max(minimum, datetime.combine(day, time.min, LOCAL_TIMEZONE))
    end = min(maximum, datetime.combine(day, time(23, 59), LOCAL_TIMEZONE))
    if start > end:
        raise ValueError("预约日期须在当前时间后 2 小时至 14 天内，请重新选择日期")
    fixed = intent.get("time")
    if fixed:
        hour, minute = (int(part) for part in fixed.split(":"))
        chosen = datetime.combine(day, time(hour, minute), LOCAL_TIMEZONE)
        if not minimum <= chosen <= maximum:
            raise ValueError("预约时刻须在当前时间后 2 小时至 14 天内，请重新选择")
        return chosen.isoformat(timespec="seconds")
    return min(max(datetime.combine(day, time(12), LOCAL_TIMEZONE), start), end).isoformat(timespec="seconds")


def target_schedule(channel, content, options, current, device):
    """Resolve only the selected account's execution method, preserving the desired day."""
    if options.get("timezone", "Asia/Shanghai") != "Asia/Shanghai":
        raise DomainError("当前排期使用 Asia/Shanghai 时区", field="timezone")
    try:
        intent = publication_intent(options.get("publication", content.get("publication", {"mode": "immediate"})),
                                    check_window=False)
    except ValueError as exc:
        raise DomainError(str(exc), field="publication") from None
    current = current.astimezone(LOCAL_TIMEZONE)
    local = options.get("local_schedule", False)
    if type(local) is not bool:
        raise DomainError("请选择是否启用软件端定时发布", field="local_schedule")
    minute = options.get("local_due_at")
    if minute is not None and not local:
        raise DomainError("请先开启当前目标的软件端定时发布", field="local_schedule")
    result = {"platform_id": channel.platform_id, "capability_version": channel.version, "timezone": "Asia/Shanghai",
              "publication": intent, "execution_method": intent["mode"], "expected_publish_at": None,
              "local_due_at": None, "execution_device": None, "schedule_authorization_source": None}
    if local and (intent["mode"] == "immediate" or channel.platform_scheduling):
        raise DomainError("软件端定时仅适用于需要择日发布且不支持平台预约的目标", field="local_schedule")
    if intent["mode"] == "immediate":
        return result
    if channel.platform_scheduling:
        try:
            result["expected_publish_at"] = channel.scheduled_minute(intent, current)
        except DomainError:
            raise
        except ValueError as exc:
            raise DomainError(str(exc), field="publication") from None
        return result
    day = date.fromisoformat(intent["date"])
    due = datetime.combine(day, time(12), LOCAL_TIMEZONE)
    if day < current.date():
        raise DomainError("期望公开日期已过，请重新选择", field="publication")
    if minute is not None:
        try:
            scheduled = datetime.fromisoformat(minute)
            if scheduled.tzinfo is None or scheduled.second or scheduled.microsecond:
                raise ValueError
            due = scheduled.astimezone(LOCAL_TIMEZONE)
            if due.date() != day:
                raise ValueError
        except (ValueError, TypeError):
            raise DomainError("本机执行时间须包含时区、精确到分钟并属于选定公开日期", field="local_due_at") from None
    if local:
        if due <= current:
            raise DomainError("本机执行时间已过，请选择未来的分钟", field="local_due_at")
        result.update(execution_method="local_scheduled", local_due_at=due.isoformat(timespec="seconds"),
                      execution_device=device, schedule_authorization_source="target_choice")
    else:
        result["execution_method"] = "needs_choice"
    return result
