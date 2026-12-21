"""Проверки календарной агрегации и безопасной иерархии активности."""

import datetime as dt
import unittest
from dataclasses import replace

from task_reporter.activity import build_activity_tree, daily_totals, filter_activity
from task_reporter.models import ActivityEvent, TaskSnapshot


class ActivityTests(unittest.TestCase):
    def event(self, key="e", task="t", user="u", hours=2, day=10):
        return ActivityEvent(key, task, "p", task, "Декабрь", "b", "Доска",
                             int(dt.datetime(2026, 12, day, 12).timestamp() * 1000),
                             user, "Одинаковое имя", "Факт часов", "timetracking", "0", "2", hours)

    def snap(self, tid, children=()):
        return TaskSnapshot(tid, "p", tid, "Задача", "b", "Доска", "c", "Статус", subtask_ids=list(children))

    def test_corrections_and_duplicates(self):
        a = self.event()
        b = self.event("fix", hours=-2)
        cell = next(iter(daily_totals([a, a, b]).values()))
        self.assertEqual(cell, [2, -2, 0])

    def test_dates_and_authors(self):
        a = self.event()
        b = self.event("b", user="other", day=11)
        selected = filter_activity([a, a, b], dt.date(2026, 12, 10), dt.date(2026, 12, 10), author_ids=("u",))
        self.assertEqual(selected, [a])
        self.assertEqual(filter_activity([a], dt.date(2026, 12, 10), dt.date(2026, 12, 10), title_query="ноябрь"), [])

    def test_hierarchy_deduplicates_totals(self):
        events = [self.event(), self.event("child", "sub", hours=3)]
        tree = build_activity_tree(events, {"t": self.snap("t", ["sub"]), "sub": self.snap("sub")})
        self.assertEqual(len(tree), 1)
        self.assertEqual(sum(e.hours_delta for e in tree[0].events.values()), 5)
        self.assertTrue(any(n.key == "task/sub" for n in tree[0].children))

    def test_cycles_and_multiple_parents(self):
        snaps = {"a": self.snap("a", ["b"]), "b": self.snap("b", ["a"]), "c": self.snap("c", ["b"])}
        tree = build_activity_tree([self.event(task="a"), self.event("b", "b")], snaps)
        self.assertEqual(sum(len(n.events) for n in tree), 2)

    def test_same_names_keep_separate_users_and_status(self):
        a = self.event()
        b = self.event("b", user="other")
        status = replace(self.event("status"), raw_type="move", event_type="Смена статуса", hours_delta=None)
        tree = build_activity_tree([a, b, status], {}, by_user=True)
        self.assertEqual(len(tree), 2)
        self.assertEqual(sum(sum(e.hours_delta or 0 for e in n.events.values()) for n in tree), 4)
        self.assertEqual(next(iter(daily_totals([status]).values()))[2], 1)
