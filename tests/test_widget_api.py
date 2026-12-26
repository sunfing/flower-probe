import asyncio
import json
import unittest
from unittest.mock import Mock

from flower_probe.widget import WidgetService


class WidgetAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.widget = WidgetService()
        self.widget.widget_api_bind = ("127.0.0.1", 0)
        self.widget.widget_api_token = "local-read"
        self.snapshot = {"app": "flower-probe", "schema": 1, "targets": []}
        self.widget.build_widget_snapshot = Mock(return_value=self.snapshot)
        await self.widget.start_widget_api_server()
        self.addAsyncCleanup(self.widget.stop_widget_api_server)
        self.address = self.widget.widget_api_server.sockets[0].getsockname()

    async def request(self, method, path, token=""):
        reader, writer = await asyncio.open_connection(*self.address)
        try:
            auth = f"Authorization: Bearer {token}\r\n" if token else ""
            writer.write(f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n{auth}\r\n".encode())
            await writer.drain()
            # Read raw bytes to detect forbidden HEAD bodies that HTTP clients discard.
            raw = await asyncio.wait_for(reader.read(), 2)
        finally:
            writer.close()
            await writer.wait_closed()
        header, body = raw.split(b"\r\n\r\n", 1)
        self.assertIn(b"Cache-Control: no-store", header)
        return int(header.split()[1]), header, body

    async def test_health_is_public(self):
        status, _, body = await self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "version": "1.7.0"})
        self.widget.build_widget_snapshot.assert_not_called()

    async def test_auth_before_snapshot(self):
        for path, token in (("/", ""), ("/api/status?token=wrong", ""), ("/api/status", "bad")):
            status, _, body = await self.request("GET", path, token)
            self.assertEqual(status, 401)
            self.assertEqual(json.loads(body), {"error": "unauthorized"})
        self.widget.build_widget_snapshot.assert_not_called()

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
