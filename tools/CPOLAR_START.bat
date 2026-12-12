@echo off
setlocal EnableExtensions
cd /d "%~dp0.."
chcp 65001 >nul

echo ============================================================
echo   START temporary cpolar tunnel (pre-flight security check)
echo ============================================================
echo.

REM 0) backend must be running
curl -s --fail -o nul -w "backend health HTTP %%{http_code}\n" --max-time 5 http://127.0.0.1:8000/api/health
if errorlevel 1 (
  echo [ERROR] Backend is not reachable. Start start.bat first.
  pause
  exit /b 1
)

REM 1) active attack simulation - refuses to continue if any check fails
"backend\.venv\Scripts\python.exe" scripts\tunnel_guard.py pre
if errorlevel 1 (
  echo [ERROR] Pre-flight security check FAILED. Tunnel NOT started.
  pause
  exit /b 1
)

REM 2) locate cpolar.exe (PATH first, then common install locations)
set "CPOLAR_EXE="
where cpolar >nul 2>&1 && set "CPOLAR_EXE=cpolar"
if not defined CPOLAR_EXE if exist "%ProgramFiles%\cpolar\cpolar.exe" set "CPOLAR_EXE=%ProgramFiles%\cpolar\cpolar.exe"
if not defined CPOLAR_EXE if exist "%ProgramFiles(x86)%\cpolar\cpolar.exe" set "CPOLAR_EXE=%ProgramFiles(x86)%\cpolar\cpolar.exe"
if not defined CPOLAR_EXE if exist "%LOCALAPPDATA%\Programs\cpolar\cpolar.exe" set "CPOLAR_EXE=%LOCALAPPDATA%\Programs\cpolar\cpolar.exe"
if not defined CPOLAR_EXE if exist "%~dp0cpolar\cpolar.exe" set "CPOLAR_EXE=%~dp0cpolar\cpolar.exe"

if not defined CPOLAR_EXE (
  echo [ERROR] cpolar.exe not found.
  echo         1. Extract tools\cpolar.zip
  echo         2. Double-click cpolar_amd64.msi and finish the installer
  echo         3. Re-run this script
  echo         Do NOT install cpolar as a Windows service for a temporary demo.
  pause
  exit /b 1
)

REM 3) optional one-time token setup from a local, git-ignored file.
REM    Create tools\cpolar_token.txt containing ONLY your authtoken.
if exist "%~dp0cpolar_token.txt" (
  set /p CPOLAR_TOKEN=<"%~dp0cpolar_token.txt"
  if not defined CPOLAR_TOKEN (
    echo [ERROR] tools\cpolar_token.txt is empty.
    pause
    exit /b 1
  )
  echo [OK] Configuring cpolar authtoken from local token file...
  "%CPOLAR_EXE%" authtoken "%CPOLAR_TOKEN%"
  if errorlevel 1 (
    echo [ERROR] cpolar rejected the authtoken.
    pause
    exit /b 1
  )
) else (
  echo [INFO] No tools\cpolar_token.txt - using existing cpolar authtoken config.
)

echo.
echo [OK] Pre-flight passed. Starting cpolar for local port 8000...
echo      The public https URL will appear below.
echo      IMPORTANT: only this 8000 HTTP tunnel should be online.
echo      Do NOT start the sample Remote Desktop (3389) tunnel.
echo      When the demo is done, press Ctrl+C here, then run TUNNEL_STOP.bat.
echo ============================================================
echo.

"%CPOLAR_EXE%" http 8000
set "CPOLAR_EXIT=%ERRORLEVEL%"

echo.
echo cpolar exited with code %CPOLAR_EXIT%. Running post-close check...
"backend\.venv\Scripts\python.exe" scripts\tunnel_guard.py post
pause
exit /b %CPOLAR_EXIT%
