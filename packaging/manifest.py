"""Record the audited public release files, never the runtime data directory."""

import argparse
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import platform

from smoke import audit_bundle
from workbench.version import APP_ID, NATIVE_CANDIDATE_ID, VERSION


def build_dependency_versions(names):
    """Record the packages that are actually installed for this build."""
    recorded = {}
    for name in names:
        try:
            recorded[name] = version(name)
        except PackageNotFoundError:
            continue
    return recorded


def artifact_record(path):
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    return {"name": path.name, "size": path.stat().st_size, "sha256": digest}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument("release", type=Path)
    edition_args = parser.add_mutually_exclusive_group()
    edition_args.add_argument("--native-candidate", action="store_const", dest="edition", const="native-candidate")
    edition_args.add_argument("--native-release", action="store_const", dest="edition", const="native-release")
    parser.add_argument("--without-installer", action="store_true")
    parser.add_argument("--managed-source-digest")
    args = parser.parse_args()
    entries = audit_bundle(args.bundle)
    suffix = {"native-candidate": "-NativeCandidate", "native-release": "-NativeRelease"}.get(args.edition, "")
    installer = args.release / f"{APP_ID}-Setup-{VERSION}{suffix}-x64.exe"
    artifacts = [args.bundle / (APP_ID + ".exe")]
    if not args.without_installer:
        if not installer.is_file():
            raise RuntimeError(f"Missing installer: {installer.name}")
        artifacts.append(installer)
    manifest = {
        "application": APP_ID, "version": VERSION, "python": platform.python_version(),
        "build_dependencies": build_dependency_versions(("PyInstaller", "playwright", "patchright", "av", "Pillow")),
        "bundle_files": entries,
        "artifacts": [artifact_record(path) for path in artifacts],
        "signed": False,
    }
    if args.edition:
        from native_candidate_smoke import native_runtime
        from verify_release import managed_source_digest, verify_edition
        verify_edition(args.bundle, args.edition)
        if args.managed_source_digest:
            if managed_source_digest() != args.managed_source_digest:
                raise RuntimeError("Managed sources changed while the native package was being built")
            manifest["managed_sources_sha256"] = args.managed_source_digest
        is_candidate = args.edition == "native-candidate"
        runtime, _ = native_runtime(args.bundle / "native")
        manifest.update(channel=args.edition, installer_app_id=NATIVE_CANDIDATE_ID if is_candidate else APP_ID,
                        runtime=runtime, launcher=APP_ID + ".exe",
                        native_ui="native/Xuzuo.Desktop.exe", background_workers=not is_candidate, native_files=[
                            {**artifact_record(args.bundle / name), "path": name}
                            for name in sorted(entries) if name.startswith("native/")
                        ])
    edition = ("-" + args.edition) if args.edition else ""
    target = args.release / f"{APP_ID}-{VERSION}{edition}-manifest.json"
    target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(target)
