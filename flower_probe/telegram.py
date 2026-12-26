import asyncio
import json
import os
import re
import urllib.error
import urllib.request

from .config import log


def text_pages(text, limit=3500):
    blocks = text.split("\n\n")
    page = []
    size = 0
    for block in blocks:
        if len(block) > limit:
            if page:
                yield "\n\n".join(page)
                page = []
                size = 0
            chunk = []
            chunk_size = 0
            for line in block.splitlines():
                if chunk and chunk_size + len(line) + 1 > limit:
                    yield "\n".join(chunk)
                    chunk = []
                    chunk_size = 0
                chunk.append(line)
                chunk_size += len(line) + 1
            if chunk:
                yield "\n".join(chunk)
            continue
        sep = 2 if page else 0
        if page and size + sep + len(block) > limit:
            yield "\n\n".join(page)
            page = []
            size = 0
            sep = 0
        page.append(block)
        size += sep + len(block)
    if page:
        yield "\n\n".join(page)


class Telegram:
    def __init__(self):
        raw_chats = [item.strip() for item in os.environ["TG_CHAT_ID"].split(",") if item.strip()]
        if not raw_chats:
            raise ValueError("TG_CHAT_ID must contain at least one Telegram chat ID")
        self.chats = []
        for item in raw_chats:
            chat_id = int(item)
            if chat_id == 0:
                raise ValueError("TG_CHAT_ID entries must be non-zero Telegram chat IDs")
            if chat_id not in self.chats:
                self.chats.append(chat_id)
        self.chat = self.chats[0]
        self.admin = int(os.environ["TG_ADMIN_ID"])
        if self.admin <= 0:
            raise ValueError("TG_ADMIN_ID must be a private Telegram user ID")
        token = os.environ["TG_BOT_TOKEN"]
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise ValueError("Invalid TG_BOT_TOKEN format")
        self.url = f"https://api.telegram.org/bot{token}/"

    async def call(self, method, **data):
        def request():
            req = urllib.request.Request(
                self.url + method, json.dumps(data).encode(),
                {"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=40) as response:
                    return json.load(response)["result"], None
            except urllib.error.HTTPError as exc:
                detail = ""
                retry_after = None
                try:
                    body = json.loads(exc.read().decode("utf-8", "replace"))
                    desc = body.get("description", "")
                    if desc:
                        detail = f" ({desc})"
                    if exc.code == 429:
                        retry_after = body.get("parameters", {}).get("retry_after")
                except Exception:
                    pass
                return None, (f"Telegram {method} failed with HTTP {exc.code}{detail}", retry_after)
            except (OSError, ValueError, KeyError) as exc:
                return None, (f"Telegram {method} request failed: {type(exc).__name__}", None)

        for attempt in range(2):
            result, err = await asyncio.to_thread(request)
            if err is None:
                return result
            err_msg, retry_after = err
            if attempt == 0 and isinstance(retry_after, (int, float)) and 0 < retry_after <= 10:
                log("WARN", f"{err_msg}; retrying after {retry_after}s")
                await asyncio.sleep(retry_after)
                continue
            raise RuntimeError(err_msg)

    async def send(self, text, buttons=None, *, chat_id=None, reply_to=None):
        base = {
            "chat_id": self.admin if chat_id is None else chat_id,
            "parse_mode": "HTML",
        }
        if reply_to is not None:
            base["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        pages = list(text_pages(text))
        last_msg = None
        for index, page in enumerate(pages):
            data = dict(base)
            if buttons and index == len(pages) - 1:
                data["reply_markup"] = {"inline_keyboard": buttons}
            last_msg = await self.call("sendMessage", text=page, **data)
        return last_msg

    async def edit(self, chat_id, message_id, text, buttons=None):
        data = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if buttons is not None:
            data["reply_markup"] = {"inline_keyboard": buttons}
        try:
            return await self.call("editMessageText", **data)
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                return None
            raise

    async def edit_buttons(self, chat_id, message_id, buttons):
        if message_id is None:
            return None
        try:
            return await self.call(
                "editMessageReplyMarkup",
                chat_id=chat_id,
                message_id=message_id,
                reply_markup={"inline_keyboard": buttons},
            )
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                return None
            log("WARN", f"Edit buttons {message_id} in {chat_id} failed: {exc}")
            return None

    async def delete_message(self, chat_id, message_id):
        if message_id is None:
            return False
        try:
            await self.call("deleteMessage", chat_id=chat_id, message_id=message_id)
            return True
        except RuntimeError as exc:
            log("WARN", f"Delete message {message_id} in {chat_id} failed: {exc}")
            return False

    async def send_or_edit(self, text, buttons=None, *, chat_id=None, edit_msg_id=None, reply_to=None):
        target_chat = self.admin if chat_id is None else chat_id
        pages = list(text_pages(text))
        if edit_msg_id is not None and pages:
            try:
                if len(pages) == 1:
                    return await self.edit(target_chat, edit_msg_id, pages[0], buttons=buttons)
                await self.edit(target_chat, edit_msg_id, pages[0], buttons=None)
                last_msg = None
                for index, page in enumerate(pages[1:], 1):
                    page_buttons = buttons if index == len(pages) - 1 else None
                    last_msg = await self.send(
                        page,
                        buttons=page_buttons,
                        chat_id=target_chat,
                        reply_to=reply_to,
                    )
                return last_msg
            except RuntimeError as exc:
                log("WARN", f"Edit message {edit_msg_id} in {target_chat} failed, falling back to send: {exc}")
        return await self.send(text, buttons=buttons, chat_id=target_chat, reply_to=reply_to)
