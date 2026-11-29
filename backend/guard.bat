@echo off
rem =====================================================================
rem  UniAI guard - lightweight health check, runs every 3 minutes
rem  NEVER touches network adapters. Only restarts dead processes.
rem =====================================================================
setlocal enabledelayedexpansion
set LOG=C:\UniAI\logs\guard.log
if not exist C:\UniAI\logs mkdir C:\UniAI\logs

for %%A in (C:\UniAI\logs\guard.log) do if %%~zA GTR 524288 del C:\UniAI\logs\guard.log

rem ---- 1. python service process ----
tasklist /fi "IMAGENAME eq python.exe" 2>nul | findstr /i "python.exe" >nul
if errorlevel 1 (
  echo [%date% %time%] python.exe missing -^> start>>"%LOG%"
  start "" /b cmd /c C:\UniAI\start-server.bat
  ping -n 6 127.0.0.1 >nul
)

rem ---- 2. local http endpoint ----
curl.exe -sf -o nul --max-time 10 http://127.0.0.1:8000/api/health
if errorlevel 1 (
  echo [%date% %time%] local http down -^> restart python>>"%LOG%"
  taskkill /f /im python.exe >nul 2>&1
  ping -n 4 127.0.0.1 >nul
  start "" /b cmd /c C:\UniAI\start-server.bat
  ping -n 6 127.0.0.1 >nul
)

rem ---- 3. cloudflared process ----
tasklist /fi "IMAGENAME eq cloudflared.exe" 2>nul | findstr /i "cloudflared.exe" >nul
if errorlevel 1 (
  echo [%date% %time%] cloudflared missing -^> start>>"%LOG%"
  call C:\UniAI\start-tunnel.bat
  goto end
)

rem ---- 4. public tunnel (3 consecutive failures = restart tunnel) ----
curl.exe -sf -o nul --max-time 20 https://unis.vision/api/health
if errorlevel 1 (
  set N=0
  if exist C:\UniAI\guard.fail set /p N=<C:\UniAI\guard.fail
  set /a N=!N!+1
  (echo !N!)>C:\UniAI\guard.fail
  echo [%date% %time%] public check failed !N!/3>>"%LOG%"
  if !N! GEQ 3 (
    echo [%date% %time%] tunnel dead 3x -^> restart cloudflared>>"%LOG%"
    del C:\UniAI\guard.fail >nul 2>&1
    taskkill /f /im cloudflared.exe >nul 2>&1
    ping -n 4 127.0.0.1 >nul
    call C:\UniAI\start-tunnel.bat
  )
) else (
  if exist C:\UniAI\guard.fail del C:\UniAI\guard.fail >nul 2>&1
)

:end
exit /b 0
