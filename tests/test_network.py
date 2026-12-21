"""Проверки повторов сетевых запросов без обращения к YouGile."""

import ssl
import subprocess
import threading
import unittest
import urllib.error
from unittest.mock import patch
from pathlib import Path

from task_reporter.connectors.base import ConnectorError
from task_reporter.connectors.yougile import YouGileConnector


class NetworkRetryTests(unittest.TestCase):
    def setUp(self):
        transport = patch("task_reporter.connectors.yougile._system_curl_path", return_value=None)
        transport.start()
        self.addCleanup(transport.stop)

    def request_with_failure(self, failure, method="GET", cancel_event=None):
        client = YouGileConnector("тестовый-ключ")
        with patch("urllib.request.urlopen", side_effect=[failure, failure, failure]) as request:
            with patch("task_reporter.connectors.yougile.time.sleep"):
                with self.assertRaises((ConnectorError, InterruptedError)):
                    client._request(method, "/columns", cancel_event=cancel_event)
        return request.call_count

    def test_timeout_then_success(self):
        client = YouGileConnector("тестовый-ключ")
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError(TimeoutError("таймаут"))):
            try:
                from task_reporter.connectors.yougile import _raw_http_json
                _raw_http_json("GET", "https://example.test")
            except ConnectorError as exc:
                failure = exc
        with patch("task_reporter.connectors.yougile._raw_http_json", side_effect=[failure, {"content": []}]) as request:
            with patch("task_reporter.connectors.yougile.time.sleep"):
                self.assertEqual(client._request("GET", "/columns"), {"content": []})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(client.api_calls, 2)

    def test_network_retry_limit(self):
        for error in (TimeoutError(), urllib.error.URLError(TimeoutError()), ConnectionResetError()):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(self.request_with_failure(error), 3)

    def test_certificate_failure_is_not_retried(self):
        self.assertEqual(self.request_with_failure(urllib.error.URLError(ssl.SSLCertVerificationError())), 1)

    def test_post_timeout_is_not_retried(self):
        self.assertEqual(self.request_with_failure(TimeoutError(), method="POST"), 1)

    def test_cancel_during_retry(self):
        cancel = threading.Event()
        client = YouGileConnector("тестовый-ключ", status_callback=lambda _: cancel.set())
        with patch("urllib.request.urlopen", side_effect=TimeoutError()) as request:
            with self.assertRaises(InterruptedError):
                client._request("GET", "/columns", cancel_event=cancel)
        self.assertEqual(request.call_count, 1)


class WindowsTransportTests(unittest.TestCase):
    def call_transport(self, result, **kwargs):
        from task_reporter.connectors.yougile import _windows_http_json
        with patch("task_reporter.connectors.yougile.subprocess.run", return_value=result) as run:
            response = _windows_http_json(Path("curl.exe"), "GET", "https://example.test", api_key="секрет", body=None, timeout=30, **kwargs)
        return response, run.call_args

    def test_json_and_secret_in_stdin(self):
        response, call = self.call_transport(subprocess.CompletedProcess([], 0, b'{"content": []}\n200', b""))
        self.assertEqual(response, {"content": []})
        self.assertNotIn("секрет", " ".join(call.args[0]))
        self.assertIn("секрет".encode(), call.kwargs["input"])
        self.assertEqual(call.args[0][1], "--disable")
        self.assertNotIn("--insecure", call.args[0])

    def test_http_error_keeps_status(self):
        with self.assertRaises(ConnectorError) as error:
            self.call_transport(subprocess.CompletedProcess([], 0, b'{}\n429', b""))
        self.assertEqual(error.exception.status, 429)

    def test_timeout_is_retryable(self):
        with self.assertRaises(ConnectorError) as error:
            self.call_transport(subprocess.CompletedProcess([], 28, b"\n000", b""))
        self.assertIsInstance(error.exception.__cause__, ConnectionError)

    def test_certificate_error_is_not_retryable(self):
        with self.assertRaises(ConnectorError) as error:
            self.call_transport(subprocess.CompletedProcess([], 60, b"\n000", b"private"))
        self.assertIsNone(error.exception.__cause__)
        self.assertNotIn("private", str(error.exception))
