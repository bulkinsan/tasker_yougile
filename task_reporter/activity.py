"""Фактическая активность: агрегация уникальных событий и иерархия."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from .models import ActivityEvent, TaskSnapshot


@dataclass
class ActivityNode:
    key: str
    title: str
    events: dict[str, ActivityEvent] = field(default_factory=dict)
    children: list[ActivityNode] = field(default_factory=list)


def filter_activity(events, date_from, date_to, *, author_ids=(), title_query=""):
    """Дата записи в локальном часовом поясе; исполнитель — автор события."""
    result = {}
    for event in events:
        date = dt.datetime.fromtimestamp(event.timestamp_ms / 1000).date()
        if not date_from <= date <= date_to:
            continue
        if author_ids and event.user_id not in author_ids:
            continue
        if title_query.casefold() not in event.task_title.casefold():
            continue
        result[event.event_key] = event
    return list(result.values())


def daily_totals(events):
    """Добавления, снятия и количество статусных событий по дням."""
    totals = {}
    unique = {e.event_key: e for e in events}
    for event in unique.values():
        day = dt.datetime.fromtimestamp(event.timestamp_ms / 1000).date()
        cell = totals.setdefault(day, [0.0, 0.0, 0])
        if event.raw_type == "timetracking" and event.hours_delta is not None:
            cell[0 if event.hours_delta >= 0 else 1] += event.hours_delta
        else:
            cell[2] += 1
    return totals


def build_activity_tree(events, snapshots: dict[str, TaskSnapshot], *, by_user=False):
    """Один родитель на задачу, защита от циклов, итоги без повторного счёта."""
    unique = {e.event_key: e for e in events}

    def forest(selected, prefix, add_authors):
        direct = {}
        for event in selected.values():
            direct.setdefault(event.task_id, {})[event.event_key] = event
        parents = {}
        for tid, snap in sorted(snapshots.items()):
            for child in snap.subtask_ids:
                if child != tid:
                    parents.setdefault(child, tid)
        relevant = set(direct)
        for tid in list(relevant):
            chain = {tid}
            while tid in parents and parents[tid] not in chain:
                tid = parents[tid]
                relevant.add(tid)
                chain.add(tid)
        placed = set()

        def make(tid):
            placed.add(tid)
            snap = snapshots.get(tid)
            sample = next(iter(direct.get(tid, {}).values()), None)
            label = f"{snap.code} {snap.title}" if snap else (f"{sample.task_code} {sample.task_title}" if sample else tid)
            node = ActivityNode(prefix + tid, label, dict(direct.get(tid, {})))
            for child in sorted(relevant):
                if parents.get(child) == tid and child not in placed:
                    nested = make(child)
                    node.children.append(nested)
                    node.events.update(nested.events)
            if add_authors:
                users = {}
                for event in direct.get(tid, {}).values():
                    users.setdefault(event.user_id, {})[event.event_key] = event
                for uid, own in sorted(users.items()):
                    name = next(iter(own.values())).user_name or "Неизвестный автор"
                    node.children.append(ActivityNode(prefix + tid + "/user/" + uid, name, own))
            return node

        roots = []
        for tid in sorted(relevant, key=lambda x: (parents.get(x) in relevant, x)):
            if tid not in placed:
                roots.append(make(tid))
        return roots

    if not by_user:
        return forest(unique, "task/", True)
    groups = {}
    for event in unique.values():
        groups.setdefault(event.user_id, {})[event.event_key] = event
    return [ActivityNode("user/" + uid, next(iter(own.values())).user_name or "Неизвестный автор",
                         own, forest(own, uid + "/", False)) for uid, own in sorted(groups.items())]
