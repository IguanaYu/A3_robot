@echo off
setlocal
pushd "%~dp0" || exit /b 1
echo A3U LIVE - http://127.0.0.1:8012/
".venv\Scripts\python.exe" -B -m uvicorn app:app --host 127.0.0.1 --port 8012
if errorlevel 1 pause
popd
endlocal
