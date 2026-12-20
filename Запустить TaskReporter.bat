@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"

set "PYTHONW="
if exist "C:\Python314\pythonw.exe" (
    set "PYTHONW=C:\Python314\pythonw.exe"
) else (
    for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do (
        if not defined PYTHONW set "PYTHONW=%%I"
    )
)

if defined PYTHONW (
    start "" /d "%~dp0" "%PYTHONW%" -m task_reporter.gui
    exit /b 0
)

set "PYTHON="
if exist "C:\Python314\python.exe" (
    set "PYTHON=C:\Python314\python.exe"
) else (
    for /f "delims=" %%I in ('where python.exe 2^>nul') do (
        if not defined PYTHON set "PYTHON=%%I"
    )
)

if defined PYTHON (
    start "" /d "%~dp0" "%PYTHON%" -m task_reporter.gui
    exit /b 0
)

:no_python
chcp 65001 >nul
echo [TaskReporter] Не найден Python 3. Установите Python 3.11+ и повторите запуск.
pause
exit /b 1
