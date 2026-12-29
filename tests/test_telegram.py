import io
import json
import os
import re
import unittest
import urllib.error
from html.parser import HTMLParser
from unittest.mock import AsyncMock, patch

from flower_probe.telegram import Telegram, text_pages


class _TagBalanceChecker(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.errors = []

    def handle_starttag(self, tag, attrs):
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"mismatched </{tag}> with stack {self.stack}")
        else:
            self.stack.pop()


def assert_balanced_html(testcase, page):
    parser = _TagBalanceChecker()
    parser.feed(page)
    parser.close()
    testcase.assertEqual(parser.errors, [], msg=f"HTML errors in page: {page!r}")
    testcase.assertEqual(parser.stack, [], msg=f"Unclosed tags in page: {page!r}")


class _FakeOkResponse:
    def __init__(self, result):
        self._raw = json.dumps({"ok": True, "result": result}).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_429(retry_after):
    payload = json.dumps(
        {
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests",
            "parameters": {"retry_after": retry_after},
        }
    ).encode("utf-8")
    return urllib.error.HTTPError(
        "https://api.telegram.org/bot1:dummy/sendMessage",
        429,
        "Too Many Requests",
        {},
        io.BytesIO(payload),
    )


class TelegramTests(unittest.IsolatedAsyncioTestCase):
    def test_text_pages_splits_oversized_single_line(self):
        raw = "x" * 125
        pages = list(text_pages(raw, limit=50))
        self.assertEqual(len(pages), 3)
        self.assertTrue(all(len(p) <= 50 for p in pages))
        self.assertEqual("".join(pages), raw)

    def test_text_pages_preserves_html_tags_on_oversized_single_line(self):
        raw = "<b>" + ("hello &amp; world " * 8) + "</b>"
        pages = list(text_pages(raw, limit=40))
        self.assertGreater(len(pages), 2)
        for page in pages:
            self.assertLessEqual(len(page), 40)
            assert_balanced_html(self, page)
            self.assertNotIn("&amp", page.replace("&amp;", ""))
        stripped = "".join(re.sub(r"</?b>", "", p) for p in pages)
        self.assertEqual(stripped, "hello &amp; world " * 8)

    def test_text_pages_balances_multiline_html_block_across_pages(self):
        block = "<b><i>line-1\nline-2\nline-3\nline-4</i></b>"
        pages = list(text_pages(block, limit=30))
        self.assertGreater(len(pages), 1)
        for page in pages:
            self.assertLessEqual(len(page), 30)
            assert_balanced_html(self, page)
        self.assertTrue(pages[0].endswith("</i></b>"))
        self.assertTrue(pages[1].startswith("<b><i>"))

    def test_text_pages_balances_code_tag_across_blocks(self):
        text = "<code>first block\n\nsecond block</code>"
        pages = list(text_pages(text, limit=26))
        self.assertEqual(len(pages), 2)
        for page in pages:
            self.assertLessEqual(len(page), 26)
            assert_balanced_html(self, page)
        self.assertEqual(pages[0], "<code>first block</code>")
        self.assertEqual(pages[1], "<code>second block</code>")

    @patch.dict(
        os.environ,
        {"TG_BOT_TOKEN": "1:dummy", "TG_CHAT_ID": "1", "TG_ADMIN_ID": "1"},
        clear=True,
    )
    async def test_call_retries_once_on_429_numeric_retry_after(self):
        tg = Telegram()
        responses = [_http_429(1.5), _FakeOkResponse({"message_id": 42})]

        def fake_urlopen(req, timeout=40):
            nxt = responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        with patch("flower_probe.telegram.urllib.request.urlopen", side_effect=fake_urlopen), \
                patch("flower_probe.telegram.asyncio.sleep", new=AsyncMock()) as sleep:
            result = await tg.call("sendMessage", chat_id=1, text="hi")
        self.assertEqual(result, {"message_id": 42})
        sleep.assert_awaited_once_with(1.5)

    @patch.dict(
        os.environ,
        {"TG_BOT_TOKEN": "1:dummy", "TG_CHAT_ID": "1", "TG_ADMIN_ID": "1"},
        clear=True,
    )
    async def test_call_ignores_bool_retry_after(self):
        tg = Telegram()
        with patch("flower_probe.telegram.urllib.request.urlopen", side_effect=_http_429(True)) as urlopen, \
                patch("flower_probe.telegram.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                await tg.call("sendMessage", chat_id=1, text="hi")
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_awaited()

    @patch.dict(
        os.environ,
        {"TG_BOT_TOKEN": "1:dummy", "TG_CHAT_ID": "1", "TG_ADMIN_ID": "1"},
        clear=True,
    )
    async def test_call_respects_retry_limit_and_max_wait(self):
        tg = Telegram()
        with patch(
            "flower_probe.telegram.urllib.request.urlopen",
            side_effect=[_http_429(1), _http_429(1)],
        ) as urlopen, patch("flower_probe.telegram.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                await tg.call("sendMessage", chat_id=1, text="hi")
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_awaited_once_with(1)

        with patch(
            "flower_probe.telegram.urllib.request.urlopen",
            side_effect=_http_429(30),
        ) as urlopen, patch("flower_probe.telegram.asyncio.sleep", new=AsyncMock()) as sleep:
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                await tg.call("sendMessage", chat_id=1, text="hi")
        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_awaited()
