@echo off
setlocal
set "PYTHONDONTWRITEBYTECODE=1"
python -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if errorlevel 1 goto try_launcher
python %*
exit /b %errorlevel%

:try_launcher
py -3 -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if errorlevel 1 goto no_python
py -3 %*
exit /b %errorlevel%

:no_python
echo Continuity Diary requires Python 3.11 or later with Tk.
exit /b 1
