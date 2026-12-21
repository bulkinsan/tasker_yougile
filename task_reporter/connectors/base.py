"""Абстрактный интерфейс коннектора к таск-менеджеру для масштабирования TaskReporter."""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from ..models import Board, Column, Project, Sticker, User


class ConnectorError(Exception):
    """Ошибка взаимодействия с внешним API таск-менеджера."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class TaskConnector(ABC):
    """Базовый контракт коннектора (сейчас реализован YouGile, позже можно добавить другие)."""

    @abstractmethod
    def list_projects(self) -> list[Project]:
        """Возвращает список доступных проектов."""

    @abstractmethod
    def list_boards(self, project_id: str) -> list[Board]:
        """Возвращает список досок проекта."""

    @abstractmethod
    def list_columns(self, board_id: str) -> list[Column]:
        """Возвращает список колонок (статусов) доски."""

    @abstractmethod
    def list_users(self, project_id: str | None = None) -> list[User]:
        """Возвращает список пользователей компании/проекта."""

    @abstractmethod
    def list_column_tasks(
        self,
        column_id: str,
        *,
        stop_before_ts_ms: int | None = None,
        deep_scan: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает сырые карточки задач указанной колонки."""

    @abstractmethod
    def get_task(self, task_id: str) -> dict[str, Any]:
        """Возвращает полную сырую карточку задачи."""

    @abstractmethod
    def get_task_log(
        self,
        task_id: str,
        *,
        stop_before_ts_ms: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает историю событий по задаче (в порядке от новых к старым)."""

    def list_stickers(self) -> list[Sticker]:
        """Возвращает справочник стикеров (опционально для коннектора)."""
        return []

    def list_filtered_tasks(self, *, title: str = "", assigned_ids: tuple[str, ...] = (),
                            cancel_event: threading.Event | None = None) -> list[dict[str, Any]] | None:
        """Серверный поиск; None означает, что коннектор его не поддерживает."""
        return None

    def list_tasks_by_sticker(
        self,
        sticker_id: str,
        *,
        sticker_state_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает сырые карточки задач с указанным стикером (и опционально значением)."""
        return []
