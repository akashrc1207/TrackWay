@echo off
REM ==========================================================================
REM  TrackWay - copy the backend to the server and update it
REM  Needs: Windows OpenSSH (ssh/scp) + tar (built into Windows 10/11).
REM  Never copies the database, venv, model registry or logs.
REM ==========================================================================
setlocal
cd /d "%~dp0"
REM ---- edit these 3 lines if your server details change ----
set KEY=%USERPROFILE%\.ssh\google_compute_engine
set HOST=akash@8.234.73.243
set REMOTE=/home/akashchandranakd/TrackWay/backend
REM -----------------------------------------------------------
set PKG=%TEMP%\trackway_backend.tgz

echo [1/3] Packing backend...
tar -czf "%PKG%" --exclude=venv --exclude=db.sqlite3 --exclude=db.sqlite3.bak --exclude=__pycache__ --exclude=.trackway_cache --exclude=logs --exclude=staticfiles --exclude=api/ml_models/registry --exclude=*/ml_models/registry --exclude=eta_model.joblib --exclude=scripts/.python_path -C backend .
if errorlevel 1 goto fail

echo [2/3] Uploading...
scp -i "%KEY%" "%PKG%" %HOST%:/tmp/trackway_backend.tgz
if errorlevel 1 goto fail

echo [3/3] Unpacking and updating on the server...
ssh -i "%KEY%" %HOST% "set -e; OWNER=$(sudo stat -c %%U %REMOTE%); sudo -u $OWNER tar --no-same-owner -xzf /tmp/trackway_backend.tgz -C %REMOTE%; sudo bash %REMOTE%/scripts/update_server.sh"
if errorlevel 1 goto fail

echo.
echo ==== Server updated.
pause
exit /b 0

:fail
echo.
echo ==== Deployment FAILED - see the messages above. The server keeps running the old code
echo ==== unless step 3 had started.
pause
exit /b 1
