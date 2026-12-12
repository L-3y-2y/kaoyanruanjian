@echo off
setlocal EnableExtensions
cd /d "%~dp0.."
chcp 65001 >nul

echo ============================================================
echo   STOP temporary cpolar tunnel + post-close security check
echo ============================================================
echo.

REM Kill ONLY cpolar, never the backend or MySQL.
tasklist /FI "IMAGENAME eq cpolar.exe" 2>nul | find /I "cpolar.exe" >nul
if errorlevel 1 (
  echo [INFO] No cpolar process running.
) else (
  echo Stopping cpolar...
  taskkill /IM cpolar.exe /F
)

timeout /t 2 >nul

"backend\.venv\Scripts\python.exe" scripts\tunnel_guard.py post
if errorlevel 1 (
  echo [WARNING] Post-close check FAILED - review the items above.
) else (
  echo [OK] Tunnel closed and all security checks passed.
  echo      Backend is still running for local / same-WiFi use.
)

echo.
echo ============================================================
pause
