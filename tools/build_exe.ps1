# Build the frozen Windows executable (PyInstaller, onedir layout).
#
#   pwsh -File tools/build_exe.ps1
#
# Produces dist\Kliktone\Kliktone.exe with the vendored ExifTool
# distribution bundled into _internal\third_party\exiftool. Needs uv on
# PATH and third_party\exiftool present (gitignored; see README).

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path 'third_party\exiftool\exiftool.exe')) {
    throw 'third_party\exiftool\exiftool.exe is missing - extract the ExifTool Windows distribution into third_party\exiftool first (see README, "Building the Windows executable").'
}

uv sync --group dev
uv run pyinstaller --noconfirm Kliktone.spec

Write-Host ''
Write-Host "Built dist\Kliktone\Kliktone.exe"
