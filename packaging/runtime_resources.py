"""Collect runtime resources required by the selected Python build."""

from pathlib import Path
import json
import os
import ssl
import sys


def ssl_resources():
    # The bundled Codex Python adds a public CA rejection policy to ssl.py.
    # Stock CPython has no such extra resource. Preserve the selected runtime's
    # policy rather than altering SSLContext or disabling certificate checks.
    source = Path(ssl.__file__).resolve()
    name = "codex-rejected-cas.pem"
    required = name in source.read_text(encoding="utf-8")
    if not required:
        return []
    resource = source.with_name(name)
    if not resource.is_file() or resource.stat().st_size > 64 * 1024:
        raise RuntimeError("The selected Python SSL policy resource is missing or invalid")
    content = resource.read_bytes()
    if b"PRIVATE KEY" in content or b"CERTIFICATE" not in content:
        raise RuntimeError("Only the runtime's public SSL policy certificate may be bundled")
    # ssl.__file__ resolves to the bundle root when frozen, even inside PYZ.
    return [(str(resource), ".")]


def native_binaries(binaries, dependency_root, project_root, version, *, report_name="native-binary-sources.json"):
    """Reject native libraries resolved from unrelated host tools."""
    windows = Path(os.environ["SystemRoot"]).resolve()
    roots = (Path(sys.base_prefix).resolve(), Path(dependency_root).resolve(), windows)
    selected = []
    for entry in binaries:
        target, source, _kind = entry
        source_path = Path(source).resolve()
        if not any(source_path.is_relative_to(root) for root in roots):
            raise RuntimeError(f"Native library resolved outside approved build roots: {source}")
        selected.append(entry)
    report = Path(os.environ.get("XUZUO_BUILD_OUTPUT", Path(project_root) / "output")) / "verification" / version / report_name
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({
        "approved_roots": [str(root) for root in roots],
        "selected": [{"target": target, "source": source} for target, source, _kind in selected],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return selected
