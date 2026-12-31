"""Telegram progress, result cards and notification delivery."""

import asyncio
import ipaddress
from datetime import datetime, timezone

from ..config import BEIJING_TZ, log
from .formatting import (
    build_notification_banner, cidr_fingerprint, describe_change_reason, esc,
    estimate_probe_seconds, format_duration, format_elapsed_cn, format_eta,
    format_today_summary, report_lines,
)


class ProbePresentation:
    def incident_duration_text(self, label, ref_time=None):
        since_iso = self.core.state.get("incident_since", {}).get(label)
        if not since_iso:
            return ""
        try:
            since_dt = datetime.fromisoformat(since_iso)
        except ValueError:
            return ""
        now_dt = ref_time or datetime.now(timezone.utc)
        elapsed = (now_dt - since_dt).total_seconds()
        if elapsed < 60:
            return ""
        return format_elapsed_cn(elapsed)

    async def show_probe_progress(self, reply_chat_id, progress_msg_id, labels, idx, completed, elapsed):
        target_chat = self.core.telegram.admin if reply_chat_id is None else reply_chat_id
        total = len(labels)
        colors = {"online": "🟢", "degraded": "🟡", "unstable": "🟡", "error": "⚠️"}
        done_badges = [f"{colors.get(status, '🔴')} {esc(label)}" for label, status in completed]
        elapsed_now = format_duration(elapsed)
        next_label = esc(labels[idx])
        try:
            await self.core.telegram.edit(
                target_chat,
                progress_msg_id,
                f"🚀 <b>正在探测入口 ({idx}/{total} · 已耗时 {elapsed_now})</b>\n"
                f"{' · '.join(done_badges)} · ⏳ {next_label}",
            )
        except RuntimeError:
            pass

    async def show_empty_probe(self, reply_chat_id, progress_msg_id, elapsed, stale):
        target_chat = self.core.telegram.admin if reply_chat_id is None else reply_chat_id
        reason = "期间目标配置已变更" if stale else "无有效结果"
        try:
            await self.core.telegram.edit(
                target_chat,
                progress_msg_id,
                f"ℹ️ <b>探测已结束</b>（耗时 {format_duration(elapsed)}，{reason}）",
            )
        except RuntimeError:
            pass

    @staticmethod
    def _probe_banner(current_events, manual, elapsed):
        if manual:
            if len(current_events) > 1:
                counts = {"online": 0, "fluctuating": 0, "offline": 0, "error": 0}
                for _, res, _, _, _, _ in current_events:
                    st = res.get("status", "offline")
                    if st == "online":
                        counts["online"] += 1
                    elif st in {"degraded", "unstable"}:
                        counts["fluctuating"] += 1
                    elif st == "error":
                        counts["error"] += 1
                    else:
                        counts["offline"] += 1
                badges = [
                    part for part in (
                        f"🟢 在线 {counts['online']}" if counts["online"] else "",
                        f"🟡 波动 {counts['fluctuating']}" if counts["fluctuating"] else "",
                        f"🔴 离线 {counts['offline']}" if counts["offline"] else "",
                        f"⚠️ 异常 {counts['error']}" if counts["error"] else "",
                    ) if part
                ]
                banner = (
                    f"🔎 <b>手动探测结果</b>（耗时 {format_duration(elapsed)}）\n"
                    f"{' · '.join(badges)}"
                )
            else:
                banner = f"🔎 <b>手动探测结果</b>（耗时 {format_duration(elapsed)}）"
        else:
            banner = build_notification_banner(current_events)
        return banner

    def _probe_report(self, current_events, manual, elapsed):
        banner = self._probe_banner(current_events, manual, elapsed)
        blocks = [banner]
        baselines = self.core.state.get("baselines", {})
        pinned_ips = self.core.state.get("pinned_ips", {})
        for label, result, _, change_reason, prev_key, meta in current_events:
            target = self.core.state["targets"].get(label, {})
            new_ips_for_card = (
                (meta or {}).get("added_ips")
                if not manual and (meta or {}).get("added_ips") and result.get("status") in {"online", "degraded"}
                else None
            )
            raw_today = (meta or {}).get("today_summary")
            if raw_today is None and hasattr(self.core, "today_summary"):
                raw_today = self.core.today_summary(label)
            today_text = format_today_summary(
                raw_today,
                mode="status" if manual else "alert",
                curr_status=result.get("status", ""),
                prev_status=prev_key[0] if prev_key else "",
            )
            blocks.append("\n".join(report_lines(
                label, result,
                enabled=target.get("enabled", True),
                name=target.get("name", ""),
                change_reason=change_reason,
                baseline_ms=baselines.get(label),
                incident_duration=self.incident_duration_text(label),
                pinned_ip=pinned_ips.get(label),
                new_ips=new_ips_for_card,
                today_summary=today_text,
            )))
        blocks.append(f"🕒 <i>{datetime.now(BEIJING_TZ):%Y-%m-%d %H:%M:%S} (UTC+8)</i>")
        return "\n\n".join(blocks)

    @staticmethod
    def _probe_buttons(current_events, manual):
        manual_buttons = None
        alert_buttons = None
        if manual:
            if len(current_events) == 1:
                label = current_events[0][0]
                manual_buttons = [
                    [
                        {"text": "🔄 重测", "callback_data": f"probe:{label}"},
                        {"text": "⚙️ 入口详情", "callback_data": f"view:{label}"},
                    ],
                    [
                        {"text": "📡 入口状态", "callback_data": "status"},
                        {"text": "❌ 关闭", "callback_data": "close"},
                    ],
                ]
            else:
                manual_buttons = [
                    [
                        {"text": "🔄 重测", "callback_data": "probe_all"},
                        {"text": "📡 入口状态", "callback_data": "status"},
                    ],
                    [
                        {"text": "🏠 控制面板", "callback_data": "panel"},
                        {"text": "❌ 关闭", "callback_data": "close"},
                    ],
                ]
        else:
            pin_rows = []
            for label, result, _, _, _, meta in current_events:
                best_ip = (meta or {}).get("best_ip")
                if (meta or {}).get("pinned_lost") and best_ip and result.get("status") in {"online", "degraded"}:
                    best_host = int(ipaddress.IPv4Address(best_ip)) % 256
                    btn_text = (
                        f"📌 改钉当前最优 {best_ip}"
                        if len(current_events) == 1
                        else f"📌 {label} 改钉最优 {best_ip}"
                    )
                    cidr_fp = cidr_fingerprint(result.get("cidr", ""))
                    pin_rows.append([{
                        "text": btn_text,
                        "callback_data": f"pin_alert:{label}:{best_host}:{cidr_fp}",
                    }])
            if pin_rows:
                alert_buttons = pin_rows
        return manual_buttons if manual else alert_buttons

    async def deliver_probe_events(self, events, manual, elapsed, reply_chat_id, progress_msg_id, reply_to):
        target_chat = self.core.telegram.admin if reply_chat_id is None else reply_chat_id
        recipients = [target_chat] if manual else list(self.core.telegram.chats)
        current_events = []
        for event in events:
            reason = "" if manual else describe_change_reason(
                event.previous, event.current,
                duration_text=(
                    format_elapsed_cn(event.recovered_seconds) if event.recovered_seconds is not None else ""
                ),
                meta=event.meta,
            )
            current_events.append((event.label, event.result, event.current, reason, event.previous, event.meta))
        report = self._probe_report(current_events, manual, elapsed)
        buttons = self._probe_buttons(current_events, manual)
        delivered = False
        event_labels = ",".join(lbl for lbl, _, _, _, _, _ in current_events)
        for recipient in recipients:
            try:
                if manual:
                    await self.core.telegram.send_or_edit(
                        report,
                        buttons=buttons,
                        chat_id=recipient,
                        edit_msg_id=progress_msg_id,
                        reply_to=reply_to,
                    )
                else:
                    await self.core.telegram.send(report, buttons=buttons, chat_id=recipient)
                delivered = True
                log("INFO", f"Notified {recipient} for [{event_labels}]")
            except RuntimeError as exc:
                log("ERROR", f"Notify {recipient} failed for [{event_labels}]: {exc}")
        return delivered

    async def start_probe_manual(self, label=None, *, chat_id=None, reply_to=None):
        target_chat = self.core.telegram.admin if chat_id is None else chat_id
        if self.core.is_probe_busy():
            await self.core.telegram.send("⏳ 上一轮仍在探测中，请稍候。", chat_id=target_chat, reply_to=reply_to)
            return
        labels = [label] if label else [
            name for name, target in self.core.state["targets"].items()
            if target.get("enabled", True)
        ]
        if not labels:
            await self.core.telegram.send("ℹ️ 当前没有启用的入口。", chat_id=target_chat, reply_to=reply_to)
            return
        self.core._probe_starting = True
        try:
            eta = format_eta(estimate_probe_seconds(len(labels)))
            scope_text = f"入口 <b>{esc(label)}</b>" if label else f" {len(labels)} 个入口"
            progress_msg = await self.core.telegram.send(
                f"🚀 已开始探测{scope_text}（预计{eta}），完成后将在此更新结果。",
                chat_id=target_chat,
                reply_to=reply_to,
            )
            msg_id = progress_msg.get("message_id") if isinstance(progress_msg, dict) else None
            self.core.probe_task = asyncio.create_task(
                self.core.probe(
                    labels,
                    manual=True,
                    mode="full",
                    reply_chat_id=target_chat,
                    reply_to=reply_to,
                    progress_msg_id=msg_id,
                )
            )
            self.core.probe_task.add_done_callback(self.core.task_finished)
        finally:
            self.core._probe_starting = False
