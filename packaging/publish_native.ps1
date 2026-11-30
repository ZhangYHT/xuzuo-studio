[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$DotNet,
    [Parameter(Mandatory)][string]$Stage,
    [Parameter(Mandatory)][string]$PackageCache
)

$ErrorActionPreference = 'Stop'
$project = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$desktop = Join-Path $project 'desktop_avalonia'
$smoke = Join-Path $project 'tests\avalonia'
$runtime = '10.0.8'
$lockFile = Join-Path $desktop 'packages.win-x64.lock.json'
if (-not (Test-Path -LiteralPath $lockFile -PathType Leaf)) { throw '缺少 win-x64 候选依赖锁文件。' }

$dotnetEnvironment = @{
    DOTNET_CLI_HOME = (Join-Path $Stage 'dotnet-cli')
    DOTNET_CLI_TELEMETRY_OPTOUT = '1'
    DOTNET_GENERATE_ASPNET_CERTIFICATE = 'false'
    DOTNET_NOLOGO = '1'
    AVALONIA_TELEMETRY_OPTOUT = '1'
    NUGET_PACKAGES = $PackageCache
}
$originalEnvironment = @{}
try {
    foreach ($name in $dotnetEnvironment.Keys) {
        $originalEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $dotnetEnvironment[$name], 'Process')
    }
    $configuration = @('--configuration', 'Release', '-p:RestoreLockedMode=true',
                       ('-p:RestoreSources=' + $PackageCache), '-p:NuGetAudit=false', '-v:q')
    $runtimeArguments = @(
        '--runtime', 'win-x64', '--self-contained', 'true',
        ('-p:RuntimeFrameworkVersion=' + $runtime),
        '-p:NuGetLockFilePath=packages.win-x64.lock.json',
        '-p:DisableTransitiveFrameworkReferenceDownloads=true',
        '-p:DebugType=None', '-p:CopyOutputSymbolsToPublishDirectory=false'
    )
    $productDirectory = Join-Path $Stage 'product'
    $smokeDirectory = Join-Path $Stage 'smoke'
    & $DotNet publish (Join-Path $desktop 'Xuzuo.Desktop.csproj') @configuration @runtimeArguments --artifacts-path (Join-Path $Stage 'publish-obj') --output $productDirectory
    if ($LASTEXITCODE -ne 0) { throw 'Windows x64 原生运行时发布失败。' }

    & $DotNet publish (Join-Path $smoke 'Xuzuo.Desktop.Smoke.csproj') @configuration @runtimeArguments --artifacts-path (Join-Path $Stage 'smoke-obj') --output $smokeDirectory
    if ($LASTEXITCODE -ne 0) { throw '原生离屏验收程序构建失败。' }
    # Exercise the published product assembly, native libraries, and CLR in the isolated test host.
    Get-ChildItem -LiteralPath $productDirectory | Copy-Item -Destination $smokeDirectory -Recurse -Force
}
finally {
    foreach ($name in $originalEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($name, $originalEnvironment[$name], 'Process')
    }
}
