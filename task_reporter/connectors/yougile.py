"""Коннектор YouGile REST API v2 с ограничением частоты запросов (<= 45 req/min)."""

from __future__ import annotations

import json
import os
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import APP_NAME, APP_VERSION
from ..models import Board, Column, Project, Sticker, StickerState, User
from .base import ConnectorError, TaskConnector

DEFAULT_TIMEOUT_SECONDS = 30
USER_AGENT = f"{APP_NAME}/{APP_VERSION}"
RETRYABLE_HTTP_CODES = {429, 502, 503, 504}


class RateLimiter:
    """Ограничитель частоты запросов со скользящим окном и мгновенной реакцией на отмену."""

    def __init__(self, max_calls: int = 45, period_seconds: float = 60.0) -> None:
        self.max_calls = max_calls
        self.period_seconds = period_seconds
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(
        self,
        *,
        cancel_event: threading.Event | None = None,
        status_callback: Callable[[str], None] | None = None,
    ) -> None:
        last_reported_sec = -1
        while True:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Операция отменена пользователем.")

            with self._lock:
                now = time.monotonic()
                while self._timestamps and (now - self._timestamps[0]) >= self.period_seconds:
                    self._timestamps.popleft()

                if len(self._timestamps) < self.max_calls:
                    self._timestamps.append(now)
                    return

                wait_seconds = self.period_seconds - (now - self._timestamps[0])

            rounded = max(1, int(wait_seconds + 0.99))
            if status_callback and rounded != last_reported_sec:
                last_reported_sec = rounded
                status_callback(f"Пауза по лимиту YouGile API ({rounded} с)...")

            step = min(0.25, max(0.05, wait_seconds))
            if cancel_event:
                if cancel_event.wait(step):
                    raise InterruptedError("Операция отменена пользователем.")
            else:
                time.sleep(step)


def _format_http_error(status: int, raw_body: str, url: str) -> str:
    details = raw_body.strip()
    if details:
        try:
            details = json.dumps(json.loads(details), ensure_ascii=False)
        except json.JSONDecodeError:
            pass
    hints = {
        401: "Проверьте YOUGILE_API_KEY — токен неверен или отозван.",
        403: "Недостаточно прав у пользователя API-ключа.",
        404: "Объект или эндпоинт не найден.",
        429: "Превышен лимит 50 запросов в минуту на компанию.",
    }
    parts = [f"Ошибка YouGile API (HTTP {status}) при запросе {url}"]
    if status in hints:
        parts.append(hints[status])
    if details:
        parts.append(f"Ответ сервера: {details}")
    return "\n".join(parts)


def _extract_items(payload: Any) -> tuple[list[dict[str, Any]], bool]:
    """Извлекает (content, has_next) из стандартного ответа пагинации YouGile."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)], False
    if isinstance(payload, dict):
        content = payload.get("content")
        items = [item for item in content if isinstance(item, dict)] if isinstance(content, list) else []
        paging = payload.get("paging")
        has_next = bool(paging.get("next")) if isinstance(paging, dict) else False
        return items, has_next
    return [], False


def _raw_http_json(
    method: str,
    url: str,
    *,
    api_key: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> Any:
    # В Windows используем системный TLS-клиент: он работает и там, где
    # соединение OpenSSL из Python зависает при согласовании TLS.
    curl_path = _system_curl_path()
    if curl_path is not None:
        return _windows_http_json(curl_path, method, url, api_key=api_key, body=body, timeout=timeout)

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url=url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        raw_error = exc.read().decode("utf-8", errors="replace")
        raise ConnectorError(_format_http_error(exc.code, raw_error, url), status=exc.code) from exc
    except urllib.error.URLError as exc:
        raise ConnectorError(f"Сетевая ошибка при обращении к {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ConnectorError(f"Таймаут ({timeout} с) при обращении к {url}") from exc
    except ConnectionError as exc:
        raise ConnectorError(f"Соединение прервано при обращении к {url}: {exc}") from exc


def _system_curl_path() -> Path | None:
    if os.name != "nt":
        return None
    path = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "curl.exe"
    return path if path.is_file() else None


def _curl_config_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t") + '"'


def _windows_http_json(
    curl_path: Path, method: str, url: str, *, api_key: str | None,
    body: dict[str, Any] | None, timeout: int,
) -> Any:
    # Секреты передаются через stdin, не попадают в аргументы процесса и файлы.
    config = [
        "header = " + _curl_config_string("Content-Type: application/json"),
        "header = " + _curl_config_string("Accept: application/json"),
    ]
    if api_key:
        config.append("header = " + _curl_config_string(f"Authorization: Bearer {api_key}"))
    if body is not None:
        config.append("data = " + _curl_config_string(json.dumps(body, ensure_ascii=False)))
    command = [
        str(curl_path), "--disable", "--silent", "--show-error", "--proto", "=https",
        "--connect-timeout", str(min(timeout, 10)), "--max-time", str(timeout),
        "--user-agent", USER_AGENT, "--request", method.upper(),
        "--url", url, "--write-out", "\n%{http_code}", "--config", "-",
    ]
    try:
        result = subprocess.run(
            command, input=("\n".join(config) + "\n").encode("utf-8"),
            capture_output=True, timeout=timeout + 5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ConnectorError(f"Таймаут ({timeout} с) при обращении к {url}") from TimeoutError()
    except OSError as exc:
        raise ConnectorError(f"Не удалось запустить системный HTTPS-клиент: {exc}") from exc
    if result.returncode:
        # Не выводим stderr: в нём могут оказаться данные запроса.
        message = f"Ошибка системного HTTPS-клиента (код {result.returncode}) при обращении к {url}"
        if result.returncode in {5, 6, 7, 18, 28, 35, 52, 55, 56}:
            raise ConnectorError(message) from ConnectionError(message)
        raise ConnectorError(message)
    raw, _, status_text = result.stdout.rpartition(b"\n")
    try:
        status = int(status_text)
    except ValueError as exc:
        raise ConnectorError("Системный HTTPS-клиент вернул некорректный статус ответа.") from exc
    text = raw.decode("utf-8", errors="replace")
    if not 200 <= status < 300:
        raise ConnectorError(_format_http_error(status, text, url), status=status)
    return json.loads(text) if text.strip() else {}


class YouGileConnector(TaskConnector):
    """Клиент YouGile REST API v2."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://yougile.com/api-v2",
        *,
        max_calls_per_minute: int = 45,
        status_callback: Callable[[str], None] | None = None,
    ) -> None:
        self.api_key = api_key.strip()
        self.base_url = base_url.strip().rstrip("/")
        self.status_callback = status_callback
        self.limiter = RateLimiter(max_calls=max_calls_per_minute, period_seconds=60.0)
        self.api_calls = 0

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Any:
        if not self.api_key:
            raise ConnectorError(
                "Не задан API-ключ YouGile (YOUGILE_API_KEY). Откройте «Подключение (API)»."
            )

        if not path.startswith("/"):
            path = "/" + path
        url = f"{self.base_url}{path}"
        if query:
            filtered = {
                k: ("true" if v else "false") if isinstance(v, bool) else str(v)
                for k, v in query.items()
                if v is not None and v != ""
            }
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"

        last_exc: ConnectorError | None = None
        for attempt in range(3):
            self.limiter.acquire(
                cancel_event=cancel_event,
                status_callback=self.status_callback,
            )
            self.api_calls += 1
            try:
                return _raw_http_json(
                    method,
                    url,
                    api_key=self.api_key,
                    body=body,
                )
            except ConnectorError as exc:
                last_exc = exc
                # Сетевые сбои чтения можно повторить без изменения данных на сервере.
                cause = exc.__cause__
                reason = cause.reason if isinstance(cause, urllib.error.URLError) else cause
                network_retry = (
                    method.upper() == "GET"
                    and isinstance(reason, (TimeoutError, ConnectionError, OSError))
                    and not isinstance(reason, ssl.SSLCertVerificationError)
                    and exc.status is None
                )
                if (exc.status in RETRYABLE_HTTP_CODES or network_retry) and attempt < 2:
                    pause = 10.0 if exc.status == 429 else 2.0 * (attempt + 1)
                    if self.status_callback:
                        self.status_callback(
                            f"{'Временная сетевая ошибка' if network_retry else f'Временная ошибка HTTP {exc.status}'}, "
                            f"повтор {attempt + 1}/2 через {int(pause)} с..."
                        )
                    if cancel_event:
                        if cancel_event.wait(pause):
                            raise InterruptedError("Операция отменена пользователем.") from exc
                    else:
                        time.sleep(pause)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def list_projects(self) -> list[Project]:
        items, _ = _extract_items(self._request("GET", "/projects", query={"limit": 100}))
        return [
            Project(id=str(item.get("id", "")), title=str(item.get("title", "")).strip())
            for item in items
            if item.get("id") and not item.get("deleted")
        ]

    def list_boards(self, project_id: str) -> list[Board]:
        items, _ = _extract_items(
            self._request("GET", "/boards", query={"projectId": project_id, "limit": 200})
        )
        boards: list[Board] = []
        for item in items:
            if not item.get("id") or item.get("deleted"):
                continue
            stickers_cfg = item.get("stickers")
            custom_map = stickers_cfg.get("custom") if isinstance(stickers_cfg, dict) else None
            custom_ids = (
                tuple(str(sid).strip() for sid, enabled in custom_map.items() if sid and enabled)
                if isinstance(custom_map, dict)
                else ()
            )
            boards.append(
                Board(
                    id=str(item.get("id", "")),
                    project_id=str(item.get("projectId") or project_id),
                    title=str(item.get("title", "")).strip(),
                    custom_sticker_ids=custom_ids,
                )
            )
        return boards

    def list_stickers(self) -> list[Sticker]:
        """Загружает спринт- и строковые стикеры компании с их состояниями."""
        result: list[Sticker] = []
        for path, kind in (("/sprint-stickers", "sprint"), ("/string-stickers", "string")):
            offset = 0
            limit = 100
            while True:
                try:
                    payload = self._request("GET", path, query={"limit": limit, "offset": offset})
                except ConnectorError as exc:
                    if exc.status == 404:
                        break
                    raise
                items, has_next = _extract_items(payload)
                if not items:
                    break
                for item in items:
                    sid = str(item.get("id", "")).strip()
                    if not sid or item.get("deleted"):
                        continue
                    raw_states = item.get("states")
                    states: list[StickerState] = []
                    if isinstance(raw_states, list):
                        for st in raw_states:
                            if not isinstance(st, dict) or st.get("deleted"):
                                continue
                            st_id = str(st.get("id", "")).strip()
                            if not st_id:
                                continue
                            try:
                                begin_ts = int(st.get("begin") or 0)
                            except (TypeError, ValueError):
                                begin_ts = 0
                            try:
                                end_ts = int(st.get("end") or 0)
                            except (TypeError, ValueError):
                                end_ts = 0
                            states.append(
                                StickerState(
                                    id=st_id,
                                    sticker_id=sid,
                                    name=str(st.get("name") or "").strip() or st_id[:8],
                                    begin_ts=begin_ts,
                                    end_ts=end_ts,
                                )
                            )
                    result.append(
                        Sticker(
                            id=sid,
                            name=str(item.get("name") or "").strip() or sid[:8],
                            kind=kind,
                            states=tuple(states),
                        )
                    )
                if not has_next or len(items) < limit:
                    break
                offset += len(items)
        return result

    def list_tasks_by_sticker(
        self,
        sticker_id: str,
        *,
        sticker_state_id: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Загружает задачи по фильтру stickerId (и опциональному stickerStateId)."""
        result: list[dict[str, Any]] = []
        offset = 0
        limit = 1000
        endpoint = "/task-list"

        while True:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Операция отменена пользователем.")
            query: dict[str, Any] = {
                "stickerId": sticker_id,
                "limit": limit,
                "offset": offset,
            }
            if sticker_state_id:
                query["stickerStateId"] = sticker_state_id
            try:
                payload = self._request("GET", endpoint, query=query, cancel_event=cancel_event)
            except ConnectorError as exc:
                if endpoint == "/task-list" and exc.status == 404:
                    endpoint = "/tasks"
                    continue
                raise

            items, has_next = _extract_items(payload)
            if not items:
                break
            result.extend(items)
            if not has_next or len(items) < limit:
                break
            offset += len(items)

        return result

    def list_columns(self, board_id: str) -> list[Column]:
        items, _ = _extract_items(
            self._request("GET", "/columns", query={"boardId": board_id, "limit": 200})
        )
        return [
            Column(
                id=str(item.get("id", "")),
                board_id=str(item.get("boardId") or board_id),
                title=str(item.get("title", "")).strip(),
            )
            for item in items
            if item.get("id") and not item.get("deleted")
        ]

    def list_users(self, project_id: str | None = None) -> list[User]:
        users_by_id: dict[str, User] = {}

        def merge(items: list[dict[str, Any]]) -> None:
            for item in items:
                uid = str(item.get("id", "")).strip()
                if not uid:
                    continue
                real_name = str(item.get("realName") or "").strip()
                email = str(item.get("email") or "").strip()
                prev = users_by_id.get(uid)
                if prev is None or (not prev.real_name and real_name):
                    users_by_id[uid] = User(
                        id=uid,
                        real_name=real_name or (prev.real_name if prev else "") or email or uid[:8],
                        email=email or (prev.email if prev else ""),
                    )

        if project_id:
            offset = 0
            while True:
                items, has_next = _extract_items(
                    self._request(
                        "GET",
                        "/users",
                        query={"projectId": project_id, "limit": 1000, "offset": offset},
                    )
                )
                merge(items)
                if not has_next or not items:
                    break
                offset += len(items)

        # Дополняем списком компании, чтобы разрешать имена админов и авторов вне проекта
        try:
            items, _ = _extract_items(self._request("GET", "/users", query={"limit": 1000}))
            merge(items)
        except ConnectorError as exc:
            if not users_by_id:
                raise exc

        return list(users_by_id.values())

    def list_column_tasks(
        self,
        column_id: str,
        *,
        stop_before_ts_ms: int | None = None,
        deep_scan: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        offset = 0
        limit = 1000
        endpoint = "/task-list"

        while True:
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Операция отменена пользователем.")
            try:
                payload = self._request(
                    "GET",
                    endpoint,
                    query={"columnId": column_id, "limit": limit, "offset": offset},
                    cancel_event=cancel_event,
                )
            except ConnectorError as exc:
                if endpoint == "/task-list" and exc.status == 404:
                    endpoint = "/tasks"
                    continue
                raise

            items, has_next = _extract_items(payload)
            if not items:
                break
            result.extend(items)

            # В YouGile задачи возвращаются от новых к старым: для больших архивных колонок
            # останавливаемся, как только хвост страницы уходит глубоко до нужного периода.
            if not deep_scan and stop_before_ts_ms is not None:
                last = items[-1]
                last_created = int(last.get("timestamp") or 0)
                last_completed = int(last.get("completedTimestamp") or 0)
                max_last_ts = max(last_created, last_completed)
                if max_last_ts and max_last_ts < stop_before_ts_ms:
                    break

            if not has_next or len(items) < limit:
                break
            offset += len(items)

        return result

    def list_filtered_tasks(self, *, title: str = "", assigned_ids: tuple[str, ...] = (),
                            cancel_event: threading.Event | None = None) -> list[dict[str, Any]]:
        """Ищет на сервере по названию и любому из выбранных исполнителей."""
        found: dict[str, dict[str, Any]] = {}
        for user_id in assigned_ids or ("",):
            offset = 0
            while True:
                payload = self._request("GET", "/task-list", query={
                    "title": title, "assignedTo": user_id, "limit": 1000, "offset": offset,
                }, cancel_event=cancel_event)
                items, has_next = _extract_items(payload)
                for item in items:
                    if item.get("id"):
                        found[str(item["id"])] = item
                if not items or not has_next:
                    break
                offset += len(items)
        return list(found.values())

    def get_task(self, task_id: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(task_id.strip(), safe="")
        payload = self._request("GET", f"/tasks/{encoded}")
        return payload if isinstance(payload, dict) else {}

    def get_task_log(
        self,
        task_id: str,
        *,
        stop_before_ts_ms: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """
        Загружает лог задачи страницами limit=100 с курсором `before` (от новых записей к старым).
        Важно: YouGile API не принимает параметры `offset` и `since` в /tasks/{id}/log (HTTP 400).
        """
        encoded = urllib.parse.quote(task_id.strip(), safe="")
        entries: list[dict[str, Any]] = []
        before_ts: int | None = None
        limit = 100
        max_pages = 20  # Защита от бесконечного цикла (до 2000 записей на задачу)

        for _ in range(max_pages):
            if cancel_event and cancel_event.is_set():
                raise InterruptedError("Операция отменена пользователем.")
            query: dict[str, Any] = {"limit": limit}
            if before_ts is not None:
                query["before"] = before_ts
            payload = self._request(
                "GET",
                f"/tasks/{encoded}/log",
                query=query,
                cancel_event=cancel_event,
            )
            items, has_next = _extract_items(payload)
            if not items:
                break
            entries.extend(items)

            timestamps = [int(it.get("timestamp") or 0) for it in items if it.get("timestamp")]
            if not timestamps:
                break
            min_ts = min(timestamps)
            if stop_before_ts_ms is not None and min_ts < stop_before_ts_ms:
                break
            if not has_next or len(items) < limit:
                break
            if before_ts is not None and min_ts >= before_ts:
                break
            before_ts = min_ts

        return entries

    @staticmethod
    def fetch_companies(
        login: str,
        password: str,
        base_url: str = "https://yougile.com/api-v2",
    ) -> list[dict[str, Any]]:
        """Получает список компаний по email и паролю YouGile."""
        url = f"{base_url.strip().rstrip('/')}/auth/companies"
        payload = _raw_http_json("POST", url, body={"login": login.strip(), "password": password})
        items, _ = _extract_items(payload)
        return items

    @staticmethod
    def create_api_key(
        login: str,
        password: str,
        company_id: str,
        base_url: str = "https://yougile.com/api-v2",
    ) -> str:
        """Выпускает постоянный Bearer API-ключ для выбранной компании."""
        url = f"{base_url.strip().rstrip('/')}/auth/keys"
        payload = _raw_http_json(
            "POST",
            url,
            body={"login": login.strip(), "password": password, "companyId": company_id.strip()},
        )
        key = str(payload.get("key", "")).strip() if isinstance(payload, dict) else ""
        if not key:
            raise ConnectorError(f"YouGile API не вернул поле 'key'. Ответ: {payload}")
        return key
