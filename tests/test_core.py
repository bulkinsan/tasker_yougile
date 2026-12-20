"""Юнит-тесты ядра TaskReporter (парсинг логов, кэш SQLite, дедупликация, генерация CSV)."""

from __future__ import annotations

import csv
import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task_reporter.models import Board, Column, TaskSnapshot, User
from task_reporter.reports import build_user_totals, write_csv_reports
from task_reporter.storage import CacheStorage
from task_reporter.sync import parse_task_log_entries, select_tasks_for_log_sync


class TaskReporterCoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.boards = {
            "b1": Board(id="b1", project_id="p1", title="Сопровождение ЗУП"),
            "b2": Board(id="b2", project_id="p1", title="Развитие ЗУП"),
        }
        self.columns = {
            "c1": Column(id="c1", board_id="b1", title="В работе"),
            "c2": Column(id="c2", board_id="b1", title="Выполнено"),
            "c3": Column(id="c3", board_id="b2", title="Тестирование (внутреннее)"),
        }
        self.users = {
            "u1": User(id="u1", real_name="Иванов Иван"),
            "u2": User(id="u2", real_name="Петрова Анна"),
        }
        self.snap = TaskSnapshot(
            task_id="t1",
            project_id="p1",
            code="SKS-100",
            title='Проверка отчёта "Резервы"; тест',
            board_id="b1",
            board_title="Сопровождение ЗУП",
            column_id="c1",
            column_title="В работе",
            work_hours=3.25,
            plan_hours=4.0,
            assigned_ids=["u1"],
            created_ts=1797500000000,
        )

    def test_parse_task_log_entries(self) -> None:
        raw_log = [
            # Положительное изменение work (+1.25)
            {
                "timestamp": 1797501000000,
                "type": "timetracking",
                "userId": "u1",
                "options": {"oldValue": {"plan": 2, "work": 2}, "newValue": {"plan": 2, "work": 3.25}},
            },
            # Отрицательное изменение work (-0.5)
            {
                "timestamp": 1797502000000,
                "type": "timetracking",
                "userId": "u1",
                "options": {"oldValue": {"plan": 2, "work": 3.75}, "newValue": {"plan": 2, "work": 3.25}},
            },
            # Только plan поменялся — должно игнорироваться
            {
                "timestamp": 1797503000000,
                "type": "timetracking",
                "userId": "u1",
                "options": {"oldValue": {"plan": 2, "work": 3.25}, "newValue": {"plan": 4, "work": 3.25}},
            },
            # Инициализация 0 -> 0 — должно игнорироваться
            {
                "timestamp": 1797504000000,
                "type": "timetracking",
                "userId": "u1",
                "options": {"newValue": {"plan": 0, "work": 0}},
            },
            # Перемещение из системного UUID 0000... на колонку b1/c1
            {
                "timestamp": 1797505000000,
                "type": "move",
                "userId": "u2",
                "from": "000071aa-fe2d-436a-bb31-489d26f4e4b8",
                "to": "c1",
            },
            # Перемещение в ту же самую колонку — должно игнорироваться
            {
                "timestamp": 1797506000000,
                "type": "move",
                "userId": "u2",
                "from": "c1",
                "to": "c1",
            },
            # Перемещение между досками — добавляем [Доска]
            {
                "timestamp": 1797507000000,
                "type": "move",
                "userId": "u2",
                "from": "c1",
                "to": "c3",
            },
            # done и undone
            {"timestamp": 1797508000000, "type": "done", "userId": "u2"},
            {"timestamp": 1797509000000, "type": "undone", "userId": "u2"},
            # Неизвестный тип — игнорируется
            {"timestamp": 1797510000000, "type": "deadline", "userId": "u2"},
        ]

        events = parse_task_log_entries(
            self.snap,
            raw_log,
            columns_by_id=self.columns,
            boards_by_id=self.boards,
            users_by_id=self.users,
        )
        self.assertEqual(len(events), 6)
        self.assertEqual(events[0].event_type, "Факт часов")
        self.assertAlmostEqual(events[0].hours_delta or 0, 1.25)
        self.assertAlmostEqual(events[1].hours_delta or 0, -0.5)
        self.assertEqual(events[2].old_value, "Вне доски / Новая")
        self.assertEqual(events[2].new_value, "В работе")
        self.assertEqual(events[3].new_value, "Тестирование (внутреннее) [Развитие ЗУП]")
        self.assertEqual(events[4].event_type, "Выполнено")
        self.assertEqual(events[5].event_type, "Возвращено в работу")

        # Детерминированный event_key при повторном разборе
        events_again = parse_task_log_entries(
            self.snap,
            raw_log,
            columns_by_id=self.columns,
            boards_by_id=self.boards,
            users_by_id=self.users,
        )
        self.assertEqual([e.event_key for e in events], [e.event_key for e in events_again])

    def test_storage_dedup_and_smart_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = CacheStorage(Path(tmp) / "cache.db")
            try:
                db.upsert_boards(list(self.boards.values()))
                db.upsert_columns(list(self.columns.values()))
                db.upsert_users(list(self.users.values()))
                db.upsert_snapshot(self.snap)

                events = parse_task_log_entries(
                    self.snap,
                    [
                        {
                            "timestamp": 1797501000000,
                            "type": "timetracking",
                            "userId": "u1",
                            "options": {"oldValue": {"work": 2}, "newValue": {"work": 3.25}},
                        }
                    ],
                    columns_by_id=self.columns,
                    boards_by_id=self.boards,
                    users_by_id=self.users,
                )
                self.assertEqual(db.upsert_events(events), 1)
                self.assertEqual(db.upsert_events(events), 0)  # повтор без дублей

                queried = db.query_events("p1", 1797500000000, 1797510000000)
                self.assertEqual(len(queried), 1)
                self.assertEqual(queried[0].user_name, "Иванов Иван")

                # Старая неизменённая выполненная задача пропускается, а изменённая попадает в отбор
                old_done = TaskSnapshot(
                    task_id="t_old",
                    project_id="p1",
                    code="SKS-1",
                    title="Старая",
                    board_id="b1",
                    board_title="Сопровождение ЗУП",
                    column_id="c2",
                    column_title="Выполнено",
                    work_hours=1.0,
                    completed=True,
                    created_ts=1700000000000,
                    completed_ts=1700000000000,
                    last_log_sync_ts=1797500000000,
                )
                changed = TaskSnapshot(
                    task_id="t1",
                    project_id="p1",
                    code="SKS-100",
                    title=self.snap.title,
                    board_id="b1",
                    board_title="Сопровождение ЗУП",
                    column_id="c1",
                    column_title="В работе",
                    work_hours=4.0,  # изменилось с 3.25
                    plan_hours=4.0,
                    last_log_sync_ts=1797600000000,
                )
                selected = select_tasks_for_log_sync(
                    [old_done, changed],
                    {"t_old": old_done, "t1": self.snap},
                    start_ts_ms=1797500000000,
                    end_ts_ms=1797550000000,
                )
                self.assertEqual([s.task_id for s in selected], ["t1"])
            finally:
                db.close()

    def test_csv_reports_excel_format(self) -> None:
        raw_log = [
            {
                "timestamp": 1797580000000,
                "type": "timetracking",
                "userId": "u1",
                "options": {"oldValue": {"work": 2}, "newValue": {"work": 3.25}},
            },
            {
                "timestamp": 1797581000000,
                "type": "move",
                "userId": "u1",
                "from": "c1",
                "to": "c2",
            },
        ]
        events = parse_task_log_entries(
            self.snap,
            raw_log,
            columns_by_id=self.columns,
            boards_by_id=self.boards,
            users_by_id=self.users,
        )
        totals = build_user_totals(events)
        self.assertEqual(len(totals), 1)
        self.assertAlmostEqual(totals[0].total_hours, 1.25)
        self.assertEqual(totals[0].status_changes, 1)

        with tempfile.TemporaryDirectory() as tmp:
            day = dt.date(2026, 12, 18)
            files = write_csv_reports(
                events,
                {"t1": self.snap},
                self.users,
                Path(tmp),
                day,
                day,
            )
            raw_ev_bytes = files.events_path.read_bytes()
            raw_sum_bytes = files.summary_path.read_bytes()
            self.assertTrue(raw_ev_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(raw_sum_bytes.startswith(b"\xef\xbb\xbf"))

            with files.events_path.open("r", encoding="utf-8-sig", newline="") as f:
                ev_rows = list(csv.reader(f, delimiter=";"))
            self.assertEqual(len(ev_rows), 3)
            self.assertEqual(ev_rows[1][6], self.snap.title)
            self.assertEqual(ev_rows[1][9], "1,25")  # десятичная запятая для Excel
            self.assertEqual(ev_rows[2][7], "В работе")
            self.assertEqual(ev_rows[2][8], "Выполнено")

            with files.summary_path.open("r", encoding="utf-8-sig", newline="") as f:
                sum_rows = list(csv.reader(f, delimiter=";"))
            self.assertEqual(len(sum_rows), 2)
            self.assertEqual(sum_rows[1][5], "1,25")
            self.assertEqual(sum_rows[1][6], "1")
            self.assertEqual(sum_rows[1][7], "В работе → Выполнено")


if __name__ == "__main__":
    unittest.main()
