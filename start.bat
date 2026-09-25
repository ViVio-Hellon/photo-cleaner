@echo off
rem ============================================================
rem  Photo Cleaner launcher
rem  Double-click this file to start Photo Cleaner.
rem  (No command input is needed.)
rem  Photos or folders dropped onto this file are loaded at startup.
rem ============================================================
setlocal
cd /d "%~dp0"

rem 1) Python Launcher (installed with Python from python.org)
py -3 -c "import tkinter" >nul 2>nul
if not errorlevel 1 (
    start "" pyw -3 "%~dp0main.py" %*
    exit /b 0
)

rem 2) python / pythonw on PATH
python -c "import tkinter" >nul 2>nul
if not errorlevel 1 (
    where pythonw >nul 2>nul
    if not errorlevel 1 (
        start "" pythonw "%~dp0main.py" %*
    ) else (
        python "%~dp0main.py" %*
        if errorlevel 1 pause
    )
    exit /b 0
)

echo.
echo  [Photo Cleaner] Python 3 (with tkinter) was not found.
echo.
echo  Please install Python 3.8 or later from https://www.python.org/downloads/
echo  and check "Add python.exe to PATH" during installation.
echo  (No extra libraries are required.)
echo.
pause
exit /b 1
