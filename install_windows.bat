@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title TTMediaBot - Windows setup

rem Python 3.15 reads and writes text as UTF-8 by default; this gives older versions
rem the same behavior for pip and for the helper scripts started below.
if not defined PYTHONUTF8 set "PYTHONUTF8=1"

echo ==============================================================
echo  TTMediaBot - Windows setup
echo ==============================================================
echo.

rem ---- Python ---------------------------------------------------
rem The bot is optimized for Python 3.15 and runs on Python 3.11 or newer (64-bit); yt-dlp needs 3.11.
call :find_python
if defined PY goto have_python

echo [INFO] Python 3.11 or newer (64-bit) was not found on this computer.
echo        Installing Python 3.15 through the Python install manager.
where winget >nul 2>nul
if errorlevel 1 goto python_manual
echo        winget install 9NQ7512CXL7T --accept-package-agreements
winget install 9NQ7512CXL7T --accept-package-agreements --accept-source-agreements
rem winget also reports an error when the manager is already installed, so only the
rem result counts: is the manager there now?
call :find_pymanager
if not defined PYM goto python_restart
echo        "%PYM%" install --configure -y
"%PYM%" install --configure -y
echo        "%PYM%" install -y 3.15
"%PYM%" install -y 3.15
call :find_python
if defined PY goto have_python
goto python_restart

:python_manual
echo [ERROR] Python 3.11 or newer (64-bit) was not found and winget is not available.
echo         Install Python 3.15 yourself (recommended):
echo           winget install 9NQ7512CXL7T --accept-package-agreements
echo           py install 3.15
echo         or download the Python install manager from https://www.python.org/downloads/
echo         Then open a NEW command window and run this file again.
goto fail

:python_restart
echo.
echo [INFO] Python 3.15 was requested, but this window cannot see it yet (Windows updates
echo        the search path only for windows opened afterwards). If the installation above
echo        reported a problem, fix it first. Then close this window, open a NEW one and
echo        run install_windows.bat again.
goto fail

:have_python
%PY% -c "import sys; print('[OK] Python {}.{}.{} ({}-bit) will be used.'.format(sys.version_info[0], sys.version_info[1], sys.version_info[2], 64 if sys.maxsize > 2**32 else 32))"
%PY% -c "import sys; raise SystemExit(0 if sys.version_info[:2] >= (3, 15) else 1)" >nul 2>nul
if errorlevel 1 call :note_older_python
echo.

echo [1/3] Creating the virtual environment...
if exist "venv\Scripts\python.exe" goto venv_ready
%PY% -m venv venv
if errorlevel 1 goto fail
:venv_ready
"venv\Scripts\python.exe" -c "import sys; print('    Virtual environment: Python {}.{}.{}'.format(sys.version_info[0], sys.version_info[1], sys.version_info[2]))"

echo [2/3] Installing the Python requirements...
"venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto fail
"venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto fail

echo [3/3] Checking Deno, FFmpeg and the TeamTalk 5 SDK library...
echo           Missing pieces are installed or downloaded for you: Deno (the JavaScript
echo           runtime of yt-dlp) with pip, FFmpeg through winget
echo           (or Chocolatey / Scoop), the SDK from the official BearWare download page.
echo           The SDK is a .7z archive: it is downloaded and unpacked in your Temp folder
echo           and deleted afterwards; only TeamTalk5.dll, TeamTalk5.lib and TeamTalk.h
echo           stay, in the TeamTalk_DLL folder of the bot. When
echo           nothing on this computer can open .7z files, 7-Zip is installed with winget
echo           or its portable 7zr.exe is downloaded for the unpacking.
"venv\Scripts\python.exe" tools\setup_deps.py all
if errorlevel 1 goto deps_attention
goto finish

:deps_attention
echo.
echo [WARNING] Deno, FFmpeg and/or the TeamTalk library still need your attention. Read the
echo           messages above; they say what to do by hand. The bot cannot start before both
echo           are in place. Afterwards run this file again, or only this step with:
echo             venv\Scripts\python.exe tools\setup_deps.py all
echo           If only the TeamTalk library failed: download the Standard Edition for
echo           Windows 10/11 x64 in your browser from https://bearware.dk/?page_id=419
echo           and install that file with:
echo             venv\Scripts\python.exe tools\setup_deps.py sdk --sdk-file "C:\path\to\tt5sdk_v5.23a_win64.7z"

:finish
echo.
echo Done. Edit config.json, then start the bot with TTMediaBot.bat.
echo Run TTMediaBot.bat --check to verify which FFmpeg will be used.
echo.
pause
exit /b 0

:fail
echo.
echo Setup failed. Fix the problem above and run this file again.
pause
exit /b 1

rem ---------------------------------------------------------------
rem Subroutines (reached only through "call")
rem ---------------------------------------------------------------

:find_python
rem Sets PY to the command that starts the best Python: 3.15 first, then any
rem 64-bit Python 3.11 or newer. PY stays empty when there is none.
set "PY="
call :try_python "py -V:3.15"
if defined PY exit /b 0
call :try_python "py -3.15"
if defined PY exit /b 0
call :try_python "py -3"
if defined PY exit /b 0
call :try_python "python"
exit /b 0

:try_python
set "CANDIDATE=%~1"
rem Standard input is closed here (nul) so a first-run question of the Python launcher
rem can never wait for a key press.
%CANDIDATE% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) and sys.maxsize > 2**32 else 1)" >nul 2>nul <nul
if errorlevel 1 exit /b 0
set "PY=%CANDIDATE%"
exit /b 0

:find_pymanager
rem Sets PYM to the Python install manager command (empty when it cannot be found).
set "PYM="
where pymanager >nul 2>nul
if not errorlevel 1 set "PYM=pymanager"
if defined PYM exit /b 0
if exist "%LOCALAPPDATA%\Microsoft\WindowsApps\pymanager.exe" set "PYM=%LOCALAPPDATA%\Microsoft\WindowsApps\pymanager.exe"
exit /b 0

:note_older_python
echo        Python 3.15 is the version the bot is optimized for; this one still works.
echo        To use 3.15 later: winget install 9NQ7512CXL7T --accept-package-agreements,
echo        then py install 3.15, delete the venv folder and run this file again.
exit /b 0
