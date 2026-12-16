# Build the installable "AI assistant" plugin packages (D-PLG-006, engine repo Book/20-设计).
#
#   powershell -ExecutionPolicy Bypass -File plugins-src\ai-assistant\build-package.ps1
#       [-CoreDir <folder with slicer-ai.exe> | -CorePackage <earlier ai-assistant-<v>.zip>]
#       [-MacCoreDir <folder with slicer-ai> | -MacCorePackage <earlier ai-assistant-<v>-macos-arm64.zip>]
#       [-WinWheels <folder of .whl>] [-MacWheels <folder of .whl>]
#
# Stages plugin.json, main.py, aia\, ui\, i18n\, icons\ and core\ into artifacts\plugin-build\ai-assistant\<platform>\ and
# zips each (plugin.json at the root) into artifacts\plugins\ (one platform per package, macOS phase 1, owner 12-15):
#   ai-assistant-<version>-win-x64.zip       Windows x64 core (slicer-ai.exe)
#   ai-assistant-<version>.zip               the same bytes, for apps that ask for the package without a platform
#   ai-assistant-<version>-macos-arm64.zip   macOS arm64 core (slicer-ai), only with -MacCoreDir
# each with <zip>.sha256 ("<hex> *<file>").
#
# The package holds the shell only (D-PLG-006 1.0): it uses the Codex installed on this computer and downloads nothing.
# The assistant core (its own licence) is built separately from the closed source (tools/build.py there):
#   -CoreDir      the Windows build folder (slicer-ai.exe and its files);
#   -CorePackage  an earlier Windows package whose core\ is reused unchanged (checked against its .sha256), when only the
#                 shell changed;
#   -MacCoreDir   the macOS arm64 build folder (build/slicer_ai_main.dist of tools/build.py run on a Mac, ad-hoc signed);
#   -MacCorePackage  an earlier macOS package whose core\ is reused unchanged (checked against its .sha256).
# The Claude connection needs the plugin's dependencies (plugin.json "dependencies", D-PLG-006 30.4): -WinWheels / -MacWheels
# are folders with every wheel they need for CPython 3.12 on that platform (pip download anthropic==<pinned> --only-binary=:all:
# --python-version 3.12 --platform win_amd64 / macosx_11_0_arm64 -d <folder>); they go into the package's wheels\ folder so the
# app installs them without the network. Without them the app downloads the dependencies when the plugin is installed.
# Without a Windows core, core\ holds only its README (placeholder). In the macOS zip the program core/slicer-ai is marked
# executable (Unix mode 0755, entries marked as made on Unix); the shell sets the bit again if an unpacker dropped it.
# Every core is checked against the shell before it is packaged (owner 12-15: 0.4.14 paired the shell with an older core
# that had no find_parts): the core's hello answer (`slicer-ai --stdio`, method "hello": version, protocol, tools) must list
# every tool of required-tools.json (= aia/actions.py REQUIRED_CORE_TOOLS), else the build stops. The Windows core is asked
# directly; a macOS core cannot run here, so its folder (or the earlier package's core\) must hold core-info.json, the
# hello answer written on the Mac:
#   printf '{"jsonrpc":"2.0","id":1,"method":"hello"}\n{"jsonrpc":"2.0","id":2,"method":"shutdown"}\n' \
#     | ./slicer-ai --stdio | head -1 > core-info.json
# The answer goes into the package as core\core-info.json.
# artifacts\ is gitignored; never commit the zips.
# ASCII only on purpose (Windows PowerShell 5.1 reads BOM-less scripts in the ANSI code page).

param([string]$CoreDir = '', [string]$CorePackage = '', [string]$MacCoreDir = '', [string]$MacCorePackage = '',
      [string]$WinWheels = '', [string]$MacWheels = '')

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3

$Src = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Src '..\..')).Path
$Build = Join-Path $Root 'artifacts\plugin-build\ai-assistant'
$OutDir = Join-Path $Root 'artifacts\plugins'

function Fail([string]$msg, [int]$code = 1) { Write-Host "build-package: $msg" -ForegroundColor Red; exit $code }

$manifest = Get-Content -Raw -Encoding UTF8 (Join-Path $Src 'plugin.json') | ConvertFrom-Json
$version = $manifest.version
if (-not $version) { Fail 'plugin.json has no version' }
if ($CoreDir -and $CorePackage) { Fail 'give -CoreDir or -CorePackage, not both' }
if ($CoreDir -and -not (Test-Path -LiteralPath (Join-Path $CoreDir 'slicer-ai.exe'))) { Fail "no slicer-ai.exe in $CoreDir" 2 }
if ($MacCoreDir -and $MacCorePackage) { Fail 'give -MacCoreDir or -MacCorePackage, not both' }
if ($MacCoreDir -and -not (Test-Path -LiteralPath (Join-Path $MacCoreDir 'slicer-ai'))) { Fail "no slicer-ai in $MacCoreDir" 2 }
foreach ($w in @($WinWheels, $MacWheels)) {
    if ($w -and -not (Get-ChildItem -LiteralPath $w -Filter '*.whl' -ErrorAction SilentlyContinue)) { Fail "no wheels in $w" 2 }
}
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem

function Get-Sha256([string]$path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($path)
    try { return (($sha.ComputeHash($stream) | ForEach-Object { $_.ToString('x2') }) -join '') } finally { $stream.Dispose() }
}

function Write-Sha256([string]$zip) {
    # LF, not Set-Content's CRLF: `shasum -a 256 -c` on macOS reads the CR as part of the file name
    [IO.File]::WriteAllText($zip + '.sha256', "$(Get-Sha256 $zip) *$([IO.Path]::GetFileName($zip))`n", [Text.Encoding]::ASCII)
}

# -CorePackage / -MacCorePackage: the package's core\ files into a folder, after checking the package against its .sha256
function Expand-Core([string]$package, [string]$folder, [string]$exe) {
    $want = ((Get-Content -Raw -Encoding ASCII ($package + '.sha256')).Trim() -split '\s+')[0].ToLowerInvariant()
    if ((Get-Sha256 $package) -ne $want) { Fail "checksum mismatch: $package" 3 }
    if (Test-Path -LiteralPath $folder) { Remove-Item -Recurse -Force -LiteralPath $folder }
    New-Item -ItemType Directory -Force -Path $folder | Out-Null
    $archive = [System.IO.Compression.ZipFile]::OpenRead($package)
    try {
        foreach ($entry in $archive.Entries) {
            if (-not $entry.FullName.StartsWith('core/') -or $entry.FullName.EndsWith('/')) { continue }
            $out = Join-Path $folder ($entry.FullName.Substring(5).Replace('/', '\'))
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $out) | Out-Null
            [System.IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $out, $true)
        }
    } finally { $archive.Dispose() }
    if (-not (Test-Path -LiteralPath (Join-Path $folder $exe))) { Fail "no core/$exe in $package" 2 }
    return $folder
}
# The core's hello answer ({version, protocol, tools}); every tool of required-tools.json must be in it
$required = @((Get-Content -Raw -Encoding UTF8 (Join-Path $Src 'required-tools.json') | ConvertFrom-Json).tools)
function Get-CoreInfo([string]$folder, [string]$exe, [bool]$run) {
    if ($run) {
        $psi = New-Object Diagnostics.ProcessStartInfo
        $psi.FileName = Join-Path $folder $exe
        $psi.Arguments = '--stdio'
        $psi.UseShellExecute = $false
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.CreateNoWindow = $true
        $proc = [Diagnostics.Process]::Start($psi)
        $err = $proc.StandardError.ReadToEndAsync()
        # Windows PowerShell 5.1 may put a UTF-8 BOM in front of the first line: that line only gets a parse error back
        $proc.StandardInput.WriteLine('')
        $proc.StandardInput.WriteLine('{"jsonrpc":"2.0","id":1,"method":"hello"}')
        $proc.StandardInput.WriteLine('{"jsonrpc":"2.0","id":2,"method":"shutdown"}')
        $proc.StandardInput.Close()
        $out = $proc.StandardOutput.ReadToEndAsync()
        if (-not $proc.WaitForExit(180000)) { $proc.Kill(); Fail "the core in $folder did not answer hello" 4 }
        $line = $out.Result -split "`n" | Where-Object { $_ -match '"id":\s*1\b' } | Select-Object -First 1
        if (-not $line) { Fail "no hello answer from the core in $folder`: $($err.Result)" 4 }
        $answer = $line | ConvertFrom-Json
        if (-not $answer.PSObject.Properties['result']) { Fail "the core in $folder does not answer hello (too old for this shell): $line" 5 }
        $info = $answer.result
    } else {
        $file = Join-Path $folder 'core-info.json'
        if (-not (Test-Path -LiteralPath $file)) { Fail "no core-info.json (the core's hello answer, see the header) in $folder" 4 }
        $info = Get-Content -Raw -Encoding UTF8 $file | ConvertFrom-Json
        if ($info.PSObject.Properties['result']) { $info = $info.result }
    }
    if (-not $info -or -not $info.PSObject.Properties['tools']) { Fail "the core in $folder gives no tool list" 4 }
    $missing = @($required | Where-Object { @($info.tools) -notcontains $_ })
    if ($missing.Count) { Fail "the core in $folder (version $($info.version)) is older than this shell: no $($missing -join ', ')" 5 }
    Write-Host "build-package: core $($info.version) in $folder has every tool the shell needs ($($required.Count))"
    return $info
}

if ($CorePackage) { $CoreDir = Expand-Core $CorePackage (Join-Path $Build 'core-from-package') 'slicer-ai.exe' }
if ($MacCorePackage) { $MacCoreDir = Expand-Core $MacCorePackage (Join-Path $Build 'mac-core-from-package') 'slicer-ai' }

$winInfo = if ($CoreDir) { Get-CoreInfo $CoreDir 'slicer-ai.exe' $true } else { $null }
$macInfo = if ($MacCoreDir) { Get-CoreInfo $MacCoreDir 'slicer-ai' $false } else { $null }
if (-not $CoreDir) { Write-Host 'build-package: no Windows core given: core\ holds only its README (not an installable package)' -ForegroundColor Yellow }

function New-Stage([string]$platform, [string]$core, [string]$wheels, $info) {
    $stage = Join-Path $Build $platform
    if (Test-Path -LiteralPath $stage) { Remove-Item -Recurse -Force -LiteralPath $stage }
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    Copy-Item -LiteralPath (Join-Path $Src 'plugin.json'), (Join-Path $Src 'main.py') -Destination $stage
    foreach ($dir in 'aia', 'ui', 'i18n', 'icons', 'core') {
        Copy-Item -Recurse -LiteralPath (Join-Path $Src $dir) -Destination (Join-Path $stage $dir)
    }
    Get-ChildItem -Recurse -Directory -LiteralPath $stage -Filter '__pycache__' | Remove-Item -Recurse -Force
    if ($core) {
        Copy-Item -Recurse -Force -Path (Join-Path $core '*') -Destination (Join-Path $stage 'core')
        [IO.File]::WriteAllText((Join-Path $stage 'core\core-info.json'), ($info | ConvertTo-Json -Compress -Depth 4), (New-Object Text.UTF8Encoding $false))
    }
    if ($wheels) {
        New-Item -ItemType Directory -Force -Path (Join-Path $stage 'wheels') | Out-Null
        Copy-Item -Force -Path (Join-Path $wheels '*.whl') -Destination (Join-Path $stage 'wheels')
    }
    return $stage
}

# Unzip tools on macOS take the Unix mode only from entries marked as made on Unix: set the host byte of "version made by"
# (central directory headers, PK\1\2, byte 5) to 3. .NET has no public way to write it.
function Set-MadeOnUnix([string]$zip) {
    $bytes = [IO.File]::ReadAllBytes($zip)
    $eocd = -1
    for ($i = $bytes.Length - 22; $i -ge [Math]::Max(0, $bytes.Length - 65557); $i--) {
        if ($bytes[$i] -eq 0x50 -and $bytes[$i + 1] -eq 0x4b -and $bytes[$i + 2] -eq 5 -and $bytes[$i + 3] -eq 6) { $eocd = $i; break }
    }
    if ($eocd -lt 0) { Fail "no end of central directory in $zip" }
    $count = [BitConverter]::ToUInt16($bytes, $eocd + 10)
    $pos = [int][BitConverter]::ToUInt32($bytes, $eocd + 16)
    for ($n = 0; $n -lt $count; $n++) {
        if ([BitConverter]::ToUInt32($bytes, $pos) -ne 0x02014b50) { Fail "bad central directory in $zip" }
        $bytes[$pos + 5] = 3
        $pos += 46 + [BitConverter]::ToUInt16($bytes, $pos + 28) + [BitConverter]::ToUInt16($bytes, $pos + 30) + [BitConverter]::ToUInt16($bytes, $pos + 32)
    }
    [IO.File]::WriteAllBytes($zip, $bytes)
}

function New-Package([string]$stage, [string]$zip, [bool]$unix) {
    if (Test-Path -LiteralPath $zip) { Remove-Item -Force -LiteralPath $zip }
    # Entries with '/' (ZipFile.CreateFromDirectory of Windows PowerShell 5.1 writes '\').
    $archive = [System.IO.Compression.ZipFile]::Open($zip, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        $base = (Resolve-Path $stage).Path.TrimEnd('\') + '\'
        foreach ($file in Get-ChildItem -LiteralPath $stage -Recurse -File) {
            $name = $file.FullName.Substring($base.Length).Replace('\', '/')
            $entry = [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $file.FullName, $name, [System.IO.Compression.CompressionLevel]::Optimal)
            if ($unix) {
                $mode = if ($name -eq 'core/slicer-ai') { 0x81ED } else { 0x81A4 }   # regular file 0755 / 0644
                $entry.ExternalAttributes = [BitConverter]::ToInt32([BitConverter]::GetBytes([uint32]($mode * 65536)), 0)   # Int32 field
            }
        }
    } finally { $archive.Dispose() }
    if ($unix) { Set-MadeOnUnix $zip }
    Write-Sha256 $zip
    $size = [Math]::Round((Get-Item -LiteralPath $zip).Length / 1KB)
    Write-Host "build-package: $zip ($size KB)"
}

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$win = Join-Path $OutDir "ai-assistant-$version-win-x64.zip"
New-Package (New-Stage 'win-x64' $CoreDir $WinWheels $winInfo) $win $false
$plain = Join-Path $OutDir "ai-assistant-$version.zip"
Copy-Item -Force -LiteralPath $win -Destination $plain
Write-Sha256 $plain
Write-Host "build-package: $plain (same bytes as the win-x64 package; core: $(if ($CoreDir) { 'included' } else { 'placeholder' }))"
if ($MacCoreDir) {
    New-Package (New-Stage 'macos-arm64' $MacCoreDir $MacWheels $macInfo) (Join-Path $OutDir "ai-assistant-$version-macos-arm64.zip") $true
}
