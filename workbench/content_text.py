"""Resolve publication copy from filenames, captions and explicit topic input.

The original text remains available for preview. A work has one editable title.
"""

import re
from pathlib import PurePosixPath

from workbench.errors import DomainError


KNOWN_MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif",
    ".mp4", ".mov", ".m4v", ".webm",
}
_MARKERS = "#＃"
_TOPIC_BOUNDARIES = set("#＃,，;；。.!！?？:：()（）[]【】{}<>《》\"“”'‘’")
_MISSING = object()


def asset_source_reference(asset):
    """Portable origin, including the container name for older ZIP imports."""
    if asset.get("source_reference"):
        return asset["source_reference"]
    member = (asset.get("source_relative_path") or asset.get("source_path") or
              asset.get("source_name") or asset.get("original_name") or asset.get("name") or "")
    label = asset.get("source_label") or ""
    if member and label and label != "本机文件" and (asset.get("source", -1) >= 0 or
            member.split("/", 1)[0].casefold() != label.casefold()):
        return label + "/" + member
    return member


def work_source_paths(work):
    """Names and locations recorded at import, including every asset in a merged work."""
    for key in ("source_path", "source_name", "original_name"):
        if work.get(key):
            yield work[key]
    yield from work.get("source_names") or ()
    for asset in work.get("assets") or ():
        yield asset_source_reference(asset)
        for key in ("local_source_path", "source_relative_path", "source_path", "source_name", "original_name", "name"):
            if asset.get(key):
                yield asset[key]


def _text(value, label):
    if not isinstance(value, str):
        raise ValueError(f"{label}需要为文本")
    return value


def _unique(values):
    return list(dict.fromkeys(value for value in values if value))


def normalize_tags(value):
    """Return ordered topics from text or a list without changing topic spelling.

    Text input accepts whitespace, commas and leading hashtag chains. List
    entries are already individual topics, so their internal spaces survive.
    A non-leading hash in an unmarked topic, such as C#开发, stays literal.
    """
    if isinstance(value, str):
        entries = re.split(r"[\s,，]+", value.strip())
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        entries = value
    else:
        raise ValueError("标签需要为文本或文本列表")
    result = []
    for entry in entries:
        entry = entry.strip()
        if entry.startswith(tuple(_MARKERS)):
            result.extend(part.strip() for part in re.split(r"[#＃]+", entry) if part.strip())
        elif entry:
            result.append(entry)
    return _unique(result)


def work_title(fields, previous=""):
    """Resolve one editable title, accepting the old request key as an alias."""
    supplied = {key: fields[key] for key in ("title", "platform_title") if key in fields}
    if any(not isinstance(value, str) for value in supplied.values()):
        raise DomainError("作品标题需要为文本", field="title")
    choices = {value.strip() for value in supplied.values() if value.strip()}
    if len(choices) > 1:
        raise DomainError("两处标题不同，请保留一个作品标题", "title_conflict", field="title")
    title = next(iter(choices), "") if supplied else previous
    if not isinstance(title, str):
        raise DomainError("作品标题需要为文本", field="title")
    title = title.strip()
    if len(title) > 200:
        raise DomainError("作品标题最多可保存 200 个字符", field="title")
    return title


def platform_length(text):
    """Use the same UTF-16 length that the creator editor counts."""
    return len(text.encode("utf-16-le")) // 2


def work_label(work):
    """Identify a work in lists without writing a generated name into the optional title."""
    for value in (work.get("title"), work.get("body")):
        if isinstance(value, str):
            first = next((line.strip() for line in value.splitlines() if line.strip()), "")
            if first:
                return first
    assets = work.get("assets") or []
    source = (assets[0].get("source_name") or assets[0].get("name")) if assets else None
    source = source or work.get("original_name") or work.get("source_name")
    if isinstance(source, str) and source.strip():
        return PurePosixPath(source.replace("\\", "/")).name
    return work.get("previous_local_title") or "未命名作品"


def snapshot_titles(snapshot):
    """Identify current works even when untitled and keep legacy plan titles historically exact."""
    if "description_body" in snapshot:
        return work_label(snapshot), ""
    title = snapshot.get("platform_title")
    name = snapshot.get("title")
    title = title if isinstance(title, str) else ""
    name = name if isinstance(name, str) else ""
    return title, name if name != title else ""


def published_title_label(title, former_name=""):
    return (title or "当时未填写投稿标题") + (f" · 原作品名称 {former_name}" if former_name else "")


def snapshot_title_label(snapshot):
    return published_title_label(*snapshot_titles(snapshot))


def publication_caption(body, tags):
    body = _text(body, "发布文案")
    topics = normalize_tags(tags)
    if topics:
        return body + ("\n" if body else "") + " ".join("#" + topic for topic in topics)
    return body


def work_description(title, body):
    """Move a title into the description, without repeating an existing headline."""
    title = _text(title, "作品标题").strip()
    body = _text(body, "发布文案")
    first_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
    if not first_line:
        return title
    if not title or body.strip() == title or first_line == title:
        return body
    return title + "\n" + body


def work_platform_fields(title, body):
    """Keep a deliberately entered short title unless the description already contains that headline."""
    title = _text(title, "作品标题").strip()
    body = _text(body, "发布文案")
    if title and body.strip() and work_description(title, body) == body:
        return "", body
    return title, body


def work_submission_text(title, body, tags):
    """Validate both actual platform fields, including the topics as they will be sent."""
    short_title, description = work_platform_fields(work_title({"title": title}), body)
    caption, _ = publication_copy(description, tags, short_title)
    return description, caption


def publication_copy(body, tags, platform_title=""):
    """Compose and bound the text sent to the current publishing adapter.

    Platform fields count UTF-16 code units. Draft storage has a larger body
    limit, so callers use this check when confirming publication and again at
    the platform boundary.
    """
    caption = publication_caption(body, tags)
    title = _text(platform_title, "作品标题")
    if "\r" in title or "\n" in title:
        raise DomainError("作品标题含有换行，请在作品库改成一行后再安排。", "content_invalid", field="title")
    for field, label, value, limit in (("title", "作品标题", title, 20), ("body", "文案与话题合计", caption, 1000)):
        used = platform_length(value)
        if used > limit:
            raise DomainError(f"{label}占 {used} 格，投稿上限 {limit} 格。请在作品库改短后再安排。",
                              "content_too_long", field=field)
    return caption, title


def _caption_topics(text):
    spans, warnings = _topic_spans(text)
    topics = [topic for _, _, topic in spans]
    pieces, previous_end = [], 0
    for start, end, _ in spans:
        pieces.append(text[previous_end:start])
        previous_end = end
    pieces.append(text[previous_end:])
    return "".join(pieces).strip(), _unique(topics), _unique(warnings)


def _topic_spans(text):
    """Locate topic tokens and the preview warnings for ambiguous markers."""
    spans, warnings = [], []
    index = 0
    while index < len(text):
        if text[index] not in _MARKERS:
            index += 1
            continue
        previous = text[index - 1] if index else ""
        adjacent_topic = bool(spans and spans[-1][1] == index)
        if previous and previous.isascii() and (previous.isalnum() or previous == "_") and not adjacent_topic:
            warnings.append("英文或数字后紧邻的 # 已按普通正文保留，请核对话题解析。")
            index += 1
            continue
        end = index + 1
        while end < len(text) and not text[end].isspace() and text[end] not in _TOPIC_BOUNDARIES:
            end += 1
        if end == index + 1:
            warnings.append("# 后没有明确的话题内容，已保留原文。")
            index += 1
            continue
        spans.append((index, end, text[index + 1:end]))
        index = end
    return spans, warnings


def trailing_topic(text):
    """Return the final topic that ends text as (start, label), or None.

    The creator editor only turns a hashtag into a topic widget after a
    separator, so the topic at the very end needs an explicit commit and a
    widget check in the readback. Only the half-width marker is reported
    because the readback recognizes half-width topic widgets.
    """
    spans, _ = _topic_spans(text)
    if not spans or text[spans[-1][0]] != "#":
        return None
    start, end, topic = spans[-1]
    return (start, topic) if end == len(text) else None

_INVISIBLE_MARKERS = "\u200b\u200c\u200d\ufeff"


def comparable_copy(text):
    """Normalize editor artifacts that carry no visible meaning.

    The editor pads lines with spaces and uses a non-breaking space between
    committed widgets. Zero-width characters are deliberately preserved:
    they can be part of the user copy, and only the readback may drop the
    platform caret markers.
    """
    lines = []
    for line in _text(text, "发布文案").replace("\r\n", "\n").replace("\u00a0", " ").split("\n"):
        lines.append(" ".join(line.split()))
    return "\n".join(lines).strip()


def _topic_signature(text):
    plain, topics, _ = _caption_topics(text)
    return plain, [topic.strip(_INVISIBLE_MARKERS) for topic in topics]


def copy_matches(expected, actual):
    """Compare confirmed and read-back copy, tolerating platform separators.

    Topic widgets may be separated by nothing, a space or a non-breaking
    space, and a widget label may carry a zero-width caret anchor. Ordered
    topics and the remaining text still have to agree; user zero-width
    characters outside topics stay significant.
    """
    if comparable_copy(expected) == comparable_copy(actual):
        return True
    expected_text, expected_topics = _topic_signature(comparable_copy(expected))
    actual_text, actual_topics = _topic_signature(comparable_copy(actual))
    return expected_topics == actual_topics and comparable_copy(expected_text) == comparable_copy(actual_text)


def copy_mismatch_detail(expected, actual, limit=80):
    """Describe the first differing line so a pause message stays actionable."""
    left = comparable_copy(expected).split("\n")
    right = comparable_copy(actual).split("\n")
    for index in range(max(len(left), len(right))):
        expected_line = left[index] if index < len(left) else ""
        actual_line = right[index] if index < len(right) else ""
        if expected_line != actual_line:
            return f"第 {index + 1} 行不一致：确认 {_excerpt(expected_line, limit)}，平台 {_excerpt(actual_line, limit)}"
    return f"确认 {_excerpt(comparable_copy(expected), limit)}，平台 {_excerpt(comparable_copy(actual), limit)}"


def _excerpt(text, limit):
    return repr(text if len(text) <= limit else text[:limit] + "…")


def parse_caption(text, *, explicit_tags=_MISSING):
    """Preview copy and topics while retaining the exact supplied text.

    Explicit topics, including an empty string/list, replace inferred topics.
    Callers that distinguish an absent tags column from clearing it must omit
    explicit_tags when absent.
    """
    text = _text(text, "发布文案")
    body, inferred, warnings = _caption_topics(text)
    tags = inferred if explicit_tags is _MISSING else normalize_tags(explicit_tags)
    if explicit_tags is not _MISSING and inferred and inferred != tags:
        warnings.append("已采用显式标签，正文中原有的话题仍保留在原文供核对。")
    suggested_name = body.splitlines()[0] if body else (tags[0] if tags else "未命名作品")
    if len(body) > 5000:
        warnings.append("文案超过当前本地 5000 字限制，已保留全文供预览处理。")
    if len(tags) > 30 or any(len(tag) > 50 for tag in tags):
        warnings.append("话题超出当前本地限制，已保留全部内容供预览处理。")
    return {"raw_text": text, "body": body, "tags": tags,
            "suggested_name": suggested_name, "warnings": _unique(warnings)}


def parse_filename(name, *, extra_extensions=()):
    """Preview a filename, removing only its final known media extension.

    source_name preserves the supplied name/path. raw_text contains the leaf
    filename stem; numbering, dates, punctuation and unknown suffixes survive.
    """
    name = _text(name, "文件名")
    if not name.strip():
        raise ValueError("文件名不能为空")
    filename = PurePosixPath(name.replace("\\", "/")).name
    extension = PurePosixPath(filename).suffix
    raw_text = filename[:-len(extension)] if extension.lower() in KNOWN_MEDIA_EXTENSIONS or extension.lower() in extra_extensions else filename
    return {"source_name": name, **parse_caption(raw_text)}
