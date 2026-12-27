# Starts one finished mm.exe on this machine and uses it once, with a home of its own.
#
#   smoke.ps1 <mm.exe> [-Models <directory with cached models>] [-Download]
#
# Without a switch it searches by keyword only. -Models uses the default embedding model from a
# cache; -Download lets the program fetch a small one (90 MB) itself.
param(
    [Parameter(Mandatory)][string]$Mm,
    [string]$Models,
    [switch]$Download
)
$ErrorActionPreference = "Stop"
$Mm = (Resolve-Path $Mm).Path
$Root = Join-Path ([IO.Path]::GetTempPath()) "mm-smoke-$([Guid]::NewGuid())"
$Notes = Join-Path $Root "notes"
$Settings = Join-Path $Root ".memtomem"
# Windows finds the local application data below USERPROFILE, and only where it exists.
$Local = Join-Path $Root "AppData\Local"
New-Item -ItemType Directory $Notes, $Settings, (Join-Path $Local "Temp") | Out-Null

# Nothing of the caller's memtomem is read or written.
Get-ChildItem env:MEMTOMEM_* | ForEach-Object { Remove-Item "env:$($_.Name)" }
$env:USERPROFILE = $Root
$env:HOME = $Root
$env:LOCALAPPDATA = $Local
$env:MEMTOMEM_NATIVE_IDLE_SECONDS = "5"
Set-Location $Root

$Embedding = @{ provider = "none"; dimension = 0 }
if ($Models) {
    $env:MEMTOMEM_FASTEMBED_CACHE = (Resolve-Path $Models).Path
    $env:HF_HUB_OFFLINE = "1"
    $Embedding = @{ provider = "onnx"; model = "multilingual-e5-small"; dimension = 384 }
} elseif ($Download) {
    Remove-Item env:HF_HUB_OFFLINE -ErrorAction Ignore
    $env:MEMTOMEM_FASTEMBED_CACHE = (Join-Path $Root "models")
    $Embedding = @{ provider = "onnx"; model = "all-MiniLM-L6-v2"; dimension = 384 }
}
$Note = "# Deploy`n`nThe canary window is forty minutes.`n`n# Lunch`n`nNoodles on Friday.`n"
[IO.File]::WriteAllText((Join-Path $Notes "a.md"), $Note)
$Config = @{
    indexing = @{ auto_discover = $false; memory_dirs = @($Notes) }
    embedding = $Embedding
} | ConvertTo-Json -Depth 5
[IO.File]::WriteAllText((Join-Path $Settings "config.json"), $Config)

function Test-Step([string]$Name, [string]$Expected, [scriptblock]$Run) {
    $Found = (& $Run) -join "`n"
    if ($LASTEXITCODE -ne 0) { throw "$Name exits with ${LASTEXITCODE}: $Found" }
    if (-not $Found.Contains($Expected)) { throw "$Name does not say '$Expected': $Found" }
    Write-Output "ok: $Name"
}

Test-Step "--version" "memtomem " { & $Mm --version }
Test-Step "index" "2 new" { & $Mm index $Notes }
Test-Step "search" "forty minutes" { & $Mm search "canary window" --format json }
if ($Embedding.provider -eq "onnx") {
    Test-Step "dense search" "+ 2 dense" { & $Mm search "canary" 2>&1 }
}
$Session = @(
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}'
    '{"jsonrpc":"2.0","method":"notifications/initialized"}'
    '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
)
Test-Step "serve-stdio" "mem_search" { $Session | & $Mm serve-stdio }
Write-Output "finished: $Mm on $([Environment]::OSVersion.VersionString)"
