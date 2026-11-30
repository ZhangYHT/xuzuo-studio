"""Exercise the frozen entry point using new fictitious data, without any UI."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from urllib.request import ProxyHandler, build_opener

from workbench.version import VERSION


PROJECT = Path(__file__).resolve().parent.parent
FORBIDDEN_NAMES = {"workbench.sqlite3", "cookies.json", "storage_state.json"}
FORBIDDEN_DIRS = {"data", "profiles", ".git", "tests", "staging"}


def audit_bundle(bundle):
    files = []
    for path in bundle.rglob("*"):
        relative = path.relative_to(bundle)
        if path.is_symlink() or any(part.lower() in FORBIDDEN_DIRS for part in relative.parts):
            raise RuntimeError(f"Forbidden release path: {relative}")
        if path.is_file():
            if "webengine" in relative.as_posix().lower() or "qtwebview" in relative.as_posix().lower():
                raise RuntimeError(f"Web runtime found in native release: {relative}")
            if path.name.lower() in FORBIDDEN_NAMES or path.suffix.lower() in {".sqlite3", ".db"}:
                raise RuntimeError(f"Runtime data found in release: {relative}")
            files.append(relative.as_posix())
    if any(path.startswith("_internal/web/") for path in files):
        raise RuntimeError("The native release must not contain any web resource")
    return files


def smoke(executable, native=False):
    from workbench.runtime import request_activation, running_instance

    root = (Path(os.environ.get("XUZUO_BUILD_OUTPUT", PROJECT / "output")) / "release-smoke" / VERSION).resolve()
    root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix="isolated-", dir=root)).resolve()
    if not temporary.is_relative_to(root):
        raise RuntimeError("Smoke data escaped the isolated output directory")
    data = temporary / "fictional-workspace"
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    if native:
        flags["env"] = {**os.environ}
    args = [str(executable), *([] if native else ["--headless"]),
            "--data-dir", str(data), "--port", "0"]
    process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, cwd=temporary, **flags)
    stopped = False
    try:
        deadline = time.monotonic() + 35
        instance = None
        while process.poll() is None and time.monotonic() < deadline:
            instance = running_instance(data)
            if instance:
                break
            time.sleep(0.1)
        if not instance:
            raise RuntimeError(f"Frozen application did not become ready (exit {process.poll()})")
        if instance["version"] != VERSION:
            raise RuntimeError("Frozen application version differs from the build version")
        opener = build_opener(ProxyHandler({}))
        for resource in ("/api/health",):
            with opener.open(instance["url"] + resource, timeout=5) as response:
                if response.status != 200 or not response.read(100):
                    raise RuntimeError(f"Static resource failed: {resource}")
        second = subprocess.run(args, cwd=temporary, timeout=20, **flags)
        current = running_instance(data)
        # A frozen bootloader may supervise a child Python process. Compare the
        # backend identity discovered before/after, not the launcher's Popen PID.
        if second.returncode != 0 or current != instance:
            raise RuntimeError(f"Second launch did not reuse the same backend (exit {second.returncode})")
        if native:
            if not request_activation(data, instance["pid"]):
                raise RuntimeError("Could not request the existing native window")
            activation = data / ".runtime" / "activate.json"
            deadline = time.monotonic() + 10
            while activation.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            if activation.exists() or process.poll() is not None:
                raise RuntimeError("Native event loop did not consume the window activation request")
        stop = subprocess.run([str(executable), "--headless", "--stop", "--data-dir", str(data)],
                              cwd=temporary, timeout=20, **flags)
        process.wait(timeout=15)
        if stop.returncode or process.returncode:
            raise RuntimeError(f"Graceful shutdown failed: {stop.returncode}/{process.returncode}")
        stopped = True
        if (data / ".runtime" / "instance.json").exists():
            raise RuntimeError("Discovery metadata was not removed after shutdown")
        return {"headless": True, "health_api": True, "single_instance": True,
                "graceful_stop": True, "version": instance["version"]}
    finally:
        if process.poll() is None:
            try:
                subprocess.run([str(executable), "--headless", "--stop", "--data-dir", str(data)],
                               cwd=temporary, timeout=15, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, **flags)
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if stopped:
            # The verified target was created by this smoke run under release-smoke.
            shutil.rmtree(temporary)


def network_smoke(executable):
    root = (Path(os.environ.get("XUZUO_BUILD_OUTPUT", PROJECT / "output")) / "release-smoke" / VERSION).resolve()
    root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix="network-", dir=root)).resolve()
    if not temporary.is_relative_to(root):
        raise RuntimeError("Network smoke escaped the isolated output directory")
    target = temporary / "result.json"
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    result = subprocess.run([str(executable), str(target)], cwd=temporary, timeout=25,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
    value = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
    expected = {"default_ssl_verification", "default_opener", "bridge_fixture", "certificate_failure_handled"}
    if result.returncode or set(value) != expected or not all(value.values()):
        raise RuntimeError(f"Frozen network component check failed: {value}")
    shutil.rmtree(temporary)
    return value


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("executable", type=Path)
    parser.add_argument("--network-executable", type=Path)
    args = parser.parse_args()
    executable = args.executable.resolve()
    files = audit_bundle(executable.parent)
    result = smoke(executable)
    if args.network_executable:
        result.update(network_smoke(args.network_executable.resolve()))
    print(json.dumps({**result, "bundle_files": len(files)}, ensure_ascii=False))