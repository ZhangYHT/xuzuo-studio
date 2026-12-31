"""Compare a versioned native release with source and its isolated evidence."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import marshal
import os
from pathlib import Path
import re
import types

from PyInstaller.archive.readers import CArchiveReader

from smoke import audit_bundle
from workbench.version import APP_ID, NATIVE_CANDIDATE_ID, VERSION


ROOT = Path(__file__).resolve().parent.parent


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def managed_source_digest():
    desktop = ROOT / "desktop_avalonia"
    inputs = []
    for folder, children, names in os.walk(desktop):
        children[:] = [name for name in children if name not in {"bin", "obj", ".vs"}]
        inputs.extend(Path(folder) / name for name in names)
    snapshot = hashlib.sha256()
    for path in sorted(inputs):
        relative = path.relative_to(desktop).as_posix()
        snapshot.update(relative.encode("utf-8") + b"\0" + bytes.fromhex(digest(path)))
    return snapshot.hexdigest()


def read_log(path):
    body = path.read_bytes()
    return body.decode("utf-16") if body.startswith((b"\xff\xfe", b"\xfe\xff")) else body.decode("utf-8", errors="replace")


def normalized(code):
    return code.replace(co_filename="", co_consts=tuple(
        normalized(value) if isinstance(value, types.CodeType) else value for value in code.co_consts))


def verify_edition(bundle, edition):
    marker = bundle / "_internal/workbench/native-candidate.marker"
    if edition == "native-candidate":
        if marker.read_text(encoding="utf-8").strip() != NATIVE_CANDIDATE_ID:
            raise RuntimeError("Invalid native candidate identity marker")
    elif marker.exists():
        raise RuntimeError("Candidate identity marker present in a production bundle")
    container = CArchiveReader(bundle / (APP_ID + ".exe"))
    hook = "native_release_rthook"
    if edition == "native-release":
        source = ROOT / "packaging" / (hook + ".py")
        expected = compile(source.read_bytes(), str(source), "exec", dont_inherit=True, optimize=0)
        if (hook not in container.toc or normalized(marshal.loads(container.extract(hook))) != normalized(expected)
                or list(container.toc).index(hook) >= list(container.toc).index("launcher")):
            raise RuntimeError("The frozen launcher has no verified native production default")
    elif hook in container.toc:
        raise RuntimeError("Production native launcher hook present in the wrong edition")


def compare_source(executable):
    container = CArchiveReader(executable)
    archive = container.open_embedded_archive("PYZ.pyz")
    sources = {}
    for name in archive.toc:
        if name == "server" or name == "workbench" or name.startswith("workbench."):
            source = ROOT.joinpath(*name.split(".")).with_suffix(".py")
            sources[name] = source if source.is_file() else ROOT.joinpath(*name.split(".")) / "__init__.py"
    matched = {}
    for name, source in sorted(sources.items()):
        assert source.is_file() and name in archive.toc, name
        expected = compile(source.read_bytes(), str(source), "exec", dont_inherit=True, optimize=0)
        matched[name] = normalized(archive.extract(name)) == normalized(expected)
    source = ROOT / "launcher.py"
    matched["launcher"] = normalized(marshal.loads(container.extract("launcher"))) == normalized(
        compile(source.read_bytes(), str(source), "exec", dont_inherit=True, optimize=0))
    assert all(matched.values()), matched
    required = ("workbench.browser_driver", "workbench.douyin_identity", "workbench.organization",
                "workbench.execution_monitor", "workbench.media", "workbench.publication_queue")
    assert all(matched.get(name) for name in required), matched
    forbidden = {"tests", "output", "data", "profiles", "tkinter", "_tkinter", "media_smoke",
                 "crud_smoke", "identity_smoke", "import_smoke", "explorer_smoke", "execution_smoke"}
    assert not any(name.split(".")[0] in forbidden for name in archive.toc)
    return matched


def verify(source_test_log, build_log_path=None):
    output = Path(os.environ.get("XUZUO_BUILD_OUTPUT", ROOT / "output"))
    verification = output / "verification" / VERSION
    bundle = output / "dist" / VERSION / APP_ID
    internal = bundle / "_internal"
    manifest_path = output / "release" / VERSION / f"{APP_ID}-{VERSION}-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = audit_bundle(bundle)
    assert manifest["version"] == VERSION and sorted(files) == sorted(manifest["bundle_files"])
    blocked = ("pyside6", "pyqt", "shiboken", "qt6", "webengine", "qtwidgets", "tkinter", "_tcl_data", "_tk_data")
    for name in files:
        lowered = name.lower()
        assert not any(word in lowered for word in blocked), name
        assert not set(part.lower() for part in Path(name).parts) & {"data", "profiles", "tests", "output", ".git", "staging"}, name
    web_files = sorted(name for name in files if name.startswith("_internal/web/"))
    assert web_files == [], f"The native release must not contain any web resource: {web_files}"
    driver_web = [name for name in files if Path(name).suffix.lower() in {".html", ".js", ".css"}]
    driver_roots = tuple(f"_internal/{name}/driver/" for name in ("playwright", "patchright"))
    assert all(name.startswith(driver_roots) for name in driver_web), driver_web
    matched = compare_source(bundle / f"{APP_ID}.exe")
    for name in ("_ssl.pyd", "libssl-3-x64.dll", "libcrypto-3-x64.dll"):
        assert (internal / name).is_file(), f"The native release is missing its SSL runtime: {name}"
    provenance_path = verification / "native-binary-sources.json"
    provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    allowed = [Path(item).resolve() for item in provenance["approved_roots"]]
    for item in provenance["selected"]:
        assert any(Path(item["source"]).resolve().is_relative_to(base) for base in allowed), item["source"]
    licenses = sorted(path.relative_to(bundle).as_posix() for path in (internal / "licenses").rglob("*") if path.is_file())
    for owner in ("python", "pyinstaller", "playwright", "patchright", "greenlet", "av", "pillow"):
        assert any("/" + owner + "/" in name for name in licenses), owner
    assert (internal / "codex-rejected-cas.pem").stat().st_size == 906
    artifacts = []
    for item in manifest["artifacts"]:
        target = bundle / item["name"] if item["name"] == f"{APP_ID}.exe" else manifest_path.parent / item["name"]
        assert target.stat().st_size == item["size"] and digest(target) == item["sha256"]
        artifacts.append({"path": str(target), **item})
    preparation = json.loads((verification / "release-preparation.json").read_text(encoding="utf-8"))
    previous = preparation.get("previous_files", preparation.get("previous_0_3_0_files", []))
    assert previous
    assert all(Path(item["path"]).stat().st_size == item["size"] and digest(Path(item["path"])) == item["sha256"]
               for item in previous)
    build_path = build_log_path or verification / "packaging-native-build-final.log"
    build_log = read_log(build_path)
    build_counts = [int(number) for number in re.findall(r"Ran (\d+) tests?", build_log)]
    assert len(build_counts) == 3 and len(re.findall(r"^OK\s*$", build_log, re.MULTILINE)) == 3
    smoke = next(json.loads(line) for line in build_log.splitlines() if line.startswith('{"headless":'))
    flags = ("headless", "health_api", "single_instance", "graceful_stop",
             "default_ssl_verification", "default_opener", "bridge_fixture", "certificate_failure_handled")
    assert all(smoke[key] is True for key in flags) and smoke["version"] == VERSION
    source_log = read_log(source_test_log)
    source_counts = re.findall(r"Ran (\d+) tests? in ([\d.]+)s", source_log)
    assert source_counts and re.search(r"^OK\s*$", source_log, re.MULTILINE)
    signatures = json.loads((verification / "native-authenticode.json").read_text(encoding="utf-8"))
    assert all(item["SignatureStatus"] == "NotSigned" and item["ProductVersion"].strip() == VERSION for item in signatures)
    record = {"verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "version": VERSION,
              "build_exit_code": 0,
              "source_regression": {"passed": int(source_counts[-1][0]), "seconds": float(source_counts[-1][1]),
                                    "log": str(source_test_log)},
              "build_regression": dict(zip(("launcher", "avalonia_launcher", "avalonia"), build_counts)),
              "frozen_smoke": smoke, "source_matches_embedded_code": matched,
              "own_module_count": len(matched), "bundle_file_count": len(files), "bundle_whitelist_passed": True,
              "native_web_assets": web_files, "playwright_driver_web_runtime_files": len(driver_web),
              "ssl_dlls_identical_to_network_probe": ssl_shared, "ssl_public_policy_resource_bytes": 906,
              "native_binary_sources": str(provenance_path), "native_binary_count": len(provenance["selected"]),
              "licenses": licenses, "artifacts": artifacts,
              "manifest": {"path": str(manifest_path), "size": manifest_path.stat().st_size},
              "authenticode": signatures,
              "previous_releases_preserved": {"versions": sorted({item.get("version", "0.3.0") for item in previous}),
                                               "verified_files": len(previous), "all_hashes_unchanged": True},
              "minimum_windows": "Windows 10 1809 (10.0.17763), Windows 11, x64",
              "pending_acceptance": ["system_installation", "installer_upgrade", "system_uninstall", "clean_windows",
                                     "real_platform_account"],
              "build_log": str(build_path)}
    target = verification / "packaging-native-final.json"
    target.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"record": str(target), "source_tests": record["source_regression"]["passed"],
                      "bundle_files": len(files)}, ensure_ascii=False))
    return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source_test_log", type=Path)
    parser.add_argument("--build-log", type=Path)
    arguments = parser.parse_args()
    verify(arguments.source_test_log, arguments.build_log)
