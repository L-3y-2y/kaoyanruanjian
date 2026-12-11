@echo off
setlocal
REM One-click rebuild of the Android APK. Requires tools\jdk-17.0.21.1+2
REM and tools\gradle-8.11.1-bin.zip (already downloaded in this workspace).
set "JAVA_HOME=%~dp0tools\jdk-17.0.21.1+2"
set "ANDROID_HOME=%LOCALAPPDATA%\Android\Sdk"
set "ANDROID_SDK_ROOT=%ANDROID_HOME%"
set "PATH=%JAVA_HOME%\bin;%PATH%"

cd /d "%~dp0frontend"
call npm run build || exit /b 1
call npx cap sync android || exit /b 1

cd /d "%~dp0frontend\android"
call gradlew.bat :app:assembleDebug --no-daemon || exit /b 1

cd /d "%~dp0"
if not exist releases mkdir releases
copy /Y "frontend\android\app\build\outputs\apk\debug\app-debug.apk" "releases\kaoyanwords-debug.apk" >nul
echo.
echo APK ready: releases\kaoyanwords-debug.apk
endlocal
