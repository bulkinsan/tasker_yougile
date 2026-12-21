"""Юнит-тесты ядра TaskReporter (парсинг логов, кэш SQLite, дедупликация, генерация CSV)."""

from __future__ import annotations

import csv
import datetime as dt
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from task_reporter import APP_VERSION
from task_reporter.config import resolve_app_paths
from task_reporter.connectors.base import TaskConnector
from task_reporter.gui import (
    compute_period_preset,
    format_user_date,
    parse_user_date,
    select_stickers_for_project,
    sort_sticker_states,
)
from task_reporter.models import (
    ActivityEvent,
    Board,
    Column,
    Project,
    Sticker,
    StickerState,
    TaskFilter,
    TaskSnapshot,
    User,
)
from task_reporter.reports import build_user_totals, write_csv_reports
from task_reporter.storage import CacheStorage
from task_reporter.sync import (
    date_bounds_ms,
    parse_task_log_entries,
    resolve_filtered_task_ids,
    select_tasks_for_log_sync,
    snapshot_matches_filter,
    sync_and_collect,
)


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
            sprint_sticker = Sticker(
                id="st_sprint",
                name="Спринт",
                kind="sprint",
                states=(
                    StickerState(id="sp50", sticker_id="st_sprint", name="Sprint2650"),
                ),
            )
            self.snap.stickers = {"st_sprint": "sp50"}
            files = write_csv_reports(
                events,
                {"t1": self.snap},
                self.users,
                Path(tmp),
                day,
                day,
                stickers_by_id={"st_sprint": sprint_sticker},
                file_suffix="Sprint2650",
            )
            self.assertTrue(files.events_path.name.endswith("_Sprint2650.csv"))
            self.assertTrue(files.summary_path.name.endswith("_Sprint2650.csv"))
            raw_ev_bytes = files.events_path.read_bytes()
            raw_sum_bytes = files.summary_path.read_bytes()
            self.assertTrue(raw_ev_bytes.startswith(b"\xef\xbb\xbf"))
            self.assertTrue(raw_sum_bytes.startswith(b"\xef\xbb\xbf"))

            with files.events_path.open("r", encoding="utf-8-sig", newline="") as f:
                ev_rows = list(csv.reader(f, delimiter=";"))
            self.assertEqual(len(ev_rows), 3)
            self.assertEqual(ev_rows[0][-1], "Стикеры")
            self.assertEqual(ev_rows[1][6], self.snap.title)
            self.assertEqual(ev_rows[1][9], "1,25")  # десятичная запятая для Excel
            self.assertEqual(ev_rows[1][-1], "Спринт: Sprint2650")
            self.assertEqual(ev_rows[2][7], "В работе")
            self.assertEqual(ev_rows[2][8], "Выполнено")

            with files.summary_path.open("r", encoding="utf-8-sig", newline="") as f:
                sum_rows = list(csv.reader(f, delimiter=";"))
            self.assertEqual(len(sum_rows), 2)
            self.assertEqual(sum_rows[0][-1], "Стикеры")
            self.assertEqual(sum_rows[1][5], "1,25")
            self.assertEqual(sum_rows[1][6], "1")
            self.assertEqual(sum_rows[1][7], "В работе → Выполнено")
            self.assertEqual(sum_rows[1][-1], "Спринт: Sprint2650")

    def test_parse_user_date(self) -> None:
        expected = dt.date(2026, 12, 18)
        self.assertEqual(parse_user_date("18.12.2026"), expected)
        self.assertEqual(parse_user_date("2026-12-18"), expected)
        self.assertEqual(parse_user_date("18/12/2026"), expected)
        self.assertEqual(parse_user_date("18-12-2026"), expected)
        self.assertEqual(parse_user_date("  18.12.2026  "), expected)
        self.assertEqual(format_user_date(expected), "18.12.2026")
        with self.assertRaises(ValueError):
            parse_user_date("32.13.2026")
        with self.assertRaises(ValueError):
            parse_user_date("не дата")

    def test_compute_period_preset(self) -> None:
        # 2026-12-20 — воскресенье (weekday() == 6)
        today = dt.date(2026, 12, 20)
        self.assertEqual(compute_period_preset("today", today), (today, today))
        self.assertEqual(
            compute_period_preset("yesterday", today),
            (dt.date(2026, 12, 19), dt.date(2026, 12, 19)),
        )
        self.assertEqual(
            compute_period_preset("this_week", today),
            (dt.date(2026, 12, 14), today),
        )
        self.assertEqual(
            compute_period_preset("7d", today),
            (dt.date(2026, 12, 14), today),
        )
        self.assertEqual(
            compute_period_preset("30d", today),
            (dt.date(2026, 11, 21), today),
        )
        self.assertEqual(
            compute_period_preset("month", today),
            (dt.date(2026, 12, 1), today),
        )
        self.assertEqual(
            compute_period_preset("prev_month", today),
            (dt.date(2026, 11, 1), dt.date(2026, 11, 30)),
        )
        # Проверка перехода года (январь -> декабрь прошлого года)
        jan_day = dt.date(2026, 1, 15)
        self.assertEqual(
            compute_period_preset("prev_month", jan_day),
            (dt.date(2025, 12, 1), dt.date(2025, 12, 31)),
        )

    def test_launcher_bat_uses_crlf(self) -> None:
        bat_path = ROOT / "Запустить TaskReporter.bat"
        self.assertTrue(bat_path.is_file(), f"Не найден {bat_path}")
        raw = bat_path.read_bytes()
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_storage_stickers_and_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Имитируем старую схему БД без stickers_json и custom_stickers_json
            legacy = sqlite3.connect(str(db_path))
            legacy.executescript(
                """
                CREATE TABLE meta_boards (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    title TEXT NOT NULL
                );
                CREATE TABLE task_snapshots (
                    task_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    board_id TEXT NOT NULL,
                    board_title TEXT NOT NULL,
                    column_id TEXT NOT NULL,
                    column_title TEXT NOT NULL,
                    code TEXT NOT NULL,
                    title TEXT NOT NULL,
                    work_hours REAL NOT NULL DEFAULT 0,
                    plan_hours REAL NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0,
                    archived INTEGER NOT NULL DEFAULT 0,
                    created_ts INTEGER NOT NULL DEFAULT 0,
                    completed_ts INTEGER NOT NULL DEFAULT 0,
                    assigned_json TEXT NOT NULL DEFAULT '[]',
                    subtasks_json TEXT NOT NULL DEFAULT '[]',
                    last_seen_ts INTEGER NOT NULL DEFAULT 0,
                    last_log_sync_ts INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            legacy.commit()
            legacy.close()

            db = CacheStorage(db_path)
            try:
                board = Board(
                    id="b1",
                    project_id="p1",
                    title="Сопровождение ЗУП",
                    custom_sticker_ids=("st_sprint",),
                )
                db.upsert_boards([board])
                loaded_boards = db.get_boards("p1")
                self.assertEqual(loaded_boards[0].custom_sticker_ids, ("st_sprint",))

                sticker = Sticker(
                    id="st_sprint",
                    name="Спринт",
                    kind="sprint",
                    states=(
                        StickerState(
                            id="sp49",
                            sticker_id="st_sprint",
                            name="Sprint2649",
                            begin_ts=1796040000000,
                            end_ts=1796385600000,
                        ),
                        StickerState(
                            id="sp50",
                            sticker_id="st_sprint",
                            name="Sprint2650",
                            begin_ts=1796644800000,
                            end_ts=1796990400000,
                        ),
                        StickerState(id="backlog", sticker_id="st_sprint", name="Backlog"),
                    ),
                )
                db.upsert_stickers([sticker])
                stickers_map = db.get_stickers_map()
                self.assertIn("st_sprint", stickers_map)
                sorted_states = sort_sticker_states(stickers_map["st_sprint"])
                self.assertEqual([s.name for s in sorted_states], ["Sprint2650", "Sprint2649", "Backlog"])

                other_sticker = Sticker(id="st_other", name="Другой проект", kind="string")
                visible = select_stickers_for_project(
                    [other_sticker, sticker],
                    loaded_boards,
                    show_all=False,
                )
                self.assertEqual([s.id for s in visible], ["st_sprint"])

                self.snap.stickers = {"st_sprint": "sp50"}
                db.upsert_snapshot(self.snap)
                loaded_snap = db.get_snapshots("p1")["t1"]
                self.assertEqual(loaded_snap.stickers, {"st_sprint": "sp50"})
            finally:
                db.close()

    def test_task_filter_and_subtask_inheritance(self) -> None:
        sticker = Sticker(
            id="st_sprint",
            name="Спринт",
            kind="sprint",
            states=(StickerState(id="sp50", sticker_id="st_sprint", name="Sprint2650"),),
        )
        catalog = {"st_sprint": sticker}
        parent = TaskSnapshot(
            task_id="t_parent",
            project_id="p1",
            code="SKS-10",
            title="Родитель в спринте",
            board_id="b1",
            board_title="Сопровождение ЗУП",
            column_id="c1",
            column_title="В работе",
            subtask_ids=["t_sub"],
            stickers={"st_sprint": "sp50"},
        )
        subtask = TaskSnapshot(
            task_id="t_sub",
            project_id="p1",
            code="SKS-11",
            title="Подзадача без стикера",
            board_id="b1",
            board_title="Сопровождение ЗУП",
            column_id="",
            column_title="Подзадача / без колонки",
            stickers={},
        )
        other = TaskSnapshot(
            task_id="t_other",
            project_id="p1",
            code="SKS-12",
            title="Чужая задача",
            board_id="b1",
            board_title="Сопровождение ЗУП",
            column_id="c1",
            column_title="В работе",
            stickers={"st_sprint": "sp49"},
        )
        snaps = {"t_parent": parent, "t_sub": subtask, "t_other": other}

        flt_state = TaskFilter(
            sticker_id="st_sprint", sticker_mode="states", sticker_state_ids=("sp50",)
        )
        self.assertTrue(snapshot_matches_filter(parent, flt_state, catalog))
        self.assertFalse(snapshot_matches_filter(other, flt_state, catalog))
        self.assertFalse(snapshot_matches_filter(subtask, flt_state, catalog))

        flt_any = TaskFilter(sticker_id="st_sprint", sticker_mode="any")
        self.assertTrue(snapshot_matches_filter(parent, flt_any, catalog))
        self.assertTrue(snapshot_matches_filter(other, flt_any, catalog))
        self.assertFalse(snapshot_matches_filter(subtask, flt_any, catalog))

        flt_missing = TaskFilter(sticker_id="st_sprint", sticker_mode="missing")
        self.assertTrue(snapshot_matches_filter(subtask, flt_missing, catalog))
        self.assertFalse(snapshot_matches_filter(parent, flt_missing, catalog))

        flt_text = TaskFilter(text_query="родитель")
        self.assertTrue(snapshot_matches_filter(parent, flt_text, catalog))
        self.assertFalse(snapshot_matches_filter(other, flt_text, catalog))

        with_subs = resolve_filtered_task_ids(
            snaps, flt_state, board_ids={"b1"}, include_subtasks=True, stickers_by_id=catalog
        )
        without_subs = resolve_filtered_task_ids(
            snaps, flt_state, board_ids={"b1"}, include_subtasks=False, stickers_by_id=catalog
        )
        self.assertEqual(with_subs, {"t_parent", "t_sub"})
        self.assertEqual(without_subs, {"t_parent"})

        with tempfile.TemporaryDirectory() as tmp:
            db = CacheStorage(Path(tmp) / "cache.db")
            try:
                for s in snaps.values():
                    db.upsert_snapshot(s)
                db.upsert_events(
                    [
                        ActivityEvent(
                            event_key="e1",
                            task_id="t_parent",
                            project_id="p1",
                            task_code="SKS-10",
                            task_title=parent.title,
                            board_id="b1",
                            board_title=parent.board_title,
                            timestamp_ms=1000,
                            user_id="u1",
                            user_name="Иванов Иван",
                            event_type="Факт часов",
                            raw_type="timetracking",
                            old_value="0",
                            new_value="1",
                            hours_delta=1.0,
                        ),
                        ActivityEvent(
                            event_key="e2",
                            task_id="t_sub",
                            project_id="p1",
                            task_code="SKS-11",
                            task_title=subtask.title,
                            board_id="b1",
                            board_title=subtask.board_title,
                            timestamp_ms=2000,
                            user_id="u1",
                            user_name="Иванов Иван",
                            event_type="Факт часов",
                            raw_type="timetracking",
                            old_value="0",
                            new_value="2",
                            hours_delta=2.0,
                        ),
                        ActivityEvent(
                            event_key="e3",
                            task_id="t_other",
                            project_id="p1",
                            task_code="SKS-12",
                            task_title=other.title,
                            board_id="b1",
                            board_title=other.board_title,
                            timestamp_ms=3000,
                            user_id="u1",
                            user_name="Иванов Иван",
                            event_type="Факт часов",
                            raw_type="timetracking",
                            old_value="0",
                            new_value="3",
                            hours_delta=3.0,
                        ),
                    ]
                )
                filtered_events = db.query_events("p1", 0, 5000, task_ids=with_subs)
                self.assertEqual([e.event_key for e in filtered_events], ["e1", "e2"])
                self.assertEqual(db.query_events("p1", 0, 5000, task_ids=set()), [])
            finally:
                db.close()

    def test_sync_with_sticker_fast_path(self) -> None:
        day = dt.date(2026, 12, 18)
        start_ms, _ = date_bounds_ms(day, day)
        event_ts = start_ms + 10_000

        class FakeConnector(TaskConnector):
            def __init__(self) -> None:
                self.api_calls = 0
                self.column_tasks_called = 0
                self.sticker_tasks_calls: list[tuple[str, str | None]] = []
                self.logs_requested: list[str] = []

            def list_projects(self) -> list[Project]:
                return [Project(id="p1", title="Проект")]

            def list_boards(self, project_id: str) -> list[Board]:
                return [
                    Board(
                        id="b1",
                        project_id=project_id,
                        title="Сопровождение ЗУП",
                        custom_sticker_ids=("st_sprint",),
                    )
                ]

            def list_columns(self, board_id: str) -> list[Column]:
                return [Column(id="c2", board_id=board_id, title="Выполнено")]

            def list_users(self, project_id: str | None = None) -> list[User]:
                return [User(id="u1", real_name="Иванов Иван")]

            def list_stickers(self) -> list[Sticker]:
                return [
                    Sticker(
                        id="st_sprint",
                        name="Спринт",
                        kind="sprint",
                        states=(StickerState(id="sp50", sticker_id="st_sprint", name="Sprint2650"),),
                    )
                ]

            def list_column_tasks(self, column_id: str, **kwargs) -> list[dict]:
                self.column_tasks_called += 1
                return []

            def list_tasks_by_sticker(
                self, sticker_id: str, *, sticker_state_id: str | None = None, cancel_event=None
            ) -> list[dict]:
                self.sticker_tasks_calls.append((sticker_id, sticker_state_id))
                return [
                    {
                        "id": "t_done",
                        "columnId": "c2",
                        "idTaskProject": "SKS-100",
                        "title": "Старая задача в спринте",
                        "completed": True,
                        "completedTimestamp": start_ms - 10 * 86_400_000,
                        "timestamp": start_ms - 15 * 86_400_000,
                        "timeTracking": {"plan": 2, "work": 2},
                        "subtasks": ["t_sub"],
                        "stickers": {"st_sprint": "sp50"},
                    }
                ]

            def get_task(self, task_id: str) -> dict:
                if task_id == "t_sub":
                    return {
                        "id": "t_sub",
                        "idTaskProject": "SKS-101",
                        "title": "Подзадача без стикера",
                        "timeTracking": {"plan": 1, "work": 1},
                    }
                return {}

            def get_task_log(self, task_id: str, **kwargs) -> list[dict]:
                self.logs_requested.append(task_id)
                if task_id in ("t_done", "t_sub"):
                    return [
                        {
                            "timestamp": event_ts,
                            "type": "timetracking",
                            "userId": "u1",
                            "options": {"oldValue": {"work": 0}, "newValue": {"work": 1}},
                        }
                    ]
                return []

        conn = FakeConnector()
        with tempfile.TemporaryDirectory() as tmp:
            db = CacheStorage(Path(tmp) / "cache.db")
            try:
                flt = TaskFilter(
                    sticker_id="st_sprint",
                    sticker_mode="states",
                    sticker_state_ids=("sp50",),
                )
                result = sync_and_collect(
                    conn,
                    db,
                    "p1",
                    ["b1"],
                    day,
                    day,
                    include_subtasks=True,
                    task_filter=flt,
                )
                self.assertEqual(conn.column_tasks_called, 0)
                self.assertEqual(conn.sticker_tasks_calls, [("st_sprint", "sp50")])
                self.assertEqual(set(conn.logs_requested), {"t_done", "t_sub"})
                self.assertEqual({e.task_id for e in result.events}, {"t_done", "t_sub"})
                self.assertIn("st_sprint", result.stickers_by_id)
            finally:
                db.close()

    def test_resolve_app_paths_modes(self) -> None:
        self.assertEqual(APP_VERSION, "1.1.0")
        fake_mod = Path(r"F:\TaskReporter\task_reporter\config.py")
        fake_home = Path(r"C:\Users\Alice")
        fake_local = Path(r"C:\Users\Alice\AppData\Local")

        # 1. Запуск из исходников
        app_root, user_dir, reports_dir = resolve_app_paths(
            frozen=False,
            executable=Path(r"C:\Python314\python.exe"),
            module_file=fake_mod,
            local_app_data=fake_local,
            home_dir=fake_home,
        )
        self.assertEqual(app_root, fake_mod.resolve().parent.parent)
        self.assertEqual(user_dir, app_root)
        self.assertEqual(reports_dir, app_root / "reports")

        # 2. Переносной .exe (portable)
        portable_exe = Path(r"D:\Tools\TaskReporter\TaskReporter.exe")
        app_root, user_dir, reports_dir = resolve_app_paths(
            frozen=True,
            executable=portable_exe,
            module_file=fake_mod,
            local_app_data=fake_local,
            home_dir=fake_home,
            is_installed=False,
        )
        self.assertEqual(app_root, portable_exe.resolve().parent)
        self.assertEqual(user_dir, app_root)
        self.assertEqual(reports_dir, app_root / "reports")

        # 3. Установленная версия
        installed_exe = Path(r"C:\Users\Alice\AppData\Local\Programs\TaskReporter\TaskReporter.exe")
        app_root, user_dir, reports_dir = resolve_app_paths(
            frozen=True,
            executable=installed_exe,
            module_file=fake_mod,
            local_app_data=fake_local,
            home_dir=fake_home,
            is_installed=True,
        )
        self.assertEqual(app_root, installed_exe.resolve().parent)
        self.assertEqual(user_dir, fake_local / "TaskReporter")
        self.assertEqual(reports_dir, fake_home / "Documents" / "TaskReporter")

    def test_installer_iss_utf8_bom_and_crlf(self) -> None:
        iss_path = ROOT / "installer" / "TaskReporter.iss"
        self.assertTrue(iss_path.is_file(), f"Не найден {iss_path}")
        raw = iss_path.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "TaskReporter.iss должен иметь UTF-8 BOM")
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        text = raw.decode("utf-8-sig")
        self.assertIn("TaskReporter.exe", text)
        self.assertIn(".installed", text)


if __name__ == "__main__":
    unittest.main()
