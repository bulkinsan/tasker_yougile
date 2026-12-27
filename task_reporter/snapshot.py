"""Версионируемый снимок данных без параметров подключения и секретов."""

import json
import os
import uuid
from dataclasses import asdict
from pathlib import Path

from .models import Project, Board, Column, User, Sticker, StickerState, TaskSnapshot, ActivityEvent
from .storage import CacheStorage


def session_snapshot_path(directory):
    return Path(directory) / f"TaskReporter-session-{os.getpid()}-{uuid.uuid4().hex}.ygsnapshot"


def write_snapshot(path, result, project, date_from, date_to):
    payload = {"format": "tasker_yougile", "version": 1,
               "period": [date_from.isoformat(), date_to.isoformat()], "project": asdict(project),
               "partial": result.cancelled, "source_cache": result.from_cache_only,
               "boards": [asdict(x) for x in result.boards_by_id.values()],
               "columns": [asdict(x) for x in result.columns_by_id.values()],
               "users": [asdict(x) for x in result.users_by_id.values()],
               "stickers": [asdict(x) for x in result.stickers_by_id.values()],
               "tasks": [asdict(x) for x in result.snapshots_by_task.values()],
               "events": [asdict(x) for x in result.events]}
    path = Path(path)
    temporary = path.with_name(path.name + ".writing")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_snapshot(path):
    """Загружает файл в изолированную память, не изменяя исходный файл и рабочий кэш."""
    storage = None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        if data.get("format") != "tasker_yougile" or data.get("version") != 1:
            raise ValueError("Неизвестный формат или версия снимка.")
        import datetime as dt
        start, end = [dt.date.fromisoformat(x) for x in data["period"]]
        if start > end:
            raise ValueError("Некорректный период снимка.")
        project = Project(**data["project"])
        storage = CacheStorage(Path(":memory:"))
        storage.upsert_projects([project])
        storage.upsert_boards([Board(**x) for x in data["boards"]])
        storage.upsert_columns([Column(**x) for x in data["columns"]])
        storage.upsert_users([User(**x) for x in data["users"]])
        stickers = []
        for item in data["stickers"]:
            item = dict(item)
            item["states"] = tuple(StickerState(**x) for x in item.get("states", []))
            stickers.append(Sticker(**item))
        storage.upsert_stickers(stickers)
        for item in data["tasks"]:
            storage.upsert_snapshot(TaskSnapshot(**item))
        storage.upsert_events([ActivityEvent(**x) for x in data["events"]])
        return storage, project, start, end, bool(data.get("partial"))
    except Exception as exc:
        if storage:
            storage.close()
        raise ValueError(f"Не удалось прочитать снимок: {exc}") from exc
