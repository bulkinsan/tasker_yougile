"""Коннекторы к таск-менеджерам."""

from .base import ConnectorError, TaskConnector
from .yougile import YouGileConnector

__all__ = ["ConnectorError", "TaskConnector", "YouGileConnector"]
