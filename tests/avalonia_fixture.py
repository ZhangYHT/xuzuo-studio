"""Run either the published self-contained headless apphost or a local development build."""

import os
from pathlib import Path


def fixture_path(override=None):
    fallback = Path(__file__).parent / "avalonia/bin/Debug/net10.0"
    apphost = "Xuzuo.Desktop.Smoke.exe" if os.name == "nt" else "Xuzuo.Desktop.Smoke"
    path = Path(override or os.environ.get("XUZUO_AVALONIA_SMOKE", fallback / apphost)).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Build tests/avalonia/Xuzuo.Desktop.Smoke.csproj or set XUZUO_AVALONIA_SMOKE: {path}")
    return path


def fixture_command(override=None):
    path = fixture_path(override)
    return ["dotnet", str(path)] if path.suffix.lower() == ".dll" else [str(path)]
