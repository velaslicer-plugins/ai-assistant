# Build the installable "AI assistant" plugin package (D-PLG-006, engine repo Book/20-设计).
#
#   powershell -ExecutionPolicy Bypass -File plugins-src\ai-assistant\build-package.ps1 [-CoreDir <folder with slicer-ai.exe>]
#
# Stages plugin.json, main.py, aia\, ui\, i18n\, icons\ and core\ into artifacts\plugin-build\ai-assistant\package\ and zips
# it (plugin.json at the root) to artifacts\plugins\ai-assistant-<version>.zip with its SHA-256 beside it.
#
# The package holds the shell only (D-PLG-006 1.0): it uses the Codex installed on this computer and downloads nothing.
# -CoreDir copies the separately built assistant core (slicer-ai.exe
# and its files, its own licence) into core\; without it core\ holds only its README (placeholder until the core is
# delivered). artifacts\ is gitignored; never commit the zip.
# ASCII only on purpose (Windows PowerShell 5.1 reads BOM-less scripts in the ANSI code page).

param([string]$CoreDir = '')

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 3

$Src = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Src '..\..')).Path
$Stage = Join-Path $Root 'artifacts\plugin-build\ai-assistant\package'
$OutDir = Join-Path $Root 'artifacts\plugins'

function Fail([string]$msg, [int]$code = 1) { Write-Host "build-package: $msg" -ForegroundColor Red; exit $code }

$manifest = Get-Content -Raw -Encoding UTF8 (Join-Path $Src 'plugin.json') | ConvertFrom-Json
$version = $manifest.version
if (-not $version) { Fail 'plugin.json has no version' }

if (Test-Path -LiteralPath $Stage) { Remove-Item -Recurse -Force -LiteralPath $Stage }
New-Item -ItemType Directory -Force -Path $Stage | Out-Null
Copy-Item -LiteralPath (Join-Path $Src 'plugin.json'), (Join-Path $Src 'main.py') -Destination $Stage
foreach ($dir in 'aia', 'ui', 'i18n', 'icons', 'core') {
    Copy-Item -Recurse -LiteralPath (Join-Path $Src $dir) -Destination (Join-Path $Stage $dir)
}
Get-ChildItem -Recurse -Directory -LiteralPath $Stage -Filter '__pycache__' | Remove-Item -Recurse -Force
if ($CoreDir) {
    if (-not (Test-Path -LiteralPath (Join-Path $CoreDir 'slicer-ai.exe'))) { Fail "no slicer-ai.exe in $CoreDir" 2 }
    Copy-Item -Recurse -Force -Path (Join-Path $CoreDir '*') -Destination (Join-Path $Stage 'core')
}

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$zip = Join-Path $OutDir "ai-assistant-$version.zip"
if (Test-Path -LiteralPath $zip) { Remove-Item -Force -LiteralPath $zip }
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
# Entries with '/' (ZipFile.CreateFromDirectory of Windows PowerShell 5.1 writes '\').
$archive = [System.IO.Compression.ZipFile]::Open($zip, [System.IO.Compression.ZipArchiveMode]::Create)
try {
    $base = (Resolve-Path $Stage).Path.TrimEnd('\') + '\'
    foreach ($file in Get-ChildItem -LiteralPath $Stage -Recurse -File) {
        $name = $file.FullName.Substring($base.Length).Replace('\', '/')
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $file.FullName, $name, [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
    }
} finally { $archive.Dispose() }
$sha = [Security.Cryptography.SHA256]::Create()
$hash = (($sha.ComputeHash([IO.File]::ReadAllBytes($zip)) | ForEach-Object { $_.ToString('x2') }) -join '')
"$hash  ai-assistant-$version.zip" | Set-Content -Encoding ASCII ($zip + '.sha256')
$size = [Math]::Round((Get-Item -LiteralPath $zip).Length / 1KB)
Write-Host "build-package: $zip ($size KB, core: $(if ($CoreDir) { 'included' } else { 'placeholder' }))"
