@echo off
REM Weekly ETA model retraining (Windows).
REM Schedule it once with:
REM   schtasks /Create /SC WEEKLY /D SUN /ST 02:00 /TN "TrackWay ETA Retrain" /TR "D:\TrackWay\backend\scripts\weekly_retrain.bat"
cd /d "%~dp0.."
if not exist logs mkdir logs
set PY=python
if exist venv\Scripts\python.exe set PY=venv\Scripts\python.exe
echo ===== %DATE% %TIME% weekly retrain ===== >> logs\retrain.log
%PY% manage.py retrain_eta_model >> logs\retrain.log 2>&1
