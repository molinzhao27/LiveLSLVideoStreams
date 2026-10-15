@echo off
setlocal
set "MOLIN_LAUNCH_DIR=%~dp0"
powershell.exe -NoLogo -NoProfile -NoExit -Command "Set-Location -LiteralPath $env:MOLIN_LAUNCH_DIR; $Host.UI.RawUI.WindowTitle = 'Molin Recording (Camera Nodes)'; Write-Host 'Starting recording with the Raspberry Pi camera nodes in gopro_nodes.json.'; Write-Host 'The nodes save the camera videos. Use Stop in the live view, then run Collect Camera Videos.bat.'; & python '.\scripts\record_session.py' --view --record-gaze-overlay --gopro-nodes; Write-Host 'Recording program finished. See output above for saved files or errors.'"
endlocal
