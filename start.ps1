param([int]$Port = 4173)
$ErrorActionPreference = 'Stop'
$bundledPython = Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
$pythonCommand = if (Test-Path -LiteralPath $bundledPython) { $bundledPython } else { 'python' }
Set-Location -LiteralPath $PSScriptRoot
Write-Host "正在启动序作工作台，地址为 http://127.0.0.1:$Port"
& $pythonCommand (Join-Path $PSScriptRoot 'server.py') --port $Port
