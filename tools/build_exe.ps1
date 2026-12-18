# Build the frozen Windows executable (PyInstaller, onedir layout).
#
#   pwsh -File tools/build_exe.ps1
#
# Produces dist\Shutterbox\Shutterbox.exe with the vendored ExifTool
# distribution bundled into _internal\third_party\exiftool. Needs uv on
# PATH and third_party\exiftool present (gitignored; see README).

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path 'third_party\exiftool\exiftool.exe')) {
    throw 'third_party\exiftool\exiftool.exe is missing - extract the ExifTool Windows distribution into third_party\exiftool first (see README, "Building the Windows executable").'
}

uv sync --group dev
uv run pyinstaller --noconfirm Shutterbox.spec

Write-Host ''
Write-Host "Built dist\Shutterbox\Shutterbox.exe"
