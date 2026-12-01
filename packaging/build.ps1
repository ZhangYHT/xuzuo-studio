[CmdletBinding()]
param(
    [string]$Python = '',
    [string]$BuildDependencies = '',
    [string]$Iscc = '',
    [string]$OutputDirectory = '',
    [string]$PreviousManifest = '',
    [switch]$SkipInstaller,
    [switch]$SkipTests,
    [switch]$NativeCandidate,
    [switch]$NativeRelease
)

$ErrorActionPreference = 'Stop'
if ($NativeCandidate -and $NativeRelease) { throw '只能选择一种原生安装包。' }
$nativeBuild = $NativeCandidate -or $NativeRelease
$edition = if ($NativeCandidate) { 'native-candidate' } elseif ($NativeRelease) { 'native-release' } else { 'legacy' }
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$projectOutput = Join-Path $projectRoot 'output'
$outputRoot = if ($OutputDirectory) { [IO.Path]::GetFullPath($OutputDirectory) } else { $projectOutput }
if ($nativeBuild) {
    $outputRoot = Join-Path $outputRoot $edition
    $dotnetCommand = (Get-Command dotnet -ErrorAction Stop).Source
    $nativePackageCache = Join-Path $projectOutput 'dotnet-packages'
}
if (-not $BuildDependencies) { $BuildDependencies = Join-Path $projectOutput 'build-deps' }
if (-not $Python) {
    $runtimePython = Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
    $Python = if (Test-Path -LiteralPath $runtimePython) { $runtimePython } else { (Get-Command python -ErrorAction Stop).Source }
}
$appVersion = (& $Python -c "import runpy,sys; print(runpy.run_path(sys.argv[1])['VERSION'])" (Join-Path $projectRoot 'workbench\version.py')).Trim()
if ($LASTEXITCODE -ne 0 -or $appVersion -notmatch '^\d+\.\d+\.\d+$') { throw '应用版本须为三段数字。' }
$releaseRoot = Join-Path (Join-Path $outputRoot 'release') $appVersion
$distRoot = Join-Path (Join-Path $outputRoot 'dist') $appVersion
$buildRoot = Join-Path (Join-Path $outputRoot 'pyinstaller-native') $appVersion
$diagnosticsRoot = Join-Path (Join-Path $outputRoot 'diagnostics') $appVersion
$verificationRoot = Join-Path (Join-Path $outputRoot 'verification') $appVersion
if (-not $Iscc) {
    $localCompiler = Join-Path $projectOutput 'tools\inno\ISCC.exe'
    if (Test-Path -LiteralPath $localCompiler) { $Iscc = $localCompiler }
    else {
        $compilerCommand = Get-Command ISCC.exe -ErrorAction SilentlyContinue
        if ($compilerCommand) { $Iscc = $compilerCommand.Source }
    }
}
if (-not $SkipInstaller -and -not $Iscc) { throw '未找到 Inno Setup ISCC.exe。请指定 -Iscc 或先准备本地便携构建工具。' }

$previousPythonPath = $env:PYTHONPATH
$previousNoUserSite = $env:PYTHONNOUSERSITE
$previousPythonOptimize = $env:PYTHONOPTIMIZE
$previousReleaseOutput = $env:XUZUO_BUILD_OUTPUT
$previousCandidateBuild = $env:XUZUO_NATIVE_CANDIDATE_BUILD
$previousNativeReleaseBuild = $env:XUZUO_NATIVE_RELEASE_BUILD
$previousAvaloniaSmoke = $env:XUZUO_AVALONIA_SMOKE
$previousBuildPath = $env:PATH
$nativeStage = $null
$buildCompleted = $false
Push-Location -LiteralPath $projectRoot
try {
    $env:XUZUO_BUILD_OUTPUT = $outputRoot
    $env:XUZUO_NATIVE_CANDIDATE_BUILD = if ($NativeCandidate) { '1' } else { $null }
    $env:XUZUO_NATIVE_RELEASE_BUILD = if ($NativeRelease) { '1' } else { $null }
    $env:PYTHONPATH = $BuildDependencies + [IO.Path]::PathSeparator + $projectRoot
    $env:PYTHONNOUSERSITE = '1'
    $env:PYTHONOPTIMIZE = '0'
    $pythonDirectory = Split-Path -Parent $Python
    $env:PATH = @($pythonDirectory, (Join-Path $pythonDirectory 'DLLs'),
        (Join-Path $env:SystemRoot 'System32'), $env:SystemRoot) -join [IO.Path]::PathSeparator
    & $Python -c "import PyInstaller, playwright.sync_api; from PIL import _avif; print('PyInstaller', PyInstaller.__version__)"
    if ($LASTEXITCODE -ne 0) { throw '构建依赖缺失，请按 packaging/README.md 安装到 output/build-deps。' }
    if (-not $SkipTests) {
        & $Python -X utf8 -m unittest discover -s tests -p test_launcher.py -v
        if ($LASTEXITCODE -ne 0) { throw '启动器回归测试失败' }
        & $Python -X utf8 -m unittest discover -s tests -p test_update_install.py -v
        if ($LASTEXITCODE -ne 0) { throw '软件更新安装交接测试失败' }
        # The native-entry tests run the Avalonia smoke fixture. A fresh checkout
        # has no Debug build, so build it before those tests instead of relying on
        # whatever an earlier local build left behind.
        $smokeFixture = Join-Path $projectRoot 'tests\avalonia\bin\Debug\net10.0\Xuzuo.Desktop.Smoke.exe'
        if (-not (Test-Path -LiteralPath $smokeFixture)) {
            # build.ps1 narrows PATH for reproducible packaging; use the dotnet path
            # resolved before that, or fall back to the host command.
            $dotnetTool = if ($dotnetCommand) { $dotnetCommand } else { (Get-Command dotnet -ErrorAction Stop).Source }
            & $dotnetTool build (Join-Path $projectRoot 'tests\avalonia\Xuzuo.Desktop.Smoke.csproj') -v q --nologo
            if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $smokeFixture)) { throw '原生验收程序构建失败' }
        }
        & $Python -X utf8 -m unittest discover -s tests -p test_avalonia_launcher.py -v
        if ($LASTEXITCODE -ne 0) { throw '原生入口回归测试失败' }
    }
    New-Item -ItemType Directory -Path $releaseRoot -Force | Out-Null
    New-Item -ItemType Directory -Path $verificationRoot -Force | Out-Null
    $bundleRoot = Join-Path $distRoot 'XuzuoStudio'
    $executable = Join-Path $bundleRoot 'XuzuoStudio.exe'
    $nativeBundle = Join-Path $bundleRoot 'native'
    $embeddedSourceCheck = @'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from verify_release import compare_source, verify_edition
executable = Path(sys.argv[2])
verify_edition(executable.parent, sys.argv[3])
matched = compare_source(executable)
print('Embedded source matched', len(matched))
'@
    $reuseBackend = $false
    if ($nativeBuild -and (Test-Path -LiteralPath $executable -PathType Leaf) -and -not (Test-Path -LiteralPath $nativeBundle)) {
        & $Python -X utf8 -c $embeddedSourceCheck $PSScriptRoot $executable $edition
        $reuseBackend = $LASTEXITCODE -eq 0
    }
    if (-not $reuseBackend) {
        & $Python -m PyInstaller --noconfirm --distpath $distRoot --workpath $buildRoot (Join-Path $PSScriptRoot 'XuzuoStudio.spec')
        if ($LASTEXITCODE -ne 0) { throw 'PyInstaller 构建失败' }
        & $Python -X utf8 -c $embeddedSourceCheck $PSScriptRoot $executable $edition
        if ($LASTEXITCODE -ne 0) {
            # A previous analysis can have read a source file while it was being edited.
            $retryBuildRoot = Join-Path $buildRoot ('source-rebuild-' + [guid]::NewGuid().ToString('N'))
            & $Python -m PyInstaller --noconfirm --distpath $distRoot --workpath $retryBuildRoot (Join-Path $PSScriptRoot 'XuzuoStudio.spec')
            if ($LASTEXITCODE -ne 0) { throw '源码一致性重建失败' }
            & $Python -X utf8 -c $embeddedSourceCheck $PSScriptRoot $executable $edition
            if ($LASTEXITCODE -ne 0) { throw '发行程序与当前源码不一致，请结束正在修改源码的任务后重建。' }
        }
    }
    if (-not $nativeBuild) {
    $networkBuildRoot = Join-Path (Join-Path $outputRoot 'pyinstaller-network-native') $appVersion
    & $Python -m PyInstaller --noconfirm --distpath $diagnosticsRoot --workpath $networkBuildRoot (Join-Path $PSScriptRoot 'NetworkSmoke.spec')
    if ($LASTEXITCODE -ne 0) { throw '通信组件验收程序构建失败' }
    $networkExecutable = Join-Path $diagnosticsRoot 'XuzuoNetworkSmoke\XuzuoNetworkSmoke.exe'
    & $Python -X utf8 (Join-Path $PSScriptRoot 'smoke.py') $executable --network-executable $networkExecutable
    if ($LASTEXITCODE -ne 0) { throw '冻结程序隔离验收失败' }
    }
    if ($nativeBuild) {
        $managedSourceCheck = @'
import sys
sys.path.insert(0, sys.argv[1])
from verify_release import managed_source_digest
print(managed_source_digest())
'@
        $managedSourceBefore = (& $Python -X utf8 -c $managedSourceCheck $PSScriptRoot).Trim()
        if ($LASTEXITCODE -ne 0 -or $managedSourceBefore -notmatch '^[a-f0-9]{64}$') { throw '无法核对原生桌面源码。' }
        $nativeStage = Join-Path $verificationRoot ('native-build-' + [guid]::NewGuid().ToString('N'))
        & (Join-Path $PSScriptRoot 'publish_native.ps1') -DotNet $dotnetCommand -Stage $nativeStage -PackageCache $nativePackageCache
        $env:XUZUO_AVALONIA_SMOKE = Join-Path $nativeStage 'smoke\Xuzuo.Desktop.Smoke.exe'
        & $env:XUZUO_AVALONIA_SMOKE --release-update-smoke
        if ($LASTEXITCODE -ne 0) { throw '软件更新验收失败。' }
        & $Python -X utf8 (Join-Path $projectRoot 'tests\avalonia\run_smoke.py') --smoke $env:XUZUO_AVALONIA_SMOKE
        if ($LASTEXITCODE -ne 0) { throw '完整原生离屏工作区验收失败。' }
        if (-not $SkipTests) {
            & $Python -X utf8 -m unittest discover -s tests -p 'test_avalonia_*.py' -v
            if ($LASTEXITCODE -ne 0) { throw '原生启动器、队列或账号验收失败。' }
        }
        $managedProduct = Get-Item -LiteralPath (Join-Path $nativeStage 'product')
        $stagePath = (Resolve-Path -LiteralPath $nativeStage).Path
        $bundlePath = (Resolve-Path -LiteralPath $bundleRoot).Path
        if ($managedProduct.FullName -ne (Join-Path $stagePath 'product') -or
            $nativeBundle -ne (Join-Path $bundlePath 'native') -or
            ($managedProduct.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw '原生运行时路径异常。'
        }
        Move-Item -LiteralPath $managedProduct.FullName -Destination $nativeBundle
        $nativeSmokeArgs = @($bundleRoot, (Join-Path $nativeStage 'smoke\Xuzuo.Desktop.Smoke.exe'),
            $nativePackageCache, (Join-Path $verificationRoot ($edition + '.json')))
        if ($NativeRelease) { $nativeSmokeArgs += '--production' }
        & $Python -X utf8 (Join-Path $PSScriptRoot 'native_candidate_smoke.py') @nativeSmokeArgs
        if ($LASTEXITCODE -ne 0) { throw '原生程序验收失败' }
    }
    $currentVersion = (& $Python -c "from workbench.version import VERSION; print(VERSION)").Trim()
    if ($currentVersion -ne $appVersion) { throw '构建期间应用版本发生变化，请重新构建。' }
    if (-not $SkipInstaller) {
        $ownedInventory = Join-Path $verificationRoot 'install-files.txt'
        $bootstrapInventory = Join-Path $verificationRoot 'previous-install-files.txt'
        $inventoryArgs = @($bundleRoot, $ownedInventory, $bootstrapInventory, '--edition', $edition)
        if ($PreviousManifest) { $inventoryArgs += @('--previous', $PreviousManifest) }
        & $Python -X utf8 (Join-Path $PSScriptRoot 'installer_inventory.py') @inventoryArgs
        if ($LASTEXITCODE -ne 0) { throw '安装文件清单生成失败。' }
        $installerArgs = @(('/DOwnedInventory=' + $ownedInventory), ('/DBootstrapInventory=' + $bootstrapInventory))
        if ($NativeCandidate) { $installerArgs += '/DNativeCandidate=1' }
        if ($NativeRelease) { $installerArgs += '/DNativeRelease=1' }
        & $Iscc /Qp /NI /NS ('/DAppVersion=' + $appVersion) ('/DSourceDir=' + $bundleRoot) ('/DOutputDir=' + $releaseRoot) @installerArgs (Join-Path $PSScriptRoot 'XuzuoStudio.iss')
        if ($LASTEXITCODE -ne 0) { throw 'Inno Setup 编译失败' }
    }
    $manifestArgs = @()
    if ($nativeBuild) { $manifestArgs += @(('--' + $edition), '--managed-source-digest', $managedSourceBefore) }
    if ($SkipInstaller) { $manifestArgs += '--without-installer' }
    & $Python -X utf8 -c $embeddedSourceCheck $PSScriptRoot $executable $edition
    if ($LASTEXITCODE -ne 0) { throw '构建期间源码发生变化，本次产物未通过交付检查。' }
    & $Python -X utf8 (Join-Path $PSScriptRoot 'manifest.py') $bundleRoot $releaseRoot @manifestArgs
    if ($LASTEXITCODE -ne 0) { throw '发行清单生成失败' }
    $buildCompleted = $true
    Write-Host ('发行构建完成：' + $releaseRoot)
}
finally {
    if ($buildCompleted -and $nativeStage -and (Test-Path -LiteralPath $nativeStage -PathType Container)) {
        $scratch = Get-Item -LiteralPath $nativeStage
        $scope = (Resolve-Path -LiteralPath $verificationRoot).Path
        if ($scratch.Name -match '^native-build-[a-f0-9]{32}$' -and
            $scratch.FullName -eq (Join-Path $scope $scratch.Name) -and
            -not ($scratch.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            Remove-Item -LiteralPath $scratch.FullName -Recurse -Force -ErrorAction Continue
        }
    }
    Pop-Location
    $env:PYTHONPATH = $previousPythonPath
    $env:PYTHONNOUSERSITE = $previousNoUserSite
    $env:PYTHONOPTIMIZE = $previousPythonOptimize
    $env:XUZUO_BUILD_OUTPUT = $previousReleaseOutput
    $env:XUZUO_NATIVE_CANDIDATE_BUILD = $previousCandidateBuild
    $env:XUZUO_NATIVE_RELEASE_BUILD = $previousNativeReleaseBuild
    $env:XUZUO_AVALONIA_SMOKE = $previousAvaloniaSmoke
    $env:PATH = $previousBuildPath
}
