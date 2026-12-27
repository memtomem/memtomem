# Install memtomem on Windows and set it up.
#
#   powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/memtomem/memtomem/main/native/install/install.ps1 | iex"
#
# It downloads one program, checks it against the SHA-256 of its release, puts it in
# %LOCALAPPDATA%\Programs\memtomem and runs `mm setup`. It needs no Python and no administrator
# rights, asks nothing, writes only under your user profile, and can be run again at any time:
# that repairs or upgrades.
#
# Arguments go to `mm setup`; `--uninstall` removes the program and keeps your memories:
#
#   & ([scriptblock]::Create((irm https://raw.githubusercontent.com/memtomem/memtomem/main/native/install/install.ps1))) --preset minimal
#
# Environment:
#   MEMTOMEM_VERSION     install this release instead of the one below
#   MEMTOMEM_BASE_URL    download the archive and SHA256SUMS from here
#   MEMTOMEM_BIN_DIR     install here instead of %LOCALAPPDATA%\Programs\memtomem
#   HTTPS_PROXY          used for every download
#
# The whole script is one function called on the last line, inside braces: a download that stops
# before the closing one is a syntax error and runs nothing. It throws instead of calling `exit`,
# which would close the window of a person who ran it with `iex`.

function Install-Memtomem {
    $setupArguments = @($args | Where-Object { $null -ne $_ })
    $ErrorActionPreference = 'Stop'
    # Windows PowerShell 5.1 draws a progress bar that slows a download many times over.
    $ProgressPreference = 'SilentlyContinue'

    $version = if ($env:MEMTOMEM_VERSION) { $env:MEMTOMEM_VERSION } else { '0.8.0' }
    $base = if ($env:MEMTOMEM_BASE_URL) { $env:MEMTOMEM_BASE_URL.TrimEnd('/') }
    else { "https://github.com/memtomem/memtomem/releases/download/native-v$version" }
    $bin = if ($env:MEMTOMEM_BIN_DIR) { $env:MEMTOMEM_BIN_DIR }
    else { Join-Path $env:LOCALAPPDATA 'Programs\memtomem' }
    if (-not [IO.Path]::IsPathRooted($bin)) {
        throw "memtomem install: MEMTOMEM_BIN_DIR is not an absolute path: $bin"
    }
    $names = 'mm.exe', 'memtomem.exe', 'memtomem-server.exe', 'memtomem-hook.exe'
    # Says that the files of these names are this script's.
    $receipt = Join-Path $bin 'install-receipt.txt'

    # A native command reports failure only through its exit code, and in 5.1 its
    # stderr becomes a terminating error under 'Stop'.
    function Invoke-Native([string]$File, [string[]]$Arguments) {
        $saved = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try { & $File @Arguments | Out-Host } finally { $ErrorActionPreference = $saved }
        return $LASTEXITCODE
    }

    # Windows does not delete or replace a program that runs, but it renames one.
    function Remove-Program([string]$Path) {
        if (-not (Test-Path -LiteralPath $Path)) { return }
        try { Remove-Item -Force -LiteralPath $Path }
        catch { Move-Item -Force -LiteralPath $Path "$Path.$([Guid]::NewGuid()).old" }
    }
    function Remove-OldPrograms {
        Get-ChildItem -LiteralPath $bin -Filter '*.old' -ErrorAction SilentlyContinue |
            Remove-Item -Force -ErrorAction SilentlyContinue
    }

    # The user's own PATH, with its %variables% as they are written.
    function Get-UserPath {
        $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment')
        if (-not $key) { return '' }
        try { return "$($key.GetValue('Path', '', 'DoNotExpandEnvironmentNames'))" }
        finally { $key.Close() }
    }
    function Set-UserPath([string]$Value) {
        $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')
        try { $key.SetValue('Path', $Value, 'ExpandString') } finally { $key.Close() }
        # Changing any variable this way tells the running programs to read them again.
        [Environment]::SetEnvironmentVariable('MEMTOMEM_INSTALLER', '1', 'User')
        [Environment]::SetEnvironmentVariable('MEMTOMEM_INSTALLER', $null, 'User')
    }

    if ($setupArguments -contains '--uninstall') {
        if ($setupArguments.Count -ne 1) { throw 'memtomem install: --uninstall takes no other argument.' }
        if (-not (Test-Path -LiteralPath $receipt)) {
            Write-Host 'Nothing to remove: this script has not installed memtomem for this user.'
            return
        }
        $mm = Join-Path $bin 'mm.exe'
        $undone = $true
        if (Test-Path -LiteralPath $mm) { $undone = (Invoke-Native $mm @('setup', '--undo')) -eq 0 }
        foreach ($name in $names) { Remove-Program (Join-Path $bin $name) }
        Remove-Item -Force -LiteralPath $receipt
        Remove-OldPrograms
        $path = Get-UserPath
        $kept = @($path -split ';' | Where-Object { $_ -and $_.TrimEnd('\') -ne $bin.TrimEnd('\') }) -join ';'
        if ($kept -ne $path) { Set-UserPath $kept }
        if (@(Get-ChildItem -Force -LiteralPath $bin).Count -eq 0) { Remove-Item -LiteralPath $bin }
        else { Write-Host "A file in $bin is still in use. Delete that folder after closing your agents." }
        Write-Host "Removed memtomem's program. Your memories and settings are still in $env:USERPROFILE\.memtomem and your notes folder."
        if (-not $undone) { Write-Host "An agent's entry was left; see above." }
        return
    }

    # On ARM too: Windows runs x64 programs there.
    $name = "mm-$version-x86_64-pc-windows-msvc"
    if (-not [Environment]::Is64BitOperatingSystem) {
        throw 'memtomem install: memtomem needs 64-bit Windows.'
    }
    if (-not (Test-Path -LiteralPath $receipt)) {
        foreach ($file in $names) {
            if (Test-Path -LiteralPath (Join-Path $bin $file)) {
                throw "memtomem install: $(Join-Path $bin $file) belongs to another program, so nothing was installed. To install memtomem beside it, set MEMTOMEM_BIN_DIR to another directory."
            }
        }
    }

    function Get-File([string]$Url, [string]$To) {
        Write-Host "  $Url"
        $request = @{ Uri = $Url; OutFile = $To; UseBasicParsing = $true }
        $proxy = if ($env:HTTPS_PROXY) { $env:HTTPS_PROXY } else { $env:ALL_PROXY }
        if ($proxy) {
            $proxyUri = [Uri]$proxy
            $request.Proxy = $proxyUri.GetLeftPart([UriPartial]::Authority) -replace '//[^/@]*@', '//'
            if ($proxyUri.UserInfo) {
                $user, $secret = $proxyUri.UserInfo -split ':', 2 |
                    ForEach-Object { [Uri]::UnescapeDataString($_) }
                $password = New-Object Security.SecureString
                foreach ($char in "$secret".ToCharArray()) { $password.AppendChar($char) }
                $request.ProxyCredential = New-Object Management.Automation.PSCredential($user, $password)
            }
        }
        try { Invoke-WebRequest @request }
        catch {
            throw "memtomem install: could not download $Url ($($_.Exception.Message)). Behind a proxy, set HTTPS_PROXY. Then run this command again."
        }
    }

    [Net.ServicePointManager]::SecurityProtocol =
        [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $work = Join-Path ([IO.Path]::GetTempPath()) ("memtomem-install-" + [Guid]::NewGuid())
    New-Item -ItemType Directory -Path $work | Out-Null
    try {
        Write-Host "memtomem: downloading $version"
        $sums = Join-Path $work 'SHA256SUMS'
        $archive = Join-Path $work "$name.zip"
        Get-File "$base/SHA256SUMS" $sums
        $line = @(Get-Content -LiteralPath $sums | Where-Object { $_ -match "^[0-9a-f]{64}  $([regex]::Escape($name))\.zip$" })
        if ($line.Count -ne 1) {
            throw "memtomem install: the release has no checksum for $name.zip, so nothing was installed."
        }
        $expected = $line[0].Substring(0, 64)
        Get-File "$base/$name.zip" $archive
        $actual = (Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash.ToLowerInvariant()
        if ($actual -ne $expected) {
            throw "memtomem install: the download does not match its checksum, so it was not used (expected $expected, received $actual)."
        }
        Expand-Archive -LiteralPath $archive -DestinationPath $work
        $program = Join-Path (Join-Path $work $name) 'mm.exe'
        $answer = & $program --version
        if ($LASTEXITCODE -ne 0) {
            throw 'memtomem install: the program does not run on this system, so nothing was installed.'
        }

        New-Item -ItemType Directory -Force -Path $bin | Out-Null
        # Written before the change, so that a run which stops halfway can be repeated and undone.
        Set-Content -LiteralPath $receipt -Value $names
        Remove-OldPrograms
        $new = Join-Path $bin 'mm.exe.new'
        Copy-Item -Force -LiteralPath $program $new
        foreach ($file in $names) { Remove-Program (Join-Path $bin $file) }
        $mm = Join-Path $bin 'mm.exe'
        Move-Item -Force -LiteralPath $new $mm
        foreach ($file in $names[1..3]) {
            $path = Join-Path $bin $file
            # Another name of the same file, or a copy on a drive without such names.
            try { New-Item -ItemType HardLink -Path $path -Value $mm | Out-Null }
            catch { Copy-Item -Force -LiteralPath $mm $path }
        }
        Write-Host "memtomem: installed $answer in $bin"
    }
    finally {
        Remove-Item -Recurse -Force -LiteralPath $work -ErrorAction SilentlyContinue
    }

    $userPath = Get-UserPath
    if (@($userPath -split ';' | ForEach-Object { $_.TrimEnd('\') }) -notcontains $bin.TrimEnd('\')) {
        # First, so that this `mm` comes before that of a Python memtomem.
        Set-UserPath (@($bin, $userPath) -ne '' -join ';')
        Write-Host "PATH: added $bin for your user"
    }
    $newTerminal = ($env:Path -split ';') -notcontains $bin
    if ($newTerminal) { $env:Path = "$bin;$env:Path" }

    Write-Host ''
    if ((Invoke-Native $mm (@('setup') + $setupArguments)) -ne 0) {
        throw "memtomem install: memtomem is installed, but its setup did not finish (see above). Run: mm setup"
    }
    if ($newTerminal) { Write-Host "Open a new terminal to use 'mm' and to start your agents." }
}

if ($true) { Install-Memtomem @args }
