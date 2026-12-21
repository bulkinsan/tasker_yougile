"""Точка входа для сборки TaskReporter в автономный .exe (PyInstaller)."""

from task_reporter.gui import main

if __name__ == "__main__":
    raise SystemExit(main())
