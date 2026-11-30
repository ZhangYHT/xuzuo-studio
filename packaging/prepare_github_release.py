"""Verify the native build manifest and stage exactly the two public release assets."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import runpy
import shutil


ROOT = Path(__file__).resolve().parents[1]


def stage_release(release_dir, destination, version):
    if not re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version):
        raise ValueError("Expected a canonical three-part version")
    name = f"XuzuoStudio-Setup-{version}-NativeRelease-x64.exe"
    source = release_dir / name
    manifest = json.loads((release_dir / f"XuzuoStudio-{version}-native-release-manifest.json").read_text(
        encoding="utf-8"))
    if (manifest["version"], manifest["channel"], manifest["installer_app_id"]) != (
            version, "native-release", "XuzuoStudio") or manifest["background_workers"] is not True:
        raise ValueError("Expected the official Windows installer manifest for this version")
    records = [asset for asset in manifest["artifacts"] if asset["name"] == name]
    if len(records) != 1 or not 0 < records[0]["size"] <= 512 * 1024 * 1024:
        raise ValueError("Expected a single installer under the updater's size limit")
    with source.open("rb") as installer:
        digest = hashlib.file_digest(installer, "sha256").hexdigest()
    if digest != records[0]["sha256"] or source.stat().st_size != records[0]["size"]:
        raise ValueError("Installer size or SHA-256 does not match the build manifest")
    destination.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(source, destination / name)
    with (destination / name).open("rb") as installer:
        if hashlib.file_digest(installer, "sha256").hexdigest() != digest:
            raise ValueError("Installer changed while staging the release")
    (destination / "SHA256SUMS.txt").write_text(f"{digest}  {name}\n", encoding="ascii", newline="\n")
    return destination / name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_dir", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    print(stage_release(args.release_dir, args.destination, runpy.run_path(ROOT / "workbench/version.py")["VERSION"]))
