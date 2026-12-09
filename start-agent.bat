@echo off
rem Starts the outreach agent backend (sending, reply checks, scheduled pipeline).
rem To run it at login: put a SHORTCUT to this file in the Startup folder (Win+R, shell:startup),
rem and set the shortcut's "Run" option to "Minimized". The dashboard still needs `npm run dev` in frontend\.
title Outreach Agent backend
cd /d "%~dp0backend"

rem Already running? Don't start a second copy (two schedulers could double-send).
netstat -ano | findstr /r /c:"127.0.0.1:8000 .*LISTENING" >nul && (
  echo The backend is already running on port 8000.
  timeout /t 5 >nul
  exit /b 0
)

set "UV=uv"
where uv >nul 2>nul || set "UV=%USERPROFILE%\.local\bin\uv.exe"

rem Right after boot PostgreSQL may still be starting: wait until migrations succeed.
:migrate
"%UV%" run alembic upgrade head && goto run
echo Database not ready yet, retrying in 15 seconds...
timeout /t 15 /nobreak >nul
goto migrate

:run
"%UV%" run uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
echo.
echo The backend stopped. Press any key to close this window.
pause >nul
