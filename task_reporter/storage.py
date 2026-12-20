"""Локальный кэш SQLite для снимков задач, метаданных и журнала событий."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .models import ActivityEvent, Board, Column, Project, TaskSnapshot, User


class CacheStorage:
    """Хранилище кэша поверх встроенного sqlite3 (безопасно переиспользуется между запусками)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta_projects (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meta_boards (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meta_columns (
                id TEXT PRIMARY KEY,
                board_id TEXT NOT NULL,
                title TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS meta_users (
                id TEXT PRIMARY KEY,
                real_name TEXT NOT NULL,
                email TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS task_snapshots (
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

            CREATE TABLE IF NOT EXISTS task_events (
                event_key TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                project_id TEXT NOT NULL,
                timestamp_ms INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                raw_type TEXT NOT NULL,
                old_value TEXT NOT NULL,
                new_value TEXT NOT NULL,
                hours_delta REAL
            );

            CREATE INDEX IF NOT EXISTS idx_task_events_project_ts
                ON task_events (project_id, timestamp_ms);
            CREATE INDEX IF NOT EXISTS idx_task_events_task_ts
                ON task_events (task_id, timestamp_ms);
            """
        )
        self._conn.commit()

    def upsert_projects(self, projects: list[Project]) -> None:
        self._conn.executemany(
            "INSERT INTO meta_projects(id, title) VALUES(?, ?) "
            "ON CONFLICT(id) DO UPDATE SET title=excluded.title",
            [(p.id, p.title) for p in projects],
        )
        self._conn.commit()

    def get_projects(self) -> list[Project]:
        rows = self._conn.execute("SELECT id, title FROM meta_projects ORDER BY title").fetchall()
        return [Project(id=r["id"], title=r["title"]) for r in rows]

    def upsert_boards(self, boards: list[Board]) -> None:
        self._conn.executemany(
            "INSERT INTO meta_boards(id, project_id, title) VALUES(?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET project_id=excluded.project_id, title=excluded.title",
            [(b.id, b.project_id, b.title) for b in boards],
        )
        self._conn.commit()

    def get_boards(self, project_id: str) -> list[Board]:
        rows = self._conn.execute(
            "SELECT id, project_id, title FROM meta_boards WHERE project_id=? ORDER BY title",
            (project_id,),
        ).fetchall()
        return [Board(id=r["id"], project_id=r["project_id"], title=r["title"]) for r in rows]

    def upsert_columns(self, columns: list[Column]) -> None:
        self._conn.executemany(
            "INSERT INTO meta_columns(id, board_id, title) VALUES(?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET board_id=excluded.board_id, title=excluded.title",
            [(c.id, c.board_id, c.title) for c in columns],
        )
        self._conn.commit()

    def get_columns_map(self, board_ids: set[str] | None = None) -> dict[str, Column]:
        rows = self._conn.execute("SELECT id, board_id, title FROM meta_columns").fetchall()
        result: dict[str, Column] = {}
        for r in rows:
            if board_ids is None or r["board_id"] in board_ids:
                result[r["id"]] = Column(id=r["id"], board_id=r["board_id"], title=r["title"])
        return result

    def upsert_users(self, users: list[User]) -> None:
        self._conn.executemany(
            "INSERT INTO meta_users(id, real_name, email) VALUES(?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET real_name=excluded.real_name, email=excluded.email",
            [(u.id, u.real_name, u.email) for u in users],
        )
        self._conn.commit()

    def get_users_map(self) -> dict[str, User]:
        rows = self._conn.execute("SELECT id, real_name, email FROM meta_users").fetchall()
        return {
            r["id"]: User(id=r["id"], real_name=r["real_name"], email=r["email"])
            for r in rows
        }

    def get_snapshots(self, project_id: str) -> dict[str, TaskSnapshot]:
        rows = self._conn.execute(
            "SELECT * FROM task_snapshots WHERE project_id=?",
            (project_id,),
        ).fetchall()
        result: dict[str, TaskSnapshot] = {}
        for r in rows:
            try:
                assigned = json.loads(r["assigned_json"] or "[]")
            except json.JSONDecodeError:
                assigned = []
            try:
                subtasks = json.loads(r["subtasks_json"] or "[]")
            except json.JSONDecodeError:
                subtasks = []
            result[r["task_id"]] = TaskSnapshot(
                task_id=r["task_id"],
                project_id=r["project_id"],
                code=r["code"],
                title=r["title"],
                board_id=r["board_id"],
                board_title=r["board_title"],
                column_id=r["column_id"],
                column_title=r["column_title"],
                work_hours=float(r["work_hours"] or 0.0),
                plan_hours=float(r["plan_hours"] or 0.0),
                completed=bool(r["completed"]),
                archived=bool(r["archived"]),
                created_ts=int(r["created_ts"] or 0),
                completed_ts=int(r["completed_ts"] or 0),
                assigned_ids=[str(x) for x in assigned],
                subtask_ids=[str(x) for x in subtasks],
                last_seen_ts=int(r["last_seen_ts"] or 0),
                last_log_sync_ts=int(r["last_log_sync_ts"] or 0),
            )
        return result

    def upsert_snapshot(self, snap: TaskSnapshot) -> None:
        self._conn.execute(
            """
            INSERT INTO task_snapshots (
                task_id, project_id, board_id, board_title, column_id, column_title,
                code, title, work_hours, plan_hours, completed, archived,
                created_ts, completed_ts, assigned_json, subtasks_json,
                last_seen_ts, last_log_sync_ts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                project_id=excluded.project_id,
                board_id=excluded.board_id,
                board_title=excluded.board_title,
                column_id=excluded.column_id,
                column_title=excluded.column_title,
                code=excluded.code,
                title=excluded.title,
                work_hours=excluded.work_hours,
                plan_hours=excluded.plan_hours,
                completed=excluded.completed,
                archived=excluded.archived,
                created_ts=excluded.created_ts,
                completed_ts=excluded.completed_ts,
                assigned_json=excluded.assigned_json,
                subtasks_json=excluded.subtasks_json,
                last_seen_ts=excluded.last_seen_ts,
                last_log_sync_ts=MAX(task_snapshots.last_log_sync_ts, excluded.last_log_sync_ts)
            """,
            (
                snap.task_id,
                snap.project_id,
                snap.board_id,
                snap.board_title,
                snap.column_id,
                snap.column_title,
                snap.code,
                snap.title,
                snap.work_hours,
                snap.plan_hours,
                1 if snap.completed else 0,
                1 if snap.archived else 0,
                snap.created_ts,
                snap.completed_ts,
                json.dumps(snap.assigned_ids, ensure_ascii=False),
                json.dumps(snap.subtask_ids, ensure_ascii=False),
                snap.last_seen_ts,
                snap.last_log_sync_ts,
            ),
        )
        self._conn.commit()

    def mark_log_synced(self, task_id: str, sync_ts_ms: int) -> None:
        self._conn.execute(
            "UPDATE task_snapshots SET last_log_sync_ts=MAX(last_log_sync_ts, ?) WHERE task_id=?",
            (sync_ts_ms, task_id),
        )
        self._conn.commit()

    def upsert_events(self, events: list[ActivityEvent]) -> int:
        if not events:
            return 0
        before = self._conn.total_changes
        self._conn.executemany(
            """
            INSERT INTO task_events (
                event_key, task_id, project_id, timestamp_ms, user_id,
                event_type, raw_type, old_value, new_value, hours_delta
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_key) DO NOTHING
            """,
            [
                (
                    ev.event_key,
                    ev.task_id,
                    ev.project_id,
                    ev.timestamp_ms,
                    ev.user_id,
                    ev.event_type,
                    ev.raw_type,
                    ev.old_value,
                    ev.new_value,
                    ev.hours_delta,
                )
                for ev in events
            ],
        )
        self._conn.commit()
        return self._conn.total_changes - before

    def query_events(
        self,
        project_id: str,
        start_ts_ms: int,
        end_ts_ms: int,
        *,
        board_ids: set[str] | None = None,
    ) -> list[ActivityEvent]:
        rows = self._conn.execute(
            """
            SELECT
                e.event_key, e.task_id, e.project_id, e.timestamp_ms, e.user_id,
                e.event_type, e.raw_type, e.old_value, e.new_value, e.hours_delta,
                COALESCE(s.code, '') AS task_code,
                COALESCE(s.title, '') AS task_title,
                COALESCE(s.board_id, '') AS board_id,
                COALESCE(s.board_title, '') AS board_title,
                COALESCE(u.real_name, '') AS user_name
            FROM task_events e
            LEFT JOIN task_snapshots s ON s.task_id = e.task_id
            LEFT JOIN meta_users u ON u.id = e.user_id
            WHERE e.project_id = ?
              AND e.timestamp_ms >= ?
              AND e.timestamp_ms <= ?
            ORDER BY e.timestamp_ms ASC, e.task_id ASC
            """,
            (project_id, start_ts_ms, end_ts_ms),
        ).fetchall()

        events: list[ActivityEvent] = []
        for r in rows:
            bid = r["board_id"]
            if board_ids is not None and bid and bid not in board_ids:
                continue
            user_name = r["user_name"] or (r["user_id"][:8] if r["user_id"] else "Неизвестно")
            events.append(
                ActivityEvent(
                    event_key=r["event_key"],
                    task_id=r["task_id"],
                    project_id=r["project_id"],
                    task_code=r["task_code"],
                    task_title=r["task_title"],
                    board_id=bid,
                    board_title=r["board_title"],
                    timestamp_ms=int(r["timestamp_ms"]),
                    user_id=r["user_id"],
                    user_name=user_name,
                    event_type=r["event_type"],
                    raw_type=r["raw_type"],
                    old_value=r["old_value"],
                    new_value=r["new_value"],
                    hours_delta=float(r["hours_delta"]) if r["hours_delta"] is not None else None,
                )
            )
        return events
