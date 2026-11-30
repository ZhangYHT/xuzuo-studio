"""Record prior release hashes and the provenance of the frozen PyAV decoder."""

import argparse
from importlib.metadata import distribution
import json
from pathlib import Path

from PyInstaller.archive.readers import CArchiveReader
from verify_release import digest, normalized
from workbench.version import APP_ID, VERSION


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def previous_release(output, version, target):
    release = output / "release" / version
    manifest = release / f"{APP_ID}-{version}-manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["version"] == version
    records = []
    for item in data["artifacts"]:
        name = item["name"]
        path = output / "dist" / version / APP_ID / name if name == APP_ID + ".exe" else release / name
        assert path.stat().st_size == item["size"] and digest(path) == item["sha256"]
        records.append({**item, "path": str(path), "version": version})
    records.append({"path": str(manifest), "version": version, "size": manifest.stat().st_size, "sha256": digest(manifest)})
    write(target / "release-preparation.json", {"previous_files": records})


def pyav_provenance(output, target):
    bundle = output / "dist" / VERSION / APP_ID
    internal = bundle / "_internal"
    wheel = distribution("av")
    module = wheel.locate_file("av/__init__.py")
    archive = CArchiveReader(bundle / (APP_ID + ".exe")).open_embedded_archive("PYZ.pyz")
    initializer = normalized(archive.extract("av")) == normalized(
        compile(module.read_bytes(), str(module), "exec", dont_inherit=True, optimize=0))
    assert initializer
    selected = json.loads((target / "native-binary-sources.json").read_text(encoding="utf-8"))["selected"]
    native, licenses = [], []
    def record(source, destination):
        checksum = digest(source)
        assert checksum == digest(destination)
        return {"source": str(source), "bundled_file": str(destination), "sha256": checksum}
    for item in selected:
        relative = Path(item["target"])
        if relative.parts[0].lower() in ("av", "av.libs") and relative.suffix.lower() in (".pyd", ".dll"):
            native.append(record(Path(item["source"]), internal / relative))
    selected_licenses = {p.name: p for p in (internal / "licenses/av").iterdir() if p.is_file()}
    for path in wheel.files:
        if path.name in selected_licenses:
            source = Path(wheel.locate_file(path))
            if source.is_file() and digest(source) == digest(selected_licenses[path.name]):
                licenses.append(record(source, selected_licenses.pop(path.name)))
    assert licenses and not selected_licenses
    write(target / "frozen-pyav-provenance.json", {"version": VERSION, "pyav_version": wheel.version,
          "pyav_module_archived": "av" in archive.toc, "pyav_initializer_matches_cached_source": initializer,
          "av_libs_dll_count": sum(Path(f["source"]).suffix.lower() == ".dll" for f in native),
          "av_cython_module_count": sum(Path(f["source"]).suffix.lower() == ".pyd" for f in native),
          "native_file_count": len(native), "native_files": native, "license_count": len(licenses), "licenses": licenses})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--previous-output", type=Path)
    parser.add_argument("--previous-version", default="0.4.32")
    options = parser.parse_args()
    out = options.output.resolve()
    verification = out / "verification" / VERSION
    if options.previous_output:
        previous_release(options.previous_output.resolve(), options.previous_version, verification)
    else:
        pyav_provenance(out, verification)
