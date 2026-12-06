@echo off
setlocal
set "MOLIN_LAUNCH_DIR=%~dp0"
powershell.exe -NoLogo -NoProfile -NoExit -Command "Set-Location -LiteralPath $env:MOLIN_LAUNCH_DIR; $Host.UI.RawUI.WindowTitle = 'Molin Recording (Camera Nodes)'; Write-Host 'Starting recording with Raspberry Pi camera nodes (gopro_nodes.json) and automatic per-node GPIO LED sync.'; Write-Host 'Nodes blink their own LEDs automatically on start, restart, and every 15 min. Use Stop, then Collect Camera Videos.bat.'; & python '.\scripts\record_session.py' --view --record-gaze-overlay --gopro-nodes; Write-Host 'Recording program finished. See output above for saved files or errors.'"
endlocal
