"""Снимки: автономное чтение, отсутствие настроек подключения, очистка сессии."""

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from task_reporter.models import Project, Board, Column, User, SyncResult, TaskSnapshot, ActivityEvent
from task_reporter.snapshot import write_snapshot, read_snapshot, session_snapshot_path
from task_reporter.gui import TaskReporterApp
from task_reporter.sync import sync_and_collect


class SnapshotTests(unittest.TestCase):
    def test_roundtrip_offline(self):
        day = dt.date(2026, 12, 14)
        task = TaskSnapshot('t','p','T','Задача','b','Доска','c','Статус',assigned_ids=['u'])
        event = ActivityEvent('e','t','p','T','Задача','b','Доска',int(dt.datetime(2026,12,14,12).timestamp()*1000),
                              'u','Автор','Факт часов','timetracking','0','2',2)
        result = SyncResult([event],{'t':task},{'u':User('u','Автор')},{'b':Board('b','p','Доска')},{'c':Column('c','b','Статус')})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'sample.ygsnapshot'
            write_snapshot(path,result,Project('p','Проект'),day,day)
            original = path.read_bytes()
            storage, project, start, end, partial = read_snapshot(path)
            try:
                loaded = sync_and_collect(None,storage,project.id,['b'],start,end,cache_only=True)
                self.assertEqual(loaded.events[0].hours_delta,2)
                self.assertEqual(loaded.users_by_id['u'].real_name,'Автор')
                self.assertEqual(path.read_bytes(),original)
                data = json.loads(original)
                self.assertNotIn('api_key',data)
                self.assertNotIn('config',data)
            finally:
                storage.close()

    def test_invalid_file_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'bad.ygsnapshot'
            for content in ('not json','{"format":"tasker_yougile","version":99}'):
                path.write_text(content)
                with self.assertRaises(ValueError):
                    read_snapshot(path)

    def test_network_entrypoints_blocked(self):
        app = TaskReporterApp.__new__(TaskReporterApp)
        app._source_mode = 'file'
        with patch('task_reporter.gui.YouGileConnector',side_effect=AssertionError('Сеть запрещена')) as network:
            with patch('task_reporter.gui.load_api_credentials',side_effect=AssertionError('Подключение не требуется')):
                app._refresh_projects_async()
                app._refresh_boards_async('p')
                app._refresh_users_async()
            network.assert_not_called()

    def test_close_removes_only_session_file(self):
        with tempfile.TemporaryDirectory() as folder:
            app = TaskReporterApp.__new__(TaskReporterApp)
            app.temp_snapshot = session_snapshot_path(folder)
            saved = Path(folder)/'saved.ygsnapshot'
            for path in (app.temp_snapshot,saved):
                path.write_text('данные')
            app.cancel_event = Mock()
            app._busy = Mock(return_value=False)
            app._save_current_config = Mock()
            app.api_storage = Mock()
            app.file_storage = Mock()
            app.root = Mock()
            app._on_close()
            self.assertFalse(app.temp_snapshot.exists())
            self.assertTrue(saved.exists())
            app.root.destroy.assert_called_once()
