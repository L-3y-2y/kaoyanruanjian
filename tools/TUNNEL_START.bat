@echo off
setlocal
cd /d "%~dp0.."
chcp 65001 >nul

echo ============================================================
echo   START temporary public tunnel  (pre-flight security check)
echo ============================================================
echo.

REM 0) backend must be running (run start.bat in another window first)
curl -s -o nul -w "backend health HTTP %%{http_code}\n" --max-time 5 http://127.0.0.1:8000/api/health
if errorlevel 1 (
  echo [ERROR] Backend is not reachable. Start start.bat first.
  pause
  exit /b 1
)

REM 1) active attack simulation - refuses to continue if any check fails
"backend\.venv\Scripts\python.exe" scripts\tunnel_guard.py pre
if errorlevel 1 (
  echo [ERROR] Pre-flight security check FAILED. Tunnel NOT started.
  echo         Do not expose the app until the failing item is fixed.
  pause
  exit /b 1
)

echo.
echo [OK] Pre-flight passed. Starting Cloudflare quick tunnel...
echo      A public https URL will appear below - give it to your testers.
echo      When the demo is done, run TUNNEL_STOP.bat IMMEDIATELY.
echo ============================================================
echo.

REM 2) launch tunnel; it prints the trycloudflare.com URL to this window
"%~dp0cloudflared.exe" tunnel --url http://127.0.0.1:8000 --no-autoupdate

echo.
echo Tunnel process exited.
pause
