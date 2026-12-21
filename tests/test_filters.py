"""Проверки отбора задач до загрузки истории и сохранения настроек."""

import datetime as dt
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from task_reporter.config import AppConfig, load_app_config, save_app_config
from task_reporter.models import Board, Column, TaskFilter, TaskSnapshot, User
from task_reporter.storage import CacheStorage
from task_reporter.sync import snapshot_matches_filter, resolve_filtered_task_ids, sync_and_collect
from task_reporter.connectors.yougile import YouGileConnector


class FilterTests(unittest.TestCase):
    def snapshot(self, **changes):
        snap = TaskSnapshot(task_id="t1", project_id="p", code="Декабрь-1", title="Работы ДЕКАБРЬ",
                            board_id="b", board_title="Доска", column_id="c", column_title="В работе",
                            assigned_ids=["u1", "u2"])
        return replace(snap, **changes)

    def test_title_and_assignees(self):
        snap = self.snapshot()
        self.assertTrue(snapshot_matches_filter(snap, TaskFilter(title_query="декабрь", assigned_ids=("u2", "u3"))))
        self.assertFalse(snapshot_matches_filter(snap, TaskFilter(title_query="Декабрь", title_match="exact")))
        self.assertTrue(snapshot_matches_filter(snap, TaskFilter(title_query="работы декабрь", title_match="exact")))
        self.assertFalse(snapshot_matches_filter(snap, TaskFilter(assigned_ids=("u3",))))
        self.assertFalse(snapshot_matches_filter(self.snapshot(title="Ноябрь"), TaskFilter(title_query="Декабрь")))

    def test_subtasks_do_not_bypass_title_or_assignee(self):
        parent = self.snapshot(subtask_ids=["t2", "t3"])
        child = self.snapshot(task_id="t2", title="Ноябрь")
        other = self.snapshot(task_id="t3", assigned_ids=["u3"])
        ids = resolve_filtered_task_ids({s.task_id: s for s in (parent, child, other)},
                                       TaskFilter(title_query="Декабрь", assigned_ids=("u1",)))
        self.assertEqual(ids, {"t1"})

    def test_settings_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch("task_reporter.config.CONFIG_FILE", Path(folder) / "config.json"):
                save_app_config(AppConfig(filter_title_query="Декабрь", filter_title_match="exact", filter_assigned_ids=["u2", "u1"]))
                saved = load_app_config()
        self.assertEqual(saved.filter_title_query, "Декабрь")
        self.assertEqual(saved.filter_title_match, "exact")
        self.assertEqual(saved.filter_assigned_ids, ["u2", "u1"])

    def test_filtered_sync_does_not_scan_columns_or_unrelated_logs(self):
        connector = Mock()
        connector.api_calls = 1
        connector.list_boards.return_value = [Board("b", "p", "Доска")]
        connector.list_columns.return_value = [Column("c", "b", "Выполнено")]
        connector.list_users.return_value = [User("u1", "Иван")]
        connector.list_stickers.return_value = []
        connector.list_filtered_tasks.return_value = [
            {"id": "yes", "columnId": "c", "title": "Декабрь", "assigned": ["u1"]},
            {"id": "wrong_title", "columnId": "c", "title": "Ноябрь", "assigned": ["u1"]},
            {"id": "wrong_user", "columnId": "c", "title": "Декабрь", "assigned": ["u2"]},
            {"id": "wrong_board", "columnId": "other", "title": "Декабрь", "assigned": ["u1"]},
        ]
        connector.get_task_log.return_value = []
        with tempfile.TemporaryDirectory() as folder:
            storage = CacheStorage(Path(folder) / "cache.db")
            try:
                result = sync_and_collect(connector, storage, "p", ["b"], dt.date.today(), dt.date.today(),
                                          task_filter=TaskFilter(title_query="Декабрь", assigned_ids=("u1",)))
                self.assertEqual(set(result.snapshots_by_task), {"yes"})
            finally:
                storage.close()
        connector.list_column_tasks.assert_not_called()
        connector.get_task_log.assert_called_once()
        self.assertEqual(connector.get_task_log.call_args.args[0], "yes")

    def test_server_pagination_and_assignee_union(self):
        connector = YouGileConnector("тест")
        with patch.object(connector, "_request", side_effect=[
            {"content": [{"id": "a"}], "paging": {"next": True}},
            {"content": [{"id": "b"}], "paging": {}},
            {"content": [{"id": "a"}, {"id": "c"}], "paging": {}},
        ]) as request:
            result = connector.list_filtered_tasks(title="Декабрь", assigned_ids=("u1", "u2"))
        self.assertEqual({row["id"] for row in result}, {"a", "b", "c"})
        self.assertEqual(request.call_args_list[1].kwargs["query"]["offset"], 1)
        self.assertEqual(request.call_args_list[2].kwargs["query"]["assignedTo"], "u2")
