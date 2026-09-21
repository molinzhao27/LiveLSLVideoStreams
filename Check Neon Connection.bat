@echo off
setlocal
set "MOLIN_LAUNCH_DIR=%~dp0"
powershell.exe -NoLogo -NoProfile -NoExit -Command "Set-Location -LiteralPath $env:MOLIN_LAUNCH_DIR; $Host.UI.RawUI.WindowTitle = 'Neon Connection Check'; & python '.\scripts\check_neon_connection.py'; Write-Host 'Connection check finished. See output above.'"
endlocal
