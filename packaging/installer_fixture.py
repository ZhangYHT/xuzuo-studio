"""Exercise the Inno lifecycle with a generated Windows registration."""

import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from smoke import audit_bundle
from installer_inventory import generate
from native_candidate_smoke import seed_legacy_fixture
from verify_release import verify_edition
from workbench.version import APP_ID, NATIVE_CANDIDATE_ID, VERSION


PROJECT = Path(__file__).resolve().parents[1]
REGISTRATION = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
NAMESPACE = "XuzuoInstallerFixture-"
SILENT = ("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART")


def require(predicate, message):
    if not predicate:
        raise RuntimeError(message)


def fixture_template(template, namespace, fallback):
    """Keep setup logic and payload intact while redirecting its host identity."""
    require(re.fullmatch(NAMESPACE + r"[a-f0-9]{32}", namespace) is not None, "Invalid fixture identity")
    require(not any(character in str(fallback) for character in "\r\n{}"), "Invalid fixture directory")
    replacements = {
        "Compression=lzma2\n": "Compression=lzma2/fast\n",
        '"{group}\\{#ShortcutName}"': '"{app}\\fixture-shortcuts\\{#ShortcutName}"',
        '"{group}\\{#StopShortcutName}"': '"{app}\\fixture-shortcuts\\{#StopShortcutName}"',
        '"{autodesktop}\\{#ShortcutName}"': '"{app}\\fixture-shortcuts\\desk\\{#ShortcutName}"',
    }
    for identity, name in ((APP_ID, "序作"), (NATIVE_CANDIDATE_ID, "序作 原生候选")):
        replacements.update({
            f"AppId={identity}\n": f"AppId={namespace}\n",
            f"AppMutex=Local\\{identity}\n": f"AppMutex=Local\\{namespace}\n",
            f"AppName={name}\n": f"AppName={namespace}\n",
            f"UninstallDisplayName={name}\n": f"UninstallDisplayName={namespace}\n",
            f"DefaultGroupName={name}\n": f"DefaultGroupName={namespace}\n",
            f"DefaultDirName={{localappdata}}\\Programs\\{identity}\n": f"DefaultDirName={fallback}\n",
            f"'Software\\{identity}'": f"'Software\\{namespace}'",
        })
    for original, isolated in replacements.items():
        require(template.count(original) == 1, f"Unexpected installer fixture substitution: {original}")
        template = template.replace(original, isolated, 1)
    require("[Registry]" not in template and "[UninstallDelete]" not in template
            and "{group}" not in template and "{autodesktop}" not in template
            and "postinstall skipifsilent" in template, "Installer has actions outside the fixture scope")
    return template


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_snapshot(directory, names=None):
    if names is None:
        names = [path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file()]
    return {name: digest(directory / name) for name in names}


def compile_setup(compiler, template, source, destination, version, edition=None):
    # The production script references branded assets relative to its own
    # directory. The fixture compiles a copy in a temporary directory, so keep
    # the compiler inputs alongside that copy.
    assets = Path(__file__).resolve().parent / "assets"
    isolated_assets = template.parent / "assets"
    if assets.is_dir() and not isolated_assets.exists():
        shutil.copytree(assets, isolated_assets)
    destination.mkdir()
    define = ["/D" + edition + "=1"] if edition else []
    inventory, bootstrap = destination / "install-files.txt", destination / "previous-files.txt"
    generate(source, inventory, bootstrap)
    subprocess.run([str(compiler), "/Qp", "/NI", "/NS", f"/DAppVersion={version}", f"/DSourceDir={source}",
                    f"/DOutputDir={destination}", f"/DOwnedInventory={inventory}", f"/DBootstrapInventory={bootstrap}",
                    *define, str(template)], check=True, timeout=390,
                   creationflags=subprocess.CREATE_NO_WINDOW)
    candidates = list(destination.glob("*.exe"))
    require(len(candidates) == 1, "Inno did not produce a unique fixture installer")
    return candidates[0]


def register_directory(name, path):
    import winreg

    registry_key = "Software\\" + name
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, registry_key, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "DataDirectory", 0, winreg.REG_SZ, str(path))
    return registry_key


def registration(name):
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{REGISTRATION}\{name}_is1", 0,
                           winreg.KEY_QUERY_VALUE | winreg.KEY_WOW64_64KEY) as key:
            return {field: winreg.QueryValueEx(key, field)[0] for field in
                    ("DisplayVersion", "Inno Setup: App Path", "UninstallString")}
    except FileNotFoundError:
        return None


def command_args(value):
    args_count = ctypes.c_int()
    parse = ctypes.WinDLL("shell32", use_last_error=True).CommandLineToArgvW
    parse.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    parse.restype = ctypes.POINTER(wintypes.LPWSTR)
    memory = parse(value, ctypes.byref(args_count))
    if not memory:
        raise ctypes.WinError(ctypes.get_last_error())
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [wintypes.HLOCAL]
    free.restype = wintypes.HLOCAL
    try:
        return [memory[index] for index in range(args_count.value)]
    finally:
        free(memory)


def _shortcut_text_variants(text):
    values = [text.encode("utf-16-le", "ignore")]
    for codec in ("mbcs", "cp936", "utf-8"):
        try:
            values.append(text.encode(codec, "ignore"))
        except LookupError:
            continue
    return values


def shortcut_parameters(root):
    """Read shortcut metadata; fall back to raw link strings in non-interactive sessions."""
    paths = sorted((root / "fixture-shortcuts").rglob("*.lnk"))
    reader = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$shell = New-Object -ComObject WScript.Shell
$results = @(Get-ChildItem -LiteralPath $env:XUZUO_FIXTURE_LINKS -Recurse -File -Filter '*.lnk' | ForEach-Object {
    $shortcut = $shell.CreateShortcut($_.FullName)
    [pscustomobject]@{ name=$_.BaseName; target=$shortcut.TargetPath; arguments=$shortcut.Arguments }
})
ConvertTo-Json -InputObject $results -Compress
"""
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    environment = {**os.environ, "XUZUO_FIXTURE_LINKS": str(root / "fixture-shortcuts")}
    com_links = []
    try:
        result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", reader],
                                env=environment, capture_output=True,
                                check=True, encoding="utf-8", timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        com_links = json.loads(result.stdout) if result.stdout.strip() else []
    except (subprocess.SubprocessError, ValueError, OSError):
        com_links = []
    # Shell COM objects return empty targets in non-interactive runner sessions.
    if os.environ.get("XUZUO_FIXTURE_RAW_LINKS") != "1" and com_links and all(link.get("target") for link in com_links):
        return sorted(com_links, key=lambda link: link["name"])
    return [{"name": path.stem, "target": "", "arguments": "", "raw": path.read_bytes()} for path in paths]


def shortcuts_equivalent(links, installed, workspace, candidate):
    if len(links) != 3 or sorted(link["name"] for link in links) != ["序作", "序作", "退出序作工作台"]:
        return False
    for link in links:
        if link["name"].startswith("退出"):
            extra = ["--headless", "--stop"]
        elif candidate:
            extra = ["--native-desktop", str(installed / "native/Xuzuo.Desktop.exe"), "--no-workers"]
        else:
            extra = []
        if not shortcut_matches(link, installed, workspace, extra):
            return False
    return True


def shortcut_matches(link, installed, workspace, extra):
    expected = os.path.normcase(str((installed / "XuzuoStudio.exe").resolve()))
    tokens = ["--saved-workspace", "--data-dir", str(workspace), *extra]
    if link.get("target"):
        return (os.path.normcase(str(Path(link["target"]).resolve())) == expected
                and all(part in (link.get("arguments") or "") for part in tokens))
    raw = link.get("raw", b"")
    variants = _shortcut_text_variants(str(installed / "XuzuoStudio.exe"))
    return any(value in raw for value in variants) and all(
        any(value in raw for value in _shortcut_text_variants(token)) for token in tokens)


@contextmanager
def active_mutex(namespace):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    mutex = kernel.CreateMutexW(None, False, "Local\\" + namespace)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel.CloseHandle(mutex)


def run_setup(setup, fixture, phase, *flags, check=True):
    return subprocess.run([str(setup), *SILENT, "/SP-", "/TASKS=desktopicon", "/LANG=chinesesimp",
                           f"/LOG={fixture / (phase + '.log')}", *flags], check=check, timeout=45,
                          creationflags=subprocess.CREATE_NO_WINDOW)


def uninstall_fixture(namespace, fixture, allowed):
    info = registration(namespace)
    if info is None:
        return
    uninstaller = Path(command_args(info["UninstallString"])[0]).resolve(strict=True)
    require(uninstaller.parent in allowed and uninstaller.is_relative_to(fixture)
            and re.fullmatch(r"unins\d+\.exe", uninstaller.name), "Unexpected fixture uninstaller path")
    subprocess.run([str(uninstaller), *SILENT, f"/LOG={fixture / 'uninstall.log'}"], check=True,
                   timeout=35, creationflags=subprocess.CREATE_NO_WINDOW)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if registration(namespace) is None and not uninstaller.exists():
            return
        time.sleep(0.1)
    raise RuntimeError("Fixture uninstaller has not released its registration and executable")


def validate(fixture, compiler, bundle, manifest):
    import winreg

    candidate = manifest["channel"] == "native-candidate"
    namespace = NAMESPACE + uuid4().hex
    installed = fixture / "首次安装 工作台"
    dummy = fixture / "虚构工作区 数据"
    default = fixture / "后续默认安装"
    conflicting = fixture / "虚构另一版 安装"
    template = fixture / "fixture.iss"
    original = PROJECT / "packaging/XuzuoStudio.iss"
    template.write_text(fixture_template(original.read_text(encoding="utf-8-sig"), namespace, default), encoding="utf-8-sig")
    shutil.copyfile(original.with_name("install-notes.txt"), template.with_name("install-notes.txt"))
    shutil.copyfile(original.with_name("installer_cleanup.iss"), template.with_name("installer_cleanup.iss"))
    baseline = fixture / "baseline"
    baseline.mkdir()
    (baseline / "XuzuoStudio.exe").write_bytes(b"Generated initial-install marker\r\n")
    retired = Path("_internal/fixture-retired.dll")
    changed = Path("_internal/fixture-modified.dll")
    unknown = Path("_internal/fixture-user-file.txt")
    (baseline / retired.parent).mkdir(parents=True)
    for name in (retired, changed):
        (baseline / name).write_bytes(b"Generated baseline program component")
    if candidate:
        marker = baseline / "_internal/workbench/native-candidate.marker"
        marker.parent.mkdir(parents=True)
        marker.write_text(NATIVE_CANDIDATE_ID + "\n", encoding="utf-8")
    previous = compile_setup(compiler, template, baseline, fixture / "setup-old", "0.0.1",
                           "NativeCandidate" if candidate else "NativeRelease")
    upgrade = compile_setup(compiler, template, bundle, fixture / "setup-native", VERSION,
                            "NativeCandidate" if candidate else "NativeRelease")
    payload = file_snapshot(bundle, audit_bundle(bundle))
    require(set(payload) == set(manifest["bundle_files"]), "Frozen manifest does not match its source bundle")
    require(all(payload[asset["path"]] == asset["sha256"] for asset in manifest["native_files"]), "Native payload differs from its manifest")

    seed_legacy_fixture(dummy)
    generated_data = file_snapshot(dummy)
    require(registration(namespace) is None, "Generated fixture identity is already present")
    key = register_directory(namespace, dummy)
    try:
        conflicting.mkdir()
        (conflicting / "XuzuoStudio.exe").write_bytes(b"Generated incompatible installation\r\n")
        if not candidate:
            marker = conflicting / "_internal/workbench/native-candidate.marker"
            marker.parent.mkdir(parents=True)
            marker.write_text(NATIVE_CANDIDATE_ID + "\n", encoding="utf-8")
        conflicting_files = file_snapshot(conflicting)
        refusal = run_setup(upgrade, fixture, "guard-refused", f"/DIR={conflicting}", check=False)
        require(refusal.returncode != 0 and registration(namespace) is None and
                file_snapshot(conflicting) == conflicting_files,
                "Installer accepted a folder occupied by an incompatible edition")
        run_setup(previous, fixture, "install", f"/DIR={installed}")
        (installed / changed).write_bytes(b"Changed by fixture user")
        (installed / unknown).write_bytes(b"Owned by fixture user")
        before = registration(namespace)
        require(before is not None and before["DisplayVersion"] == "0.0.1"
                and Path(before["Inno Setup: App Path"]).resolve() == installed,
                "Initial setup did not register the fixture directory")
        require((installed / "XuzuoStudio.exe").read_bytes() == (baseline / "XuzuoStudio.exe").read_bytes(),
                "Initial setup did not install the generated marker")
        with active_mutex(namespace):
            blocked = run_setup(upgrade, fixture, "mutex-refused", check=False)
        require(blocked.returncode != 0 and registration(namespace) == before, "Installer ignored a running fixture mutex")

        # Omitting /DIR exercises Inno's previous installation lookup.
        run_setup(upgrade, fixture, "upgrade")
        after = registration(namespace)
        require(after is not None and after["DisplayVersion"] == VERSION
                and Path(after["Inno Setup: App Path"]).resolve() == installed and not default.exists(),
                "Upgrade did not reuse the registered fixture directory")
        require(payload == file_snapshot(installed, payload), "Installed payload differs from the audited bundle")
        require(not (installed / retired).exists() and (installed / changed).read_bytes() == b"Changed by fixture user" and
                (installed / unknown).read_bytes() == b"Owned by fixture user", "Upgrade retired the wrong files")
        links = shortcut_parameters(installed)
        require(len(links) == 3 and sorted(link["name"] for link in links) == ["序作", "序作", "退出序作工作台"],
                "Installed shortcuts have unexpected names or count: " + json.dumps(
                    [link["name"] for link in links], ensure_ascii=False))
        for link in links:
            app = []
            if link["name"].startswith("退出"):
                app = ["--headless", "--stop"]
            elif candidate:
                app = ["--native-desktop", str(installed / "native/Xuzuo.Desktop.exe"), "--no-workers"]
            require(shortcut_matches(link, installed, dummy, app),
                    "Installed shortcut lost the frozen launcher, fixture workspace or startup mode: "
                    + json.dumps({key: value for key, value in link.items() if key != "raw"}, ensure_ascii=False))
        subprocess.run([str(installed / "native/Xuzuo.Desktop.exe"), "--check-packaged-runtime"], check=True,
                       timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)

        if not candidate:
            run_setup(previous, fixture, "reinstall-previous")
            restored = registration(namespace)
            require(restored == before and (installed / "XuzuoStudio.exe").read_bytes() ==
                    (baseline / "XuzuoStudio.exe").read_bytes()
                    and shortcuts_equivalent(shortcut_parameters(installed), installed, dummy, candidate),
                    "Reinstalling the previous edition changed the installation directory or shortcuts")
            require(not (installed / "native/Xuzuo.Desktop.exe").exists(), "Reinstall retained a retired native apphost")
        uninstall_fixture(namespace, fixture, {installed})
        require(all(not (installed / name).exists() for name in payload) and
                not list((installed / "fixture-shortcuts").rglob("*.lnk")), "Uninstall retained fixture application files")
        require(file_snapshot(dummy) == generated_data, "Installer or uninstaller changed the generated workspace")
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as saved:
            require(winreg.QueryValueEx(saved, "DataDirectory") == (str(dummy), winreg.REG_SZ),
                    "Uninstall removed the generated workspace preference")
        return {"version": VERSION, "channel": manifest["channel"], "fixture_app_id": namespace,
                "protected_product_app_id_used": False, "initial_install": True,
                "incompatible_edition_protected": True, "running_mutex_blocks_upgrade": True,
                "upgrade_reused_install_directory": True, "installed_files_verified": len(payload),
                "shortcuts_verified": len(links), "installed_native_runtime": True,
                "previous_reinstall_reused_install_directory": True if not candidate else None,
                "uninstaller_removed_payload_and_registration": registration(namespace) is None,
                "workspace_and_preference_preserved": True, "workers_started": False}
    finally:
        try:
            uninstall_fixture(namespace, fixture, {installed, default, conflicting})
        finally:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--iscc", type=Path, default=PROJECT / "output/tools/inno/ISCC.exe")
    parser.add_argument("--fixture-root", type=Path, help="Optional new directory for generated installer test files")
    args = parser.parse_args()
    require(os.name == "nt", "Inno lifecycle acceptance requires Windows")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    edition = manifest["channel"]
    identity = {"native-candidate": NATIVE_CANDIDATE_ID, "native-release": APP_ID}.get(edition)
    require(identity is not None and manifest["version"] == VERSION and manifest["installer_app_id"] == identity
            and manifest["background_workers"] is (edition == "native-release"), "Select a matching native package manifest")
    if args.fixture_root is None:
        output = (PROJECT / "output/installer-fixtures").resolve()
        require(output.is_relative_to(PROJECT.resolve()), "The installer fixture output is outside the project")
        output.mkdir(parents=True, exist_ok=True)
    else:
        output = args.fixture_root.resolve()
        require(output.parent.is_dir() and not output.exists(), "Select a new installer fixture directory")
        output.mkdir()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    bundle = args.bundle.resolve(strict=True)
    verify_edition(bundle, edition)
    # Inno uninstallers can hand the log file to a helper process that outlives
    # the parent; leftover temp files must not fail the acceptance run.
    with TemporaryDirectory(prefix="inno-", dir=output, ignore_cleanup_errors=True) as temporary:
        fixture = Path(temporary).resolve()
        require(fixture.is_relative_to(output), "The generated fixture escaped its output root")
        report = validate(fixture, args.iscc.resolve(strict=True), bundle, manifest)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()