"""Десктопный интерфейс Windows (tkinter/ttk) для TaskReporter."""

from __future__ import annotations

import calendar
import datetime as dt
import os
import queue
import threading
import tkinter as tk
import traceback
from collections.abc import Callable
from pathlib import Path
from dataclasses import replace
from tkinter import filedialog, messagebox, ttk
from typing import Any

from . import APP_NAME, APP_VERSION
from .config import (
    CACHE_DB_PATH,
    APP_ROOT,
    DATA_DIR,
    DEFAULT_BASE_URL,
    ENV_FILE,
    AppConfig,
    is_default_working_board,
    load_api_credentials,
    load_app_config,
    save_api_credentials,
    save_app_config,
)
from .connectors import ConnectorError, YouGileConnector
from .models import (
    ActivityEvent,
    Board,
    Project,
    Sticker,
    StickerState,
    SyncProgress,
    SyncResult,
    TaskFilter,
)
from .reports import ReportFiles, build_user_totals, format_number, write_csv_reports
from .storage import CacheStorage
from .sync import sync_and_collect
from .activity_gui import ActivityWindow
from .responsive import ResponsiveBar
from .snapshot import read_snapshot, write_snapshot, session_snapshot_path
import shutil
import atexit

DATE_DISPLAY_FORMAT = "%d.%m.%Y"
_DATE_INPUT_FORMATS = ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y")
MONTH_NAMES_RU = (
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
)
WEEKDAY_SHORT_RU = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def format_user_date(value: dt.date) -> str:
    """Форматирует дату для отображения в интерфейсе (ДД.ММ.ГГГГ)."""
    return value.strftime(DATE_DISPLAY_FORMAT)


def parse_user_date(raw: str) -> dt.date:
    """Разбирает дату из строки (ДД.ММ.ГГГГ, ГГГГ-ММ-ДД, ДД/ММ/ГГГГ, ДД-ММ-ГГГГ)."""
    text = raw.strip()
    for fmt in _DATE_INPUT_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError("Укажите дату в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД")


def compute_period_preset(preset: str, today: dt.date | None = None) -> tuple[dt.date, dt.date]:
    """Вычисляет пару дат (начало, конец) для быстрого выбора периода."""
    current = today or dt.date.today()
    if preset == "today":
        return current, current
    if preset == "yesterday":
        y = current - dt.timedelta(days=1)
        return y, y
    if preset == "this_week":
        monday = current - dt.timedelta(days=current.weekday())
        return monday, current
    if preset == "7d":
        return current - dt.timedelta(days=6), current
    if preset == "30d":
        return current - dt.timedelta(days=29), current
    if preset == "month":
        return current.replace(day=1), current
    if preset == "prev_month":
        first_of_this_month = current.replace(day=1)
        last_of_prev = first_of_this_month - dt.timedelta(days=1)
        first_of_prev = last_of_prev.replace(day=1)
        return first_of_prev, last_of_prev
    raise ValueError(f"Неизвестный пресет периода: {preset}")


def format_sticker_state_label(state: StickerState) -> str:
    """Форматирует подпись значения стикера (для спринтов добавляет даты)."""
    if state.begin_ts > 0 and state.end_ts > 0:
        b = dt.datetime.fromtimestamp(state.begin_ts / 1000.0).astimezone().date()
        e = dt.datetime.fromtimestamp(state.end_ts / 1000.0).astimezone().date()
        return f"{state.name} ({b.strftime('%d.%m')}–{e.strftime('%d.%m.%Y')})"
    return state.name


def sort_sticker_states(sticker: Sticker) -> list[StickerState]:
    """Сортирует значения стикера: для спринтов — свежие даты сверху, без дат — ниже."""
    if sticker.kind == "sprint":
        with_dates = [st for st in sticker.states if st.begin_ts > 0]
        without_dates = [st for st in sticker.states if st.begin_ts <= 0]
        with_dates.sort(key=lambda st: (-st.begin_ts, st.name.lower()))
        return with_dates + without_dates
    return list(sticker.states)


def select_stickers_for_project(
    all_stickers: list[Sticker],
    boards: list[Board],
    *,
    show_all: bool = False,
    keep_sticker_id: str = "",
) -> list[Sticker]:
    """Отбирает стикеры для выпадающего списка (приоритет — стикеры досок проекта, спринты первыми)."""
    project_custom_ids: set[str] = set()
    for board in boards:
        project_custom_ids.update(board.custom_sticker_ids)

    if show_all or not project_custom_ids:
        selected = list(all_stickers)
    else:
        selected = [
            st
            for st in all_stickers
            if st.id in project_custom_ids or (keep_sticker_id and st.id == keep_sticker_id)
        ]
        if not selected:
            selected = list(all_stickers)

    selected.sort(key=lambda st: (0 if st.kind == "sprint" else 1, st.name.lower()))
    return selected


class DatePickerDialog(tk.Toplevel):
    """Всплывающий календарь для выбора даты (без внешних зависимостей)."""

    def __init__(
        self,
        parent: tk.Misc,
        initial_date: dt.date,
        on_select: Callable[[dt.date], None],
        anchor_widget: tk.Widget | None = None,
    ) -> None:
        super().__init__(parent)
        self.title("Выбор даты")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()

        self._on_select = on_select
        self._selected = initial_date
        self._year = initial_date.year
        self._month = initial_date.month
        self._today = dt.date.today()
        self._cal = calendar.Calendar(firstweekday=0)

        self.bind("<Escape>", lambda _e: self.destroy())

        outer = ttk.Frame(self, padding=8)
        outer.pack(fill="both", expand=True)

        # Навигация по месяцам и годам
        nav = ttk.Frame(outer)
        nav.pack(fill="x", pady=(0, 6))
        ttk.Button(nav, text="«", width=3, command=lambda: self._shift_year(-1)).pack(side="left")
        ttk.Button(nav, text="‹", width=3, command=lambda: self._shift_month(-1)).pack(
            side="left", padx=(2, 4)
        )
        self._month_label_var = tk.StringVar()
        ttk.Label(
            nav,
            textvariable=self._month_label_var,
            anchor="center",
            font=("Segoe UI", 9, "bold"),
            width=16,
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(nav, text="›", width=3, command=lambda: self._shift_month(1)).pack(
            side="left", padx=(4, 2)
        )
        ttk.Button(nav, text="»", width=3, command=lambda: self._shift_year(1)).pack(side="left")

        # Сетка дней
        self._grid_frame = ttk.Frame(outer)
        self._grid_frame.pack(fill="both", expand=True)

        # Нижняя панель
        footer = ttk.Frame(outer)
        footer.pack(fill="x", pady=(6, 0))
        ttk.Button(footer, text="Сегодня", command=self._pick_today).pack(side="left")
        ttk.Button(footer, text="Закрыть", command=self.destroy).pack(side="right")

        self._render_month()
        self._position_near(anchor_widget)

    def _position_near(self, anchor_widget: tk.Widget | None) -> None:
        self.update_idletasks()
        w = self.winfo_reqwidth()
        h = self.winfo_reqheight()
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()

        if anchor_widget is not None:
            x = anchor_widget.winfo_rootx()
            y = anchor_widget.winfo_rooty() + anchor_widget.winfo_height() + 2
        else:
            x = (screen_w - w) // 2
            y = (screen_h - h) // 2

        x = max(0, min(x, screen_w - w - 8))
        y = max(0, min(y, screen_h - h - 40))
        self.geometry(f"+{x}+{y}")

    def _shift_year(self, delta: int) -> None:
        new_year = self._year + delta
        if 1970 <= new_year <= 2100:
            self._year = new_year
            self._render_month()

    def _shift_month(self, delta: int) -> None:
        month = self._month + delta
        year = self._year
        if month < 1:
            month = 12
            year -= 1
        elif month > 12:
            month = 1
            year += 1
        if 1970 <= year <= 2100:
            self._year = year
            self._month = month
            self._render_month()

    def _render_month(self) -> None:
        for widget in self._grid_frame.winfo_children():
            widget.destroy()

        self._month_label_var.set(f"{MONTH_NAMES_RU[self._month - 1]} {self._year}")

        for col, name in enumerate(WEEKDAY_SHORT_RU):
            fg = "#b00020" if col >= 5 else "#333333"
            tk.Label(
                self._grid_frame,
                text=name,
                width=4,
                font=("Segoe UI", 9, "bold"),
                fg=fg,
                pady=2,
            ).grid(row=0, column=col)

        for row_idx, week in enumerate(self._cal.monthdayscalendar(self._year, self._month), start=1):
            for col_idx, day in enumerate(week):
                if day == 0:
                    tk.Label(self._grid_frame, text="", width=4).grid(row=row_idx, column=col_idx)
                    continue
                current = dt.date(self._year, self._month, day)
                is_selected = current == self._selected
                is_today = current == self._today
                is_weekend = col_idx >= 5

                bg = "#0078d4" if is_selected else ("#e6f2ff" if is_today else "#f5f5f5")
                fg = "#ffffff" if is_selected else ("#b00020" if is_weekend else "#111111")
                relief = "solid" if is_today and not is_selected else "flat"

                btn = tk.Button(
                    self._grid_frame,
                    text=str(day),
                    width=4,
                    bg=bg,
                    fg=fg,
                    activebackground="#cce4f7",
                    relief=relief,
                    borderwidth=1,
                    cursor="hand2",
                    font=("Segoe UI", 9, "bold" if (is_selected or is_today) else "normal"),
                    command=lambda d=current: self._choose(d),
                )
                btn.grid(row=row_idx, column=col_idx, padx=1, pady=1)

    def _choose(self, value: dt.date) -> None:
        self._on_select(value)
        self.destroy()

    def _pick_today(self) -> None:
        self._choose(dt.date.today())


class ConnectionDialog(tk.Toplevel):
    """Модальное окно настройки подключения к YouGile (готовый ключ или выпуск по логину/паролю)."""

    def __init__(self, parent: tk.Misc, on_saved: Any) -> None:
        super().__init__(parent)
        self.title("Подключение к YouGile (API)")
        self.geometry("540x360")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.on_saved = on_saved
        self._companies: list[dict[str, Any]] = []

        api_key, base_url, source = load_api_credentials()

        container = ttk.Frame(self, padding=12)
        container.pack(fill="both", expand=True)

        info_text = f"Файл хранения: {ENV_FILE}"
        if source:
            info_text += f"\nТекущий ключ загружен из: {source}"
        ttk.Label(container, text=info_text, foreground="#444444", wraplength=500).pack(
            anchor="w", pady=(0, 8)
        )

        notebook = ttk.Notebook(container)
        notebook.pack(fill="both", expand=True)

        # Вкладка 1: Вставить готовый ключ
        tab_key = ttk.Frame(notebook, padding=12)
        notebook.add(tab_key, text="Вставить API-ключ")

        ttk.Label(tab_key, text="URL YouGile API v2:").pack(anchor="w")
        self.url_var = tk.StringVar(value=base_url or DEFAULT_BASE_URL)
        ttk.Entry(tab_key, textvariable=self.url_var).pack(fill="x", pady=(2, 10))

        ttk.Label(tab_key, text="YOUGILE_API_KEY (Bearer-токен):").pack(anchor="w")
        self.key_var = tk.StringVar(value=api_key)
        ttk.Entry(tab_key, textvariable=self.key_var, show="*").pack(fill="x", pady=(2, 6))

        self.show_key_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            tab_key,
            text="Показать ключ",
            variable=self.show_key_var,
            command=lambda: self._toggle_key(tab_key),
        ).pack(anchor="w", pady=(0, 12))

        self._key_entry = [w for w in tab_key.winfo_children() if isinstance(w, ttk.Entry)][1]
        ttk.Button(tab_key, text="Проверить и сохранить", command=self._save_direct_key).pack(
            anchor="e"
        )

        # Вкладка 2: Получить ключ по логину и паролю
        tab_auth = ttk.Frame(notebook, padding=12)
        notebook.add(tab_auth, text="Получить ключ по логину и паролю")

        ttk.Label(tab_auth, text="URL YouGile API v2:").pack(anchor="w")
        self.auth_url_var = tk.StringVar(value=base_url or DEFAULT_BASE_URL)
        ttk.Entry(tab_auth, textvariable=self.auth_url_var).pack(fill="x", pady=(2, 6))

        ttk.Label(tab_auth, text="Email от аккаунта YouGile:").pack(anchor="w")
        self.login_var = tk.StringVar()
        ttk.Entry(tab_auth, textvariable=self.login_var).pack(fill="x", pady=(2, 6))

        ttk.Label(tab_auth, text="Пароль (не сохраняется на диске):").pack(anchor="w")
        self.password_var = tk.StringVar()
        ttk.Entry(tab_auth, textvariable=self.password_var, show="*").pack(fill="x", pady=(2, 8))

        comp_row = ttk.Frame(tab_auth)
        comp_row.pack(fill="x", pady=(0, 8))
        ttk.Button(comp_row, text="Загрузить компании", command=self._load_companies).pack(side="left")
        self.company_var = tk.StringVar()
        self.company_combo = ttk.Combobox(comp_row, textvariable=self.company_var, state="readonly")
        self.company_combo.pack(side="left", fill="x", expand=True, padx=(8, 0))

        ttk.Button(
            tab_auth,
            text="Выпустить ключ и сохранить",
            command=self._issue_key_by_password,
        ).pack(anchor="e")

        self.status_var = tk.StringVar(value="")
        ttk.Label(container, textvariable=self.status_var, foreground="#0055aa", wraplength=500).pack(
            anchor="w", pady=(8, 0)
        )

    def _toggle_key(self, _tab: ttk.Frame) -> None:
        self._key_entry.configure(show="" if self.show_key_var.get() else "*")

    def _save_direct_key(self) -> None:
        api_key = self.key_var.get().strip()
        base_url = self.url_var.get().strip() or DEFAULT_BASE_URL
        if not api_key:
            messagebox.showwarning("Проверка", "Введите API-ключ.", parent=self)
            return
        self.status_var.set("Проверяю ключ...")
        self.update_idletasks()
        try:
            conn = YouGileConnector(api_key, base_url)
            projects = conn.list_projects()
        except ConnectorError as exc:
            self.status_var.set("")
            messagebox.showerror("Ошибка проверки", str(exc), parent=self)
            return

        save_api_credentials(api_key, base_url)
        self.status_var.set(f"Ключ проверен и сохранён (проектов: {len(projects)}).")
        messagebox.showinfo(
            "Готово",
            f"Подключение успешно!\nДоступно проектов: {len(projects)}.\nКлюч сохранён в {ENV_FILE}.",
            parent=self,
        )
        self.on_saved()
        self.destroy()

    def _load_companies(self) -> None:
        login = self.login_var.get().strip()
        password = self.password_var.get()
        base_url = self.auth_url_var.get().strip() or DEFAULT_BASE_URL
        if not login or not password:
            messagebox.showwarning("Ввод данных", "Введите email и пароль YouGile.", parent=self)
            return
        self.status_var.set("Запрашиваю список компаний...")
        self.update_idletasks()
        try:
            self._companies = YouGileConnector.fetch_companies(login, password, base_url)
        except ConnectorError as exc:
            self.status_var.set("")
            messagebox.showerror("Ошибка авторизации", str(exc), parent=self)
            return

        if not self._companies:
            self.status_var.set("Список компаний пуст.")
            messagebox.showwarning(
                "Компании не найдены",
                "Не удалось получить список компаний. Проверьте логин и пароль.",
                parent=self,
            )
            return

        labels = [f"{c.get('name', 'Без названия')} ({c.get('id', '')})" for c in self._companies]
        self.company_combo.configure(values=labels)
        self.company_combo.current(0)
        self.status_var.set(f"Найдено компаний: {len(labels)}. Выберите нужную и нажмите «Выпустить ключ».")

    def _issue_key_by_password(self) -> None:
        login = self.login_var.get().strip()
        password = self.password_var.get()
        base_url = self.auth_url_var.get().strip() or DEFAULT_BASE_URL
        idx = self.company_combo.current()
        if idx < 0 or idx >= len(self._companies):
            messagebox.showwarning("Выбор компании", "Сначала загрузите и выберите компанию.", parent=self)
            return
        company_id = str(self._companies[idx].get("id", "")).strip()
        self.status_var.set("Выпускаю API-ключ...")
        self.update_idletasks()
        try:
            key = YouGileConnector.create_api_key(login, password, company_id, base_url)
            conn = YouGileConnector(key, base_url)
            projects = conn.list_projects()
        except ConnectorError as exc:
            self.status_var.set("")
            messagebox.showerror("Ошибка", str(exc), parent=self)
            return

        save_api_credentials(key, base_url)
        messagebox.showinfo(
            "Готово",
            f"API-ключ выпущен и сохранён в {ENV_FILE}.\nДоступно проектов: {len(projects)}.",
            parent=self,
        )
        self.on_saved()
        self.destroy()


class AssigneeDropdown(tk.Toplevel):
    """Выпадающий список исполнителей с поиском и независимыми флажками."""

    def __init__(self, parent, anchor, users, selected_ids, on_apply):
        super().__init__(parent)
        self.transient(parent)
        self.title("Исполнители")
        self.geometry(f"360x410+{anchor.winfo_rootx()}+{anchor.winfo_rooty() + anchor.winfo_height()}")
        self.bind("<Escape>", lambda _e: self.destroy())
        self.users = sorted(users.values(), key=lambda u: u.real_name.casefold())
        self.variables = {u.id: tk.BooleanVar(value=u.id in selected_ids) for u in self.users}
        # Сохраняем выбранные ID, даже если сотрудника больше нет в справочнике.
        self.unknown_ids = set(selected_ids) - set(self.variables)
        self.search = tk.StringVar()
        entry = ttk.Entry(self, textvariable=self.search)
        entry.pack(fill="x", padx=8, pady=8)
        self.search.trace_add("write", lambda *_: self.render())
        self.select_all = tk.BooleanVar()
        ttk.Checkbutton(self, text="Выбрать всех в результатах поиска", variable=self.select_all,
                        command=self.toggle_visible).pack(anchor="w", padx=8)
        area = ttk.Frame(self)
        area.pack(fill="both", expand=True, padx=8, pady=6)
        self.canvas = tk.Canvas(area, highlightthickness=0)
        scroll = ttk.Scrollbar(area, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = ttk.Frame(self.canvas)
        self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        buttons = ttk.Frame(self)
        buttons.pack(fill="x", padx=8, pady=8)

        def apply(all_users=False):
            chosen = [] if all_users else sorted(self.unknown_ids | {uid for uid, v in self.variables.items() if v.get()})
            if not all_users and not chosen:
                messagebox.showwarning("Исполнители", "Выберите исполнителя или нажмите «Все исполнители».", parent=self)
                return
            on_apply(chosen)
            self.destroy()

        ttk.Button(buttons, text="Все исполнители", command=lambda: apply(True)).pack(side="left")
        ttk.Button(buttons, text="Применить", command=apply).pack(side="right")
        self.render()
        entry.focus_set()
        self.grab_set()

    def visible_users(self):
        query = self.search.get().strip().casefold()
        return [u for u in self.users if query in u.real_name.casefold()]

    def render(self):
        for child in self.inner.winfo_children():
            child.destroy()
        users = self.visible_users()
        self.select_all.set(bool(users) and all(self.variables[u.id].get() for u in users))
        for user in users:
            ttk.Checkbutton(self.inner, text=user.real_name or user.id, variable=self.variables[user.id],
                            command=self.update_select_all).pack(anchor="w")
        if not users:
            ttk.Label(self.inner, text="Исполнители не найдены").pack(anchor="w")

    def update_select_all(self):
        users = self.visible_users()
        self.select_all.set(bool(users) and all(self.variables[u.id].get() for u in users))

    def toggle_visible(self):
        for user in self.visible_users():
            self.variables[user.id].set(self.select_all.get())


class TaskReporterApp:
    """Главное окно TaskReporter."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} {APP_VERSION} — Отчёт по часам и статусам YouGile")
        self.root.geometry("1120x800")
        self.root.minsize(760, 480)

        self.cfg: AppConfig = load_app_config()
        self.storage = CacheStorage(CACHE_DB_PATH)
        self.api_storage = self.storage
        self.file_storage = None
        self.loaded_snapshot = None
        self.last_snapshot_path = None
        self.temp_snapshot = session_snapshot_path(APP_ROOT)
        atexit.register(self.temp_snapshot.unlink, missing_ok=True)
        self._background_threads = []
        self._source_mode = self.cfg.source_mode
        if self._source_mode == "file":
            self.file_storage = CacheStorage(Path(":memory:"))
            self.storage = self.file_storage
        self.msg_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker_thread: threading.Thread | None = None

        self.projects: list[Project] = []
        self.boards: list[Board] = []
        self.all_stickers: list[Sticker] = []
        self.visible_stickers: list[Sticker] = []
        self._state_options: list[tuple[str, str, str, StickerState | None]] = []
        self.board_vars: dict[str, tk.BooleanVar] = {}
        self.last_report_files: ReportFiles | None = None
        self._period_save_job = None
        self._restoring_period = True

        self._configure_styles()
        self._build_ui()
        self._load_cached_meta()
        self._restore_period()
        self._restoring_period = False
        self._poll_queue()

        # При наличии API-ключа мягко подгружаем актуальный список проектов и досок
        api_key = load_api_credentials()[0] if self._source_mode == "api" else ""
        if api_key and self._source_mode == "api":
            self._append_log("API-ключ найден. Обновляю список проектов и досок...")
            self.root.after(200, self._refresh_projects_async)
        elif self._source_mode == "file":
            self._append_log("Файловый режим: откройте снимок. Сетевые запросы отключены.")
        else:
            self._append_log(
                "API-ключ не найден. Нажмите «Подключение (API)» в верхней панели."
            )

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._apply_source_controls()

    def _configure_styles(self) -> None:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"), padding=(12, 6))
        style.configure("Header.TLabelframe.Label", font=("Segoe UI", 9, "bold"))

    def _build_ui(self) -> None:
        shell = ttk.Frame(self.root)
        shell.pack(fill="both", expand=True)
        form_canvas = tk.Canvas(shell, highlightthickness=0)
        form_scroll = ttk.Scrollbar(shell, orient="vertical", command=form_canvas.yview)
        form_scroll.pack(side="right", fill="y")
        form_canvas.pack(fill="both", expand=True)
        form_canvas.configure(yscrollcommand=form_scroll.set)
        outer = ttk.Frame(form_canvas, padding=10)
        form_item = form_canvas.create_window(0, 0, window=outer, anchor="nw")
        def resize_form(_event=None):
            form_canvas.itemconfigure(form_item, width=form_canvas.winfo_width(),
                                      height=max(outer.winfo_reqheight(), form_canvas.winfo_height()))
            form_canvas.configure(scrollregion=form_canvas.bbox("all"))
        form_canvas.bind("<Configure>", resize_form)
        outer.bind("<Configure>", resize_form)
        sources = ResponsiveBar(outer)
        sources.pack(fill="x", pady=(0, 6))
        ttk.Label(sources, text="Источник данных:").pack(side="left")
        self.source_var = tk.StringVar(value=self._source_mode)
        for label, value in (("API YouGile", "api"), ("Файл снимка (без сети)", "file")):
            ttk.Radiobutton(sources, text=label, value=value, variable=self.source_var, command=self._change_source).pack(side="left")
        ttk.Button(sources, text="Открыть снимок…", command=self._open_snapshot).pack(side="left")
        ttk.Button(sources, text="Сохранить снимок как…", command=self._save_snapshot_as).pack(side="left")

        # 1. Верхняя панель: проект и подключение
        top_box = ttk.LabelFrame(outer, text="Проект YouGile", padding=8, style="Header.TLabelframe")
        top_box.pack(fill="x", pady=(0, 8))
        top = ResponsiveBar(top_box)
        top.pack(fill="x")

        ttk.Label(top, text="Проект:").pack(side="left")
        self.project_var = tk.StringVar()
        self.project_combo = ttk.Combobox(top, textvariable=self.project_var, state="readonly", width=42)
        self.project_combo.pack(side="left", padx=(6, 8))
        self.project_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_project_selected())

        self.refresh_btn = ttk.Button(top, text="Обновить доски", command=self._refresh_projects_async)
        self.refresh_btn.pack(side="left", padx=(0, 8))

        ttk.Button(top, text="Подключение (API)", command=self._open_connection_dialog).pack(side="right")

        # 2. Средний ряд: период слева + доски справа
        mid = ttk.Frame(outer)
        mid.pack(fill="x", pady=(0, 8))
        mid.columnconfigure(1, weight=1)

        # Период
        period_frame = ttk.LabelFrame(mid, text="Период отчёта", padding=8, style="Header.TLabelframe")
        period_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        presets_row1 = ttk.Frame(period_frame)
        presets_row1.pack(fill="x", pady=(0, 4))
        for text, preset in (
            ("Сегодня", "today"),
            ("Вчера", "yesterday"),
            ("Эта неделя", "this_week"),
            ("7 дней", "7d"),
        ):
            ttk.Button(
                presets_row1,
                text=text,
                width=11 if preset == "this_week" else 9,
                command=lambda p=preset: self._apply_preset(p),
            ).pack(side="left", padx=(0, 4))

        presets_row2 = ttk.Frame(period_frame)
        presets_row2.pack(fill="x", pady=(0, 8))
        for text, preset, width in (
            ("Этот месяц", "month", 11),
            ("Прошлый месяц", "prev_month", 15),
            ("30 дней", "30d", 9),
        ):
            ttk.Button(
                presets_row2,
                text=text,
                width=width,
                command=lambda p=preset: self._apply_preset(p),
            ).pack(side="left", padx=(0, 4))

        dates = ttk.Frame(period_frame)
        dates.pack(fill="x")

        self.date_from_var = tk.StringVar()
        self.date_to_var = tk.StringVar()

        ttk.Label(dates, text="С:").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=2)
        ttk.Entry(dates, textvariable=self.date_from_var, width=13).grid(
            row=0, column=1, sticky="w", pady=2
        )
        self.date_from_btn = ttk.Button(
            dates,
            text="Календарь",
            width=11,
            command=lambda: self._open_date_picker("from"),
        )
        self.date_from_btn.grid(row=0, column=2, sticky="w", padx=(6, 0), pady=2)

        ttk.Label(dates, text="По:").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=2)
        ttk.Entry(dates, textvariable=self.date_to_var, width=13).grid(
            row=1, column=1, sticky="w", pady=2
        )
        self.date_to_btn = ttk.Button(
            dates,
            text="Календарь",
            width=11,
            command=lambda: self._open_date_picker("to"),
        )
        self.date_to_btn.grid(row=1, column=2, sticky="w", padx=(6, 0), pady=2)

        self.period_hint_var = tk.StringVar(value="")
        self.period_hint_label = ttk.Label(
            period_frame, textvariable=self.period_hint_var, foreground="#444444"
        )
        self.period_hint_label.pack(anchor="w", pady=(6, 0))

        self.date_from_var.trace_add("write", lambda *_: self._period_changed())
        self.date_to_var.trace_add("write", lambda *_: self._period_changed())

        # Доски проекта (прокручиваемый список чекбоксов)
        boards_frame = ttk.LabelFrame(mid, text="Доски проекта", padding=8, style="Header.TLabelframe")
        boards_frame.grid(row=0, column=1, sticky="nsew")

        b_btns = ttk.Frame(boards_frame)
        b_btns.pack(fill="x", pady=(0, 4))
        ttk.Button(b_btns, text="Рабочие", width=10, command=self._select_working_boards).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(b_btns, text="Все", width=7, command=lambda: self._set_all_boards(True)).pack(
            side="left", padx=(0, 4)
        )
        ttk.Button(b_btns, text="Снять", width=8, command=lambda: self._set_all_boards(False)).pack(
            side="left"
        )

        canvas_wrap = ttk.Frame(boards_frame)
        canvas_wrap.pack(fill="both", expand=True)
        self.boards_canvas = tk.Canvas(canvas_wrap, height=84, highlightthickness=0)
        b_scroll = ttk.Scrollbar(canvas_wrap, orient="vertical", command=self.boards_canvas.yview)
        self.boards_inner = ttk.Frame(self.boards_canvas)
        self.boards_inner.bind(
            "<Configure>",
            lambda _e: self.boards_canvas.configure(scrollregion=self.boards_canvas.bbox("all")),
        )
        self.boards_canvas.create_window((0, 0), window=self.boards_inner, anchor="nw")
        self.boards_canvas.configure(yscrollcommand=b_scroll.set)
        self.boards_canvas.pack(side="left", fill="both", expand=True)
        b_scroll.pack(side="right", fill="y")

        # 2.5. Фильтр задач (стикер, например Спринт, и поиск по коду/названию)
        filter_frame = ttk.LabelFrame(
            outer, text="Фильтр задач", padding=8, style="Header.TLabelframe"
        )
        filter_frame.pack(fill="x", pady=(0, 8))

        f_row1 = ResponsiveBar(filter_frame)
        f_row1.pack(fill="x", pady=(0, 4))

        ttk.Label(f_row1, text="Стикер:").pack(side="left")
        self.sticker_var = tk.StringVar()
        self.sticker_combo = ttk.Combobox(
            f_row1, textvariable=self.sticker_var, state="readonly", width=28
        )
        self.sticker_combo.pack(side="left", padx=(6, 10))
        self.sticker_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_sticker_selected())

        ttk.Label(f_row1, text="Значение:").pack(side="left")
        self.sticker_state_var = tk.StringVar()
        self.sticker_state_combo = ttk.Combobox(
            f_row1, textvariable=self.sticker_state_var, state="readonly", width=34
        )
        self.sticker_state_combo.pack(side="left", padx=(6, 8))
        self.sticker_state_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._on_sticker_state_selected()
        )

        self.apply_sprint_dates_btn = ttk.Button(
            f_row1,
            text="Даты спринта",
            command=self._apply_selected_sprint_dates,
            state="disabled",
        )
        self.apply_sprint_dates_btn.pack(side="left", padx=(0, 6))

        ttk.Button(f_row1, text="Сбросить", command=self._reset_task_filter).pack(side="right")

        f_row2 = ResponsiveBar(filter_frame)
        f_row2.pack(fill="x")

        ttk.Label(f_row2, text="Название:").pack(side="left")
        self.filter_text_var = tk.StringVar(value=self.cfg.filter_title_query or self.cfg.filter_text_query)
        self.title_match_var = tk.StringVar(value="Точное совпадение" if self.cfg.filter_title_match == "exact" else "Содержит")
        ttk.Combobox(f_row2, textvariable=self.title_match_var, values=("Содержит", "Точное совпадение"),
                     state="readonly", width=19).pack(side="left", padx=6)
        title_entry = ttk.Entry(f_row2, textvariable=self.filter_text_var, width=32)
        title_entry.pack(side="left", padx=(0, 16))
        title_entry.bind("<FocusOut>", lambda _e: self._save_current_config())

        self.selected_assigned_ids = list(self.cfg.filter_assigned_ids)
        f_row3 = ResponsiveBar(filter_frame)
        f_row3.pack(fill="x", pady=(6, 0))
        ttk.Label(f_row3, text="Исполнители:").pack(side="left")
        self.assignee_button = ttk.Button(f_row3, command=self._open_assignees)
        self.assignee_button.pack(side="left", padx=6)
        self._update_assignee_label()
        self.refresh_users_btn = ttk.Button(f_row3, text="Обновить список", command=self._refresh_users_async)
        self.refresh_users_btn.pack(side="left")

        self.show_all_stickers_var = tk.BooleanVar(value=self.cfg.show_all_company_stickers)
        ttk.Checkbutton(
            f_row2,
            text="Все стикеры компании",
            variable=self.show_all_stickers_var,
            command=self._on_show_all_stickers_toggled,
        ).pack(side="left")

        # 3. Параметры и запуск отчёта
        ctrl = ttk.LabelFrame(
            outer, text="Выгрузка в CSV для Excel (UTF-8 BOM, разделитель ';')", padding=8, style="Header.TLabelframe"
        )
        ctrl.pack(fill="x", pady=(0, 8))

        dir_row = ttk.Frame(ctrl)
        dir_row.pack(fill="x", pady=(0, 6))
        ttk.Label(dir_row, text="Папка отчётов:").pack(side="left")
        self.reports_dir_var = tk.StringVar(value=self.cfg.reports_dir)
        ttk.Entry(dir_row, textvariable=self.reports_dir_var).pack(
            side="left", fill="x", expand=True, padx=(6, 6)
        )
        ttk.Button(dir_row, text="Обзор...", command=self._choose_reports_dir).pack(side="left")

        opt_row = ResponsiveBar(ctrl)
        opt_row.pack(fill="x", pady=(0, 6))
        self.mode_var = tk.StringVar(value="sync")
        ttk.Radiobutton(
            opt_row, text="Обновить с YouGile", value="sync", variable=self.mode_var
        ).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(
            opt_row, text="Только из кэша (мгновенно)", value="cache", variable=self.mode_var
        ).pack(side="left", padx=(0, 16))

        self.include_subtasks_var = tk.BooleanVar(value=self.cfg.include_subtasks)
        ttk.Checkbutton(
            opt_row, text="Подзадачи", variable=self.include_subtasks_var
        ).pack(side="left", padx=(0, 12))

        self.scan_active_var = tk.BooleanVar(value=self.cfg.scan_active_columns)
        ttk.Checkbutton(
            opt_row, text="Проверять активные колонки", variable=self.scan_active_var
        ).pack(side="left")

        self.cancel_btn = ttk.Button(
            opt_row, text="Отменить", command=self._cancel_run, state="disabled"
        )
        self.cancel_btn.pack(side="right", padx=(6, 0))
        self.run_btn = ttk.Button(
            opt_row,
            text="Сформировать отчёт (CSV)",
            style="Accent.TButton",
            command=self._start_report_async,
        )
        self.run_btn.pack(side="right")
        self.activity_btn = ttk.Button(ctrl, text="Диаграмма фактической активности", command=lambda: self._start_report_async(activity=True))
        self.activity_btn.pack(anchor="e", pady=(0, 6))
        ttk.Label(ctrl, text="Для диаграммы выбранные исполнители означают авторов записей часов.").pack(anchor="w")

        prog_row = ttk.Frame(ctrl)
        prog_row.pack(fill="x")
        self.progress = ttk.Progressbar(prog_row, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(0, 3))
        self.status_var = tk.StringVar(value="Готов к работе.")
        ttk.Label(prog_row, textvariable=self.status_var, foreground="#333333").pack(anchor="w")

        # 4. Вкладки результатов
        notebook = ttk.Notebook(outer)
        notebook.pack(fill="both", expand=True, pady=(0, 8))

        # Вкладка: Сводка по сотрудникам
        tab_summary = ttk.Frame(notebook, padding=4)
        notebook.add(tab_summary, text="Сводка по сотрудникам")
        sum_cols = ("user", "hours", "tasks", "moves", "total")
        self.summary_tree = ttk.Treeview(tab_summary, columns=sum_cols, show="headings")
        sum_headers = {
            "user": ("Сотрудник", 320, "w"),
            "hours": ("Часов за период", 140, "e"),
            "tasks": ("Задач с часами", 130, "center"),
            "moves": ("Переводов статусов", 150, "center"),
            "total": ("Всего событий", 130, "center"),
        }
        for col, (text, width, anchor) in sum_headers.items():
            self.summary_tree.heading(
                col, text=text, command=lambda c=col: self._sort_treeview(self.summary_tree, c, False)
            )
            self.summary_tree.column(col, width=width, anchor=anchor)
        s_scroll = ttk.Scrollbar(tab_summary, orient="vertical", command=self.summary_tree.yview)
        self.summary_tree.configure(yscrollcommand=s_scroll.set)
        self.summary_tree.pack(side="left", fill="both", expand=True)
        s_scroll.pack(side="right", fill="y")

        # Вкладка: Журнал событий
        tab_events = ttk.Frame(notebook, padding=4)
        notebook.add(tab_events, text="Журнал событий")
        ev_cols = ("dt", "user", "type", "board", "code", "title", "change", "hours")
        self.events_tree = ttk.Treeview(tab_events, columns=ev_cols, show="headings")
        ev_headers = {
            "dt": ("Дата и время", 130, "center"),
            "user": ("Сотрудник", 180, "w"),
            "type": ("Тип", 115, "center"),
            "board": ("Доска", 140, "w"),
            "code": ("Код", 80, "center"),
            "title": ("Задача", 250, "w"),
            "change": ("Было → Стало", 180, "w"),
            "hours": ("Часы", 65, "e"),
        }
        for col, (text, width, anchor) in ev_headers.items():
            self.events_tree.heading(col, text=text)
            self.events_tree.column(col, width=width, anchor=anchor)
        e_scroll = ttk.Scrollbar(tab_events, orient="vertical", command=self.events_tree.yview)
        self.events_tree.configure(yscrollcommand=e_scroll.set)
        self.events_tree.pack(side="left", fill="both", expand=True)
        e_scroll.pack(side="right", fill="y")

        # Вкладка: Лог
        tab_log = ttk.Frame(notebook, padding=4)
        notebook.add(tab_log, text="Лог")
        self.log_text = tk.Text(tab_log, state="disabled", wrap="word", font=("Consolas", 9))
        l_scroll = ttk.Scrollbar(tab_log, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=l_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        l_scroll.pack(side="right", fill="y")

        # 5. Нижняя панель быстрого открытия файлов
        bottom = ttk.Frame(outer)
        bottom.pack(fill="x")
        self.open_summary_btn = ttk.Button(
            bottom, text="Открыть сводку (CSV)", command=self._open_summary_csv, state="disabled"
        )
        self.open_summary_btn.pack(side="left", padx=(0, 6))
        self.open_events_btn = ttk.Button(
            bottom, text="Открыть журнал (CSV)", command=self._open_events_csv, state="disabled"
        )
        self.open_events_btn.pack(side="left", padx=(0, 6))
        ttk.Button(bottom, text="Открыть папку отчётов", command=self._open_reports_dir).pack(side="left")

        self.totals_label_var = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.totals_label_var, font=("Segoe UI", 9, "bold")).pack(
            side="right"
        )

    def _append_log(self, text: str) -> None:
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{ts}] {text}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _load_cached_meta(self) -> None:
        self.projects = self.storage.get_projects()
        if not self.projects and self.cfg.project_id:
            self.projects = [Project(id=self.cfg.project_id, title=self.cfg.project_title)]
        self._render_projects()
        self.boards = self.storage.get_boards(self._current_project_id())
        self._render_boards()
        self.all_stickers = self.storage.get_stickers()
        self._render_stickers(
            preferred_sticker_id=self.cfg.filter_sticker_id,
            preferred_mode=self.cfg.filter_sticker_mode,
            preferred_state_ids=self.cfg.filter_sticker_state_ids,
        )

    def _render_projects(self) -> None:
        titles = [f"{p.title}" for p in self.projects]
        self.project_combo.configure(values=titles)
        selected_idx = 0
        for idx, p in enumerate(self.projects):
            if p.id == self.cfg.project_id:
                selected_idx = idx
                break
        if titles:
            self.project_combo.current(selected_idx)

    def _current_project_id(self) -> str:
        idx = self.project_combo.current()
        if 0 <= idx < len(self.projects):
            return self.projects[idx].id
        return self.cfg.project_id

    def _current_project_title(self) -> str:
        idx = self.project_combo.current()
        if 0 <= idx < len(self.projects):
            return self.projects[idx].title
        return self.cfg.project_title

    def _render_boards(self) -> None:
        for widget in self.boards_inner.winfo_children():
            widget.destroy()
        self.board_vars.clear()

        saved_ids = set(self.cfg.selected_board_ids)
        use_saved = bool(saved_ids and any(b.id in saved_ids for b in self.boards))

        for idx, board in enumerate(self.boards):
            default_checked = (
                (board.id in saved_ids) if use_saved else is_default_working_board(board.title)
            )
            var = tk.BooleanVar(value=default_checked)
            self.board_vars[board.id] = var
            row = idx // 2
            col = idx % 2
            ttk.Checkbutton(self.boards_inner, text=board.title, variable=var).grid(
                row=row, column=col, sticky="w", padx=(2, 16), pady=1
            )

    def _select_working_boards(self) -> None:
        for board in self.boards:
            if board.id in self.board_vars:
                self.board_vars[board.id].set(is_default_working_board(board.title))

    def _set_all_boards(self, value: bool) -> None:
        for var in self.board_vars.values():
            var.set(value)

    def _selected_sticker(self) -> Sticker | None:
        idx = self.sticker_combo.current()
        if idx <= 0:
            return None
        real_idx = idx - 1
        if 0 <= real_idx < len(self.visible_stickers):
            return self.visible_stickers[real_idx]
        return None

    def _render_stickers(
        self,
        *,
        preferred_sticker_id: str = "",
        preferred_mode: str = "any",
        preferred_state_ids: list[str] | tuple[str, ...] = (),
    ) -> None:
        self.visible_stickers = select_stickers_for_project(
            self.all_stickers,
            self.boards,
            show_all=bool(self.show_all_stickers_var.get()),
            keep_sticker_id=preferred_sticker_id,
        )
        labels = ["Все задачи (без фильтра)"]
        for st in self.visible_stickers:
            tag = " [спринт]" if st.kind == "sprint" else ""
            labels.append(f"{st.name}{tag}")
        self.sticker_combo.configure(values=labels)

        selected_idx = 0
        if preferred_sticker_id:
            for idx, st in enumerate(self.visible_stickers, start=1):
                if st.id == preferred_sticker_id:
                    selected_idx = idx
                    break
        self.sticker_combo.current(selected_idx)
        self._render_sticker_states(
            preferred_mode=preferred_mode,
            preferred_state_ids=preferred_state_ids,
        )

    def _render_sticker_states(
        self,
        *,
        preferred_mode: str = "any",
        preferred_state_ids: list[str] | tuple[str, ...] = (),
    ) -> None:
        sticker = self._selected_sticker()
        self._state_options = []
        if sticker is None:
            self.sticker_state_combo.configure(values=["—"], state="disabled")
            self.sticker_state_combo.current(0)
            self.apply_sprint_dates_btn.configure(state="disabled")
            return

        self._state_options.append(("Любое значение (есть стикер)", "any", "", None))
        self._state_options.append(("Без этого стикера", "missing", "", None))

        sorted_states = sort_sticker_states(sticker)
        base_labels = [format_sticker_state_label(s) for s in sorted_states]
        label_counts: dict[str, int] = {}
        for lbl in base_labels:
            label_counts[lbl] = label_counts.get(lbl, 0) + 1

        for st, base in zip(sorted_states, base_labels):
            lbl = f"{base} [#{st.id[:4]}]" if label_counts.get(base, 0) > 1 else base
            self._state_options.append((lbl, "states", st.id, st))

        self.sticker_state_combo.configure(
            values=[opt[0] for opt in self._state_options],
            state="readonly",
        )

        selected_idx = 0
        if preferred_mode == "missing":
            selected_idx = 1
        elif preferred_state_ids:
            target = preferred_state_ids[0]
            for idx, opt in enumerate(self._state_options):
                if opt[1] == "states" and opt[2] == target:
                    selected_idx = idx
                    break
        self.sticker_state_combo.current(selected_idx)
        self._on_sticker_state_selected()

    def _on_sticker_selected(self) -> None:
        self._render_sticker_states(preferred_mode="any", preferred_state_ids=())

    def _on_sticker_state_selected(self) -> None:
        idx = self.sticker_state_combo.current()
        if 0 <= idx < len(self._state_options):
            st_obj = self._state_options[idx][3]
            if st_obj is not None and st_obj.begin_ts > 0 and st_obj.end_ts > 0:
                self.apply_sprint_dates_btn.configure(state="normal")
                return
        self.apply_sprint_dates_btn.configure(state="disabled")

    def _on_show_all_stickers_toggled(self) -> None:
        curr_filter = self._build_task_filter()
        self._render_stickers(
            preferred_sticker_id=curr_filter.sticker_id,
            preferred_mode=curr_filter.sticker_mode,
            preferred_state_ids=curr_filter.sticker_state_ids,
        )

    def _apply_selected_sprint_dates(self) -> None:
        idx = self.sticker_state_combo.current()
        if not (0 <= idx < len(self._state_options)):
            return
        st_obj = self._state_options[idx][3]
        if st_obj is None or st_obj.begin_ts <= 0 or st_obj.end_ts <= 0:
            return
        d1 = dt.datetime.fromtimestamp(st_obj.begin_ts / 1000.0).astimezone().date()
        d2 = dt.datetime.fromtimestamp(st_obj.end_ts / 1000.0).astimezone().date()
        if d1 > d2:
            d1, d2 = d2, d1
        self.date_from_var.set(format_user_date(d1))
        self.date_to_var.set(format_user_date(d2))

    def _reset_task_filter(self) -> None:
        self.filter_text_var.set("")
        self.title_match_var.set("Содержит")
        self.selected_assigned_ids = []
        self._update_assignee_label()
        self.sticker_combo.current(0)
        self._render_sticker_states()
        self._save_current_config()

    def _update_assignee_label(self) -> None:
        users = self.storage.get_users_map()
        names = [users[uid].real_name if uid in users else uid[:8] for uid in self.selected_assigned_ids]
        label = "Все исполнители" if not names else (names[0] if len(names) == 1 else f"Выбрано: {len(names)}")
        self.assignee_button.configure(text=label + " ▾")

    def _open_assignees(self) -> None:
        def apply(ids):
            self.selected_assigned_ids = ids
            self._update_assignee_label()
            self._save_current_config()
        AssigneeDropdown(self.root, self.assignee_button, self.storage.get_users_map(),
                         self.selected_assigned_ids, apply)

    def _refresh_users_async(self) -> None:
        if self._source_mode == "file":
            return
        key, url, _ = load_api_credentials()
        if not key:
            messagebox.showinfo("Исполнители", "Сначала настройте подключение к YouGile.")
            return
        self.refresh_users_btn.configure(state="disabled")
        project_id = self._current_project_id()
        def worker():
            try:
                users = YouGileConnector(key, url).list_users(project_id)
                self.storage.upsert_users(users)
                self.msg_queue.put(("users_loaded", len(users)))
            except Exception as exc:
                self.msg_queue.put(("users_error", str(exc)))
        self._start_metadata_worker(worker)

    def _build_task_filter(self) -> TaskFilter:
        sticker = self._selected_sticker()
        title_options = dict(title_query=self.filter_text_var.get().strip(),
                             title_match="exact" if self.title_match_var.get() == "Точное совпадение" else "contains",
                             assigned_ids=tuple(self.selected_assigned_ids))
        if sticker is None:
            return TaskFilter(**title_options)
        idx = self.sticker_state_combo.current()
        mode = "any"
        state_ids: tuple[str, ...] = ()
        if 0 <= idx < len(self._state_options):
            _, opt_mode, opt_id, _ = self._state_options[idx]
            mode = opt_mode
            if opt_mode == "states" and opt_id:
                state_ids = (opt_id,)
        return TaskFilter(
            sticker_id=sticker.id,
            sticker_mode=mode,
            sticker_state_ids=state_ids,
            **title_options,
        )

    def _describe_filter_and_suffix(self, task_filter: TaskFilter) -> tuple[str, str]:
        if not task_filter.is_active:
            return "", ""
        parts: list[str] = []
        suffix_parts: list[str] = []
        sticker = self._selected_sticker()
        if task_filter.sticker_id and sticker is not None:
            if task_filter.sticker_mode == "missing":
                parts.append(f"без стикера «{sticker.name}»")
                suffix_parts.append(f"no_{sticker.name}")
            elif task_filter.sticker_state_ids:
                sid = task_filter.sticker_state_ids[0]
                st_name = sid[:8]
                for st in sticker.states:
                    if st.id == sid:
                        st_name = st.name
                        break
                parts.append(f"{sticker.name} = {st_name}")
                suffix_parts.append(st_name)
            else:
                parts.append(f"есть стикер «{sticker.name}»")
                suffix_parts.append(sticker.name)
        if task_filter.text_query:
            parts.append(f"поиск «{task_filter.text_query}»")
            suffix_parts.append(task_filter.text_query)
        if task_filter.title_query:
            mode = "равно" if task_filter.title_match == "exact" else "содержит"
            parts.append(f"название {mode} «{task_filter.title_query}»")
            suffix_parts.append(task_filter.title_query)
        if task_filter.assigned_ids:
            users = self.storage.get_users_map()
            names = [users[uid].real_name if uid in users else uid[:8] for uid in task_filter.assigned_ids]
            parts.append("исполнители: " + ", ".join(names))
            suffix_parts.extend(names)
        return ", ".join(parts), "_".join(suffix_parts)

    def _apply_preset(self, preset: str) -> None:
        d1, d2 = compute_period_preset(preset)
        self.date_from_var.set(format_user_date(d1))
        self.date_to_var.set(format_user_date(d2))

    def _restore_period(self) -> None:
        try:
            start = parse_user_date(self.cfg.period_from)
            end = parse_user_date(self.cfg.period_to)
            if start > end:
                raise ValueError()
        except ValueError:
            self._apply_preset("today")
            return
        self.date_from_var.set(format_user_date(start))
        self.date_to_var.set(format_user_date(end))

    def _capture_period(self) -> bool:
        try:
            start = parse_user_date(self.date_from_var.get())
            end = parse_user_date(self.date_to_var.get())
            if start > end:
                return False
        except ValueError:
            return False
        self.cfg.period_from = start.isoformat()
        self.cfg.period_to = end.isoformat()
        return True

    def _period_changed(self) -> None:
        self._update_period_hint()
        if self._restoring_period:
            return
        if self._period_save_job:
            self.root.after_cancel(self._period_save_job)
        self._period_save_job = self.root.after(500, self._persist_period)

    def _persist_period(self) -> None:
        if self._period_save_job:
            self.root.after_cancel(self._period_save_job)
        self._period_save_job = None
        if self._capture_period():
            save_app_config(self.cfg)

    def _activity_period_changed(self, start, end) -> None:
        self.date_from_var.set(format_user_date(start))
        self.date_to_var.set(format_user_date(end))
        self._persist_period()

    def _open_date_picker(self, which: str) -> None:
        target_var = self.date_from_var if which == "from" else self.date_to_var
        anchor = self.date_from_btn if which == "from" else self.date_to_btn
        try:
            initial = parse_user_date(target_var.get())
        except ValueError:
            initial = dt.date.today()

        def on_select(chosen: dt.date) -> None:
            if which == "from":
                self.date_from_var.set(format_user_date(chosen))
                try:
                    current_to = parse_user_date(self.date_to_var.get())
                except ValueError:
                    current_to = None
                if current_to is not None and chosen > current_to:
                    self.date_to_var.set(format_user_date(chosen))
            else:
                self.date_to_var.set(format_user_date(chosen))
                try:
                    current_from = parse_user_date(self.date_from_var.get())
                except ValueError:
                    current_from = None
                if current_from is not None and chosen < current_from:
                    self.date_from_var.set(format_user_date(chosen))

        DatePickerDialog(self.root, initial, on_select, anchor_widget=anchor)

    def _update_period_hint(self) -> None:
        try:
            d1 = parse_user_date(self.date_from_var.get())
            d2 = parse_user_date(self.date_to_var.get())
        except ValueError:
            self.period_hint_var.set("Формат дат: ДД.ММ.ГГГГ или ГГГГ-ММ-ДД")
            self.period_hint_label.configure(foreground="#b00020")
            return

        if d1 > d2:
            self.period_hint_var.set("Начальная дата позже конечной")
            self.period_hint_label.configure(foreground="#b00020")
            return

        days = (d2 - d1).days + 1
        if d1 == d2:
            self.period_hint_var.set(f"Период: {format_user_date(d1)} (1 дн.)")
        else:
            self.period_hint_var.set(
                f"Период: {format_user_date(d1)} — {format_user_date(d2)} ({days} дн.)"
            )
        self.period_hint_label.configure(foreground="#444444")

    def _choose_reports_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.reports_dir_var.get() or str(Path.cwd()))
        if chosen:
            self.reports_dir_var.set(chosen)

    def _open_connection_dialog(self) -> None:
        if self._source_mode == "file":
            messagebox.showinfo("Файловый режим", "Для подключения переключитесь в режим API.")
            return
        ConnectionDialog(self.root, on_saved=self._refresh_projects_async)

    def _on_project_selected(self) -> None:
        pid = self._current_project_id()
        self.cfg.project_id = pid
        self.cfg.project_title = self._current_project_title()
        self.cfg.selected_board_ids = []
        self.boards = self.storage.get_boards(pid)
        self._render_boards()
        api_key, _, _ = load_api_credentials()
        if api_key:
            self._refresh_boards_async(pid)

    def _refresh_projects_async(self) -> None:
        if self._source_mode == "file":
            return
        api_key, base_url, _ = load_api_credentials()
        if not api_key:
            messagebox.showinfo("Подключение", "Сначала настройте API-ключ в «Подключение (API)».")
            return
        target_pid = self._current_project_id()
        self.refresh_btn.configure(state="disabled")
        self.status_var.set("Загружаю проекты и доски из YouGile...")

        def worker() -> None:
            try:
                conn = YouGileConnector(api_key, base_url)
                projects = conn.list_projects()
                pid = target_pid
                if not any(p.id == pid for p in projects) and projects:
                    pid = projects[0].id
                boards = conn.list_boards(pid) if pid else []
                stickers = conn.list_stickers()
                self.storage.upsert_users(conn.list_users(pid))
                self.storage.upsert_projects(projects)
                self.storage.upsert_boards(boards)
                if stickers:
                    self.storage.upsert_stickers(stickers)
                self.msg_queue.put(("meta_loaded", (projects, boards, pid, stickers)))
            except Exception as exc:  # noqa: BLE001
                self.msg_queue.put(("meta_error", str(exc)))

        self._start_metadata_worker(worker)

    def _refresh_boards_async(self, project_id: str) -> None:
        if self._source_mode == "file":
            return
        api_key, base_url, _ = load_api_credentials()
        if not api_key:
            return
        self.refresh_btn.configure(state="disabled")

        def worker() -> None:
            try:
                conn = YouGileConnector(api_key, base_url)
                boards = conn.list_boards(project_id)
                self.storage.upsert_boards(boards)
                self.msg_queue.put(("boards_loaded", (project_id, boards)))
            except Exception as exc:  # noqa: BLE001
                self.msg_queue.put(("meta_error", str(exc)))

        self._start_metadata_worker(worker)

    def _start_metadata_worker(self, worker):
        thread = threading.Thread(target=worker, daemon=True)
        self._background_threads.append(thread)
        thread.start()

    def _busy(self):
        return (self.worker_thread and self.worker_thread.is_alive()) or any(t.is_alive() for t in self._background_threads)

    def _apply_source_controls(self):
        state = "disabled" if self._source_mode == "file" else "normal"
        self.refresh_btn.configure(state=state)
        self.refresh_users_btn.configure(state=state)
        if self._source_mode == "file":
            self.mode_var.set("cache")

    def _change_source(self):
        if self._busy():
            self.source_var.set(self._source_mode)
            messagebox.showinfo("Загрузка", "Дождитесь окончания загрузки или отмените её перед сменой режима.")
            return False
        new_mode = self.source_var.get()
        if new_mode != self._source_mode:
            self._source_mode = new_mode
            if new_mode == "file":
                if self.file_storage is None:
                    self.file_storage = CacheStorage(Path(":memory:"))
                self.storage = self.file_storage
            else:
                self.storage = self.api_storage
            self.cfg.selected_board_ids = []
            self._load_cached_meta()
            self._update_assignee_label()
            self.cfg.source_mode = new_mode
            save_app_config(self.cfg)
        self._apply_source_controls()
        self.status_var.set("Файловый режим: откройте снимок. Запросы к YouGile отключены." if new_mode == "file" else "Режим API. Обновление выполняется по команде пользователя.")
        return True

    def _open_snapshot(self):
        if self._busy():
            messagebox.showinfo("Загрузка", "Сначала дождитесь окончания текущей загрузки.")
            return
        path = filedialog.askopenfilename(filetypes=[("Снимок TaskReporter", "*.ygsnapshot"), ("Все файлы", "*.*")])
        if not path:
            return
        try:
            storage, project, start, end, partial = read_snapshot(path)
        except ValueError as exc:
            messagebox.showerror("Ошибка снимка", str(exc))
            return
        if self.file_storage:
            self.file_storage.close()
        self.file_storage = storage
        self.loaded_snapshot = Path(path)
        self._source_mode = "file"
        self.source_var.set("file")
        self.storage = storage
        self.cfg.project_id, self.cfg.project_title = project.id, project.title
        self.cfg.selected_board_ids = []
        self.cfg.source_mode = "file"
        self._load_cached_meta()
        self._update_assignee_label()
        self.date_from_var.set(format_user_date(start))
        self.date_to_var.set(format_user_date(end))
        self._save_current_config()
        self._apply_source_controls()
        self.status_var.set(f"Снимок открыт: {Path(path).name}. Без сети. История ограничена сохранёнными данными." + (" Загрузка была прервана." if partial else ""))

    def _save_snapshot_as(self):
        source = self.loaded_snapshot if self._source_mode == "file" else self.last_snapshot_path
        if not source or not source.is_file():
            messagebox.showinfo("Снимок", "Сначала загрузите данные отчёта или диаграммы в режиме API либо откройте готовый снимок.")
            return
        target = filedialog.asksaveasfilename(defaultextension=".ygsnapshot", filetypes=[("Снимок TaskReporter", "*.ygsnapshot")])
        if target and Path(target).resolve() != source.resolve():
            try:
                shutil.copyfile(source, target)
                self.status_var.set("Снимок сохранён. Файл содержит задачи, сотрудников и события.")
            except OSError as exc:
                messagebox.showerror("Сохранение снимка", str(exc))

    def _save_current_config(self) -> None:
        self._capture_period()
        self.cfg.project_id = self._current_project_id()
        self.cfg.project_title = self._current_project_title()
        self.cfg.selected_board_ids = [bid for bid, var in self.board_vars.items() if var.get()]
        self.cfg.reports_dir = self.reports_dir_var.get().strip() or self.cfg.reports_dir
        self.cfg.include_subtasks = bool(self.include_subtasks_var.get())
        self.cfg.scan_active_columns = bool(self.scan_active_var.get())
        task_filter = self._build_task_filter()
        self.cfg.filter_sticker_id = task_filter.sticker_id
        self.cfg.filter_sticker_mode = task_filter.sticker_mode
        self.cfg.filter_sticker_state_ids = list(task_filter.sticker_state_ids)
        self.cfg.filter_text_query = task_filter.text_query
        self.cfg.filter_title_query = task_filter.title_query
        self.cfg.filter_title_match = task_filter.title_match
        self.cfg.filter_assigned_ids = list(task_filter.assigned_ids)
        self.cfg.show_all_company_stickers = bool(self.show_all_stickers_var.get())
        save_app_config(self.cfg)

    def _start_report_async(self, *, activity: bool = False) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            return

        try:
            date_from = parse_user_date(self.date_from_var.get())
            date_to = parse_user_date(self.date_to_var.get())
        except ValueError:
            messagebox.showwarning(
                "Период", "Укажите корректные даты в формате ДД.ММ.ГГГГ или ГГГГ-ММ-ДД."
            )
            return
        if date_from > date_to:
            messagebox.showwarning("Период", "Начальная дата не может быть позже конечной.")
            return

        selected_boards = [bid for bid, var in self.board_vars.items() if var.get()]
        if self.boards and not selected_boards:
            messagebox.showwarning("Доски", "Отметьте хотя бы одну доску для отчёта.")
            return

        if self._source_mode == "file" and not self.loaded_snapshot:
            messagebox.showinfo("Файловый режим", "Откройте файл снимка перед построением отчёта или диаграммы.")
            return
        cache_only = self._source_mode == "file" or self.mode_var.get() == "cache"
        api_key, base_url, _ = load_api_credentials() if not cache_only else ("", DEFAULT_BASE_URL, "")
        if not cache_only and not api_key:
            messagebox.showwarning(
                "Подключение",
                "Не задан API-ключ YouGile. Нажмите «Подключение (API)» или выберите «Только из кэша».",
            )
            return

        self._save_current_config()
        project_id = self.cfg.project_id
        snapshot_project = Project(project_id, self.cfg.project_title)
        source_mode = self._source_mode
        out_dir = Path(self.cfg.reports_dir)
        include_subtasks = self.cfg.include_subtasks
        scan_active = self.cfg.scan_active_columns
        delimiter = self.cfg.csv_delimiter
        decimal_sep = self.cfg.decimal_separator
        lookback = self.cfg.terminal_lookback_days
        task_filter = self._build_task_filter()
        author_ids = task_filter.assigned_ids if activity else ()
        if activity:
            # Текущий исполнитель карточки не ограничивает исторического автора записи.
            task_filter = replace(task_filter, assigned_ids=())
        filter_desc, filter_suffix = self._describe_filter_and_suffix(task_filter)

        self.cancel_event.clear()
        self.run_btn.configure(state="disabled")
        self.activity_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.refresh_btn.configure(state="disabled")
        self.progress.configure(value=0)
        filter_log = f", фильтр: {filter_desc}" if filter_desc else ""
        self._append_log(
            f"Старт отчёта: {self.cfg.project_title}, {date_from} — {date_to}, "
            f"досок: {len(selected_boards)}{filter_log}, режим: {'кэш' if cache_only else 'YouGile API'}."
        )

        def worker() -> None:
            try:
                connector = (
                    None
                    if cache_only
                    else YouGileConnector(
                        api_key,
                        base_url,
                        status_callback=lambda m: self.msg_queue.put(("api_status", m)),
                    )
                )
                result = sync_and_collect(
                    connector,
                    self.storage,
                    project_id,
                    selected_boards or None,
                    date_from,
                    date_to,
                    cache_only=cache_only,
                    scan_active_columns=scan_active,
                    include_subtasks=include_subtasks,
                    terminal_lookback_days=lookback,
                    task_filter=task_filter,
                    progress_cb=lambda p: self.msg_queue.put(("progress", p)),
                    cancel_event=self.cancel_event,
                    force_history=activity,
                )
                if source_mode == "api":
                    write_snapshot(self.temp_snapshot, result, snapshot_project, date_from, date_to)
                    self.last_snapshot_path = self.temp_snapshot
                if activity:
                    self.msg_queue.put(("activity_done", (result, date_from, date_to, author_ids)))
                    return
                files = write_csv_reports(
                    result.events,
                    result.snapshots_by_task,
                    result.users_by_id,
                    out_dir,
                    date_from,
                    date_to,
                    delimiter=delimiter,
                    decimal_separator=decimal_sep,
                    stickers_by_id=result.stickers_by_id,
                    file_suffix=filter_suffix,
                )
                self.msg_queue.put(("report_done", (result, files, task_filter)))
            except Exception as exc:  # noqa: BLE001
                self.msg_queue.put(("report_error", str(exc)))

        self.worker_thread = threading.Thread(target=worker, daemon=True)
        self.worker_thread.start()

    def _cancel_run(self) -> None:
        self.cancel_event.set()
        self.status_var.set("Остановка операции (сохраняю уже загруженные данные)...")
        self.cancel_btn.configure(state="disabled")

    def _populate_results(self, result: SyncResult) -> None:
        decimal_sep = self.cfg.decimal_separator
        for item in self.summary_tree.get_children():
            self.summary_tree.delete(item)
        for item in self.events_tree.get_children():
            self.events_tree.delete(item)

        totals = build_user_totals(result.events)
        grand_hours = 0.0
        grand_moves = 0
        for row in totals:
            grand_hours += row.total_hours
            grand_moves += row.status_changes
            self.summary_tree.insert(
                "",
                "end",
                values=(
                    row.user_name,
                    format_number(row.total_hours, decimal_sep),
                    row.tasks_with_hours,
                    row.status_changes,
                    row.total_events,
                ),
            )

        for ev in sorted(result.events, key=lambda e: (e.timestamp_ms, e.user_name.lower())):
            local_dt = dt.datetime.fromtimestamp(ev.timestamp_ms / 1000.0).astimezone()
            if ev.event_type == "Факт часов":
                change = f"{format_number(float(ev.old_value), decimal_sep)} → {format_number(float(ev.new_value), decimal_sep)}"
                hours_txt = format_number(ev.hours_delta, decimal_sep)
            else:
                change = f"{ev.old_value} → {ev.new_value}"
                hours_txt = ""
            self.events_tree.insert(
                "",
                "end",
                values=(
                    local_dt.strftime("%d.%m.%Y %H:%M"),
                    ev.user_name,
                    ev.event_type,
                    ev.board_title,
                    ev.task_code,
                    ev.task_title,
                    change,
                    hours_txt,
                ),
            )

        self.totals_label_var.set(
            f"Итого: {format_number(grand_hours, decimal_sep)} ч | "
            f"переводов статусов: {grand_moves} | событий: {len(result.events)}"
        )

    def _sort_treeview(self, tree: ttk.Treeview, col: str, reverse: bool) -> None:
        rows = [(tree.set(k, col), k) for k in tree.get_children("")]

        def sort_key(pair: tuple[str, str]):
            val = pair[0].replace(",", ".").strip()
            try:
                return (0, float(val))
            except ValueError:
                return (1, pair[0].lower())

        rows.sort(key=sort_key, reverse=reverse)
        for index, (_, k) in enumerate(rows):
            tree.move(k, "", index)
        tree.heading(col, command=lambda: self._sort_treeview(tree, col, not reverse))

    def _poll_queue(self) -> None:
        while True:
            try:
                kind, payload = self.msg_queue.get_nowait()
            except queue.Empty:
                break

            if self._source_mode == "file" and kind in ("meta_loaded", "boards_loaded", "meta_error", "users_loaded", "users_error"):
                continue

            if kind in ("users_loaded", "users_error"):
                self.refresh_users_btn.configure(state="normal")
                self._update_assignee_label()
                self._append_log(f"Загружено исполнителей: {payload}" if kind == "users_loaded" else f"Ошибка загрузки исполнителей: {payload}")

            elif kind == "meta_loaded":
                self._update_assignee_label()
                projects, boards, pid, stickers = payload
                curr_filter = self._build_task_filter()
                self.projects = projects
                self.cfg.project_id = pid
                self._render_projects()
                self.boards = boards
                self._render_boards()
                if stickers:
                    self.all_stickers = stickers
                else:
                    self.all_stickers = self.storage.get_stickers()
                self._render_stickers(
                    preferred_sticker_id=curr_filter.sticker_id or self.cfg.filter_sticker_id,
                    preferred_mode=curr_filter.sticker_mode
                    if curr_filter.sticker_id
                    else self.cfg.filter_sticker_mode,
                    preferred_state_ids=list(curr_filter.sticker_state_ids)
                    if curr_filter.sticker_id
                    else self.cfg.filter_sticker_state_ids,
                )
                self.refresh_btn.configure(state="normal")
                self.status_var.set(
                    f"Загружено проектов: {len(projects)}, досок: {len(boards)}, стикеров: {len(self.all_stickers)}."
                )
                self._append_log(
                    f"Метаданные обновлены (проектов: {len(projects)}, досок: {len(boards)}, стикеров: {len(self.all_stickers)})."
                )

            elif kind == "boards_loaded":
                pid, boards = payload
                if pid == self._current_project_id():
                    curr_filter = self._build_task_filter()
                    self.boards = boards
                    self._render_boards()
                    self._render_stickers(
                        preferred_sticker_id=curr_filter.sticker_id,
                        preferred_mode=curr_filter.sticker_mode,
                        preferred_state_ids=curr_filter.sticker_state_ids,
                    )
                self.refresh_btn.configure(state="normal")
                self.status_var.set(f"Загружено досок: {len(boards)}.")

            elif kind == "meta_error":
                self.refresh_btn.configure(state="normal")
                self.status_var.set("Ошибка обновления метаданных.")
                self._append_log(f"Ошибка метаданных: {payload}")

            elif kind == "api_status":
                self.status_var.set(str(payload))
                self._append_log(str(payload))

            elif kind == "progress":
                p: SyncProgress = payload
                pct = (p.current / p.total * 100.0) if p.total > 0 else 0.0
                if p.stage == "meta":
                    pct = pct * 0.1
                elif p.stage == "columns":
                    pct = 10.0 + pct * 0.25
                elif p.stage == "subtasks":
                    pct = 35.0 + pct * 0.15
                elif p.stage == "logs":
                    pct = 50.0 + pct * 0.48
                elif p.stage in ("done", "cache"):
                    pct = 100.0
                self.progress.configure(value=min(100.0, pct))
                self.status_var.set(p.message)

            elif kind == "activity_done":
                result, date_from, date_to, author_ids = payload
                self.run_btn.configure(state="normal")
                self.activity_btn.configure(state="normal")
                self.cancel_btn.configure(state="disabled")
                self.refresh_btn.configure(state="normal")
                self.status_var.set(f"Данные диаграммы: {len(result.events)} событий.")
                ActivityWindow(self.root, result, date_from, date_to, author_ids,
                               on_period_change=self._activity_period_changed)

            elif kind == "report_done":
                self.activity_btn.configure(state="normal")
                result, files, used_filter = payload
                self.last_report_files = files
                if result.stickers_by_id:
                    curr_filter = self._build_task_filter()
                    self.all_stickers = sorted(
                        result.stickers_by_id.values(), key=lambda s: s.name.lower()
                    )
                    self._render_stickers(
                        preferred_sticker_id=curr_filter.sticker_id,
                        preferred_mode=curr_filter.sticker_mode,
                        preferred_state_ids=curr_filter.sticker_state_ids,
                    )
                self._populate_results(result)
                self.run_btn.configure(state="normal")
                self.cancel_btn.configure(state="disabled")
                self.refresh_btn.configure(state="normal")
                self.open_summary_btn.configure(state="normal")
                self.open_events_btn.configure(state="normal")
                if (
                    result.from_cache_only
                    and used_filter.sticker_id
                    and not result.events
                    and not any(s.stickers for s in result.snapshots_by_task.values())
                ):
                    hint = (
                        "В кэше ещё нет данных о стикерах задач — выполните один раз «Обновить с YouGile»."
                    )
                    self.status_var.set(hint)
                    self._append_log(hint)
                self._append_log(f"Сводка CSV: {files.summary_path}")
                self._append_log(f"Журнал CSV: {files.events_path}")
                self._append_log(
                    f"Завершено: событий={len(result.events)}, проверено логов={result.logs_fetched}, вызовов API={result.api_calls}."
                )

            elif kind == "report_error":
                self.activity_btn.configure(state="normal")
                self.run_btn.configure(state="normal")
                self.cancel_btn.configure(state="disabled")
                self.refresh_btn.configure(state="normal")
                self.status_var.set("Ошибка формирования отчёта.")
                self._append_log(f"Ошибка отчёта: {payload}")
                messagebox.showerror("Ошибка отчёта", str(payload))

        if self._source_mode == "file":
            self._apply_source_controls()
        self.root.after(100, self._poll_queue)

    def _open_path(self, path: Path) -> None:
        if not path.exists():
            messagebox.showwarning("Файл не найден", f"Путь не существует: {path}")
            return
        os.startfile(str(path))  # type: ignore[attr-defined]

    def _open_summary_csv(self) -> None:
        if self.last_report_files:
            self._open_path(self.last_report_files.summary_path)

    def _open_events_csv(self) -> None:
        if self.last_report_files:
            self._open_path(self.last_report_files.events_path)

    def _open_reports_dir(self) -> None:
        folder = Path(self.reports_dir_var.get().strip() or self.cfg.reports_dir)
        folder.mkdir(parents=True, exist_ok=True)
        self._open_path(folder)

    def _on_close(self) -> None:
        self.cancel_event.set()
        if self._busy():
            self.status_var.set("Завершение загрузки и удаление временного снимка…")
            self.root.after(200, self._on_close)
            return
        self._save_current_config()
        self.api_storage.close()
        if self.file_storage:
            self.file_storage.close()
        try:
            self.temp_snapshot.unlink(missing_ok=True)
        except OSError as exc:
            messagebox.showerror("Временный снимок", f"Не удалось удалить {self.temp_snapshot}: {exc}")
        self.root.destroy()


def main() -> int:
    root: tk.Tk | None = None
    try:
        root = tk.Tk()
        TaskReporterApp(root)
        root.mainloop()
        return 0
    except Exception:  # noqa: BLE001
        tb = traceback.format_exc()
        log_path = DATA_DIR / "gui_error.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"=== {stamp} ===\n{tb}\n")
        except OSError:
            pass
        try:
            err_root = root if root is not None else tk.Tk()
            if root is None:
                err_root.withdraw()
            messagebox.showerror(
                f"{APP_NAME} — ошибка запуска",
                f"Не удалось запустить интерфейс.\n\nПодробности записаны в:\n{log_path}",
                parent=err_root,
            )
            if root is None:
                err_root.destroy()
        except Exception:  # noqa: BLE001
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
