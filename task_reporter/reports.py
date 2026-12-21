"""Формирование Excel-совместимых CSV-отчётов (UTF-8 с BOM, ';', десятичная запятая)."""

from __future__ import annotations

import csv
import datetime as dt
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .models import ActivityEvent, Sticker, TaskSnapshot, User
from .sync import format_task_stickers


@dataclass(frozen=True)
class ReportFiles:
    events_path: Path
    summary_path: Path


@dataclass(frozen=True)
class UserTotalRow:
    user_name: str
    total_hours: float
    tasks_with_hours: int
    status_changes: int
    total_events: int


def format_number(value: float | None, decimal_separator: str = ",") -> str:
    """Форматирует число для Excel (убирает лишние нули, заменяет точку на запятую)."""
    if value is None:
        return ""
    rounded = round(float(value), 4)
    if abs(rounded) < 1e-9:
        rounded = 0.0
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    text = f"{rounded:.4f}".rstrip("0").rstrip(".")
    return text.replace(".", decimal_separator)


def format_period_label(date_from: dt.date, date_to: dt.date) -> str:
    if date_from == date_to:
        return date_from.strftime("%Y-%m-%d")
    return f"{date_from.strftime('%Y-%m-%d')}_{date_to.strftime('%Y-%m-%d')}"


def _format_period_human(date_from: dt.date, date_to: dt.date) -> str:
    if date_from == date_to:
        return date_from.strftime("%d.%m.%Y")
    return f"{date_from.strftime('%d.%m.%Y')}–{date_to.strftime('%d.%m.%Y')}"


def _local_datetime(timestamp_ms: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(timestamp_ms / 1000.0).astimezone()


def _assigned_names(snap: TaskSnapshot | None, users_by_id: dict[str, User]) -> str:
    if snap is None or not snap.assigned_ids:
        return ""
    names = []
    for uid in snap.assigned_ids:
        user = users_by_id.get(uid)
        names.append(user.real_name if user else uid[:8])
    return ", ".join(names)


def build_user_totals(events: list[ActivityEvent]) -> list[UserTotalRow]:
    """Агрегирует итоги по сотрудникам для таблицы GUI и консольной сводки."""
    hours_by_user: dict[str, float] = defaultdict(float)
    tasks_with_hours: dict[str, set[str]] = defaultdict(set)
    status_changes: dict[str, int] = defaultdict(int)
    total_events: dict[str, int] = defaultdict(int)

    for ev in events:
        name = ev.user_name or "Неизвестно"
        total_events[name] += 1
        if ev.event_type == "Факт часов" and ev.hours_delta is not None:
            hours_by_user[name] += ev.hours_delta
            tasks_with_hours[name].add(ev.task_id)
        else:
            status_changes[name] += 1

    rows = [
        UserTotalRow(
            user_name=name,
            total_hours=round(hours_by_user[name], 4),
            tasks_with_hours=len(tasks_with_hours[name]),
            status_changes=status_changes[name],
            total_events=total_events[name],
        )
        for name in total_events
    ]
    rows.sort(key=lambda r: (-r.total_hours, -r.status_changes, r.user_name.lower()))
    return rows


def _sanitize_file_suffix(raw_suffix: str) -> str:
    """Очищает суффикс имени CSV-файла от символов, запрещённых в Windows."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw_suffix.strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._- ")
    return cleaned[:48]


def write_csv_reports(
    events: list[ActivityEvent],
    snapshots_by_task: dict[str, TaskSnapshot],
    users_by_id: dict[str, User],
    out_dir: Path,
    date_from: dt.date,
    date_to: dt.date,
    *,
    delimiter: str = ";",
    decimal_separator: str = ",",
    stickers_by_id: dict[str, Sticker] | None = None,
    file_suffix: str = "",
) -> ReportFiles:
    """Генерирует два Excel-совместимых CSV-файла: детальный журнал и сводку."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    period_tag = format_period_label(date_from, date_to)
    period_human = _format_period_human(date_from, date_to)
    safe_suffix = _sanitize_file_suffix(file_suffix)
    name_tail = f"{period_tag}_{safe_suffix}" if safe_suffix else period_tag

    events_path = out_dir / f"yougile_events_{name_tail}.csv"
    summary_path = out_dir / f"yougile_summary_{name_tail}.csv"
    sticker_catalog = stickers_by_id or {}

    sorted_events = sorted(events, key=lambda e: (e.timestamp_ms, e.user_name.lower(), e.task_code))

    # 1. Детальный журнал событий
    with events_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=delimiter, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(
            [
                "Дата",
                "Время",
                "Сотрудник",
                "Тип события",
                "Доска",
                "Код задачи",
                "Название задачи",
                "Было",
                "Стало",
                "Изменение часов",
                "Текущий статус задачи",
                "Всего факт часов",
                "План часов",
                "Исполнители задачи",
                "ID задачи",
                "Стикеры",
            ]
        )
        for ev in sorted_events:
            local_dt = _local_datetime(ev.timestamp_ms)
            snap = snapshots_by_task.get(ev.task_id)
            old_val = (
                format_number(float(ev.old_value), decimal_separator)
                if ev.event_type == "Факт часов"
                else ev.old_value
            )
            new_val = (
                format_number(float(ev.new_value), decimal_separator)
                if ev.event_type == "Факт часов"
                else ev.new_value
            )
            writer.writerow(
                [
                    local_dt.strftime("%d.%m.%Y"),
                    local_dt.strftime("%H:%M:%S"),
                    ev.user_name,
                    ev.event_type,
                    ev.board_title or (snap.board_title if snap else ""),
                    ev.task_code or (snap.code if snap else ""),
                    ev.task_title or (snap.title if snap else ""),
                    old_val,
                    new_val,
                    format_number(ev.hours_delta, decimal_separator),
                    snap.column_title if snap else "",
                    format_number(snap.work_hours if snap else None, decimal_separator),
                    format_number(snap.plan_hours if snap else None, decimal_separator),
                    _assigned_names(snap, users_by_id),
                    ev.task_id,
                    format_task_stickers(snap, sticker_catalog),
                ]
            )

    # 2. Сводка по (Сотрудник, Доска, Код задачи, Название задачи)
    grouped: dict[tuple[str, str], dict] = {}
    for ev in sorted_events:
        snap = snapshots_by_task.get(ev.task_id)
        key = (ev.user_name, ev.task_id)
        if key not in grouped:
            grouped[key] = {
                "user_name": ev.user_name,
                "board_title": ev.board_title or (snap.board_title if snap else ""),
                "task_code": ev.task_code or (snap.code if snap else ""),
                "task_title": ev.task_title or (snap.title if snap else ""),
                "hours_sum": 0.0,
                "hours_count": 0,
                "transitions": [],
                "transitions_count": 0,
                "current_status": snap.column_title if snap else "",
                "total_work": snap.work_hours if snap else None,
                "total_plan": snap.plan_hours if snap else None,
                "snap": snap,
            }
        bucket = grouped[key]
        if ev.event_type == "Факт часов" and ev.hours_delta is not None:
            bucket["hours_sum"] += ev.hours_delta
            bucket["hours_count"] += 1
        else:
            bucket["transitions"].append(f"{ev.old_value} → {ev.new_value}")
            bucket["transitions_count"] += 1

    summary_rows = sorted(
        grouped.values(),
        key=lambda b: (b["user_name"].lower(), -b["hours_sum"], b["task_code"]),
    )

    with summary_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=delimiter, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(
            [
                "Период",
                "Сотрудник",
                "Доска",
                "Код задачи",
                "Название задачи",
                "Отмечено часов за период",
                "Кол-во отметок часов",
                "Переводы статусов за период",
                "Кол-во переводов статусов",
                "Текущий статус задачи",
                "Всего факт часов по задаче",
                "План часов по задаче",
                "Стикеры",
            ]
        )
        for row in summary_rows:
            writer.writerow(
                [
                    period_human,
                    row["user_name"],
                    row["board_title"],
                    row["task_code"],
                    row["task_title"],
                    format_number(row["hours_sum"] if row["hours_count"] else 0.0, decimal_separator),
                    row["hours_count"],
                    " | ".join(row["transitions"]),
                    row["transitions_count"],
                    row["current_status"],
                    format_number(row["total_work"], decimal_separator),
                    format_number(row["total_plan"], decimal_separator),
                    format_task_stickers(row.get("snap"), sticker_catalog),
                ]
            )

    return ReportFiles(events_path=events_path, summary_path=summary_path)
