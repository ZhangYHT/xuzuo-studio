[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Repository,
    [Parameter(Mandatory)][string]$Tag,
    [Parameter(Mandatory)][string]$Version,
    [Parameter(Mandatory)][string]$Commit,
    [Parameter(Mandatory)][string]$AssetsDirectory
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$versionPattern = '(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
if ($Version -cnotmatch "^$versionPattern$" -or $Tag -cne "v$Version" -or $Commit -cnotmatch '^[a-f0-9]{40}$') {
    throw 'Unexpected release version, tag or commit.'
}
$notes = Join-Path (Join-Path $PSScriptRoot '../docs/releases') "$Version.md"
if (!(Test-Path -LiteralPath $notes -PathType Leaf) -or [string]::IsNullOrWhiteSpace((Get-Content -LiteralPath $notes -Raw))) {
    throw "Missing release notes for $Tag."
}

function Invoke-GitHub([string[]]$Arguments, [string]$MissingPattern = '') {
    $output = (& gh @Arguments 2>&1) -join "`n"
    if ($LASTEXITCODE -eq 0) { return $output }
    if ($MissingPattern -and $output -match $MissingPattern) { return $null }
    throw "GitHub CLI failed: $output"
}

function Get-Release {
    $json = Invoke-GitHub -Arguments @('release', 'view', $Tag, '--repo', $Repository, '--json',
        'isDraft,isImmutable,isPrerelease,tagName,url,assets') -MissingPattern 'release not found|HTTP 404'
    if ($null -ne $json) { $json | ConvertFrom-Json }
}

function Assert-TagCommit {
    $actual = Invoke-GitHub -Arguments @('api', "repos/$Repository/commits/$Tag", '--jq', '.sha')
    if ($actual -cne $Commit) { throw "Tag $Tag no longer points to the verified build." }
}

$installerName = "XuzuoStudio-Setup-$Version-NativeRelease-x64.exe"
$expectedAssets = @{}
foreach ($name in @($installerName, 'SHA256SUMS.txt')) {
    $file = Get-Item -LiteralPath (Join-Path $AssetsDirectory $name)
    $expectedAssets[$name] = @{
        Path = $file.FullName
        Size = $file.Length
        Sha256 = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    }
}
$record = (Get-Content -LiteralPath $expectedAssets['SHA256SUMS.txt'].Path -Raw).TrimEnd()
if ($record -cne "$($expectedAssets[$installerName].Sha256)  $installerName") {
    throw 'The downloaded build artifact does not match its SHA-256 file.'
}

function Assert-ReleaseAssets($Release, [switch]$MatchBuild) {
    if ($Release.tagName -cne $Tag -or $Release.isPrerelease -or $Release.assets.Count -ne $expectedAssets.Count) {
        throw "Release $Tag has unexpected metadata or attachments."
    }
    foreach ($name in $expectedAssets.Keys) {
        $asset = @($Release.assets | Where-Object name -CEQ $name)
        if ($asset.Count -ne 1 -or $asset[0].state -cne 'uploaded' -or $asset[0].size -le 0 -or
            $asset[0].digest -cnotmatch '^sha256:[a-f0-9]{64}$') {
            throw "GitHub did not confirm the uploaded asset $name."
        }
        $expected = $expectedAssets[$name]
        if ($MatchBuild -and ($asset[0].size -ne $expected.Size -or $asset[0].digest -cne "sha256:$($expected.Sha256)")) {
            throw "GitHub asset $name differs from the verified build."
        }
    }
}

Assert-TagCommit
$release = Get-Release
if ($release -and !$release.isDraft) {
    Assert-ReleaseAssets $release
    if (!$release.isImmutable) { throw "Existing release $Tag is not immutable." }
    Write-Output "Release already published: $($release.url)"
    return
}
if (!$release) {
    Invoke-GitHub -Arguments @('release', 'create', $Tag, '--repo', $Repository, '--verify-tag', '--draft',
        '--title', "序作 $Tag", '--notes-file', $notes) | Out-Null
    $release = Get-Release
}
if (!$release -or !$release.isDraft -or $release.isPrerelease -or $release.tagName -cne $Tag -or
    @($release.assets | Where-Object { !$expectedAssets.ContainsKey($_.name) }).Count) {
    throw "Release $Tag is not a compatible draft."
}

Invoke-GitHub -Arguments @('release', 'upload', $Tag, '--repo', $Repository, '--clobber',
    $expectedAssets[$installerName].Path, $expectedAssets['SHA256SUMS.txt'].Path) | Out-Null
$release = Get-Release
Assert-ReleaseAssets $release -MatchBuild
if (!$release.isDraft) { throw "Release $Tag was published outside this workflow." }

$previous = Invoke-GitHub -Arguments @('api', "repos/$Repository/releases/latest", '--jq', '.tag_name') -MissingPattern 'HTTP 404'
if ($previous -and $previous -cnotmatch "^v$versionPattern$") { throw 'Latest release has an unexpected version tag.' }
$latest = if (!$previous -or [version]$Version -gt [version]$previous.Substring(1)) { 'true' } else { 'false' }
Assert-TagCommit
Invoke-GitHub -Arguments @('release', 'edit', $Tag, '--repo', $Repository, '--draft=false', "--latest=$latest",
    '--title', "序作 $Tag", '--notes-file', $notes) | Out-Null
$release = Get-Release
Assert-ReleaseAssets $release -MatchBuild
if ($release.isDraft -or !$release.isImmutable) { throw "Release $Tag was not published as an immutable release." }
Write-Output $release.url
