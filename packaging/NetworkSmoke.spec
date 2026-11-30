# Kept outside the product bundle: a no-UI, no-network frozen component check.
from pathlib import Path
import runpy

project = Path(SPECPATH).resolve().parent
resources = runpy.run_path(str(project / "packaging" / "runtime_resources.py"))["ssl_resources"]()
analysis = Analysis([str(project / "packaging" / "network_smoke.py")],
                    pathex=[str(project)], binaries=[], datas=resources,
                    hiddenimports=[], hookspath=[], hooksconfig={}, runtime_hooks=[],
                    excludes=["pytest", "IPython", "tests"], noarchive=False)
archive = PYZ(analysis.pure)
executable = EXE(archive, analysis.scripts, [], exclude_binaries=True,
                 name="XuzuoNetworkSmoke", debug=False, strip=False, upx=False,
                 console=False)
bundle = COLLECT(executable, analysis.binaries, analysis.datas,
                 strip=False, upx=False, name="XuzuoNetworkSmoke")
