# Compares the native program with the Python package of this checkout on a Windows machine.
#
#   windows-parity.ps1 [-Work <directory>] [-Jobs 3] [-Add <sequences>]
#
# Needs uv and the Rust toolchain. The Python package gets an environment of its own in -Work, with
# the versions of uv.lock. No home but scratch ones is read or written.
param(
    [string]$Work = (Join-Path ([IO.Path]::GetTempPath()) "mm-parity"),
    [int]$Jobs = 3,
    [string[]]$Add = @()
)
$ErrorActionPreference = "Stop"
$Native = Split-Path $PSScriptRoot
$Repo = Split-Path $Native
New-Item -ItemType Directory -Force $Work | Out-Null

Get-ChildItem env:MEMTOMEM_* | ForEach-Object { Remove-Item "env:$($_.Name)" }
$env:PYTHONUTF8 = "1"
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:UV_PROJECT_ENVIRONMENT = Join-Path $Work "venv"
if (-not $env:CARGO_TARGET_DIR) { $env:CARGO_TARGET_DIR = Join-Path $Work "target" }

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program $Arguments exits with $LASTEXITCODE" }
}

Push-Location $Repo
Invoke-Checked uv @("sync", "--frozen", "--no-dev", "--package", "memtomem", "--python", "3.12")
Pop-Location
$Python = Join-Path $env:UV_PROJECT_ENVIRONMENT "Scripts\python.exe"

Push-Location $Native
Invoke-Checked cargo @("build", "--locked", "-p", "mm-index", "--examples")
Pop-Location
$Examples = Join-Path $env:CARGO_TARGET_DIR "debug\examples"

$Failed = @()
function Test-Parity([string]$Name, [string[]]$Arguments) {
    Write-Output "== $Name"
    Push-Location (Join-Path $Native "tests\$Name")
    & $Python run.py @Arguments
    if ($LASTEXITCODE -ne 0) { $script:Failed += $Name }
    Pop-Location
}

$env:MM_ADD_BIN = Join-Path $Examples "add_cli.exe"
Test-Parity "parity-add" (@("--jobs", "$Jobs", "--show", "40") + $Add)

if ($Failed) { throw "not the same: $Failed" }
Write-Output "all the same"
