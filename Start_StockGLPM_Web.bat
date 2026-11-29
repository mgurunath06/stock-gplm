@echo off
setlocal

if /i "%~1"=="--watch-8765" goto watcher
if /i "%~1"=="--cloud-download" goto cloud_download_worker

title Start StockGLPM Web
set "APP_DIR=%~dp0"
call :find_python
if errorlevel 1 exit /b 1
call :set_environment
call :start_downloader

curl -fsS --max-time 5 http://127.0.0.1:8765/ >nul 2>&1
if errorlevel 1 (
  echo Starting StockGLPM Live Lab...
  call :start_server
) else (
  echo StockGLPM Live Lab is already responding.
)

tasklist /FI "WINDOWTITLE eq StockGLPM Web Watcher" /NH 2>nul | findstr /I /C:"cmd.exe" >nul
if errorlevel 1 (
  echo Starting the web watchdog...
  start "StockGLPM Web Watcher" /min cmd /c ""%~f0" --watch-8765"
) else (
  echo Web watchdog is already running.
)

echo Waiting for http://127.0.0.1:8765 ...
set /a TRIES=0
:wait_for_web
curl -fsS --max-time 5 http://127.0.0.1:8765/ >nul 2>&1
if not errorlevel 1 goto web_ready
set /a TRIES+=1
if %TRIES% GEQ 120 goto web_slow
timeout /t 5 /nobreak >nul
goto wait_for_web

:web_ready
echo Live Lab is ready.
call :start_cloud
echo Opening the browser.
start "" http://127.0.0.1:8765
exit /b 0

:web_slow
echo Live Lab has not responded yet. The watchdog will keep trying.
echo Open http://127.0.0.1:8765 after the server finishes starting.
pause
exit /b 1

:watcher
title StockGLPM Web Watcher
set "APP_DIR=%~dp0"
call :find_python
if errorlevel 1 exit /b 1
call :set_environment
if not exist "%APP_DIR%var\live-lab" mkdir "%APP_DIR%var\live-lab"
set "WATCH_LOG=%APP_DIR%var\live-lab\web-watcher.log"
set /a FAILURES=0
echo [%date% %time%] Watchdog started.>>"%WATCH_LOG%"

:watch_loop
curl -fsS --max-time 5 http://127.0.0.1:8765/ >nul 2>&1
if errorlevel 1 goto watch_failed
set /a FAILURES=0
timeout /t 30 /nobreak >nul
goto watch_loop

:cloud_download_worker
title StockGLPM Cloud Download
set "APP_DIR=%~dp0"
call :find_python
if errorlevel 1 exit /b 1
call :set_environment
if not exist "%APP_DIR%var\runs" mkdir "%APP_DIR%var\runs"
echo [%date% %time%] Verified cloud download worker started.>>"%APP_DIR%var\runs\cloud-retention.log"
"%PY%" -m stock_gplm.app.cloud_retention >>"%APP_DIR%var\runs\cloud-retention.log" 2>&1
exit /b %errorlevel%

:watch_failed
set /a FAILURES+=1
echo [%date% %time%] Health check failed (%FAILURES%/3).>>"%WATCH_LOG%"
if %FAILURES% LSS 3 (
  timeout /t 10 /nobreak >nul
  goto watch_loop
)

echo [%date% %time%] Live Lab is unresponsive; restarting it.>>"%WATCH_LOG%"
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /R /C:":8765 .*LISTENING"') do taskkill /PID %%P /F >nul 2>&1
timeout /t 2 /nobreak >nul
call :start_server
set /a FAILURES=0
timeout /t 30 /nobreak >nul
goto watch_loop

:find_python
set "PY=E:\Guru\Learning\Alekhya\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%APP_DIR%.venv\Scripts\python.exe"
if exist "%PY%" exit /b 0
echo Python environment not found.
echo Checked:
echo   E:\Guru\Learning\Alekhya\venv\Scripts\python.exe
echo   %APP_DIR%.venv\Scripts\python.exe
pause
exit /b 1

:set_environment
cd /d "%APP_DIR%"
set "PYTHONPATH=%APP_DIR%src"
set "PYTHONUTF8=1"
exit /b 0

:start_server
start "StockGLPM Live Lab" /min cmd /c ""%PY%" -m stock_gplm.app.live_lab --port 8765"
exit /b 0

:start_downloader
tasklist /FI "WINDOWTITLE eq StockGLPM Cloud Download" /NH 2>nul | findstr /I /C:"cmd.exe" >nul
if errorlevel 1 (
  echo Starting verified cloud-to-PC download...
  start "StockGLPM Cloud Download" /min cmd /c ""%~f0" --cloud-download"
) else (
  echo Verified cloud-to-PC download is already running.
)
exit /b 0

:start_cloud
echo Ensuring the Oracle live collector and cloud sync are running...
powershell.exe -NoProfile -Command "$ProgressPreference='SilentlyContinue'; try { $r=Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8765/api/collector/start' -ContentType 'application/json' -Body '{}' -TimeoutSec 75; $r | ConvertTo-Json -Compress -Depth 6; if(-not $r.ok){exit 1} } catch { Write-Error $_.Exception.Message; exit 1 }"
if errorlevel 1 (
  echo.
  echo WARNING: The dashboard started, but Oracle collector startup failed.
  echo Check the dashboard Data link for token or cloud connection details.
) else (
  echo.
  echo Oracle startup request completed. Existing processes are left running.
)
exit /b 0
