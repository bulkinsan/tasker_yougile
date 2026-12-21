"""Общие модели данных TaskReporter (не зависят от конкретного таск-менеджера и UI)."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Project:
    id: str
    title: str


@dataclass(frozen=True)
class Board:
    id: str
    project_id: str
    title: str
    custom_sticker_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Column:
    id: str
    board_id: str
    title: str


@dataclass(frozen=True)
class User:
    id: str
    real_name: str
    email: str = ""


@dataclass(frozen=True)
class StickerState:
    id: str
    sticker_id: str
    name: str
    begin_ts: int = 0
    end_ts: int = 0


@dataclass(frozen=True)
class Sticker:
    id: str
    name: str
    kind: str = "string"
    states: tuple[StickerState, ...] = ()


@dataclass(frozen=True)
class TaskFilter:
    sticker_id: str = ""
    sticker_mode: str = "any"  # "any" | "states" | "missing"
    sticker_state_ids: tuple[str, ...] = ()
    text_query: str = ""
    title_query: str = ""
    title_match: str = "contains"
    assigned_ids: tuple[str, ...] = ()

    @property
    def is_active(self) -> bool:
        return bool(self.sticker_id.strip() or self.text_query.strip() or self.title_query.strip() or self.assigned_ids)


@dataclass
class TaskSnapshot:
    task_id: str
    project_id: str
    code: str
    title: str
    board_id: str
    board_title: str
    column_id: str
    column_title: str
    work_hours: float = 0.0
    plan_hours: float = 0.0
    completed: bool = False
    archived: bool = False
    created_ts: int = 0
    completed_ts: int = 0
    assigned_ids: list[str] = field(default_factory=list)
    subtask_ids: list[str] = field(default_factory=list)
    stickers: dict[str, str] = field(default_factory=dict)
    last_seen_ts: int = 0
    last_log_sync_ts: int = 0


@dataclass(frozen=True)
class ActivityEvent:
    event_key: str
    task_id: str
    project_id: str
    task_code: str
    task_title: str
    board_id: str
    board_title: str
    timestamp_ms: int
    user_id: str
    user_name: str
    event_type: str
    raw_type: str
    old_value: str
    new_value: str
    hours_delta: float | None = None


@dataclass(frozen=True)
class SyncProgress:
    stage: str
    current: int
    total: int
    message: str


@dataclass
class SyncResult:
    events: list[ActivityEvent]
    snapshots_by_task: dict[str, TaskSnapshot]
    users_by_id: dict[str, User]
    boards_by_id: dict[str, Board]
    columns_by_id: dict[str, Column]
    stickers_by_id: dict[str, Sticker] = field(default_factory=dict)
    tasks_scanned: int = 0
    logs_fetched: int = 0
    api_calls: int = 0
    from_cache_only: bool = False
    cancelled: bool = False
