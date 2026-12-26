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
    if _PRIVATE_TEXT.search(normalized) or any(secret in normalized for secret in private_values):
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

    def build_widget_snapshot(self):
        now_dt = datetime.now(BEIJING_TZ)
        now_ts = int(now_dt.timestamp())
        targets = self.state.get("targets", {})
        summary = {"online": 0, "degraded": 0, "offline": 0, "disabled": 0, "total": 0}
        private_values = tuple(value for value in (self.widget_push_token, self.widget_api_token) if value)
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
        with urllib.request.urlopen(req, timeout=WIDGET_PUSH_TIMEOUT) as resp:
            status = getattr(resp, "status", 200)
            resp.read(512)
            return status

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
            while self.widget_push_dirty:
                self.widget_push_dirty = False
                snapshot = self.build_widget_snapshot()
                payload_bytes = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                try:
                    status = await asyncio.to_thread(self._post_widget_snapshot_sync, payload_bytes)
                    log(
                        "INFO",
                        f"Widget snapshot pushed ({reason or 'update'}): HTTP {status} ({len(payload_bytes)}B)",
                    )
                except urllib.error.HTTPError as exc:
                    body = ""
                    try:
                        body = exc.read(200).decode("utf-8", "replace").strip()
                    except Exception:
                        pass
                    detail = f" ({body})" if body else ""
                    log("WARN", f"Widget snapshot push failed: HTTP {exc.code}{detail}")
                except (OSError, ValueError) as exc:
                    log("WARN", f"Widget snapshot push failed: {type(exc).__name__}: {exc}")

    async def _handle_widget_http(self, reader, writer):
        async def send_json(status_code, reason_phrase, payload_obj):
            body = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            header = (
                f"HTTP/1.1 {status_code} {reason_phrase}\r\n"
                f"Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Cache-Control: no-store\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")

            writer.write(header if method == "HEAD" else header + body)
            await writer.drain()

        method = ""
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            lines = raw.decode("latin-1").split("\r\n")
            req_line = lines[0].split()
            method = req_line[0].upper() if req_line else ""
            if len(raw) > WIDGET_API_MAX_HEADER_BYTES:
                await send_json(431, "Request Header Fields Too Large", {"error": "headers_too_large"})
                return
            if len(req_line) < 2:
                await send_json(400, "Bad Request", {"error": "bad_request"})
                return
            target_url = req_line[1]
            if method not in {"GET", "HEAD"}:
                await send_json(405, "Method Not Allowed", {"error": "method_not_allowed"})
                return
            try:
                parsed = urllib.parse.urlsplit(target_url)
            except ValueError:
                await send_json(400, "Bad Request", {"error": "bad_request"})
                return
            path = parsed.path or "/"
            if path == "/healthz":
                await send_json(200, "OK", {"ok": True, "version": APP_VERSION})
                return
            if path not in {"/", "/api/status"}:
                await send_json(404, "Not Found", {"error": "not_found"})
                return
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            provided = ""
            auth_hdr = headers.get("authorization", "")
            if auth_hdr.lower().startswith("bearer "):
                provided = auth_hdr[7:].strip()
            if not provided:
                qs = urllib.parse.parse_qs(parsed.query)
                if qs.get("token"):
                    provided = qs["token"][0].strip()
            if not provided or not secrets.compare_digest(
                provided.encode(), self.widget_api_token.encode()
            ):
                await send_json(401, "Unauthorized", {"error": "unauthorized"})
                return
            snapshot = self.build_widget_snapshot()
            await send_json(200, "OK", snapshot)
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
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
