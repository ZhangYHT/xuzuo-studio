"""Generate exact, hashed program file inventories for Inno upgrade cleanup."""

import argparse
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import stat


def program_path(value):
    parts = value.split("/")
    path = PureWindowsPath(value)
    if (not (value == "XuzuoStudio.exe" or parts[0] in {"_internal", "native"}) or
            path.suffix.lower() in {".db", ".sqlite", ".sqlite3"} or
            path.name.lower() in {"cookies", "cookies.json", "storage_state.json"} or
            {"data", "profiles", ".runtime", "staging"} & {part.lower() for part in parts} or
            any(not part or part in {".", ".."} or part.endswith((".", " ")) or
                re.search(r'[\x00-\x1f\\:*?"<>|]', part) or PureWindowsPath(part).is_reserved() for part in parts) or
            path.drive or path.root):
        raise ValueError(f"Invalid program file name: {value}")
    return str(path)


def write_inventory(path, entries):
    rows = []
    seen = set()
    for name, digest in sorted(entries):
        relative = program_path(name)
        if relative.casefold() in seen or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid program inventory entry: {name}")
        seen.add(relative.casefold())
        rows.append(digest + "|" + relative + "\n")
    path.write_text("".join(rows), encoding="utf-8-sig")


def generate(bundle, inventory, bootstrap, previous=None, edition="native-release"):
    entries = []
    for path in bundle.rglob("*"):
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Unexpected release link: {path.name}")
        if stat.S_ISREG(info.st_mode):
            name = path.relative_to(bundle).as_posix()
            program_path(name)
            with path.open("rb") as stream:
                entries.append((name, hashlib.file_digest(stream, "sha256").hexdigest()))
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Unexpected release file type: {path.name}")
    write_inventory(inventory, entries)
    historical = []
    if previous:
        manifest = json.loads(previous.read_text(encoding="utf-8-sig"))
        candidate = manifest.get("channel") == "native-candidate"
        if manifest.get("application") != "XuzuoStudio" or candidate != (edition == "native-candidate"):
            raise ValueError("Previous manifest belongs to a different application or installer identity")
        launcher = next(item for item in manifest["artifacts"] if item["name"] == "XuzuoStudio.exe")
        historical = [(launcher["name"], launcher["sha256"])]
        for item in manifest.get("native_files", []):
            if not item["path"].startswith("native/"):
                raise ValueError("Previous native release manifest contains a non-native path")
            historical.append((item["path"], item["sha256"]))
    write_inventory(bootstrap, historical)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("bundle", "inventory", "bootstrap"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--edition", choices=("native-candidate", "native-release"), default="native-release")
    generate(**vars(parser.parse_args()))
