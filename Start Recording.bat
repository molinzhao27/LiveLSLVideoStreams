@echo off
setlocal
set "MOLIN_LAUNCH_DIR=%~dp0"
powershell.exe -NoLogo -NoProfile -NoExit -Command "Set-Location -LiteralPath $env:MOLIN_LAUNCH_DIR; $Host.UI.RawUI.WindowTitle = 'Molin Recording'; Write-Host 'Starting recording with live view and Neon gaze overlay.'; Write-Host 'Use Stop in the live view, then wait for all exports to finish before closing PowerShell.'; & python '.\scripts\record_session.py' --view --record-gaze-overlay; Write-Host 'Recording program finished. See output above for saved files or errors.'"
endlocal
