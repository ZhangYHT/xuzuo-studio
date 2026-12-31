# Build from the source entry point and an explicit static-resource allowlist.
# No workspace data, browser profiles, screenshots or test fixtures are inputs.
from importlib.metadata import distribution, PackageNotFoundError
from pathlib import Path
import os
import runpy
import sys

from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable,
    VarFileInfo, VarStruct, VSVersionInfo,
)

project = Path(SPECPATH).resolve().parent
identity = runpy.run_path(str(project / "workbench" / "version.py"))
app_id, version = identity["APP_ID"], identity["VERSION"]
numeric_version = tuple(int(part) for part in version.split("."))
numeric_version = (numeric_version + (0, 0, 0, 0))[:4]

resources = runpy.run_path(str(project / "packaging" / "runtime_resources.py"))["ssl_resources"]()
for licence in sorted((project / "licenses").glob("*")):
    if licence.is_file():
        resources.append((str(licence), "licenses/third-party"))
# The public repository does not bundle a company CA. Deployments that use a
# private CA point XUZUO_COLLECTION_CA at a PEM file in the runtime environment.
native_candidate = os.environ.get("XUZUO_NATIVE_CANDIDATE_BUILD") == "1"
native_release = os.environ.get("XUZUO_NATIVE_RELEASE_BUILD") == "1"
if native_candidate and native_release:
    raise RuntimeError("Select one native package edition")
if native_candidate:
    resources.append((str(project / "packaging" / "native-candidate.marker"), "workbench"))

python_license = Path(sys.base_prefix) / "LICENSE.txt"
if python_license.is_file():
    resources.append((str(python_license), "licenses/python"))
for package in ("pyinstaller", "playwright", "patchright", "greenlet", "pyee", "av", "pillow"):
    try:
        installed = distribution(package)
    except PackageNotFoundError:
        continue
    for entry in installed.files or []:
        if (entry.name.upper().startswith(("LICENSE", "COPYING", "NOTICE")) or
                any(part.lower() == "licenses" for part in entry.parts)):
            source = Path(installed.locate_file(entry))
            if source.is_file():
                resources.append((str(source), f"licenses/{package}"))

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=numeric_version, prodvers=numeric_version,
                      mask=0x3F, flags=0, OS=0x40004, fileType=0x1, subtype=0, date=(0, 0)),
    kids=[StringFileInfo([StringTable("040904B0", [
        StringStruct("FileDescription", "序作本地投稿工作台"),
        StringStruct("FileVersion", version),
        StringStruct("InternalName", app_id),
        StringStruct("OriginalFilename", app_id + ".exe"),
        StringStruct("ProductName", "序作"),
        StringStruct("ProductVersion", version),
    ])]), VarFileInfo([VarStruct("Translation", [1033, 1200])])],
)

analysis = Analysis(
    [str(project / "launcher.py")], pathex=[str(project)],
    binaries=[], datas=resources,
    hiddenimports=["playwright.sync_api", "patchright.sync_api"],
    hookspath=[], hooksconfig={}, runtime_hooks=[
        str(project / "packaging" / "native_release_rthook.py")
    ] if native_release else [],
    excludes=["pytest", "IPython", "tests", "tkinter", "_tkinter"],
    noarchive=False,
)
dependency_root = Path(next((entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep) if entry),
                                    sys.base_prefix))
analysis.binaries = runpy.run_path(str(project / "packaging" / "runtime_resources.py"))["native_binaries"](
    analysis.binaries, dependency_root, project, version)
archive = PYZ(analysis.pure)
executable = EXE(
    archive, analysis.scripts, [], exclude_binaries=True,
    name=app_id, debug=False, bootloader_ignore_signals=False,
    strip=False, upx=False, console=False, version=version_info,
    icon=str(project / "packaging" / "assets" / "xuzuo.ico"),
    disable_windowed_traceback=False,
)
bundle = COLLECT(executable, analysis.binaries, analysis.datas,
                 strip=False, upx=False, name=app_id)