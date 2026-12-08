@echo off
REM ==========================================================================
REM  TrackWay - one-click check before deployment
REM  Double-click this file. It runs every check and writes verify_report.txt
REM  next to it. At the end it prints ALL PASSED or which step failed.
REM  Note: step names must not contain ( or ) - cmd.exe would misread them.
REM ==========================================================================
setlocal EnableDelayedExpansion
cd /d "%~dp0"
set ROOT=%~dp0
set LOG=%ROOT%verify_report.txt
set FAILED=
if exist D:\flutter\bin\flutter.bat set PATH=D:\flutter\bin;%PATH%

echo TrackWay verification - %DATE% %TIME% > "%LOG%"
echo. >> "%LOG%"

REM ---------------- backend ----------------
pushd "%ROOT%backend"
set PY=python
if exist venv\Scripts\python.exe set PY=venv\Scripts\python.exe

call :step "Backend: install light ML test deps - numpy, pandas, scikit-learn" "%PY% -m pip install -q numpy pandas scikit-learn scipy joblib"
call :step "Backend: Django system check" "%PY% manage.py check"
call :step "Backend: no missing migrations" "%PY% manage.py makemigrations --check --dry-run"
call :step "Backend: all tests - API, retraining, ETA ranges" "%PY% manage.py test api --noinput"
popd

REM ---------------- Flutter app ----------------
pushd "%ROOT%trackway_app"
call :step "App: flutter pub get" "flutter pub get"
call :step "App: flutter analyze" "flutter analyze --no-fatal-infos"
call :step "App: flutter test" "flutter test"
call :step "App: build release APK" "flutter build apk --release"
popd

echo. >> "%LOG%"
if defined FAILED (
  echo RESULT: FAILED STEPS:!FAILED! >> "%LOG%"
  echo.
  echo ==== SOME CHECKS FAILED:!FAILED!
  echo ==== Details are in verify_report.txt
) else (
  echo RESULT: ALL PASSED >> "%LOG%"
  echo.
  echo ==== ALL PASSED. APK: trackway_app\build\app\outputs\flutter-apk\app-release.apk
)
pause
exit /b 0

:step
echo.
echo ---- %~1
echo. >> "%LOG%"
echo ==================== %~1 >> "%LOG%"
call %~2 >> "%LOG%" 2>&1
if errorlevel 1 (
  echo      FAILED
  echo [FAILED] %~1 >> "%LOG%"
  set FAILED=!FAILED! [%~1]
) else (
  echo      ok
  echo [OK] %~1 >> "%LOG%"
)
exit /b 0
