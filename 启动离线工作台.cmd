@echo off
setlocal
pushd "%~dp0" || exit /b 1
echo A3U OFFLINE - http://127.0.0.1:8013/
".venv\Scripts\python.exe" -B offline_workbench.py
if errorlevel 1 pause
popd
endlocal
