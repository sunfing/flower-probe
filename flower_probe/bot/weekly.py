from datetime import datetime, timezone

from ..config import BEIJING_TZ
from ..weekly import weekly_stats
from .formatting import format_elapsed_cn, format_ring_12_emoji, target_title_html


def _active_card(label, target, acc, avail_pct, avg_ms, ring24h=""):
    paused_tag = " <i>[已暂停]</i>" if not target.get("enabled", True) else ""
    if avail_pct >= 99.0 and acc["degraded_count"] == 0 and acc["degraded_sec"] < 300:
        icon = "🟢"
    elif avail_pct >= 90.0:
        icon = "🟡"
    else:
        icon = "🔴"
    title = target_title_html(label, target)
    card = [f"{icon} {title}{paused_tag} · 可用 <b>{avail_pct:.1f}%</b>"]
    if avg_ms is not None:
        range_text = ""
        if acc["min_ms"] is not None and acc["max_ms"] is not None:
            range_text = f"（{acc['min_ms']:.1f}–{acc['max_ms']:.1f} ms）"
        card.append(f"├ ⏱ 均 <b>{avg_ms:.1f} ms</b>{range_text}")
    event_parts = []
    deg_dur = format_elapsed_cn(acc["degraded_sec"]) if acc["degraded_sec"] >= 60 else ""
    out_dur = format_elapsed_cn(acc["downtime_sec"]) if acc["downtime_sec"] >= 60 else ""
    if acc["degraded_count"] > 0 or deg_dur:
        deg_label = f"波动 {acc['degraded_count']} 次"
        if deg_dur:
            deg_label += f" ({deg_dur})"
        event_parts.append(deg_label)
    else:
        event_parts.append("波动 0 次")
    if acc.get("unstable", 0) > 0:
        event_parts.append(f"不稳定 {acc['unstable']} 次")
    if acc["outage_count"] > 0 or out_dur:
        out_label = f"离线 {acc['outage_count']} 次"
        if out_dur:
            out_label += f" ({out_dur})"
        event_parts.append(out_label)
    event_parts.append(f"IP 变动 {acc['ip_changes']} 次")
    ring_bar = format_ring_12_emoji(ring24h)
    if ring_bar:
        card.append(f"├ 📊 {' · '.join(event_parts)}")
        card.append(f"└ 📈 近24h：{ring_bar}")
    else:
        card.append(f"└ 📊 {' · '.join(event_parts)}")
    return "\n".join(card)


class WeeklyReport:
    def build_weekly_report(self, mode="rolling", ref_time=None):
        now_bj = (ref_time or datetime.now(BEIJING_TZ)).astimezone(BEIJING_TZ)
        start_date, end_date, day_keys = self.core.weekly_period_days(mode=mode, ref_time=now_bj)
        stats = weekly_stats(self.core.state, day_keys)

        title_text = "Flower Probe · 每周总结" if mode == "scheduled" else "Flower Probe · 近 7 日统计"
        period_str = f"{start_date:%m-%d} ~ {end_date:%m-%d}"
        if stats.total_checks == 0:
            return (
                f"📊 <b>{title_text}</b>\n"
                f"📅 {period_str}\n\n"
                "暂无周期统计数据，将在后续定时探测后自动累计。\n\n"
                f"🕒 <i>{now_bj:%Y-%m-%d %H:%M:%S} (UTC+8)</i>",
                0,
            )

        blocks = [self._weekly_header(title_text, period_str, start_date, stats)]
        blocks.extend(
            _active_card(
                *row,
                ring24h=self.core.build_hourly_ring_str(row[0], ref_bj=now_bj),
            )
            for row in stats.active_rows
        )
        long_offline_rows = stats.long_offline_rows
        if stats.long_offline_rows:
            off_lines = ["🔴 <b>持续离线入口</b>"]
            for idx, (label, target, _) in enumerate(long_offline_rows):
                branch = "└" if idx == len(long_offline_rows) - 1 else "├"
                title = target_title_html(label, target)
                dur = self.incident_duration_text(label, ref_time=now_bj.astimezone(timezone.utc))
                suffix = f" · 已持续 {dur}" if dur else " · 区间内无在线记录"
                off_lines.append(f"{branch} {title}{suffix}")
            blocks.append("\n".join(off_lines))

        blocks.append(f"🕒 <i>{now_bj:%Y-%m-%d %H:%M:%S} (UTC+8)</i>")
        return "\n\n".join(blocks), stats.total_checks

    def _weekly_header(self, title_text, period_str, start_date, stats):
        header_lines = [f"📊 <b>{title_text}</b>"]
        sub_parts = [f"📅 {period_str}"]
        stats_since = self.core.state.get("stats_since", "")
        if stats_since:
            try:
                since_bj = datetime.fromisoformat(stats_since).astimezone(BEIJING_TZ)
                if since_bj.date() > start_date:
                    sub_parts.append(f"统计自 {since_bj:%m-%d %H:%M}")
            except ValueError:
                pass
        header_lines.append(" · ".join(sub_parts))

        summary_badges = []
        if stats.availability is not None:
            summary_badges.append(f"在线入口可用 {stats.availability:.1f}%")
        summary_badges.append(f"波动 {stats.degraded_events} 次")
        summary_badges.append(f"离线 {stats.outage_events} 次")
        summary_badges.append(f"IP 变动 {stats.ip_changes} 次")
        if stats.long_offline_rows:
            summary_badges.append(f"持续离线 {len(stats.long_offline_rows)} 个")
        header_lines.append(" · ".join(summary_badges))
        return "\n".join(header_lines)
