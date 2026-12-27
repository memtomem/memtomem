# Builds one release archive of mm on Windows. Run it in a Visual Studio 2022 developer prompt with
# rustup, Git for Windows and Python 3.12 on PATH.
#
#   release\build.ps1 [-Target x86_64-pc-windows-msvc] [-Out <dir>] [-Cache <dir>]
#
# It writes what release/build.sh writes, with a .zip in place of the .tar.gz. SIGN_COMMAND, when
# set, is run with the path of mm.exe before the program is measured. Give a short -Cache such as
# C:\mm: ONNX Runtime's build repeats its own path in the names of its files.
param(
    [ValidateSet("x86_64-pc-windows-msvc")]
    [string]$Target = "x86_64-pc-windows-msvc",
    [string]$Out,
    [string]$Cache
)
$ErrorActionPreference = "Stop"
$RustVersion = "1.100.1"

$Native = (Resolve-Path "$PSScriptRoot\..").Path
$Repo = (Resolve-Path "$Native\..").Path
if (-not $Out) { $Out = "$Native\target\release-archives" }
if (-not $Cache) { $Cache = "$Native\target\release-cache\$Target" }
New-Item -ItemType Directory -Force $Out, $Cache | Out-Null
$Out = (Resolve-Path $Out).Path
$Cache = (Resolve-Path $Cache).Path

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program failed with $LASTEXITCODE" }
}

$env:RUSTUP_TOOLCHAIN = $RustVersion
Invoke-Checked rustup @("toolchain", "install", $RustVersion, "--profile", "minimal",
    "--no-self-update", "--target", $Target)

$Ort = "$Cache\onnxruntime"
$Inputs = "$Native\tools\build-onnxruntime.sh", "$Native\tools\onnxruntime-ops.config"
$Key = ($Inputs | ForEach-Object { (Get-FileHash $_ -Algorithm SHA256).Hash }) -join "-"
if (-not (Test-Path "$Ort\KEY") -or (Get-Content "$Ort\KEY") -ne $Key) {
    if (Test-Path $Ort) { Remove-Item -Recurse -Force $Ort }
    # By its path: the `bash` that Windows itself has starts WSL.
    $Bash = Join-Path (Split-Path (Split-Path (Get-Command git).Source)) "bin\bash.exe"
    # A shell script takes paths with forward slashes.
    $Unix = { param($Path) $Path.Replace("\", "/") }
    Invoke-Checked $Bash @((& $Unix "$Native\tools\build-onnxruntime.sh"), "--target", $Target,
        "--out", (& $Unix $Ort), "--work", (& $Unix "$Cache\onnxruntime-work"))
    Set-Content "$Ort\KEY" $Key
}

$env:MM_ORT_DIR = $Ort
$env:MM_REQUIRE_ORT = "1"
$env:CARGO_TARGET_DIR = "$Cache\target"
$CargoHome = if ($env:CARGO_HOME) { $env:CARGO_HOME } else { "$env:USERPROFILE\.cargo" }
$Flags = "target.$Target.rustflags=['--remap-path-prefix=$Native=/mm','--remap-path-prefix=$CargoHome=/cargo']"
Push-Location $Native
try {
    # Everything is downloaded and checked here; the build itself, with its scripts, stays offline.
    Invoke-Checked cargo @("fetch", "--locked")
    $env:CARGO_NET_OFFLINE = "true"
    Invoke-Checked cargo @("build", "--config", $Flags, "--release", "--locked",
        "--package", "mm-cli", "--bin", "mm", "--target", $Target)
    $Version = [regex]::Match((Get-Content Cargo.toml -Raw), '(?m)^version = "(.+?)"').Groups[1].Value
    $Name = "mm-$Version-$Target"
    if (Test-Path "$Out\$Name") { Remove-Item -Recurse -Force "$Out\$Name" }
    New-Item -ItemType Directory "$Out\$Name" | Out-Null
    Copy-Item "$env:CARGO_TARGET_DIR\$Target\release\mm.exe", "$Repo\LICENSE" "$Out\$Name"
    if ($env:SIGN_COMMAND) { Invoke-Checked $env:SIGN_COMMAND @("$Out\$Name\mm.exe") }
    Invoke-Checked python @("release\notices.py", "--target", $Target, "--ort", $Ort,
        "--binary", "$Out\$Name\mm.exe", "--version", $Version, "--out", "$Out\$Name")
} finally { Pop-Location }

$Archive = "$Out\$Name.zip"
Compress-Archive -Force -Path "$Out\$Name" -DestinationPath $Archive
$Lines = foreach ($File in "$Name.zip", "$Name/mm.exe") {
    "$((Get-FileHash "$Out\$File" -Algorithm SHA256).Hash.ToLower())  $File"
}
[IO.File]::WriteAllText("$Out\$Name.sha256", ($Lines -join "`n") + "`n")
$Lines
