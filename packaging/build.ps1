# Builds the downloadable app: dist\Voice Pilot\ and release\VoicePilot-windows.zip.
# Run from the project folder:  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
& .\.venv\Scripts\python.exe -m pip install -q -r packaging\requirements-build.txt
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean packaging\voice_pilot.spec
New-Item -ItemType Directory -Force release | Out-Null
$zip = "release\VoicePilot-windows.zip"
if (Test-Path $zip) { Remove-Item $zip }
Compress-Archive -Path "dist\Voice Pilot" -DestinationPath $zip -CompressionLevel Optimal
Get-Item $zip | Select-Object Name, Length
