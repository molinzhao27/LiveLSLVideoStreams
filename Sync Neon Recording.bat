@echo off
setlocal
set "MOLIN_LAUNCH_DIR=%~dp0"
set "MOLIN_NEON_FOLDER=%~1"
powershell.exe -NoLogo -NoProfile -NoExit -Command "Set-Location -LiteralPath $env:MOLIN_LAUNCH_DIR; $Host.UI.RawUI.WindowTitle = 'Sync Neon Recording'; $folder = $env:MOLIN_NEON_FOLDER; if (-not $folder) { $folder = Read-Host 'Neon recording folder (or drag it onto this .bat)' }; & python '.\scripts\neon_sync.py' --latest $folder; Write-Host 'Finished. See output above.'"
endlocal
