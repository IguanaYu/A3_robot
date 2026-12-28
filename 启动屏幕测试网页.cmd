@echo off
setlocal
pushd "%~dp0" || exit /b 1
echo A3U HALL SCREEN TEST - http://127.0.0.1:8014/  (close this window to stop)
if not exist ".venv\Scripts\python.exe" goto fallback
".venv\Scripts\python.exe" -B -X utf8 hall_web.py %*
goto done
:fallback
python -B -X utf8 hall_web.py %*
:done
set "rc=%errorlevel%"
if not "%rc%"=="0" pause
popd
exit /b %rc%
