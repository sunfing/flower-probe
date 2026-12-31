import asyncio
import io
import json
import unittest
import urllib.error
from unittest.mock import Mock, patch

from flower_probe.config import WIDGET_API_MAX_HEADER_BYTES
from flower_probe.widget import WidgetService


class WidgetAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.widget = WidgetService()
        self.widget.widget_api_bind = ("127.0.0.1", 0)
        self.widget.widget_api_token = "local-read"
        self.widget.widget_push_lock = asyncio.Lock()
        self.widget.widget_push_dirty = False
        self.widget.stop_requested = asyncio.Event()
        self.snapshot = {"app": "flower-probe", "schema": 1, "targets": []}
        self.widget.build_widget_snapshot = Mock(return_value=self.snapshot)
        await self.widget.start_widget_api_server()
        self.addAsyncCleanup(self.widget.stop_widget_api_server)
        self.address = self.widget.widget_api_server.sockets[0].getsockname()

    async def raw_request(self, payload):
        reader, writer = await asyncio.open_connection(*self.address)
        try:
            writer.write(payload)
            await writer.drain()
            raw = await asyncio.wait_for(reader.read(), 2)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        header, body = raw.split(b"\r\n\r\n", 1)
        self.assertIn(b"Cache-Control: no-store", header)
        return int(header.split()[1]), header, body

    async def request(self, method, path, token="", extra_headers=""):
        auth = f"Authorization: Bearer {token}\r\n" if token else ""
        payload = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n{auth}{extra_headers}\r\n".encode()
        return await self.raw_request(payload)

    async def test_health_is_public(self):
        status, _, body = await self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "version": "1.7.2"})
        self.widget.build_widget_snapshot.assert_not_called()

    async def test_auth_before_snapshot(self):
        for path, token in (("/", ""), ("/api/status?token=wrong", ""), ("/api/status", "bad")):
            status, _, body = await self.request("GET", path, token)
            self.assertEqual(status, 401)
            self.assertEqual(json.loads(body), {"error": "unauthorized"})
        self.widget.build_widget_snapshot.assert_not_called()

    async def test_empty_bearer_fails_closed_without_query_fallback(self):
        for auth_header in ("Authorization: Bearer   \r\n", "Authorization: bearer   \r\n", "Authorization: Bearer\r\n"):
            with self.subTest(auth_header=auth_header):
                status, _, body = await self.request(
                    "GET", "/api/status?token=local-read", extra_headers=auth_header
                )
                self.assertEqual(status, 401)
                self.assertEqual(json.loads(body), {"error": "unauthorized"})
        self.widget.build_widget_snapshot.assert_not_called()

    async def test_method_not_allowed_includes_allow_header(self):
        status, header, body = await self.request("POST", "/api/status", "local-read")
        self.assertEqual(status, 405)
        self.assertIn(b"Allow: GET, HEAD", header)
        self.assertEqual(json.loads(body), {"error": "method_not_allowed"})
        self.widget.build_widget_snapshot.assert_not_called()

    async def test_oversized_headers_return_431(self):
        oversized = (
            b"GET /healthz HTTP/1.1\r\nHost: localhost\r\nX-Pad: "
            + b"a" * (WIDGET_API_MAX_HEADER_BYTES + 1024)
            + b"\r\n\r\n"
        )
        status, _, body = await self.raw_request(oversized)
        self.assertEqual(status, 431)
        self.assertEqual(json.loads(body), {"error": "request_header_fields_too_large"})

    async def test_bearer_and_query(self):
        for path, token in (("/api/status", "local-read"), ("/?token=local-read", "")):
            status, _, body = await self.request("GET", path, token)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), self.snapshot)

    async def test_head_headers_and_empty_body(self):
        for path, token in (("/healthz", ""), ("/api/status", ""), ("/", "local-read"),
                            ("/api/status?token=local-read", ""), ("/missing", "")):
            with self.subTest(path=path):
                status, headers, _ = await self.request("GET", path, token)
                self.assertEqual(await self.request("HEAD", path, token), (status, headers, b""))

    async def test_stop_closes_partial_requests(self):
        reader, writer = await asyncio.open_connection(*self.address)
        try:
            writer.write(b"GET /healthz HTTP/1.1\r\n")
            await writer.drain()
            await asyncio.wait_for(self.widget.stop_widget_api_server(), 2)
            self.assertIsNone(self.widget.widget_api_server)
            try:
                self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
            except ConnectionResetError:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionResetError:
                pass

    async def test_push_worker_retries_transient_errors_and_sanitizes_logs(self):
        sent_payloads = []
        seq = [0]

        def fake_post(payload_bytes):
            sent_payloads.append(json.loads(payload_bytes.decode("utf-8")))
            seq[0] += 1
            if seq[0] == 1:
                self.widget.widget_push_dirty = True
                raise urllib.error.HTTPError(
                    "http://127.0.0.1/api/push",
                    503,
                    "Service Unavailable",
                    hdrs={},
                    fp=io.BytesIO(b"<html>upstream SECRET_BODY</html>"),
                )
            if seq[0] == 2:
                raise OSError("temporary network glitch")
            return 200

        snapshots = [
            {"app": "flower-probe", "schema": 1, "targets": [], "seq": 1},
            {"app": "flower-probe", "schema": 1, "targets": [], "seq": 2},
            {"app": "flower-probe", "schema": 1, "targets": [], "seq": 3},
        ]
        self.widget.build_widget_snapshot = Mock(side_effect=snapshots)
        self.widget._post_widget_snapshot_sync = Mock(side_effect=fake_post)
        self.widget.widget_push_dirty = True

        with (
            patch("flower_probe.widget.WIDGET_PUSH_RETRY_DELAYS", (0.01, 0.01)),
            patch("flower_probe.widget.log") as mock_log,
        ):
            await self.widget._widget_push_worker(reason="test")

        self.assertEqual(len(sent_payloads), 3)
        self.assertEqual([item["seq"] for item in sent_payloads], [1, 2, 3])
        logged = "\n".join(call.args[1] for call in mock_log.call_args_list)
        self.assertNotIn("SECRET_BODY", logged)
        self.assertIn("HTTP 503", logged)

    async def test_push_worker_logs_json_error_code_and_does_not_retry_4xx(self):
        def fake_post(_payload_bytes):
            raise urllib.error.HTTPError(
                "http://127.0.0.1/api/push",
                401,
                "Unauthorized",
                hdrs={},
                fp=io.BytesIO(b'{"error":"unauthorized","detail":"should_not_log"}'),
            )

        self.widget._post_widget_snapshot_sync = Mock(side_effect=fake_post)
        self.widget.widget_push_dirty = True

        with (
            patch("flower_probe.widget.WIDGET_PUSH_RETRY_DELAYS", (0.01, 0.01)),
            patch("flower_probe.widget.log") as mock_log,
        ):
            await self.widget._widget_push_worker(reason="test")

        self.assertEqual(self.widget._post_widget_snapshot_sync.call_count, 1)
        logged = "\n".join(call.args[1] for call in mock_log.call_args_list)
        self.assertIn("HTTP 401 (unauthorized)", logged)
        self.assertNotIn("should_not_log", logged)

    async def test_push_worker_stops_immediately_during_backoff(self):
        def fake_post(_payload_bytes):
            raise OSError("network down")

        self.widget._post_widget_snapshot_sync = Mock(side_effect=fake_post)
        self.widget.widget_push_dirty = True

        with (
            patch("flower_probe.widget.WIDGET_PUSH_RETRY_DELAYS", (30.0, 30.0)),
            patch("flower_probe.widget.log"),
        ):
            task = asyncio.create_task(self.widget._widget_push_worker(reason="test"))
            await asyncio.sleep(0.05)
            self.widget.stop_requested.set()
            await asyncio.wait_for(task, 1.0)

        self.assertEqual(self.widget._post_widget_snapshot_sync.call_count, 1)

    async def test_push_refuses_redirect_without_leaking_token(self):
        seen = []

        async def handle_redirect_server(reader, writer):
            try:
                raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
                lines = raw.decode("latin-1").split("\r\n")
                path = lines[0].split()[1]
                headers = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                content_len = int(headers.get("content-length", "0"))
                if content_len > 0:
                    await asyncio.wait_for(reader.readexactly(content_len), 2)
                seen.append((path, headers.get("authorization", "")))
                if path == "/redirect":
                    resp = (
                        f"HTTP/1.1 302 Found\r\n"
                        f"Location: http://127.0.0.1:{redirect_port}/leaked\r\n"
                        f"Content-Length: 0\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii")
                else:
                    resp = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
                writer.write(resp)
                await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass

        server = await asyncio.start_server(handle_redirect_server, "127.0.0.1", 0)
        redirect_port = server.sockets[0].getsockname()[1]
        try:
            self.widget.widget_push_url = f"http://127.0.0.1:{redirect_port}/redirect"
            self.widget.widget_push_token = "secret-push-token"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                await asyncio.to_thread(self.widget._post_widget_snapshot_sync, b"{}")
            self.assertEqual(ctx.exception.code, 302)
            ctx.exception.close()
            self.assertEqual(seen, [("/redirect", "Bearer secret-push-token")])

            self.widget.widget_push_dirty = True
            with (
                patch("flower_probe.widget.WIDGET_PUSH_RETRY_DELAYS", (0.01, 0.01)),
                patch("flower_probe.widget.log") as mock_log,
            ):
                await self.widget._widget_push_worker(reason="redirect-test")
            self.assertEqual(len(seen), 2)
            self.assertTrue(all(path == "/redirect" for path, _ in seen))
            logged = "\n".join(call.args[1] for call in mock_log.call_args_list)
            self.assertIn("HTTP 302", logged)
        finally:
            server.close()
            await server.wait_closed()
