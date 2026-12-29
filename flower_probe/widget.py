"""Snapshot v1 projection, outbound relay and read-only loopback/HTTP endpoint."""

import asyncio
import json
import re
import secrets
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from .config import APP_VERSION, BEIJING_TZ, WIDGET_API_MAX_HEADER_BYTES, WIDGET_PUSH_TIMEOUT, log
from .health import best_ranked_item
from .state import STATUS_PRIORITY, status_sort_key

WIDGET_API_TIMEOUT_SECONDS = 5
WIDGET_PUSH_RETRY_DELAYS = (2.0, 5.0)
_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HTTP_REASONS = {
    200: "OK",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    405: "Method Not Allowed",
    431: "Request Header Fields Too Large",
}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "Redirect refused", headers, fp)


_WIDGET_PUSH_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _extract_http_error_code(exc):
    try:
        raw = exc.read(1024)
    except Exception:
        return ""
    finally:
        try:
            exc.close()
        except Exception:
            pass
    if not raw:
        return ""
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    code = parsed.get("error")
    if isinstance(code, str) and _ERROR_CODE_RE.fullmatch(code):
        return code
    return ""


async def _write_widget_http_response(
    writer,
    status_code,
    payload_obj,
    *,
    head=False,
    extra_headers=None,
):
    reason_phrase = _HTTP_REASONS.get(status_code, "Error")
    body = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    header_lines = [
        f"HTTP/1.1 {status_code} {reason_phrase}",
        "Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(body)}",
        "Cache-Control: no-store",
    ]
    if extra_headers:
        for name, value in extra_headers.items():
            header_lines.append(f"{name}: {value}")
    header_lines.append("Connection: close")
    header = ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii")
    writer.write(header if head else header + body)
    await asyncio.wait_for(writer.drain(), timeout=WIDGET_API_TIMEOUT_SECONDS)


def short_widget_reason(result):
    if not isinstance(result, dict):
        return ""
    status = result.get("status", "offline")
    if status == "online":
        return ""
    if status == "degraded":
        raw = str(result.get("degraded_reason") or "")
        has_latency = ("延迟" in raw)
        has_loss = ("丢包" in raw)
        if has_latency and has_loss:
            return "延迟高·丢包"
        if has_loss:
            return "全段丢包"
        if has_latency:
            return "延迟升高"
        return "链路波动"
    if status == "unstable":
        return "复测未确认"
    if status == "error":
        return "探测异常"
    return "全段未连通"


# Only display text is eligible for projection. Never include raw exception messages.
_PRIVATE_TEXT = re.compile(
    r"""
    (?:\d{1,3}\.){3}\d{1,3}              # IPv4, including CIDR
    | :: | (?:[a-f0-9]{1,4}:){2}         # IPv6
    | [a-z0-9-]+\.[a-z]{2,} | [^\W_]+\.[^\W\d_]{2,}
    | (?:https?://|@|/ \d{1,3}\b)
    | (?<!\d)\.\d{1,3}(?!\d)             # final octet
    | (?: : | port | 端口 | tcp | udp | D\s*段 | 尾号 | ID ) [\s:=/#_-]* \d+
    | (?<!\d) \d{1,5} [\s:=/#_-]* (?: port | 端口 | tcp | udp ) (?![a-z0-9])
    | ^\s*\d{1,5}\s*$ | \d{6,}           # bare port or long numeric ID
    | token | bearer | [a-z0-9_-]{20,}
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _public_text(value, private_values):
    text = str(value or "")
    if any(unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"} for c in text):
        return ""
    normalized = unicodedata.normalize("NFKC", text).replace("。", ".")
    folded = normalized.casefold()
    if _PRIVATE_TEXT.search(normalized) or any(
        secret and unicodedata.normalize("NFKC", str(secret)).casefold() in folded
        for secret in private_values
    ):
        return ""
    return text.strip()


class WidgetService:
    def _widget_item(self, label, target, now_dt, private_values):
        res = self.state.get("results", {}).get(label)
        name = _public_text(target.get("name"), private_values)
        item = {
            "label": label,
            "name": name,
            "display_name": name or label,
            "status": "pending",
            "best_ms": None,
            "baseline_ms": None,
            "delta_pct": None,
            "online_ips": 0,
            "incident_sec": 0,
            "reason": "待探测",
            "ring24h": self.build_hourly_ring_str(label, now_dt),
            "probed_at": 0,
        }
        if not isinstance(res, dict):
            return item

        status = str(res.get("status") or "offline")
        item["status"] = status if status in STATUS_PRIORITY else "error"
        item["reason"] = short_widget_reason(res) if status in STATUS_PRIORITY else "探测异常"
        ranked = res.get("ranked") or []
        item["online_ips"] = len(ranked)
        best = best_ranked_item(ranked)
        baseline = self.state.get("baselines", {}).get(label)
        if baseline is None:
            baseline = res.get("baseline_ms")
        if best is not None:
            item["best_ms"] = round(float(best["ms"]), 2)
        if isinstance(baseline, (int, float)) and baseline > 0:
            item["baseline_ms"] = round(float(baseline), 2)
        if item["best_ms"] is not None and item["baseline_ms"]:
            delta = item["best_ms"] - item["baseline_ms"]
            item["delta_pct"] = round(delta / item["baseline_ms"] * 100.0, 1)

        if res.get("time"):
            try:
                item["probed_at"] = int(datetime.fromisoformat(res["time"]).timestamp())
            except (ValueError, TypeError):
                pass
        since = self.state.get("incident_since", {}).get(label)
        if status != "online" and since:
            try:
                elapsed = now_dt - datetime.fromisoformat(since)
                item["incident_sec"] = max(0, int(elapsed.total_seconds()))
            except (ValueError, TypeError):
                pass
        return item

    def _collect_private_values(self):
        values = []

        def add(raw, *, min_len=1):
            if raw is None:
                return
            text = unicodedata.normalize("NFKC", str(raw)).strip().casefold()
            if len(text) >= min_len:
                values.append(text)

        add(getattr(self, "widget_push_token", None))
        add(getattr(self, "widget_api_token", None))

        telegram = getattr(self, "telegram", None)
        if telegram is not None:
            add(getattr(telegram, "token", None))
            tg_url = getattr(telegram, "url", None)
            if isinstance(tg_url, str) and "/bot" in tg_url:
                token_part = tg_url.split("/bot", 1)[1].split("/", 1)[0]
                add(token_part)
            add(getattr(telegram, "admin", None), min_len=4)
            chats = getattr(telegram, "chats", None)
            if isinstance(chats, (list, tuple, set)):
                for chat in chats:
                    add(chat, min_len=4)

        domains = self.state.get("domains")
        if isinstance(domains, (list, tuple, set)):
            for domain in domains:
                if isinstance(domain, str):
                    add(domain)

        targets = self.state.get("targets")
        if isinstance(targets, dict):
            for target in targets.values():
                if isinstance(target, dict):
                    cidr = target.get("cidr")
                    if isinstance(cidr, str):
                        add(cidr)

        return tuple(dict.fromkeys(values))

    def build_widget_snapshot(self):
        now_dt = datetime.now(BEIJING_TZ)
        now_ts = int(now_dt.timestamp())
        targets = self.state.get("targets", {})
        summary = {"online": 0, "degraded": 0, "offline": 0, "disabled": 0, "total": 0}
        private_values = self._collect_private_values()
        items = []
        max_probed_at = 0
        for label, target in targets.items():
            if not target.get("enabled", True):
                summary["disabled"] += 1
                continue
            item = self._widget_item(label, target, now_dt, private_values)
            status = item["status"]
            if status == "online":
                summary["online"] += 1
            elif status in {"degraded", "unstable"}:
                summary["degraded"] += 1
            else:
                summary["offline"] += 1
            summary["total"] += 1
            max_probed_at = max(max_probed_at, item["probed_at"])
            items.append(item)

        # Sort by the original keys before replacing any sensitive legacy labels.
        order_map = self.target_order_map()
        items.sort(key=lambda item: status_sort_key(item["status"], item["label"], order_map))
        for item in items:
            if not _public_text(item["label"], private_values):
                alias = f"节点-{order_map[item['label']] + 1}"
                item["label"] = alias
                item["display_name"] = item["name"] or alias

        updated_at = self.last_probe_at or max_probed_at or now_ts
        updated_at_iso = datetime.fromtimestamp(updated_at, tz=BEIJING_TZ).isoformat(timespec="seconds")
        next_fast_at = int(self.next_fast_at.timestamp()) if self.next_fast_at is not None else None
        return {
            "schema": 1,
            "app": "flower-probe",
            "version": APP_VERSION,
            "updated_at": updated_at,
            "updated_at_iso": updated_at_iso,
            "fast_interval": self.fast_interval,
            "full_interval": self.interval,
            "next_fast_at": next_fast_at,
            "summary": summary,
            "targets": items,
        }

    def _post_widget_snapshot_sync(self, payload_bytes):
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": f"FlowerProbe/{APP_VERSION}",
        }
        if self.widget_push_token:
            headers["Authorization"] = f"Bearer {self.widget_push_token}"
        req = urllib.request.Request(
            self.widget_push_url,
            data=payload_bytes,
            headers=headers,
            method="POST",
        )
        with _WIDGET_PUSH_OPENER.open(req, timeout=WIDGET_PUSH_TIMEOUT) as resp:
            status = getattr(resp, "status", 200)
            resp.read(512)
            return status

    def _is_stopping(self):
        stop_event = getattr(self, "stop_requested", None)
        return bool(stop_event is not None and stop_event.is_set())

    async def _wait_retry_delay(self, delay):
        stop_event = getattr(self, "stop_requested", None)
        if stop_event is None:
            await asyncio.sleep(delay)
            return False
        if stop_event.is_set():
            return True
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
            return True
        except TimeoutError:
            return stop_event.is_set()

    def schedule_widget_push(self, reason=""):
        if not self.widget_push_url:
            return
        self.widget_push_dirty = True
        if self.widget_push_task and not self.widget_push_task.done():
            return
        self.widget_push_task = asyncio.create_task(self._widget_push_worker(reason))
        self.widget_push_task.add_done_callback(self.task_finished)

    async def _widget_push_worker(self, reason=""):
        async with self.widget_push_lock:
            while self.widget_push_dirty and not self._is_stopping():
                delays = WIDGET_PUSH_RETRY_DELAYS
                for attempt in range(len(delays) + 1):
                    if self._is_stopping():
                        return
                    self.widget_push_dirty = False
                    snapshot = self.build_widget_snapshot()
                    payload_bytes = json.dumps(
                        snapshot, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    retryable = False
                    try:
                        status = await asyncio.to_thread(
                            self._post_widget_snapshot_sync, payload_bytes
                        )
                    except urllib.error.HTTPError as exc:
                        err_code = _extract_http_error_code(exc)
                        detail = f" ({err_code})" if err_code else ""
                        retryable = exc.code >= 500
                        will_retry = retryable and attempt < len(delays) and not self._is_stopping()
                        suffix = f"; retrying in {delays[attempt]:g}s" if will_retry else ""
                        log("WARN", f"Widget snapshot push failed: HTTP {exc.code}{detail}{suffix}")
                    except OSError as exc:
                        retryable = True
                        will_retry = attempt < len(delays) and not self._is_stopping()
                        suffix = f"; retrying in {delays[attempt]:g}s" if will_retry else ""
                        log("WARN", f"Widget snapshot push failed: {type(exc).__name__}{suffix}")
                    except ValueError as exc:
                        log("WARN", f"Widget snapshot push failed: {type(exc).__name__}")
                        break
                    else:
                        log(
                            "INFO",
                            f"Widget snapshot pushed ({reason or 'update'}): HTTP {status} ({len(payload_bytes)}B)",
                        )
                        break

                    if not retryable or attempt >= len(delays):
                        break
                    if await self._wait_retry_delay(delays[attempt]):
                        return

    async def _handle_widget_http(self, reader, writer):
        try:
            try:
                raw = await asyncio.wait_for(
                    reader.readuntil(b"\r\n\r\n"),
                    timeout=WIDGET_API_TIMEOUT_SECONDS,
                )
            except asyncio.LimitOverrunError:
                await _write_widget_http_response(
                    writer,
                    431,
                    {"error": "request_header_fields_too_large"},
                )
                return
            lines = raw.decode("latin-1").split("\r\n")
            req_line = lines[0].split()
            method = req_line[0].upper() if req_line else ""
            is_head = (method == "HEAD")
            if len(raw) > WIDGET_API_MAX_HEADER_BYTES:
                await _write_widget_http_response(
                    writer,
                    431,
                    {"error": "request_header_fields_too_large"},
                    head=is_head,
                )
                return
            if len(req_line) < 2:
                await _write_widget_http_response(
                    writer,
                    400,
                    {"error": "bad_request"},
                    head=is_head,
                )
                return
            target_url = req_line[1]
            if method not in {"GET", "HEAD"}:
                await _write_widget_http_response(
                    writer,
                    405,
                    {"error": "method_not_allowed"},
                    extra_headers={"Allow": "GET, HEAD"},
                )
                return
            try:
                parsed = urllib.parse.urlsplit(target_url)
            except ValueError:
                await _write_widget_http_response(
                    writer,
                    400,
                    {"error": "bad_request"},
                    head=is_head,
                )
                return
            path = parsed.path or "/"
            if path == "/healthz":
                await _write_widget_http_response(
                    writer,
                    200,
                    {"ok": True, "version": APP_VERSION},
                    head=is_head,
                )
                return
            if path not in {"/", "/api/status"}:
                await _write_widget_http_response(
                    writer,
                    404,
                    {"error": "not_found"},
                    head=is_head,
                )
                return
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            auth_hdr = headers.get("authorization", "")
            auth_lower = auth_hdr.lower()
            if auth_lower == "bearer" or auth_lower.startswith(("bearer ", "bearer\t")):
                provided = auth_hdr[6:].strip()
            else:
                qs = urllib.parse.parse_qs(parsed.query)
                provided = qs["token"][0].strip() if qs.get("token") else ""
            if not provided or not secrets.compare_digest(
                provided.encode(), self.widget_api_token.encode()
            ):
                await _write_widget_http_response(
                    writer,
                    401,
                    {"error": "unauthorized"},
                    head=is_head,
                )
                return
            snapshot = self.build_widget_snapshot()
            await _write_widget_http_response(
                writer,
                200,
                snapshot,
                head=is_head,
            )
        except (TimeoutError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=WIDGET_API_TIMEOUT_SECONDS)
            except (TimeoutError, OSError):
                pass

    async def start_widget_api_server(self):
        if not self.widget_api_bind:
            return
        host, port = self.widget_api_bind
        self.widget_api_server = await asyncio.start_server(
            self._handle_widget_http,
            host=host,
            port=port,
            limit=WIDGET_API_MAX_HEADER_BYTES,
        )
        log("INFO", f"Widget read-only HTTP API listening on {host}:{port}")

    async def stop_widget_api_server(self):
        server = self.widget_api_server
        if server is not None:
            server.close()
            server.close_clients()
            await server.wait_closed()
            self.widget_api_server = None
