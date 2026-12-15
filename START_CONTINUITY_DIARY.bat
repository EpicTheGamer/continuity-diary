@echo off
cd /d "%~dp0"
call "%~dp0run_python.bat" -m continuity_diary.desktop %*
if errorlevel 1 pause
