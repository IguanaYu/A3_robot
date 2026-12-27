@echo off
setlocal
pushd "%~dp0"
if not exist ".venv\Scripts\python.exe" goto fallback
".venv\Scripts\python.exe" -B -X utf8 hall_test.py %*
goto done
:fallback
python -B -X utf8 hall_test.py %*
:done
set "rc=%errorlevel%"
if "%~1"=="" if not "%rc%"=="0" pause
popd
exit /b %rc%
