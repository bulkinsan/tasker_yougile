@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"

if exist "C:\Python314\pythonw.exe" (
    set "PYTHONW=C:\Python314\pythonw.exe"
) else (
    for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do (
        if not defined PYTHONW set "PYTHONW=%%I"
    )
)

if defined PYTHONW (
    start "" "%PYTHONW%" -m task_reporter.gui
    exit /b 0
)

where python.exe >nul 2>&1
if %ERRORLEVEL%==0 (
    start "" python.exe -m task_reporter.gui
    exit /b 0
)

echo [TaskReporter] Не найден Python 3. Установите Python 3.11+ и повторите запуск.
pause
exit /b 1
