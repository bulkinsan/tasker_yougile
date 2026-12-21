"""Панель с переносом элементов на следующую строку по ширине окна."""

from tkinter import ttk


class ResponsiveBar(ttk.Frame):
    def __init__(self, parent, **kwargs):
        super().__init__(parent, **kwargs)
        self._width = None
        self.bind("<Configure>", self._resize)
        self.after_idle(self.reflow)

    def _resize(self, event):
        if event.width != self._width:
            self.reflow()

    def reflow(self):
        width = max(1, self.winfo_width())
        self._width = width
        children = self.winfo_children()
        # Сначала освобождаем всех детей: pack и grid нельзя смешивать в одном контейнере.
        for child in children:
            child.pack_forget()
            child.grid_forget()
        row, column, used = 0, 0, 0
        for child in children:
            requested = child.winfo_reqwidth() + 8
            if used and used + requested > width:
                row, column, used = row + 1, 0, 0
            child.grid(row=row, column=column, sticky="w", padx=(0, 8), pady=3)
            used += requested
            column += 1
