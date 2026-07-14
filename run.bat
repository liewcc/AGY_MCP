@echo off
REM Launches the Ink control panel (see run.ps1). Replaces the old Textual
REM tui.py launcher, which is retired. run.ps1 starts agy_service.py via the
REM REAL pythoncore interpreter (not the %LOCALAPPDATA%\Python\bin shim, which
REM activates MSIX filesystem virtualization and hides agy.exe).
title AGY MCP - Control Panel
cd /d "%~dp0"
powershell -ExecutionPolicy Bypass -File "%~dp0run.ps1"
