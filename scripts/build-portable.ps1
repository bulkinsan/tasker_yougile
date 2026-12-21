param([string]$Python = 'python')

# Сборщик устанавливается только в отдельное окружение, не в основной Python.
$ErrorActionPreference = 'Stop'
$taskRoot = Split-Path -Parent $PSScriptRoot
$taskBuildPython = Join-Path $taskRoot 'build\portable-venv\Scripts\python.exe'
Push-Location $taskRoot
try {
    if (-not (Test-Path -LiteralPath $taskBuildPython)) {
        & $Python -m venv build\portable-venv
        if ($LASTEXITCODE -ne 0) { throw 'Не удалось создать окружение сборки.' }
    }
    & $taskBuildPython -m pip install 'PyInstaller==6.22.3'
    if ($LASTEXITCODE -ne 0) { throw 'Не удалось установить сборщик.' }
    & $taskBuildPython -B -m unittest discover -s tests -q
    if ($LASTEXITCODE -ne 0) { throw 'Тесты завершились с ошибкой.' }
    # Добавляем только модули приложения. Личные файлы и рабочий кэш не включаются.
    & $taskBuildPython -m PyInstaller --noconfirm --clean --onefile --windowed --name TaskReporter --collect-submodules task_reporter --specpath build --workpath build\pyinstaller --distpath dist run_gui.py
    if ($LASTEXITCODE -ne 0) { throw 'Не удалось собрать переносимое приложение.' }
    Get-Item -LiteralPath (Join-Path $taskRoot 'dist\TaskReporter.exe') | Select-Object FullName, Length
} finally {
    Pop-Location
}
