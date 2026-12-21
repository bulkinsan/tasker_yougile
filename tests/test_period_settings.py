"""Сохранение периода и восстановление после запуска без сброса на сегодня."""

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from task_reporter.config import AppConfig, load_app_config, save_app_config
from task_reporter.gui import TaskReporterApp


class PeriodSettingsTests(unittest.TestCase):
    def app(self, start="14.12.2026", end="18.12.2026"):
        app = TaskReporterApp.__new__(TaskReporterApp)
        app.cfg = AppConfig()
        app.date_from_var = Mock()
        app.date_to_var = Mock()
        app.date_from_var.get.return_value = start
        app.date_to_var.get.return_value = end
        return app

    def test_round_trip_and_restore(self):
        app = self.app()
        self.assertTrue(app._capture_period())
        with tempfile.TemporaryDirectory() as folder:
            with patch("task_reporter.config.CONFIG_FILE", Path(folder) / "config.json"):
                save_app_config(app.cfg)
                app.cfg = load_app_config()
        app._restore_period()
        app.date_from_var.set.assert_called_once_with("14.12.2026")
        app.date_to_var.set.assert_called_once_with("18.12.2026")

    def test_invalid_input_keeps_previous_period(self):
        for start, end in (("14.", "18.12.2026"), ("20.12.2026", "18.12.2026")):
            app = self.app(start, end)
            app.cfg.period_from, app.cfg.period_to = "2026-12-01", "2026-12-05"
            self.assertFalse(app._capture_period())
            self.assertEqual((app.cfg.period_from, app.cfg.period_to), ("2026-12-01", "2026-12-05"))

    def test_first_launch_or_corrupt_saved_dates_uses_today(self):
        app = self.app()
        for start, end in (("", ""), ("bad", "2026-12-18"), ("2026-12-20", "2026-12-18")):
            app.cfg.period_from, app.cfg.period_to = start, end
            with patch.object(app, "_apply_preset") as preset:
                app._restore_period()
                preset.assert_called_once_with("today")
