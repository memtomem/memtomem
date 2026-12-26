# Install memtomem on Windows and set it up.
#
#   powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/memtomem/memtomem/main/install.ps1 | iex"
#
# It installs uv if it is missing (a pinned release, checked against the SHA-256
# below), installs memtomem with uv, and runs `mm setup`. It asks nothing, needs no
# administrator rights, writes only under your user profile, and can be run again at
# any time.
#
# Arguments go to `mm setup`:
#
#   & ([scriptblock]::Create((irm https://raw.githubusercontent.com/memtomem/memtomem/main/install.ps1))) --preset minimal
#
# Environment:
#   MEMTOMEM_VERSION     install this release instead of the pinned one
#   MEMTOMEM_WHEEL       install this local wheel file instead of a release
#   MEMTOMEM_EXTRAS      extras to install (default: all)
#   HTTPS_PROXY          used for every download
#
# The whole script is one function called on the last line, inside braces: a download
# that stops before the closing one is a syntax error and runs nothing. It throws instead of calling `exit`, which would
# close the window of a person who ran it with `iex`.

function Install-Memtomem {
    $setupArguments = @($args | Where-Object { $null -ne $_ })
    $ErrorActionPreference = 'Stop'
    # Windows PowerShell 5.1 draws a progress bar that slows a download many times over.
    $ProgressPreference = 'SilentlyContinue'

    $version = if ($env:MEMTOMEM_VERSION) { $env:MEMTOMEM_VERSION } else { '0.8.0' }
    $extras = if ($env:MEMTOMEM_EXTRAS) { $env:MEMTOMEM_EXTRAS } else { 'all' }
    $uvVersion = '0.12.17'
    # x64 on ARM too: sqlite-vec has no Windows ARM64 build, and Windows runs x64 programs there.
    $uvArchive = 'uv-x86_64-pc-windows-msvc.zip'
    $uvSha256 = 'a252121d5b59398fcb137c6ea448176459a44010f33f67e0072305a637119ca7'

    $binDir = if ($env:XDG_BIN_HOME) { $env:XDG_BIN_HOME } else { Join-Path $env:USERPROFILE '.local\bin' }

    # A native command reports failure only through its exit code, and in 5.1 its
    # stderr becomes a terminating error under 'Stop'.
    function Invoke-Native([string]$File, [string[]]$Arguments) {
        $saved = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { & $File @Arguments | Out-Host } finally { $ErrorActionPreference = $saved }
        return $LASTEXITCODE
    }

    $uv = $null
    $onPath = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($onPath) { $uv = $onPath.Source }
    elseif (Test-Path (Join-Path $binDir 'uv.exe')) { $uv = Join-Path $binDir 'uv.exe' }

    if ($uv) {
        Write-Host "uv: found $uv"
    }
    else {
        Write-Host "uv: installing $uvVersion"
        $work = Join-Path ([IO.Path]::GetTempPath()) ("memtomem-install-" + [Guid]::NewGuid())
        New-Item -ItemType Directory -Path $work | Out-Null
        try {
            $archive = Join-Path $work $uvArchive
            $url = "https://github.com/astral-sh/uv/releases/download/$uvVersion/$uvArchive"
            [Net.ServicePointManager]::SecurityProtocol =
                [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
            $request = @{ Uri = $url; OutFile = $archive; UseBasicParsing = $true }
            $proxy = if ($env:HTTPS_PROXY) { $env:HTTPS_PROXY } else { $env:ALL_PROXY }
            if ($proxy) {
                $proxyUri = [Uri]$proxy
                $request.Proxy = $proxyUri.GetLeftPart([UriPartial]::Authority) -replace '//[^/@]*@', '//'
                if ($proxyUri.UserInfo) {
                    $name, $secret = $proxyUri.UserInfo -split ':', 2 |
                        ForEach-Object { [Uri]::UnescapeDataString($_) }
                    $password = New-Object Security.SecureString
                    foreach ($char in "$secret".ToCharArray()) { $password.AppendChar($char) }
                    $request.ProxyCredential = New-Object Management.Automation.PSCredential($name, $password)
                }
            }
            try { Invoke-WebRequest @request }
            catch {
                throw "memtomem install: could not download $url ($($_.Exception.Message)). Behind a proxy, set HTTPS_PROXY. Then run this command again."
            }
            $actual = (Get-FileHash -Algorithm SHA256 -Path $archive).Hash.ToLowerInvariant()
            if ($actual -ne $uvSha256) {
                throw "memtomem install: the uv download does not match its checksum, so it was not used (expected $uvSha256, received $actual)."
            }
            Expand-Archive -Path $archive -DestinationPath (Join-Path $work 'uv')
            New-Item -ItemType Directory -Force -Path $binDir | Out-Null
            foreach ($name in 'uv.exe', 'uvx.exe') {
                Copy-Item -Force (Join-Path (Join-Path $work 'uv') $name) (Join-Path $binDir $name)
            }
            $uv = Join-Path $binDir 'uv.exe'
        }
        finally {
            Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
        }
    }

    $arguments = @('tool', 'install', '--python', '3.12')
    if ($env:MEMTOMEM_WHEEL) {
        if (-not (Test-Path -PathType Leaf $env:MEMTOMEM_WHEEL)) {
            throw "memtomem install: MEMTOMEM_WHEEL names no file: $env:MEMTOMEM_WHEEL"
        }
        $wheel = (Resolve-Path $env:MEMTOMEM_WHEEL).ProviderPath
        $wheelUri = ([Uri]('file:///' + ($wheel -replace '\\', '/').TrimStart('/'))).AbsoluteUri
        Write-Host "memtomem: installing $(Split-Path -Leaf $wheel)"
        # Same version number, possibly another build: do not reuse the old one.
        $arguments += @('--reinstall-package', 'memtomem', "memtomem[$extras] @ $wheelUri")
    }
    else {
        Write-Host "memtomem: installing $version"
        $arguments += "memtomem[$extras]==$version"
    }
    if ((Invoke-Native $uv $arguments) -ne 0) {
        throw "memtomem install: uv could not install memtomem (see its message above). Close agents that are using memtomem; behind a proxy, set HTTPS_PROXY. Then run this command again."
    }

    $toolBin = "$(@(& $uv tool dir --bin)[0])".Trim()
    $mm = Join-Path $toolBin 'mm.exe'
    if (-not (Test-Path $mm)) { throw "memtomem install: $mm is missing. Run: $uv tool list" }
    $newTerminal = ($env:Path -split ';') -notcontains $toolBin
    if ($newTerminal) {
        Invoke-Native $uv @('tool', 'update-shell') | Out-Null
        $env:Path = "$toolBin;$env:Path"
    }

    Write-Host ''
    if ((Invoke-Native $mm (@('setup') + $setupArguments)) -ne 0) {
        throw "memtomem install: memtomem is installed, but its setup did not finish (see above). Run: mm setup"
    }
    if ($newTerminal) { Write-Host "Open a new terminal to use 'mm' and to start your agents." }
}

if ($true) { Install-Memtomem @args }
