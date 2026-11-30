"""Outcomes shared by browser adapters and the durable publication worker."""

import re


def safe_publication_diagnostic(value):
    """Keep bounded action facts without retaining browser errors or page data."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ("operation", "error_type"):
        item = value.get(key)
        if isinstance(item, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", item):
            result[key] = item
    for key, limit in (("elapsed_ms", 86400000), ("retry_count", 1)):
        item = value.get(key)
        if isinstance(item, int) and not isinstance(item, bool) and 0 <= item <= limit:
            result[key] = item
    for key, limit in (("music_name", 200), ("category", 40)):
        item = value.get(key)
        if (isinstance(item, str) and 0 < len(item) <= limit
                and not any(ord(character) < 32 for character in item)
                and "://" not in item):
            result[key] = item
    return result


class PublicationPaused(Exception):
    """No submission was attempted; a person or a configuration change is needed."""

    def __init__(self, code, message, *, diagnostic=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.diagnostic = safe_publication_diagnostic(diagnostic)


class SubmissionUncertain(Exception):
    """A submission may have reached the platform and must not be retried blindly."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message
