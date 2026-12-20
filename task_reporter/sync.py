"""Синхронизация с YouGile, умный отбор задач и разбор событий истории /tasks/{id}/log."""

from __future__ import annotations

import datetime as dt
import hashlib
import threading
import time
from collections.abc import Callable
from typing import Any

from .connectors.base import ConnectorError, TaskConnector
from .models import ActivityEvent, Board, Column, SyncProgress, SyncResult, TaskSnapshot, User
from .storage import CacheStorage

TERMINAL_COLUMN_MARKERS = ("выполнен", "отмен", "архив", "done", "cancel")
DAY_MS = 86_400_000


def date_bounds_ms(date_from: dt.date, date_to: dt.date) -> tuple[int, int]:
    """Возвращает (start_ms, end_ms) в локальном часовом поясе Windows (включительно)."""
    start_dt = dt.datetime.combine(date_from, dt.time(0, 0, 0, 0)).astimezone()
    end_dt = dt.datetime.combine(date_to, dt.time(23, 59, 59, 999000)).astimezone()
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def is_terminal_column(title: str) -> bool:
    """Определяет завершающую/архивную колонку, где бывают тысячи старых задач."""
    lowered = title.strip().lower()
    return any(marker in lowered for marker in TERMINAL_COLUMN_MARKERS)


def format_hours_plain(value: float) -> str:
    """Форматирует часы без хвостовых нулей (для хранения в old_value/new_value)."""
    rounded = round(float(value), 4)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:.4f}".rstrip("0").rstrip(".")


def _make_event_key(
    task_id: str,
    timestamp_ms: int,
    raw_type: str,
    user_id: str,
    old_value: str,
    new_value: str,
    hours_delta: float | None,
) -> str:
    delta_str = "" if hours_delta is None else f"{round(hours_delta, 4):.4f}"
    raw = "|".join([task_id, str(timestamp_ms), raw_type, user_id, old_value, new_value, delta_str])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _resolve_column_label(
    column_id: str,
    current_board_id: str,
    columns_by_id: dict[str, Column],
    boards_by_id: dict[str, Board],
) -> str:
    cid = (column_id or "").strip()
    if not cid or cid.startswith("0000"):
        return "Вне доски / Новая"
    col = columns_by_id.get(cid)
    if col is None:
        return f"Другая колонка ({cid[:8]})"
    if col.board_id and current_board_id and col.board_id != current_board_id:
        other_board = boards_by_id.get(col.board_id)
        if other_board:
            return f"{col.title} [{other_board.title}]"
    return col.title


def _extract_work_plan(raw_task: dict[str, Any]) -> tuple[float, float]:
    tt = raw_task.get("timeTracking")
    if not isinstance(tt, dict):
        return 0.0, 0.0
    try:
        work = float(tt.get("work") or 0.0)
    except (TypeError, ValueError):
        work = 0.0
    try:
        plan = float(tt.get("plan") or 0.0)
    except (TypeError, ValueError):
        plan = 0.0
    return round(work, 4), round(plan, 4)


def build_snapshot(
    raw_task: dict[str, Any],
    *,
    project_id: str,
    columns_by_id: dict[str, Column],
    boards_by_id: dict[str, Board],
    now_ms: int,
    fallback_board_id: str = "",
    prev_snapshot: TaskSnapshot | None = None,
) -> TaskSnapshot:
    """Строит актуальный снимок задачи из сырого JSON YouGile."""
    task_id = str(raw_task.get("id", "")).strip()
    col_id = str(raw_task.get("columnId") or "").strip()
    col = columns_by_id.get(col_id)
    board_id = col.board_id if col else (fallback_board_id or (prev_snapshot.board_id if prev_snapshot else ""))
    board = boards_by_id.get(board_id)
    board_title = board.title if board else (prev_snapshot.board_title if prev_snapshot else "")
    col_title = col.title if col else ("Подзадача / без колонки" if not col_id else col_id[:8])
    work_hours, plan_hours = _extract_work_plan(raw_task)

    assigned = raw_task.get("assigned")
    subtasks = raw_task.get("subtasks")
    code = str(raw_task.get("idTaskProject") or raw_task.get("idTaskCommon") or task_id[:8]).strip()
    title = str(raw_task.get("title") or "").strip()

    return TaskSnapshot(
        task_id=task_id,
        project_id=project_id,
        code=code,
        title=title,
        board_id=board_id,
        board_title=board_title,
        column_id=col_id,
        column_title=col_title,
        work_hours=work_hours,
        plan_hours=plan_hours,
        completed=bool(raw_task.get("completed")),
        archived=bool(raw_task.get("archived")),
        created_ts=int(raw_task.get("timestamp") or 0),
        completed_ts=int(raw_task.get("completedTimestamp") or 0),
        assigned_ids=[str(x) for x in assigned] if isinstance(assigned, list) else [],
        subtask_ids=[str(x) for x in subtasks] if isinstance(subtasks, list) else [],
        last_seen_ts=now_ms,
        last_log_sync_ts=prev_snapshot.last_log_sync_ts if prev_snapshot else 0,
    )


def parse_task_log_entries(
    snapshot: TaskSnapshot,
    raw_entries: list[dict[str, Any]],
    *,
    columns_by_id: dict[str, Column],
    boards_by_id: dict[str, Board],
    users_by_id: dict[str, User] | None = None,
) -> list[ActivityEvent]:
    """Разбирает сырой лог /tasks/{id}/log в унифицированные события ActivityEvent."""
    events: list[ActivityEvent] = []
    users = users_by_id or {}

    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        raw_type = str(entry.get("type") or "").strip()
        ts_ms = int(entry.get("timestamp") or 0)
        if ts_ms <= 0:
            continue
        user_id = str(entry.get("userId") or "").strip()
        user_obj = users.get(user_id)
        user_name = user_obj.real_name if user_obj else (user_id[:8] if user_id else "Неизвестно")

        event_type = ""
        old_value = ""
        new_value = ""
        hours_delta: float | None = None

        if raw_type == "timetracking":
            options = entry.get("options")
            if not isinstance(options, dict):
                continue
            old_obj = options.get("oldValue") if isinstance(options.get("oldValue"), dict) else {}
            new_obj = options.get("newValue") if isinstance(options.get("newValue"), dict) else {}
            try:
                old_work = float(old_obj.get("work") or 0.0)
            except (TypeError, ValueError):
                old_work = 0.0
            try:
                new_work = float(new_obj.get("work") or 0.0)
            except (TypeError, ValueError):
                new_work = 0.0
            delta = round(new_work - old_work, 4)
            # Игнорируем чисто плановые правки и первичную инициализацию 0 -> 0
            if abs(delta) < 1e-6:
                continue
            event_type = "Факт часов"
            old_value = format_hours_plain(old_work)
            new_value = format_hours_plain(new_work)
            hours_delta = delta

        elif raw_type == "move":
            from_id = str(entry.get("from") or "").strip()
            to_id = str(entry.get("to") or "").strip()
            if from_id == to_id:
                continue
            event_type = "Смена статуса"
            old_value = _resolve_column_label(from_id, snapshot.board_id, columns_by_id, boards_by_id)
            new_value = _resolve_column_label(to_id, snapshot.board_id, columns_by_id, boards_by_id)

        elif raw_type == "done":
            event_type = "Выполнено"
            old_value = "Не завершена"
            new_value = "Выполнена"

        elif raw_type == "undone":
            event_type = "Возвращено в работу"
            old_value = "Выполнена"
            new_value = "Не завершена"

        else:
            continue

        event_key = _make_event_key(
            snapshot.task_id,
            ts_ms,
            raw_type,
            user_id,
            old_value,
            new_value,
            hours_delta,
        )
        events.append(
            ActivityEvent(
                event_key=event_key,
                task_id=snapshot.task_id,
                project_id=snapshot.project_id,
                task_code=snapshot.code,
                task_title=snapshot.title,
                board_id=snapshot.board_id,
                board_title=snapshot.board_title,
                timestamp_ms=ts_ms,
                user_id=user_id,
                user_name=user_name,
                event_type=event_type,
                raw_type=raw_type,
                old_value=old_value,
                new_value=new_value,
                hours_delta=hours_delta,
            )
        )

    return events


def snapshot_changed(prev: TaskSnapshot | None, curr: TaskSnapshot) -> bool:
    """Проверяет, изменились ли поля задачи, влияющие на часы или статус."""
    if prev is None:
        return True
    return (
        abs(prev.work_hours - curr.work_hours) >= 1e-6
        or abs(prev.plan_hours - curr.plan_hours) >= 1e-6
        or prev.column_id != curr.column_id
        or prev.completed != curr.completed
        or prev.archived != curr.archived
    )


def select_tasks_for_log_sync(
    current_snapshots: list[TaskSnapshot],
    prev_snapshots: dict[str, TaskSnapshot],
    *,
    start_ts_ms: int,
    end_ts_ms: int,
    scan_active_columns: bool = True,
) -> list[TaskSnapshot]:
    """
    Умно отбирает задачи для опроса /tasks/{id}/log, чтобы не перечитывать тысячи
    старых неизменённых карточек из колонки «Выполнено».
    """
    selected: list[TaskSnapshot] = []
    for snap in current_snapshots:
        prev = prev_snapshots.get(snap.task_id)
        terminal = is_terminal_column(snap.column_title)
        changed = prev is not None and snapshot_changed(prev, snap)
        max_task_ts = max(snap.created_ts, snap.completed_ts)

        # 1. Состояние задачи изменилось относительно прошлого снимка
        if changed:
            selected.append(snap)
            continue

        # 2. Новая задача (ранее не была в кэше)
        if prev is None:
            if (not terminal) or (max_task_ts >= start_ts_ms - 7 * DAY_MS):
                selected.append(snap)
            continue

        # 3. Рабочая (нетерминальная) колонка: пропускаем, если уже просинкана после end_ts_ms и не менялась
        if not terminal and scan_active_columns:
            if prev.last_log_sync_ts < end_ts_ms:
                selected.append(snap)
            continue

        # 4. Терминальная колонка: проверяем только задачи, затронутые около выбранного периода
        if terminal:
            in_window = (
                (snap.completed_ts and start_ts_ms - DAY_MS <= snap.completed_ts <= end_ts_ms + DAY_MS)
                or (snap.created_ts and start_ts_ms - DAY_MS <= snap.created_ts <= end_ts_ms + DAY_MS)
            )
            target_sync = max(end_ts_ms, snap.completed_ts)
            if in_window and prev.last_log_sync_ts < target_sync:
                selected.append(snap)

    return selected


def sync_and_collect(
    connector: TaskConnector | None,
    storage: CacheStorage,
    project_id: str,
    board_ids: list[str] | None,
    date_from: dt.date,
    date_to: dt.date,
    *,
    cache_only: bool = False,
    scan_active_columns: bool = True,
    include_subtasks: bool = True,
    terminal_lookback_days: int = 14,
    progress_cb: Callable[[SyncProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> SyncResult:
    """Синхронизирует данные из YouGile (или читает только из кэша) и возвращает события за период."""
    start_ts_ms, end_ts_ms = date_bounds_ms(date_from, date_to)
    target_board_set = set(board_ids) if board_ids else None

    def emit(stage: str, current: int, total: int, message: str) -> None:
        if progress_cb:
            progress_cb(SyncProgress(stage=stage, current=current, total=total, message=message))

    if cache_only or connector is None:
        emit("cache", 1, 1, "Чтение событий из локального кэша SQLite...")
        boards = {b.id: b for b in storage.get_boards(project_id)}
        columns = storage.get_columns_map()
        users = storage.get_users_map()
        snapshots = storage.get_snapshots(project_id)
        events = storage.query_events(
            project_id,
            start_ts_ms,
            end_ts_ms,
            board_ids=target_board_set,
        )
        return SyncResult(
            events=events,
            snapshots_by_task=snapshots,
            users_by_id=users,
            boards_by_id=boards,
            columns_by_id=columns,
            tasks_scanned=0,
            logs_fetched=0,
            api_calls=0,
            from_cache_only=True,
            cancelled=False,
        )

    now_ms = int(time.time() * 1000)
    cancelled = False
    logs_fetched = 0
    tasks_scanned = 0

    # Шаг 1. Метаданные проекта: доски, колонки, сотрудники
    emit("meta", 0, 3, "Загрузка списка досок проекта...")
    all_boards = connector.list_boards(project_id)
    storage.upsert_boards(all_boards)
    boards_by_id = {b.id: b for b in all_boards}

    selected_boards = (
        [b for b in all_boards if b.id in target_board_set] if target_board_set else all_boards
    )

    emit("meta", 1, 3, f"Загрузка колонок для {len(selected_boards)} досок...")
    all_columns: list[Column] = []
    columns_by_id = storage.get_columns_map()
    for board in selected_boards:
        if cancel_event and cancel_event.is_set():
            cancelled = True
            break
        cols = connector.list_columns(board.id)
        all_columns.extend(cols)
        for c in cols:
            columns_by_id[c.id] = c
    if all_columns:
        storage.upsert_columns(all_columns)

    emit("meta", 2, 3, "Загрузка справочника сотрудников...")
    users_list = connector.list_users(project_id)
    storage.upsert_users(users_list)
    users_by_id = storage.get_users_map()

    # Шаг 2. Снимки задач по колонкам выбранных досок
    prev_snapshots = storage.get_snapshots(project_id)
    current_by_id: dict[str, TaskSnapshot] = {}
    stop_terminal_ts = min(start_ts_ms, now_ms) - max(7, terminal_lookback_days) * DAY_MS

    selected_columns = [c for c in all_columns if not target_board_set or c.board_id in target_board_set]
    total_cols = max(1, len(selected_columns))

    if not cancelled:
        for idx, col in enumerate(selected_columns, start=1):
            if cancel_event and cancel_event.is_set():
                cancelled = True
                break
            board_title = boards_by_id[col.board_id].title if col.board_id in boards_by_id else ""
            terminal = is_terminal_column(col.title)
            emit(
                "columns",
                idx,
                total_cols,
                f"Чтение колонки ({idx}/{total_cols}): {board_title} → {col.title}",
            )
            try:
                raw_tasks = connector.list_column_tasks(
                    col.id,
                    stop_before_ts_ms=stop_terminal_ts if terminal else None,
                    deep_scan=not terminal,
                    cancel_event=cancel_event,
                )
            except InterruptedError:
                cancelled = True
                break

            tasks_scanned += len(raw_tasks)
            for raw_task in raw_tasks:
                tid = str(raw_task.get("id", "")).strip()
                if not tid:
                    continue
                prev = prev_snapshots.get(tid)
                snap = build_snapshot(
                    raw_task,
                    project_id=project_id,
                    columns_by_id=columns_by_id,
                    boards_by_id=boards_by_id,
                    now_ms=now_ms,
                    fallback_board_id=col.board_id,
                    prev_snapshot=prev,
                )
                current_by_id[tid] = snap
                storage.upsert_snapshot(snap)

    # Шаг 3. Умный отбор задач для опроса /tasks/{id}/log
    candidates: list[TaskSnapshot] = []
    if not cancelled:
        candidates = select_tasks_for_log_sync(
            list(current_by_id.values()),
            prev_snapshots,
            start_ts_ms=start_ts_ms,
            end_ts_ms=end_ts_ms,
            scan_active_columns=scan_active_columns,
        )

    # Добавляем подзадачи отобранных задач (если они не попали в колонки выбранных досок)
    candidate_ids = {s.task_id for s in candidates}
    if not cancelled and include_subtasks:
        subtask_parents: dict[str, str] = {}
        for snap in list(candidates):
            for sub_id in snap.subtask_ids:
                if sub_id and sub_id not in candidate_ids and sub_id not in subtask_parents:
                    subtask_parents[sub_id] = snap.board_id

        if subtask_parents:
            total_sub = len(subtask_parents)
            for idx, (sub_id, parent_board_id) in enumerate(subtask_parents.items(), start=1):
                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    break
                emit("subtasks", idx, total_sub, f"Загрузка подзадачи {idx}/{total_sub}...")
                try:
                    raw_sub = connector.get_task(sub_id)
                except InterruptedError:
                    cancelled = True
                    break
                except ConnectorError:
                    continue
                if not raw_sub.get("id"):
                    continue
                prev = prev_snapshots.get(sub_id)
                sub_snap = build_snapshot(
                    raw_sub,
                    project_id=project_id,
                    columns_by_id=columns_by_id,
                    boards_by_id=boards_by_id,
                    now_ms=now_ms,
                    fallback_board_id=parent_board_id,
                    prev_snapshot=prev,
                )
                current_by_id[sub_id] = sub_snap
                storage.upsert_snapshot(sub_snap)
                if sub_snap.task_id not in candidate_ids:
                    candidate_ids.add(sub_snap.task_id)
                    candidates.append(sub_snap)

    # Шаг 4. Опрос истории /tasks/{id}/log и запись событий в SQLite
    total_logs = max(1, len(candidates))
    log_errors = 0
    if not cancelled and candidates:
        for idx, snap in enumerate(candidates, start=1):
            if cancel_event and cancel_event.is_set():
                cancelled = True
                break
            emit(
                "logs",
                idx,
                total_logs,
                f"История задач ({idx}/{len(candidates)}): {snap.code} {snap.title[:40]}",
            )
            try:
                raw_log = connector.get_task_log(
                    snap.task_id,
                    stop_before_ts_ms=start_ts_ms - DAY_MS,
                    cancel_event=cancel_event,
                )
            except InterruptedError:
                cancelled = True
                break
            except ConnectorError as exc:
                log_errors += 1
                if log_errors <= 3:
                    emit("logs", idx, total_logs, f"Предупреждение ({snap.code}): {str(exc).splitlines()[0]}")
                continue

            parsed_events = parse_task_log_entries(
                snap,
                raw_log,
                columns_by_id=columns_by_id,
                boards_by_id=boards_by_id,
                users_by_id=users_by_id,
            )
            storage.upsert_events(parsed_events)
            storage.mark_log_synced(snap.task_id, now_ms)
            logs_fetched += 1

    # Финальная выборка из SQLite (уже с учётом дедупликации и всех ранее кэшированных событий)
    all_snapshots = storage.get_snapshots(project_id)
    events = storage.query_events(
        project_id,
        start_ts_ms,
        end_ts_ms,
        board_ids=target_board_set,
    )
    api_calls = getattr(connector, "api_calls", 0)
    err_suffix = f", ошибок логов: {log_errors}" if log_errors else ""
    emit(
        "done",
        1,
        1,
        (
            f"Отменено (сохранены частичные данные). Событий: {len(events)}, вызовов API: {api_calls}{err_suffix}."
            if cancelled
            else f"Готово. Событий: {len(events)}, проверено логов: {logs_fetched}, вызовов API: {api_calls}{err_suffix}."
        ),
    )
    return SyncResult(
        events=events,
        snapshots_by_task=all_snapshots,
        users_by_id=users_by_id,
        boards_by_id=boards_by_id,
        columns_by_id=columns_by_id,
        tasks_scanned=tasks_scanned,
        logs_fetched=logs_fetched,
        api_calls=api_calls,
        from_cache_only=False,
        cancelled=cancelled,
    )
