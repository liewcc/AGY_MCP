@echo off
title AGY MCP - Control Panel
cd /d "%~dp0"

REM Bare `python` / `py` resolve to the Microsoft Store App Execution Alias,
REM which runs under filesystem virtualization and CANNOT see
REM %LOCALAPPDATA%\agy\bin\agy.exe -- so the TUI shows version/model as
REM "(unknown)" / "(none)". Prefer the python.org Install Manager shim, which is
REM not virtualized; fall back to bare python on machines without it.
set "PY=%LOCALAPPDATA%\Python\bin\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" tui.py
