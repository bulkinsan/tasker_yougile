"""Управление локальными путями, API-ключами (.env) и настройками (config.json)."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def resolve_app_paths(
    *,
    frozen: bool,
    executable: Path,
    module_file: Path,
    local_app_data: Path | None = None,
    home_dir: Path | None = None,
    is_installed: bool | None = None,
) -> tuple[Path, Path, Path]:
    """
    Возвращает кортеж (app_root, user_data_dir, default_reports_dir).
    - Из исходников (frozen=False): всё хранится в корне репозитория (обратная совместимость).
    - Переносной .exe (portable): настройки, кэш и отчёты лежат рядом с TaskReporter.exe.
    - Установленная версия (маркер .installed / Program Files / нет прав записи):
      настройки и кэш — в %LOCALAPPDATA%\\TaskReporter, отчёты — в Документы\\TaskReporter.
    """
    if not frozen:
        app_root = module_file.resolve().parent.parent
        return app_root, app_root, app_root / "reports"

    app_root = executable.resolve().parent
    home = home_dir if home_dir is not None else Path.home()

    if is_installed is None:
        lowered = str(app_root).lower()
        is_installed = (
            (app_root / ".installed").is_file()
            or "program files" in lowered
            or not os.access(app_root, os.W_OK)
        )

    if is_installed:
        env_local = os.environ.get("LOCALAPPDATA", "").strip()
        base_local = local_app_data if local_app_data is not None else (Path(env_local) if env_local else home)
        user_data_dir = base_local / "TaskReporter"
        default_reports_dir = home / "Documents" / "TaskReporter"
        return app_root, user_data_dir, default_reports_dir

    return app_root, app_root, app_root / "reports"


# Корень приложения и каталоги данных (поддерживает запуск из исходников, portable .exe и установщика)
APP_ROOT, USER_DATA_DIR, DEFAULT_REPORTS_DIR = resolve_app_paths(
    frozen=bool(getattr(sys, "frozen", False)),
    executable=Path(sys.executable),
    module_file=Path(__file__),
)
ENV_FILE = USER_DATA_DIR / ".env"
CONFIG_FILE = USER_DATA_DIR / "config.json"
DATA_DIR = USER_DATA_DIR / "data"
CACHE_DB_PATH = DATA_DIR / "cache.db"
DEFAULT_BASE_URL = "https://yougile.com/api-v2"

# Резервный источник ключа (только чтение): локальный плагин YouGile для Antigravity
FALLBACK_ENV_FILE = Path.home() / ".gemini" / "config" / "plugins" / "yougile" / ".env"

# Проект по умолчанию для СК_СОПР_1СЗУП
DEFAULT_PROJECT_ID = "268c2748-0a8d-455a-a04b-a448a2cefa3f"
DEFAULT_PROJECT_TITLE = "СК_СОПР_1СЗУП"

# Доски, которые по умолчанию исключаются из автовыбора «Рабочие доски»
EXCLUDED_DEFAULT_BOARDS = ("база знаний", "информация")


@dataclass
class AppConfig:
    project_id: str = DEFAULT_PROJECT_ID
    project_title: str = DEFAULT_PROJECT_TITLE
    selected_board_ids: list[str] = field(default_factory=list)
    reports_dir: str = str(DEFAULT_REPORTS_DIR)
    csv_delimiter: str = ";"
    decimal_separator: str = ","
    include_subtasks: bool = True
    scan_active_columns: bool = True
    terminal_lookback_days: int = 14
    filter_sticker_id: str = ""
    filter_sticker_mode: str = "any"
    filter_sticker_state_ids: list[str] = field(default_factory=list)
    filter_text_query: str = ""
    filter_title_query: str = ""
    filter_title_match: str = "contains"
    filter_assigned_ids: list[str] = field(default_factory=list)
    show_all_company_stickers: bool = False
    period_from: str = ""
    period_to: str = ""
    source_mode: str = "api"


def parse_env_file(path: Path) -> dict[str, str]:
    """Читает пары КЛЮЧ=ЗНАЧЕНИЕ из .env, игнорируя комментарии и пустые строки."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        content = path.read_text(encoding="utf-8-sig")
    except OSError:
        return values

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def update_env_file(path: Path, updates: dict[str, str]) -> None:
    """Обновляет указанные ключи в .env, сохраняя комментарии и прочие строки."""
    existing_lines: list[str] = []
    if path.is_file():
        existing_lines = path.read_text(encoding="utf-8-sig").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={remaining.pop(key)}")
                continue
        new_lines.append(line)

    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def load_api_credentials() -> tuple[str, str, str]:
    """
    Возвращает (api_key, base_url, source_label).
    Порядок поиска ключа:
    1) переменная окружения YOUGILE_API_KEY;
    2) локальный F:\\TaskReporter\\.env;
    3) резервный .env плагина YouGile в профиле пользователя (только чтение).
    """
    local_env = parse_env_file(ENV_FILE)
    fallback_env = parse_env_file(FALLBACK_ENV_FILE)

    api_key = os.environ.get("YOUGILE_API_KEY", "").strip()
    source = "переменная окружения"
    if not api_key:
        api_key = local_env.get("YOUGILE_API_KEY", "").strip()
        source = str(ENV_FILE)
    if not api_key:
        api_key = fallback_env.get("YOUGILE_API_KEY", "").strip()
        source = f"{FALLBACK_ENV_FILE} (резерв)"
    if not api_key:
        source = ""

    base_url = (
        os.environ.get("YOUGILE_API_BASE_URL", "").strip()
        or local_env.get("YOUGILE_API_BASE_URL", "").strip()
        or fallback_env.get("YOUGILE_API_BASE_URL", "").strip()
        or DEFAULT_BASE_URL
    ).rstrip("/")
    return api_key, base_url, source


def save_api_credentials(api_key: str, base_url: str = DEFAULT_BASE_URL) -> None:
    """Сохраняет API-ключ и URL в локальный файл F:\\TaskReporter\\.env."""
    clean_url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    update_env_file(
        ENV_FILE,
        {
            "YOUGILE_API_KEY": api_key.strip(),
            "YOUGILE_API_BASE_URL": clean_url,
        },
    )


def load_app_config() -> AppConfig:
    """Загружает настройки интерфейса/отчёта из config.json либо возвращает значения по умолчанию."""
    if not CONFIG_FILE.is_file():
        return AppConfig()
    try:
        raw: dict[str, Any] = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return AppConfig()

    defaults = AppConfig()
    selected = raw.get("selected_board_ids")
    sticker_states = raw.get("filter_sticker_state_ids")
    return AppConfig(
        project_id=str(raw.get("project_id") or defaults.project_id),
        project_title=str(raw.get("project_title") or defaults.project_title),
        selected_board_ids=[str(x) for x in selected] if isinstance(selected, list) else [],
        reports_dir=str(raw.get("reports_dir") or defaults.reports_dir),
        csv_delimiter=str(raw.get("csv_delimiter") or defaults.csv_delimiter),
        decimal_separator=str(raw.get("decimal_separator") or defaults.decimal_separator),
        include_subtasks=bool(raw.get("include_subtasks", defaults.include_subtasks)),
        scan_active_columns=bool(raw.get("scan_active_columns", defaults.scan_active_columns)),
        terminal_lookback_days=int(
            raw.get("terminal_lookback_days", defaults.terminal_lookback_days)
        ),
        filter_sticker_id=str(raw.get("filter_sticker_id") or defaults.filter_sticker_id),
        filter_sticker_mode=str(raw.get("filter_sticker_mode") or defaults.filter_sticker_mode),
        filter_sticker_state_ids=(
            [str(x) for x in sticker_states] if isinstance(sticker_states, list) else []
        ),
        filter_text_query=str(raw.get("filter_text_query") or defaults.filter_text_query),
        filter_title_query=str(raw.get("filter_title_query") or ""),
        filter_title_match="exact" if raw.get("filter_title_match") == "exact" else "contains",
        filter_assigned_ids=[str(x) for x in raw.get("filter_assigned_ids", [])] if isinstance(raw.get("filter_assigned_ids"), list) else [],
        show_all_company_stickers=bool(
            raw.get("show_all_company_stickers", defaults.show_all_company_stickers)
        ),
        period_from=str(raw.get("period_from") or ""),
        period_to=str(raw.get("period_to") or ""),
        source_mode="file" if raw.get("source_mode") == "file" else "api",
    )


def save_app_config(cfg: AppConfig) -> None:
    """Сохраняет настройки в config.json (UTF-8)."""
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def is_default_working_board(title: str) -> bool:
    """Возвращает True для рабочих досок проекта (исключая Базу знаний и ИНФОРМАЦИЯ)."""
    lowered = title.strip().lower()
    return not any(marker in lowered for marker in EXCLUDED_DEFAULT_BOARDS)
