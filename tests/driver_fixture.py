"""Name the sync API module the workbench resolves in this test process.

Tests that stand a fake driver in for the real one must register it under the
same module name production imports, which depends on the selected driver.
"""

from workbench import browser_driver


SYNC_API = f"{browser_driver.selected_name()}.sync_api"