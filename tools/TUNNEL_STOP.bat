@echo off
setlocal
cd /d "%~dp0.."
chcp 65001 >nul

echo ============================================================
echo   STOP temporary public tunnel  +  post-close security check
echo ============================================================
echo.

REM 1) kill ONLY tunnel clients, never the backend
tasklist /FI "IMAGENAME eq cloudflared.exe" 2>nul | find /I "cloudflared.exe" >nul
if not errorlevel 1 (
  echo Stopping cloudflared...
  taskkill /IM cloudflared.exe /F
)
tasklist /FI "IMAGENAME eq cpolar.exe" 2>nul | find /I "cpolar.exe" >nul
if not errorlevel 1 (
  echo Stopping cpolar...
  taskkill /IM cpolar.exe /F
)
echo Tunnel clients stopped ^(if they were running^).

REM 2) wait a moment for the socket to close
timeout /t 2 >nul

REM 3) re-run every security check - must all pass with tunnel closed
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
