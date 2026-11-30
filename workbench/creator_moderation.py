"""Open the account's Creator Center review filter through visible controls."""

import re
import time

from workbench.douyin_identity import CREATOR_ORIGIN, read_current_account_identity
from workbench.errors import DomainError
from workbench.evidence_queue import publisher_identity


CREATOR_MANAGE_URL = CREATOR_ORIGIN + "/creator-micro/content/manage"
AUDIT_FILTER = "审核状态"
REJECTED = "未通过"


def _require_manage_page(page):
    if page.url != CREATOR_MANAGE_URL:
        raise DomainError("创作者中心未打开到作品管理，请先核对登录状态。", "creator_management_unavailable", 409)


def _require_identity(page, expected):
    observed = read_current_account_identity(page)
    if observed.get("login_required"):
        raise DomainError("请在该账号原来的 Chrome 中登录抖音后重试。", "login_required", 409)
    if not observed.get("ambiguous"):
        for key, value in expected.items():
            values = observed[key]
            if key == "handle":
                value = value.casefold()
                values = {item.casefold() for item in values}
            if values and values != {value}:
                raise DomainError("专用 Chrome 当前登录的抖音账号与所选账号不一致。", "identity_mismatch", 409)
        if any(observed[key] for key in expected):
            return
    raise DomainError("暂时无法确认创作者中心当前登录的账号，请核对后重试。", "identity_unverifiable", 409)


def _displayed_value(control):
    # Read selection from the field's value and rendered text. A label or
    # placeholder describes the control and alone cannot prove selection.
    return control.evaluate("""element => Array.from(new Set([
        element.getAttribute('aria-valuetext'), element.value, element.innerText
    ].filter(value => typeof value === 'string').map(value => value.trim()).filter(Boolean)))""", timeout=1500)


def _audit_control(page):
    named = page.get_by_role("combobox", name=AUDIT_FILTER, exact=True).filter(visible=True)
    count = named.count()
    if count == 1:
        return named
    if count > 1:
        raise DomainError("发现多个审核状态筛选框，请在创作者中心手动选择。", "audit_filter_ambiguous", 409)
    controls = page.get_by_role("combobox").filter(visible=True)
    if controls.count() > 20:
        raise DomainError("审核状态筛选框暂时无法定位，请在创作者中心手动选择。", "audit_filter_unavailable", 409)
    matches = [item for item in controls.all() if set(_displayed_value(item)) & {AUDIT_FILTER, REJECTED}]
    if len(matches) > 1:
        raise DomainError("发现多个审核状态筛选框，请在创作者中心手动选择。", "audit_filter_ambiguous", 409)
    return matches[0] if matches else None


def _wait_for(page, resolve, message):
    deadline = time.monotonic() + 2.5
    while True:
        _require_manage_page(page)
        match = resolve()
        if match:
            return match
        if time.monotonic() >= deadline:
            raise DomainError(message, "audit_filter_unconfirmed", 409)
        page.wait_for_timeout(100)


def show_rejected(page, identity):
    """Verify account ownership and select the exact observed audit option."""
    _require_manage_page(page)
    _require_identity(page, publisher_identity(identity))
    control = _wait_for(page, lambda: _audit_control(page), "未找到审核状态筛选框，请在创作者中心手动选择。")
    if REJECTED in _displayed_value(control):
        return
    popup_id = control.get_attribute("aria-controls", timeout=1500) or control.get_attribute("aria-owns", timeout=1500)
    scope = page
    if popup_id and re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", popup_id):
        scope = page.locator(f'[id="{popup_id}"]')
    _require_manage_page(page)
    control.click(timeout=1500)

    def option():
        choices = scope.get_by_role("option", name=REJECTED, exact=True).filter(visible=True)
        count = choices.count()
        if count > 1:
            raise DomainError("出现多个“未通过”选项，请在创作者中心手动选择。", "audit_filter_ambiguous", 409)
        return choices if count == 1 else None

    choice = _wait_for(page, option, "未找到“未通过”审核选项，请在创作者中心手动选择。")
    _require_manage_page(page)
    choice.click(timeout=1500)

    def selected():
        latest = _audit_control(page)
        return latest is not None and REJECTED in _displayed_value(latest)

    _wait_for(page, selected, "未能核实筛选结果，请在创作者中心查看审核状态。")
