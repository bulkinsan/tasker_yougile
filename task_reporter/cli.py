"""Консольный интерфейс (CLI) TaskReporter для запуска из терминала, Планировщика Windows или ИИ-агента."""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

from . import APP_NAME, APP_VERSION
from .config import (
    CACHE_DB_PATH,
    DEFAULT_PROJECT_ID,
    is_default_working_board,
    load_api_credentials,
    load_app_config,
)
from .connectors import ConnectorError, YouGileConnector
from .reports import build_user_totals, format_number, write_csv_reports
from .storage import CacheStorage
from .sync import sync_and_collect


def _parse_date(raw: str) -> dt.date:
    try:
        return dt.date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Неверный формат даты '{raw}'. Ожидается ГГГГ-ММ-ДД (например, 2026-12-18)."
        ) from exc


def _resolve_period(args: argparse.Namespace) -> tuple[dt.date, dt.date]:
    today = dt.date.today()
    if args.date_from or args.date_to:
        date_from = args.date_from or args.date_to
        date_to = args.date_to or args.date_from
        assert date_from is not None and date_to is not None
        if date_from > date_to:
            raise ValueError("Начальная дата (--from) не может быть позже конечной (--to).")
        return date_from, date_to

    preset = args.period or "today"
    if preset == "today":
        return today, today
    if preset == "yesterday":
        y = today - dt.timedelta(days=1)
        return y, y
    if preset == "7d":
        return today - dt.timedelta(days=6), today
    if preset == "month":
        return today.replace(day=1), today
    raise ValueError(f"Неизвестный пресет периода: {preset}")


def _resolve_project(
    query: str | None,
    connector: YouGileConnector | None,
    storage: CacheStorage,
    default_project_id: str,
) -> tuple[str, str]:
    target = (query or "").strip()
    if connector is not None:
        projects = connector.list_projects()
        storage.upsert_projects(projects)
    else:
        projects = storage.get_projects()

    if not target:
        for p in projects:
            if p.id == default_project_id:
                return p.id, p.title
        return default_project_id, default_project_id

    for p in projects:
        if p.id.lower() == target.lower():
            return p.id, p.title
    matches = [p for p in projects if target.lower() in p.title.lower()]
    if len(matches) == 1:
        return matches[0].id, matches[0].title
    if len(matches) > 1:
        titles = ", ".join(p.title for p in matches)
        raise ValueError(f"Найдено несколько проектов по '{target}': {titles}. Уточните название или UUID.")
    if len(target) >= 32 and "-" in target:
        return target, target
    raise ValueError(f"Проект '{target}' не найден.")


def _resolve_boards(
    raw_boards: str | None,
    project_id: str,
    connector: YouGileConnector | None,
    storage: CacheStorage,
) -> list[str]:
    if connector is not None:
        boards = connector.list_boards(project_id)
        storage.upsert_boards(boards)
    else:
        boards = storage.get_boards(project_id)

    if not raw_boards:
        return [b.id for b in boards if is_default_working_board(b.title)]

    tokens = [t.strip() for t in raw_boards.split(",") if t.strip()]
    selected_ids: list[str] = []
    for token in tokens:
        matched = [
            b for b in boards if b.id.lower() == token.lower() or token.lower() == b.title.lower()
        ]
        if not matched:
            matched = [b for b in boards if token.lower() in b.title.lower()]
        if not matched:
            raise ValueError(f"Доска '{token}' не найдена в выбранном проекте.")
        for b in matched:
            if b.id not in selected_ids:
                selected_ids.append(b.id)
    return selected_ids


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m task_reporter.cli",
        description=f"{APP_NAME} {APP_VERSION} — ежедневный отчёт по часам и статусам YouGile в CSV для Excel.",
    )
    parser.add_argument("--project", help="UUID или часть названия проекта (по умолчанию СК_СОПР_1СЗУП).")
    parser.add_argument(
        "--boards",
        help="Список названий или UUID досок через запятую (по умолчанию — рабочие доски проекта).",
    )
    parser.add_argument(
        "--period",
        choices=["today", "yesterday", "7d", "month"],
        help="Пресет периода: today, yesterday, 7d, month (по умолчанию today).",
    )
    parser.add_argument("--from", dest="date_from", type=_parse_date, help="Начальная дата (ГГГГ-ММ-ДД).")
    parser.add_argument("--to", dest="date_to", type=_parse_date, help="Конечная дата (ГГГГ-ММ-ДД).")
    parser.add_argument("--out-dir", type=Path, help="Папка для сохранения CSV-отчётов.")
    parser.add_argument(
        "--cache-only",
        action="store_true",
        help="Собрать CSV мгновенно из локального SQLite-кэша без запросов к API.",
    )
    parser.add_argument(
        "--no-subtasks",
        action="store_true",
        help="Не подгружать историю дочерних подзадач.",
    )
    parser.add_argument(
        "--no-active-scan",
        action="store_true",
        help="Не перечитывать логи неизменившихся задач в рабочих колонках.",
    )
    parser.add_argument("--delimiter", default=None, help="Разделитель CSV (по умолчанию ';').")
    parser.add_argument("--decimal", default=None, help="Десятичный разделитель (по умолчанию ',').")
    parser.add_argument("--list-projects", action="store_true", help="Показать список проектов и выйти.")
    parser.add_argument("--list-boards", action="store_true", help="Показать доски проекта и выйти.")
    return parser


def main(argv: list[str] | None = None) -> int:
    # Настраиваем UTF-8 вывод в Windows PowerShell/cmd
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except OSError:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_app_config()
    storage = CacheStorage(CACHE_DB_PATH)

    try:
        connector: YouGileConnector | None = None
        if not args.cache_only:
            api_key, base_url, source = load_api_credentials()
            if not api_key:
                print(
                    "Ошибка: не задан YOUGILE_API_KEY. "
                    "Запустите GUI («Запустить TaskReporter.bat» → «Подключение (API)») "
                    "или задайте ключ в F:\\TaskReporter\\.env.",
                    file=sys.stderr,
                )
                return 1
            print(f"Подключение к {base_url} (источник ключа: {source})")
            connector = YouGileConnector(
                api_key,
                base_url,
                status_callback=lambda msg: print(f"  [API] {msg}", flush=True),
            )

        if args.list_projects:
            if connector is None:
                projects = storage.get_projects()
            else:
                projects = connector.list_projects()
                storage.upsert_projects(projects)
            print("Доступные проекты:")
            for p in projects:
                print(f"  - {p.title} ({p.id})")
            return 0

        project_id, project_title = _resolve_project(
            args.project,
            connector,
            storage,
            cfg.project_id or DEFAULT_PROJECT_ID,
        )

        if args.list_boards:
            if connector is None:
                boards = storage.get_boards(project_id)
            else:
                boards = connector.list_boards(project_id)
                storage.upsert_boards(boards)
            print(f"Доски проекта '{project_title}':")
            for b in boards:
                mark = "рабочая" if is_default_working_board(b.title) else "служебная"
                print(f"  - {b.title} [{mark}] ({b.id})")
            return 0

        date_from, date_to = _resolve_period(args)
        board_ids = _resolve_boards(args.boards, project_id, connector, storage)
        out_dir = args.out_dir or Path(cfg.reports_dir)
        delimiter = args.delimiter if args.delimiter is not None else cfg.csv_delimiter
        decimal_sep = args.decimal if args.decimal is not None else cfg.decimal_separator

        print(f"Проект: {project_title}")
        print(f"Период: {date_from.isoformat()} — {date_to.isoformat()}")
        print(f"Досок выбрано: {len(board_ids)}")
        if args.cache_only:
            print("Режим: только локальный кэш (без сетевых запросов)")

        def on_progress(p) -> None:
            if p.stage in ("columns", "logs", "subtasks", "done", "cache"):
                print(f"  [{p.stage}] {p.message}", flush=True)

        result = sync_and_collect(
            connector,
            storage,
            project_id,
            board_ids,
            date_from,
            date_to,
            cache_only=args.cache_only,
            scan_active_columns=not args.no_active_scan,
            include_subtasks=not args.no_subtasks,
            terminal_lookback_days=cfg.terminal_lookback_days,
            progress_cb=on_progress,
        )

        report_files = write_csv_reports(
            result.events,
            result.snapshots_by_task,
            result.users_by_id,
            out_dir,
            date_from,
            date_to,
            delimiter=delimiter,
            decimal_separator=decimal_sep,
        )

        totals = build_user_totals(result.events)
        print("\nИтоги по сотрудникам:")
        if not totals:
            print("  (событий за выбранный период не найдено)")
        else:
            grand_hours = 0.0
            grand_moves = 0
            for row in totals:
                grand_hours += row.total_hours
                grand_moves += row.status_changes
                print(
                    f"  - {row.user_name}: "
                    f"часы={format_number(row.total_hours, decimal_sep)} "
                    f"(задач: {row.tasks_with_hours}), "
                    f"переводов статусов={row.status_changes}"
                )
            print(
                f"  ИТОГО: часы={format_number(grand_hours, decimal_sep)}, "
                f"переводов статусов={grand_moves}, событий={len(result.events)}"
            )

        print(f"\nВызовы API: {result.api_calls}, проверено логов: {result.logs_fetched}")
        print(f"Журнал CSV: {report_files.events_path}")
        print(f"Сводка CSV: {report_files.summary_path}")
        return 0
    except (ConnectorError, ValueError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nОперация прервана пользователем.", file=sys.stderr)
        return 130
    finally:
        storage.close()


if __name__ == "__main__":
    raise SystemExit(main())
