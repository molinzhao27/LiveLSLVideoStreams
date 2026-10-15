@echo off
setlocal
set "MOLIN_LAUNCH_DIR=%~dp0"
powershell.exe -NoLogo -NoProfile -NoExit -Command "Set-Location -LiteralPath $env:MOLIN_LAUNCH_DIR; $Host.UI.RawUI.WindowTitle = 'Collect Camera Videos'; Write-Host 'Downloading the newest session from the camera nodes, then calibrating and exporting.'; & python '.\scripts\ingest_nodes.py' --latest; Write-Host 'Finished. See output above for saved files or errors.'"
endlocal
