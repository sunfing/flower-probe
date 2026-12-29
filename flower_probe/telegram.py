import asyncio
import json
import os
import re
import urllib.error
import urllib.request

from .config import log


_SIMPLE_HTML_TAG_RE = re.compile(r"<(/?)(b|i|u|s|code|pre)>", re.IGNORECASE)
_HTML_ENTITY_RE = re.compile(r"&(?:#[0-9]{1,7}|#x[0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")


def _update_open_tags(open_tags, fragment):
    stack = list(open_tags)
    for match in _SIMPLE_HTML_TAG_RE.finditer(fragment):
        closing = bool(match.group(1))
        tag = match.group(2).lower()
        if not closing:
            stack.append(tag)
        else:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx] == tag:
                    del stack[idx]
                    break
    return stack


def _opening_tags(open_tags):
    return "".join(f"<{tag}>" for tag in open_tags)


def _closing_tags(open_tags):
    return "".join(f"</{tag}>" for tag in reversed(open_tags))


def _safe_split_index(line, pos, end, length):
    if end >= length:
        return length
    last_lt = line.rfind("<", pos, end)
    last_gt = line.rfind(">", pos, end)
    if last_lt > last_gt and last_lt > pos:
        next_gt = line.find(">", end, min(length, last_lt + 32))
        if next_gt != -1:
            end = last_lt
    search_start = max(pos, end - 12)
    last_amp = line.rfind("&", search_start, end)
    if last_amp > pos:
        match = _HTML_ENTITY_RE.match(line, last_amp)
        if match and match.end() > end:
            end = last_amp
    return end


def _split_oversized_line(line, limit, open_tags):
    pos = 0
    length = len(line)
    while pos < length:
        prefix = _opening_tags(open_tags)
        budget = limit - len(prefix)
        if budget <= 0:
            end = min(length, pos + max(1, limit))
            piece = line[pos:end]
            open_tags = _update_open_tags(open_tags, piece)
            yield prefix + piece + _closing_tags(open_tags), open_tags
            pos = end
            continue

        end = min(length, pos + budget)
        end = _safe_split_index(line, pos, end, length)
        candidate_tags = _update_open_tags(open_tags, line[pos:end])
        suffix = _closing_tags(candidate_tags)
        while end > pos and len(prefix) + (end - pos) + len(suffix) > limit:
            overflow = (len(prefix) + (end - pos) + len(suffix)) - limit
            end = max(pos, end - overflow)
            if end > pos:
                end = _safe_split_index(line, pos, end, length)
            candidate_tags = _update_open_tags(open_tags, line[pos:end])
            suffix = _closing_tags(candidate_tags)
        if end == pos:
            end = min(length, pos + 1)
            candidate_tags = _update_open_tags(open_tags, line[pos:end])
            suffix = _closing_tags(candidate_tags)
        yield prefix + line[pos:end] + suffix, candidate_tags
        open_tags = candidate_tags
        pos = end


def text_pages(text, limit=3500):
    blocks = text.split("\n\n")
    page = []
    page_open_tags = []
    page_prefix = ""
    size = 0

    def flush_page():
        nonlocal page, page_prefix, size
        out = page_prefix + "\n\n".join(page) + _closing_tags(page_open_tags)
        page = []
        page_prefix = _opening_tags(page_open_tags)
        size = 0
        return out

    for block in blocks:
        block_tags = _update_open_tags(page_open_tags, block)
        block_suffix = _closing_tags(block_tags)
        sep = 2 if page else 0
        if page and len(page_prefix) + size + sep + len(block) + len(block_suffix) <= limit:
            page.append(block)
            size += sep + len(block)
            page_open_tags = block_tags
            continue

        if page:
            yield flush_page()
            block_tags = _update_open_tags(page_open_tags, block)
            block_suffix = _closing_tags(block_tags)

        if len(page_prefix) + len(block) + len(block_suffix) <= limit:
            page = [block]
            size = len(block)
            page_open_tags = block_tags
            continue

        chunk = []
        chunk_prefix = _opening_tags(page_open_tags)
        chunk_size = 0
        for line in block.split("\n"):
            line_tags = _update_open_tags(page_open_tags, line)
            line_suffix = _closing_tags(line_tags)
            line_sep = 1 if chunk else 0
            if chunk and len(chunk_prefix) + chunk_size + line_sep + len(line) + len(line_suffix) <= limit:
                chunk.append(line)
                chunk_size += line_sep + len(line)
                page_open_tags = line_tags
                continue
            if chunk:
                yield chunk_prefix + "\n".join(chunk) + _closing_tags(page_open_tags)
                chunk = []
                chunk_prefix = _opening_tags(page_open_tags)
                chunk_size = 0
                line_tags = _update_open_tags(page_open_tags, line)
                line_suffix = _closing_tags(line_tags)
            if len(chunk_prefix) + len(line) + len(line_suffix) <= limit:
                chunk = [line]
                chunk_size = len(line)
                page_open_tags = line_tags
            else:
                for piece, new_tags in _split_oversized_line(line, limit, page_open_tags):
                    yield piece
                    page_open_tags = new_tags
                chunk_prefix = _opening_tags(page_open_tags)
        if chunk:
            yield chunk_prefix + "\n".join(chunk) + _closing_tags(page_open_tags)
        page_prefix = _opening_tags(page_open_tags)

    if page:
        yield flush_page()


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
                    if isinstance(body, dict):
                        desc = body.get("description", "")
                        if desc:
                            detail = f" ({desc})"
                        if exc.code == 429:
                            params = body.get("parameters")
                            if isinstance(params, dict):
                                retry_after = params.get("retry_after")
                except Exception:
                    pass
                finally:
                    try:
                        exc.close()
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
            if (
                attempt == 0
                and isinstance(retry_after, (int, float))
                and not isinstance(retry_after, bool)
                and 0 < retry_after <= 10
            ):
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
