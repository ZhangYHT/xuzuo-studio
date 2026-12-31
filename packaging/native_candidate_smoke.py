"""Audit the packaged Avalonia runtime and try a frozen upgrade on generated data."""

import argparse
import filecmp
from base64 import b64decode
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4
from xml.etree import ElementTree

from smoke import audit_bundle
from verify_release import verify_edition
from workbench.runtime import remember_workspace, request_activation, running_instance
from workbench.store import Store
from workbench.version import APP_ID, NATIVE_CANDIDATE_ID, VERSION
from workbench.workspace import SCHEMA, inspect_workspace, readonly


RUNTIME_FILES = {
    "Xuzuo.Desktop.exe", "Xuzuo.Desktop.dll", "Xuzuo.Desktop.runtimeconfig.json", "Xuzuo.Desktop.deps.json",
    "Avalonia.Base.dll", "Avalonia.Win32.dll", "Avalonia.Skia.dll", "libSkiaSharp.dll",
    "coreclr.dll", "hostfxr.dll", "hostpolicy.dll", "System.Private.CoreLib.dll",
}


def native_runtime(directory):
    for name in RUNTIME_FILES:
        if not (directory / name).is_file():
            raise RuntimeError(f"Missing Windows runtime file: {name}")
    if any(path.name.startswith("Xuzuo.Desktop.Smoke") for path in directory.rglob("*")):
        raise RuntimeError("An offline fixture was included in the native runtime")
    config = json.loads((directory / "Xuzuo.Desktop.runtimeconfig.json").read_text(encoding="utf-8"))
    versions = {framework["name"]: framework["version"] for framework in config["runtimeOptions"]["includedFrameworks"]}
    dependencies = json.loads((directory / "Xuzuo.Desktop.deps.json").read_text(encoding="utf-8"))
    if (not dependencies["runtimeTarget"]["name"].endswith("/win-x64")
            or not versions.get("Microsoft.NETCore.App")):
        raise RuntimeError("The native apphost requires a pinned self-contained win-x64 runtime")
    return versions, dependencies["libraries"]


def verify_smoke_runtime(product, smoke, runtime):
    config = json.loads((smoke.parent / "Xuzuo.Desktop.Smoke.runtimeconfig.json").read_text(encoding="utf-8"))
    frameworks = config["runtimeOptions"].get("includedFrameworks", [])
    if {item["name"]: item["version"] for item in frameworks} != runtime:
        raise RuntimeError("Smoke must use the same self-contained runtime as the staged product")
    for name in RUNTIME_FILES:
        if not filecmp.cmp(product / name, smoke.parent / name, shallow=False):
            raise RuntimeError(f"Smoke runtime differs from the staged product: {name}")


def copy_package_notices(directory, cache, packages):
    notices = directory / "licenses"
    notices.mkdir(exist_ok=True)
    metadata = {}
    for package, fields in packages.items():
        if fields["type"] not in {"package", "runtimepack"}:
            continue
        name, version = package.removeprefix("runtimepack.").split("/", 1)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name) or not re.fullmatch(r"[0-9][a-zA-Z0-9_.+-]*", version):
            raise RuntimeError("Invalid runtime package name in dependency manifest")
        package_root = cache / name.lower() / version
        spec = package_root / (name.lower() + ".nuspec")
        content = ElementTree.parse(spec).getroot().find("{*}metadata")
        license_element = content.find("{*}license")
        entry = {"license": license_element.text if license_element is not None else None,
                 "copyright": content.findtext("{*}copyright"),
                 "license_url": content.findtext("{*}licenseUrl"), "notices": []}
        for notice in sorted(package_root.iterdir()):
            if notice.is_file() and re.match(r"(?i)^(license(\..*)?|copying(\..*)?|.*notice.*\.(txt|md))$", notice.name):
                target = notices / name / notice.name
                target.parent.mkdir(exist_ok=True)
                shutil.copyfile(notice, target)
                entry["notices"].append(target.relative_to(notices).as_posix())
        metadata[package] = entry
    (notices / "packages.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")


class OfflineCredentials:
    def get(self, key):
        return None


def seed_legacy_fixture(data):
    with patch("workbench.workspace.SCHEMA", SCHEMA - 1):
        store = Store(data, credentials=OfflineCredentials(), browser_available=True)
    account = store.add_account({"name": "虚构候选升级账号"})
    store.integration.bind_account(account, {"handle": "native_candidate_fixture", "expected_revision": 1})
    asset = uuid4().hex
    media = data / "media" / (asset + ".png")
    media.parent.mkdir(exist_ok=True)
    media.write_bytes(b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/mWoAAAAASUVORK5CYII="))
    store.register_assets([{"id": asset, "file": media.name, "name": "虚构稿件.png", "mime": "image/png"}])
    work = store.create_work({"body": "虚构候选升级稿件", "account_id": account, "asset_ids": [asset]})
    plan = store.create_plan({"work_id": work["id"], "expected_revision": work["revision"], "idempotency_key": uuid4().hex})
    store.start_plan(plan["id"], {"expected_revision": 1})
    marker = data / "profiles" / account / "fixture.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("fictional profile files", encoding="utf-8")
    return store.workspace_id, plan["id"], marker, media


def wait_for_workspace(data, process):
    deadline = time.monotonic() + 25
    while process.poll() is None and time.monotonic() < deadline:
        if running := running_instance(data):
            return running
        time.sleep(0.1)
    raise RuntimeError(f"Frozen native sidecar did not open its saved workspace (exit {process.poll()})")


def catalog_counts(path, plan):
    with closing(readonly(path)) as db:
        return {
            "schema": db.execute("PRAGMA user_version").fetchone()[0],
            "accounts": db.execute("SELECT count(*) FROM accounts").fetchone()[0],
            "works": db.execute("SELECT count(*) FROM drafts").fetchone()[0],
            "receipts": db.execute("SELECT count(*) FROM receipts").fetchone()[0],
            "attempts": db.execute("SELECT count(*) FROM execution_attempts").fetchone()[0],
            "plan_authorized": db.execute("SELECT execution_authorized FROM tasks WHERE id=?", (plan,)).fetchone()[0],
        }


def upgrade_smoke(bundle, fixture, temporary):
    data = temporary / "moved-fictional-data"
    configured = temporary / "former-fictional-data"
    environment = {**os.environ, "LOCALAPPDATA": str(temporary / "local-appdata")}
    identity, plan, marker, media = seed_legacy_fixture(data)
    with patch.dict(os.environ, {"LOCALAPPDATA": environment["LOCALAPPDATA"]}):
        # A candidate must never follow the ordinary edition's saved location.
        remember_workspace(temporary / "unavailable-ordinary-workspace", configured, "f" * 32)
        with patch("workbench.runtime.is_native_candidate", return_value=True):
            remember_workspace(data, configured, identity)
    previous = inspect_workspace(data)
    baseline = catalog_counts(previous["path"], plan)
    if not baseline["plan_authorized"] or baseline["attempts"]:
        raise RuntimeError("Generated upgrade fixture did not hold one unclaimed legacy grant")

    executable = bundle / (APP_ID + ".exe")
    launch = [str(executable), "--saved-workspace", "--data-dir", str(configured)]
    native = [*launch, "--native-desktop", str(fixture), "--port", "0"]
    stop = [*launch, "--headless", "--stop"]
    options = {"cwd": temporary, "env": environment, "creationflags": subprocess.CREATE_NO_WINDOW,
               "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    process = subprocess.Popen(native, **options)
    try:
        first = wait_for_workspace(data, process)
        if first["version"] != VERSION:
            raise RuntimeError("Frozen native sidecar reported the wrong release version")
        subprocess.run(native, check=True, timeout=20, **options)
        if running_instance(data) != first or not request_activation(data, first["pid"]):
            raise RuntimeError("Frozen native launcher did not reuse the same service")
        signal = data / ".runtime" / "activate.json"
        deadline = time.monotonic() + 12
        while signal.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if signal.exists() or process.poll() is not None:
            raise RuntimeError("The frozen launcher did not receive native window readiness")
        opener = build_opener(ProxyHandler({}))
        token = (data / ".runtime" / "workspace-token").read_text(encoding="utf-8").strip()
        auth = {"X-Workspace-Token": token}
        with opener.open(Request(first["url"] + "/api/v4/overview", headers=auth), timeout=5) as response:
            overview = json.load(response)
        if (overview["accounts"], overview["works"]) != (1, 1):
            raise RuntimeError("Frozen native service did not read the generated account and draft")
        with opener.open(Request(first["url"] + "/api/v4/workspace-changes", headers=auth), timeout=5) as response:
            if json.load(response)["dispatch_mode"] != "isolated":
                raise RuntimeError("Frozen candidate did not enforce the isolated worker mode")
        subprocess.run(stop, check=True, timeout=20, **options)
        if process.wait(timeout=15) != 0:
            raise RuntimeError("Frozen native service did not exit cleanly")
    finally:
        if process.poll() is None:
            try:
                subprocess.run(stop, check=False, timeout=15, **options)
            except (OSError, subprocess.TimeoutExpired):
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=5)

    current = inspect_workspace(data)
    upgraded = catalog_counts(current["path"], plan)
    if current["id"] != identity or configured.exists() or (data / ".runtime" / "instance.json").exists():
        raise RuntimeError("Saved workspace identity, location or shutdown was not preserved")
    if marker.read_text(encoding="utf-8") != "fictional profile files":
        raise RuntimeError("The fictional account profile was changed")
    if upgraded != {**baseline, "schema": SCHEMA, "plan_authorized": 0}:
        raise RuntimeError("Prepared native upgrade did not keep the catalog while disarming old grants")

    subprocess.run([*launch, "--headless", "--rollback-report"], check=True, timeout=20, **options)
    report = json.loads((data / "logs" / "rollback-report.json").read_text(encoding="utf-8"))
    if not report["previous_generation"] or report["post_upgrade_activity"]:
        raise RuntimeError("Updated native package does not have a clean previous-generation snapshot")
    rollback = temporary / "fictional-rollback-copy"
    subprocess.run([*launch, "--headless", "--restore-previous-to", str(rollback)], check=True, timeout=20, **options)
    if catalog_counts(inspect_workspace(rollback)["path"], plan) != {**baseline, "plan_authorized": 0}:
        raise RuntimeError("Rollback did not produce a separate, disarmed copy of the previous fixture")
    if catalog_counts(current["path"], plan) != upgraded or (rollback / "media" / media.name).read_bytes() != media.read_bytes():
        raise RuntimeError("Rollback changed the upgraded catalog")
    return {"saved_workspace_preserved": True, "candidate_preferences_isolated": True,
            "single_instance": True, "native_pipe_ready": True,
            "graceful_stop": True, "old_grants_disarmed": True, "rollback_copy_preserved": True,
            "background_workers_started": False, "execution_attempts": upgraded["attempts"]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("packages", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--production", action="store_true")
    args = parser.parse_args()
    bundle = args.bundle.resolve()
    edition = "native-release" if args.production else "native-candidate"
    identity = APP_ID if args.production else NATIVE_CANDIDATE_ID
    verify_edition(bundle, edition)
    runtime, packages = native_runtime(bundle / "native")
    verify_smoke_runtime(bundle / "native", args.fixture, runtime)
    copy_package_notices(bundle / "native", args.packages, packages)
    files = audit_bundle(bundle)
    env = {**os.environ, "DOTNET_MULTILEVEL_LOOKUP": "0"}
    subprocess.run([str(bundle / "native" / "Xuzuo.Desktop.exe"), "--check-packaged-runtime"],
                   env=env, check=True, timeout=25, creationflags=subprocess.CREATE_NO_WINDOW)
    if args.production:
        # The full production launcher owns the real Windows app mutex. Exercise
        # that lifecycle through the separately registered Inno and source fixtures.
        subprocess.run([str(bundle / (APP_ID + ".exe")), "--version"], env=env, check=True,
                       timeout=25, creationflags=subprocess.CREATE_NO_WINDOW)
        checks = {"embedded_native_default_verified": True, "frozen_launcher_loaded": True}
    else:
        with TemporaryDirectory(prefix="native-upgrade-", dir=args.report.parent) as temporary:
            checks = upgrade_smoke(bundle, args.fixture.resolve(), Path(temporary))
    output = {"version": VERSION, "installer_app_id": identity, "runtime": runtime, "visual_runtime_loaded": True,
              "bundle_files": len(files), "checks": checks}
    args.report.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
