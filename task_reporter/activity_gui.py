"""Календарная диаграмма фактической активности без сторонних библиотек."""

import datetime as dt
import tkinter as tk
from tkinter import ttk, messagebox
from tkinter import font as tkfont

from .activity import build_activity_tree, daily_totals, filter_activity
from .reports import format_number
from .responsive import ResponsiveBar


class ActivityWindow(tk.Toplevel):
    def __init__(self, parent, result, date_from, date_to, author_ids=(), on_period_change=None):
        super().__init__(parent)
        self.title("Фактическая активность — по дате записи")
        screen_width, screen_height = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{min(1200, screen_width - 80)}x{min(820, screen_height - 100)}+30+30")
        self.minsize(640, 480)
        self.label_width = 380
        self._resize_job = None
        self.text_font = tkfont.nametofont("TkDefaultFont")
        self.result = result
        self.on_period_change = on_period_change
        self._last_period = (date_from, date_to)
        self.closed_nodes = set()
        self.rows = []
        self.period_from, self.period_to = date_from, date_to
        top = ResponsiveBar(self, padding=8)
        top.pack(fill="x")
        self.group = tk.StringVar(value="По сотрудникам")
        combo = ttk.Combobox(top, textvariable=self.group, values=("По сотрудникам", "По задачам"), state="readonly", width=19)
        combo.pack(side="left", padx=4)
        combo.bind("<<ComboboxSelected>>", lambda _e: self.render())
        self.start = tk.StringVar(value=date_from.strftime("%d.%m.%Y"))
        self.end = tk.StringVar(value=date_to.strftime("%d.%m.%Y"))
        for label, variable in (("С", self.start), ("По", self.end)):
            group = ttk.Frame(top)
            group.pack(side="left")
            ttk.Label(group, text=label).pack(side="left")
            ttk.Entry(group, textvariable=variable, width=12).pack(side="left", padx=4)
        self.scale = tk.StringVar(value="Дни")
        scale = ttk.Combobox(top, textvariable=self.scale, values=("Дни", "Недели"), state="readonly", width=9)
        scale.pack(side="left", padx=4)
        scale.bind("<<ComboboxSelected>>", lambda _e: self.render())
        ttk.Button(top, text="Применить", command=self.render).pack(side="left", padx=4)
        ttk.Button(top, text="Развернуть всё", command=self.expand_all).pack(side="right")
        filters = ResponsiveBar(self, padding=(8, 0, 8, 8))
        filters.pack(fill="x")
        ttk.Label(filters, text="Название содержит:").pack(side="left")
        self.query = tk.StringVar()
        ttk.Entry(filters, textvariable=self.query, width=30).pack(side="left", padx=6)
        menu_button = ttk.Menubutton(filters, text="Авторы записей ▾")
        menu_button.pack(side="left", padx=6)
        menu = tk.Menu(menu_button, tearoff=False)
        menu_button.configure(menu=menu)
        users = {e.user_id: e.user_name for e in result.events}
        self.authors = {uid: tk.BooleanVar(value=not author_ids or uid in author_ids) for uid in users}
        menu.add_command(label="Выбрать всех", command=lambda: self.set_authors(True))
        menu.add_command(label="Снять все", command=lambda: self.set_authors(False))
        menu.add_separator()
        for uid, name in sorted(users.items(), key=lambda x: x[1].casefold()):
            menu.add_checkbutton(label=name or "Неизвестный автор", variable=self.authors[uid], command=self.render)
        self.notice = tk.StringVar()
        self.notice_label = ttk.Label(self, textvariable=self.notice, padding=(8, 0, 8, 6), wraplength=1150)
        self.notice_label.pack(fill="x")
        self.explanation = ttk.Label(self, text="Сотрудник — автор записи часов или изменения статуса. Дата записи может отличаться от даты выполнения.", padding=(8, 0, 8, 6))
        self.explanation.pack(fill="x")
        legend_control = ttk.Frame(self)
        legend_control.pack(fill="x", padx=8)
        self.legend_visible = tk.BooleanVar(value=True)
        ttk.Checkbutton(legend_control, text="Показать легенду", variable=self.legend_visible, command=self.toggle_legend).pack(anchor="w")
        legend = ttk.LabelFrame(self, text="Обозначения на диаграмме", padding=6)
        legend.pack(fill="x", padx=8, pady=(0, 6))
        self.legend = legend
        self.legend_items = []
        for column, (sample, description, color) in enumerate((
            ("2 ч", "Добавлены часы", "#dcfce7"),
            ("−1 ч", "Сняты часы / корректировка", "#fee2e2"),
            ("◆", "Смена статуса, завершение или возврат в работу", "#dbeafe"),
            ("±", "Были и добавления, и снятия часов", "#fee2e2"),
        )):
            row, col = divmod(column, 2)
            item = ttk.Frame(legend)
            item.grid(row=row, column=col, sticky="w", padx=(0, 24), pady=2)
            self.legend_items.append(item)
            tk.Label(item, text=sample, background=color, width=6).pack(side="left", padx=(0, 6))
            ttk.Label(item, text=description, wraplength=380).pack(side="left")
        self.legend_note = ttk.Label(legend, text="◆ с числом — количество изменений статуса. Часы в ячейке — итог за день/неделю. Нажмите ячейку, чтобы увидеть записи.")
        self.legend_note.grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 0))
        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=8)
        self.body = body
        panes = ttk.Panedwindow(body, orient="horizontal")
        panes.pack(fill="both", expand=True)
        left, right = ttk.Frame(panes, width=380), ttk.Frame(panes)
        panes.add(left, weight=1)
        panes.add(right, weight=3)
        self.panes = panes
        self.total_label = tk.Canvas(left, height=34, background="#e2e8f0", highlightthickness=0)
        self.total_label.pack(side="bottom", fill="x", pady=(0, 17))
        self.labels = tk.Canvas(left, width=380, background="#f8fafc", highlightthickness=0)
        self.chart = tk.Canvas(right, background="white", highlightthickness=0)
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.scroll_y)
        panes.pack_forget()
        scroll.pack(side="right", fill="y")
        panes.pack(fill="both", expand=True)
        self.labels.pack(fill="both", expand=True)
        self.chart.configure(yscrollcommand=scroll.set)
        horizontal = ttk.Scrollbar(right, orient="horizontal", command=self.chart.xview)
        horizontal.pack(side="bottom", fill="x")
        self.total_label.pack_configure(pady=(0, horizontal.winfo_reqheight()))
        self.footer = tk.Canvas(right, height=34, background="#e2e8f0", highlightthickness=0)
        self.footer.pack(side="bottom", fill="x")
        self.chart.pack(fill="both", expand=True)
        self.footer.bind("<Button-1>", self.show_total_details)
        def sync_horizontal(first, last):
            horizontal.set(first, last)
            self.footer.xview_moveto(first)
        self.chart.configure(xscrollcommand=sync_horizontal)
        self.footer.bind("<Configure>", lambda _e: self.footer.xview_moveto(self.chart.xview()[0]))
        self.help_label = ttk.Label(self, text="Итого — часы по выбранным задачам и авторам. Нажмите ячейку для записей. Ширину списка меняйте разделителем панелей.", padding=(8, 0, 8, 6))
        self.help_label.pack(fill="x")
        self.bind("<Configure>", self.resize_layout)
        self.labels.bind("<Configure>", self.resize_labels)
        self.labels.bind("<Button-1>", self.toggle)
        self.chart.bind("<Button-1>", self.show_details)
        for canvas in (self.labels, self.chart):
            canvas.bind("<MouseWheel>", self.wheel)
        self.render()

    def toggle_legend(self):
        if self.legend_visible.get():
            self.legend.pack(fill="x", padx=8, pady=(0, 6), before=self.body)
        else:
            self.legend.pack_forget()

    def resize_layout(self, event):
        if event.widget is not self:
            return
        width = max(250, event.width - 32)
        for label in (self.notice_label, self.explanation, self.legend_note, self.help_label):
            label.configure(wraplength=width)
        columns = 2 if event.width >= 1000 else 1
        for index, item in enumerate(self.legend_items):
            item.grid_configure(row=index // columns, column=index % columns)
        self.legend_note.grid_configure(row=(len(self.legend_items) + columns - 1) // columns, columnspan=columns)
        compact = event.height < 650
        if getattr(self, "_compact", None) != compact:
            self._compact = compact
            self.legend_visible.set(not compact)
            self.toggle_legend()

    def resize_labels(self, event):
        if abs(event.width - self.label_width) < 2:
            return
        self.label_width = max(100, event.width)
        if self._resize_job:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(80, self.redraw_after_resize)

    def redraw_after_resize(self):
        self._resize_job = None
        if self.winfo_exists():
            self.render()

    def fit_text(self, text, pixels):
        if self.text_font.measure(text) <= pixels:
            return text
        while text and self.text_font.measure(text + "…") > pixels:
            text = text[:-1]
        return text + "…"

    def set_authors(self, value):
        for variable in self.authors.values():
            variable.set(value)
        self.render()

    def expand_all(self):
        self.closed_nodes.clear()
        self.render()

    def scroll_y(self, *args):
        self.labels.yview(*args)
        self.chart.yview(*args)

    def wheel(self, event):
        self.scroll_y("scroll", -int(event.delta / 120), "units")
        return "break"

    def toggle(self, event):
        index = int(self.labels.canvasy(event.y) // 28) - 1
        if 0 <= index < len(self.rows):
            node, _ = self.rows[index]
            if node.children:
                if node.key in self.closed_nodes:
                    self.closed_nodes.remove(node.key)
                else:
                    self.closed_nodes.add(node.key)
                self.render()

    def render(self):
        try:
            first = dt.datetime.strptime(self.start.get(), "%d.%m.%Y").date()
            last = dt.datetime.strptime(self.end.get(), "%d.%m.%Y").date()
            if first > last or (last - first).days > 3660:
                raise ValueError()
        except ValueError:
            messagebox.showwarning("Период", "Введите даты ДД.ММ.ГГГГ: начало не позже окончания, период не более 10 лет.", parent=self)
            return
        if (first, last) != self._last_period:
            self._last_period = (first, last)
            if self.on_period_change:
                self.on_period_change(first, last)
        selected = tuple(uid for uid, variable in self.authors.items() if variable.get())
        events = filter_activity(self.result.events, first, last, author_ids=selected, title_query=self.query.get().strip()) if selected else []
        self.visible_events = events
        totals = daily_totals(events)
        roots = build_activity_tree(events, self.result.snapshots_by_task, by_user=self.group.get() == "По сотрудникам")
        self.rows = []
        def visit(nodes, level):
            for node in nodes:
                self.rows.append((node, level))
                if node.key not in self.closed_nodes:
                    visit(node.children, level + 1)
        visit(roots, 0)
        self.step = 7 if self.scale.get() == "Недели" else 1
        self.first = first
        self.last = last
        self.cell_width = 92 if self.step == 7 else 74
        columns = (last - first).days // self.step + 1
        width, height = columns * self.cell_width, max(500, (len(self.rows) + 1) * 28)
        for canvas, w in ((self.labels, self.label_width), (self.chart, width)):
            canvas.delete("all")
            canvas.configure(scrollregion=(0, 0, w, height))
        total = sum(e.hours_delta or 0 for e in events)
        self.total_label.delete("all")
        self.total_label.create_text(8, 17, anchor="w", text="Итого, ч", font=("Segoe UI", 10, "bold"))
        self.total_label.create_text(self.label_width - 6, 17, anchor="e", text=format_number(total), font=("Segoe UI", 10, "bold"))
        self.footer.delete("all")
        self.footer.configure(scrollregion=(0, 0, width, 34))
        column_totals = {}
        for day, (added, removed, _) in totals.items():
            col = (day - first).days // self.step
            column_totals[col] = column_totals.get(col, 0) + added + removed
        for col in range(columns):
            x = col * self.cell_width
            self.footer.create_rectangle(x, 0, x + self.cell_width, 34, outline="#94a3b8")
            self.footer.create_text(x + self.cell_width / 2, 17, text=format_number(column_totals.get(col, 0)) + " ч", font=("Segoe UI", 10, "bold"))
        self.footer.xview_moveto(self.chart.xview()[0])
        coverage = "Кэш может содержать неполную историю." if self.result.from_cache_only else f"Загружено журналов: {self.result.logs_fetched}. Недоступные журналы могут отсутствовать."
        if self.result.cancelled:
            coverage = "Загрузка отменена; показаны частичные данные."
        if first < self.period_from or last > self.period_to:
            coverage += " Период за пределами загрузки: обновите данные из главного окна."
        self.notice.set(f"Событий: {len(events)}; итог: {format_number(total)} ч. {coverage}")
        heading = "Сотрудник → задачи → подзадачи" if self.group.get() == "По сотрудникам" else "Задача → подзадачи → сотрудники"
        self.labels.create_text(8, 14, anchor="w", text=self.fit_text(heading, self.label_width - 90), font=("Segoe UI", 10, "bold"))
        self.labels.create_text(self.label_width - 6, 14, anchor="e", text="Часы", font=("Segoe UI", 10, "bold"))
        for column in range(columns):
            day = first + dt.timedelta(days=column * self.step)
            x = column * self.cell_width
            self.chart.create_rectangle(x, 0, x + self.cell_width, height, fill="#f1f5f9" if day.weekday() >= 5 else "white", outline="#e2e8f0")
            self.chart.create_text(x + self.cell_width / 2, 14, text=day.strftime("%d.%m.%y"))
        for index, (node, level) in enumerate(self.rows):
            y = (index + 1) * 28
            marker = ("▸ " if node.key in self.closed_nodes else "▾ ") if node.children else "  "
            label = marker + node.title
            label = self.fit_text(label, max(10, self.label_width - 75 - level * 16))
            self.labels.create_text(6 + level * 16, y + 14, anchor="w", text=label)
            self.labels.create_text(self.label_width - 6, y + 14, anchor="e", text=format_number(sum(e.hours_delta or 0 for e in node.events.values())))
            self.labels.create_line(0, y + 28, self.label_width, y + 28, fill="#e2e8f0")
            buckets = {}
            for day, values in daily_totals(node.events.values()).items():
                col = (day - first).days // self.step
                target = buckets.setdefault(col, [0.0, 0.0, 0])
                for k in range(3):
                    target[k] += values[k]
            for col, (plus, minus, statuses) in buckets.items():
                x = col * self.cell_width
                color = "#fee2e2" if minus < 0 else "#dcfce7" if plus > 0 else "#dbeafe"
                text = format_number(plus + minus) + " ч" if plus or minus else ""
                if plus and minus:
                    text += " ±"
                if statuses:
                    text += f" ◆{int(statuses)}"
                self.chart.create_rectangle(x + 2, y + 3, x + self.cell_width - 2, y + 25, fill=color, outline="")
                self.chart.create_text(x + self.cell_width / 2, y + 14, text=text.strip())

    def show_details(self, event):
        index = int(self.chart.canvasy(event.y) // 28) - 1
        col = int(self.chart.canvasx(event.x) // self.cell_width)
        if not 0 <= index < len(self.rows) or not 0 <= col <= (self.last - self.first).days // self.step:
            return
        node, _ = self.rows[index]
        start = self.first + dt.timedelta(days=col * self.step)
        end = min(self.last, start + dt.timedelta(days=self.step - 1))
        entries = filter_activity(node.events.values(), start, end)
        self.open_details(node.title, entries, start, end)

    def show_total_details(self, event):
        col = int(self.footer.canvasx(event.x) // self.cell_width)
        if not 0 <= col <= (self.last - self.first).days // self.step:
            return
        start = self.first + dt.timedelta(days=col * self.step)
        end = min(self.last, start + dt.timedelta(days=self.step - 1))
        self.open_details("Итого — все выбранные задачи и авторы", filter_activity(self.visible_events, start, end), start, end)

    def open_details(self, title, entries, start, end):
        window = tk.Toplevel(self)
        window.title("Расшифровка фактической активности")
        window.geometry("1150x480")
        window.minsize(800, 350)
        window.transient(self)
        title_label = ttk.Label(window, text=title, padding=8, wraplength=1100)
        title_label.pack(fill="x")
        window.bind("<Configure>", lambda e: title_label.configure(wraplength=max(200, e.width - 24)) if e.widget is window else None)
        total = sum(e.hours_delta or 0 for e in entries)
        ttk.Label(window, text=f"{start:%d.%m.%Y} — {end:%d.%m.%Y}. Записей: {len(entries)}; итог: {format_number(total)} ч.", padding=(8, 0, 8, 8)).pack(anchor="w")
        area = ttk.Frame(window)
        area.pack(fill="both", expand=True, padx=8)
        columns = (("time", "Дата и время", 145), ("author", "Автор", 180), ("code", "Код задачи", 110),
                   ("task", "Задача", 300), ("action", "Событие", 150), ("before", "Было", 140),
                   ("after", "Стало", 140), ("hours", "Изменение, ч", 115))
        tree = ttk.Treeview(area, columns=tuple(c[0] for c in columns), show="headings")
        for name, label, width in columns:
            tree.heading(name, text=label)
            tree.column(name, width=width, minwidth=70, stretch=False)
        vertical = ttk.Scrollbar(area, orient="vertical", command=tree.yview)
        horizontal = ttk.Scrollbar(window, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        vertical.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        horizontal.pack(fill="x", padx=8, pady=(0, 8))
        for e in sorted(entries, key=lambda e: (e.timestamp_ms, e.event_key)):
            tree.insert("", "end", values=(dt.datetime.fromtimestamp(e.timestamp_ms / 1000).strftime("%d.%m.%Y %H:%M"),
                                            e.user_name, e.task_code, e.task_title, e.event_type,
                                            e.old_value, e.new_value, format_number(e.hours_delta)))
        if not entries:
            ttk.Label(window, text="За выбранный день записей нет.", padding=8).pack(anchor="w")
