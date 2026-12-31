"""Resolve the browser automation package the workbench drives Chrome with.

Two interchangeable packages are supported. `patchright` is a fork of the same
API that patches two protocol level leaks (Runtime.enable and Console.enable)
which a creator page can observe; a packaged build drives Chrome with it.
`playwright` stays the default for a source checkout and the fallback when the
fork is not installed. `XUZUO_DRIVER` forces one of them either way. Nothing
else in the workbench may import either package directly.

Module attributes are resolved lazily on purpose: `sync_api` is re-imported on
every call so that tests which replace the selected package's module in
`sys.modules` keep exercising the production path, and so that `Error` /
`TimeoutError` always belong to the package that produced the exception.
"""

import importlib
import importlib.util
import inspect
import os
import sys


DRIVER_ENV = "XUZUO_DRIVER"
# A packaged build prefers the patched driver; the plain one keeps a source
# checkout, an older install or a pinned rollback working unchanged.
PREFERRED_DRIVER = "patchright"
FALLBACK_DRIVER = "playwright"
SUPPORTED_DRIVERS = (PREFERRED_DRIVER, FALLBACK_DRIVER)


class DriverUnavailable(ImportError):
    """The selected browser automation package cannot be used."""


def _installed(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def selected_name():
    """Return the package used to drive Chrome.

    An explicit ``XUZUO_DRIVER`` is obeyed even when the package is missing so a
    misconfiguration fails loudly. Without it a packaged build uses the patched
    driver when installed, and everything else uses the plain one.
    """
    value = os.environ.get(DRIVER_ENV, "").strip().lower()
    if value:
        if value not in SUPPORTED_DRIVERS:
            raise DriverUnavailable(
                f"{DRIVER_ENV} 只能为 " + " 或 ".join(SUPPORTED_DRIVERS) + f"，当前为 {value}")
        return value
    # A packaged build is the product and uses the patched driver. A source
    # checkout keeps the plain one so unit tests and local debugging stay
    # deterministic; XUZUO_DRIVER overrides either case.
    if getattr(sys, "frozen", False) and _installed(PREFERRED_DRIVER):
        return PREFERRED_DRIVER
    return FALLBACK_DRIVER


def available():
    """Report whether the selected package is importable without importing it."""
    try:
        name = selected_name()
    except DriverUnavailable:
        return False
    return _installed(name)


def describe():
    """Return the active driver for the health page and the first log line."""
    try:
        name = selected_name()
    except DriverUnavailable as exc:
        return {"name": None, "available": False, "message": str(exc)}
    installed = _installed(name)
    return {"name": name, "available": installed, "message": "" if installed else dependency_message()}


def sync_api():
    """Import the selected package's synchronous API module."""
    name = selected_name()
    try:
        return importlib.import_module(f"{name}.sync_api")
    except ModuleNotFoundError as exc:
        raise DriverUnavailable(f"当前缺少自动投稿组件 {name}，请先安装项目发布依赖") from exc


def sync_playwright():
    """Start the selected driver; used as ``with sync_playwright() as driver``."""
    return sync_api().sync_playwright()


_CDP_TIMEOUT_SUPPORT = {}


def supports_cdp_timeout(session):
    """Report whether this driver build accepts a timeout on a CDP command."""
    key = type(session)
    cached = _CDP_TIMEOUT_SUPPORT.get(key)
    if cached is None:
        try:
            cached = "timeout" in inspect.signature(session.send).parameters
        except (TypeError, ValueError):
            cached = False
        _CDP_TIMEOUT_SUPPORT[key] = cached
    return cached


def cdp_send(session, method, parameters=None, *, timeout_ms=None):
    """Send one CDP command through the selected driver.

    Playwright 1.65 accepts a timeout here and the 1.64 fork does not, so the
    keyword is only passed when the installed build actually declares it.
    """
    if timeout_ms is not None and supports_cdp_timeout(session):
        return session.send(method, parameters, timeout=timeout_ms)
    return session.send(method, parameters)


def dependency_message():
    """Human readable reason for a missing or unusable driver."""
    try:
        name = selected_name()
    except DriverUnavailable as exc:
        return str(exc)
    return f"缺少自动投稿组件 {name}，请先安装项目发布依赖"


def __getattr__(name):
    """Expose the selected package's exception types as module attributes."""
    if name in {"Error", "TimeoutError"}:
        return getattr(sync_api(), name)
    raise AttributeError(name)
