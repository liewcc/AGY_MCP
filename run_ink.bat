@echo off
REM Temporary launcher for the in-progress Ink TUI rebuild (TUI_REBUILD_PLAN.md).
REM run.bat still launches the Textual tui.py until Phase 7 swaps it over.
title AGY MCP - Ink Control Panel (preview)
cd /d "%~dp0"
powershell -ExecutionPolicy Bypass -File "%~dp0run.ps1"
