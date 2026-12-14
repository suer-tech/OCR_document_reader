@echo off
setlocal
py -3.14 "%~dp0trace_viewer.py"
if errorlevel 1 pause
