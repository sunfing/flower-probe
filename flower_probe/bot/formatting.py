import hashlib
import html
import ipaddress
from datetime import datetime

from ..config import (
    BEIJING_TZ, CHECK_TIMEOUT, CONCURRENCY, INPUT_TIMEOUT_SECONDS, WIDGET_STATUS_SEVERITY,
)
from ..health import best_ranked_item, ip_sort_key, notified_ips


ADMIN_COMMANDS = {
    "status": "📡 查看入口状态",
    "probe": "🔎 立即全量探测",
    "discover": "🧭 立即发现网段",
    "targets": "⚙️ 管理探测入口",
    "domains": "🌐 管理发现域名",
    "access": "🔐 查看访问权限",
    "authorize": "👤 管理用户授权",
    "allowgroup": "👥 管理群组授权",
    "start": "🏠 打开管理面板",
    "cancel": "✖️ 取消当前操作",
    "help": "📖 查看命令说明",
}
READ_COMMANDS = {
    "status": ADMIN_COMMANDS["status"],
    "help": ADMIN_COMMANDS["help"],
}
def _group_command_desc(desc, role_tag):
    emoji, sep, rest = desc.partition(" ")
    if not sep:
        return f"[{role_tag}] {desc}"
    return f"{emoji} [{role_tag}] {rest}"


GROUP_ADMIN_COMMANDS = {
    name: _group_command_desc(desc, "访客" if name in READ_COMMANDS else "管理")
    for name, desc in ADMIN_COMMANDS.items()
}
ACCESS_COMMANDS = {
    "authorize": (
        "authorized_users",
        "用法：/authorize 用户ID/@用户名 [备注]，或在群里引用回复发 /authorize [备注]（无备注自动切换授权/撤销，带备注授权或改备注）",
    ),
    "allowgroup": (
        "authorized_groups",
        "用法：/allowgroup 群组ID/@群用户名 [备注]，或在群内直发 /allowgroup [备注]（无备注自动切换授权/撤销，带备注授权或改备注）",
    ),
}
CANCEL_BUTTON = [[{"text": "✖️ 取消", "callback_data": "cancel"}]]
ADMIN_STATUS_BUTTONS = [
    [
        {"text": "🔄 刷新", "callback_data": "status_refresh"},
        {"text": "🔎 立即探测", "callback_data": "probe_all"},
    ],
    [
        {"text": "🏠 控制面板", "callback_data": "panel"},
        {"text": "❌ 关闭", "callback_data": "close"},
    ],
]


def guest_close_buttons(user_id):
    return [[{"text": "❌ 关闭", "callback_data": f"close:{user_id}"}]]

def format_duration(seconds):
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.1f}s"
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins}m{secs:02d}s"


def format_eta(seconds):
    seconds = max(1, int(round(seconds)))
    if seconds < 60:
        return f"约 {seconds} 秒"
    mins = seconds // 60
    rem = seconds % 60
    if rem < 10:
        return f"约 {mins} 分钟"
    return f"约 {mins} 分 {rem} 秒"


def format_interval(seconds):
    seconds = int(seconds)
    if seconds <= 0:
        return "已关闭"
    seconds = max(60, seconds)
    mins = seconds // 60
    if mins % 60 == 0 and mins >= 60:
        return f"{mins // 60} 小时"
    return f"{mins} 分钟"


def format_interval_short(seconds):
    seconds = int(seconds)
    if seconds <= 0:
        return "关闭"
    mins = max(1, seconds // 60)
    if mins % 60 == 0 and mins >= 60:
        return f"{mins // 60}h"
    return f"{mins}m"


def format_elapsed_cn(seconds):
    total = max(0, int(round(seconds)))
    if total < 60:
        return "<1 分钟"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours:
        return f"{hours} 小时 {mins} 分钟" if mins else f"{hours} 小时"
    return f"{mins} 分钟"


def format_uptime(seconds):
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts = []
    if days:
        parts.append(f"{days} 天")
    if hours:
        parts.append(f"{hours} 小时")
    if mins or not parts:
        parts.append(f"{mins} 分钟")
    return " ".join(parts)


def estimate_probe_seconds(target_count):
    per_target = (254 / CONCURRENCY) * CHECK_TIMEOUT * 2.05
    return max(5, round(target_count * per_target))


def estimate_discover_seconds(domain_count):
    return max(3, round(domain_count * 0.5))


def input_footer(is_group=False):
    minutes = INPUT_TIMEOUT_SECONDS // 60
    if is_group:
        return (
            f"\n<i>⏱ 请在 {minutes} 分钟内<b>引用回复本消息</b>发送内容，"
            "发送 /cancel 或点击下方按钮可取消。</i>"
        )
    return f"\n<i>⏱ 请在 {minutes} 分钟内回复，发送 /cancel 或点击下方按钮可取消。</i>"

def format_user_display(user):
    if not isinstance(user, dict):
        return ""
    parts = [user.get("first_name", "").strip(), user.get("last_name", "").strip()]
    full = " ".join(p for p in parts if p)
    username = user.get("username", "").strip()
    if full and username:
        return f"{full} (@{username})"[:32]
    if full:
        return full[:32]
    if username:
        return f"@{username}"[:32]
    return ""

def esc(value):
    return html.escape(str(value), quote=False)


def code(value):
    return f"<code>{esc(value)}</code>"


def cidr_fingerprint(cidr):
    return hashlib.sha256(str(cidr).encode("utf-8")).hexdigest()[:6]


def domain_fingerprint(domain):
    return hashlib.sha256(str(domain).encode("utf-8")).hexdigest()[:8]


def _pinned_host_tag(pinned_ip):
    try:
        return f".{int(ipaddress.IPv4Address(pinned_ip)) % 256}"
    except ValueError:
        return str(pinned_ip)


def target_title_plain(label, target=None):
    name = (target or {}).get("name", "").strip()
    return f"{name} ({label})" if name else label


def target_title_html(label, target=None):
    name = (target or {}).get("name", "").strip()
    if name:
        return f"<b>{esc(name)}</b> ({code(label)})"
    return code(label)

RING_EMOJI_MAP = {
    "g": "🟩",
    "y": "🟨",
    "r": "🟥",
    "-": "▫️",
}


def format_ring_12_emoji(ring24h):
    if not isinstance(ring24h, str) or not ring24h:
        return ""
    raw = ring24h.rjust(24, "-")[-24:]
    if all(ch not in ("g", "y", "r") for ch in raw):
        return ""
    cells = []
    for idx in range(0, 24, 2):
        first, second = raw[idx], raw[idx + 1]
        worst = (
            first
            if WIDGET_STATUS_SEVERITY.get(first, 0) >= WIDGET_STATUS_SEVERITY.get(second, 0)
            else second
        )
        cells.append(RING_EMOJI_MAP.get(worst, "▫️"))
    return "".join(cells)


def format_ports_html(ports):
    return "、".join(code(p) for p in ports)


def format_ip_list_html(ips, limit=6):
    if not ips:
        return ""
    shown = [code(ip) for ip in ips[:limit]]
    text = "、".join(shown)
    if len(ips) > limit:
        text += f" 等 {len(ips)} 个"
    return text


STATUS_LABELS = {
    "online": "🟢 在线",
    "degraded": "🟡 波动",
    "unstable": "🟡 仅单次连通",
    "error": "⚠️ 异常",
    "offline": "🔴 离线",
}


def describe_change_reason(previous, current, duration_text="", meta=None):
    if not previous:
        return "📝 首次探测记录"
    meta = meta or {}
    prev_status = previous[0]
    curr_status = current[0]
    added = meta.get("added_ips") or []
    removed = meta.get("removed_ips") or []
    truly_new = meta.get("truly_new_ips") or []
    pinned_ip = meta.get("pinned_ip")
    pinned_lost = bool(meta.get("pinned_lost"))
    best_ip = meta.get("best_ip")
    online_count = len(notified_ips(current))

    if prev_status == curr_status and curr_status in {"online", "degraded"} and (added or removed):
        if pinned_lost and pinned_ip:
            parts = [f"📌 在用 IP {code(pinned_ip)} 已失联"]
            other_removed = [ip for ip in removed if ip != pinned_ip]
            if other_removed:
                parts.append(f"同时离线 {format_ip_list_html(other_removed)}")
            if added:
                parts.append(f"新增 {format_ip_list_html(added)}")
            if best_ip:
                parts.append(f"建议切换至当前最优 {code(best_ip)}")
            return "，".join(parts)
        if added and removed:
            return (
                f"📝 新增 {format_ip_list_html(added)} · "
                f"离线 {format_ip_list_html(removed)}（剩余 {online_count} 个在线）"
            )
        if added:
            prefix = "发现新 IP" if len(truly_new) == len(added) else "新增可用 IP"
            return f"📝 {prefix}（+{len(added)}）：{format_ip_list_html(added)}"
        if removed:
            suffix = f"，当前最优 {code(best_ip)}" if best_ip else ""
            return (
                f"📝 离线 IP：{format_ip_list_html(removed)}"
                f"（剩余 {online_count} 个在线{suffix}）"
            )

    prev_tag = STATUS_LABELS.get(prev_status, esc(prev_status))
    curr_tag = STATUS_LABELS.get(curr_status, esc(curr_status))
    dur_suffix = f"（持续 {duration_text}）" if duration_text else ""
    prefix_icon = "📌" if (pinned_lost and pinned_ip) else "📝"
    if prev_status == "degraded" and curr_status == "online":
        base = f"{prefix_icon} 🟡 波动 → 🟢 恢复正常{dur_suffix}"
    elif prev_status in {"offline", "unstable", "error"} and curr_status == "online":
        base = f"{prefix_icon} {prev_tag} → 🟢 恢复在线{dur_suffix}"
    elif prev_status == "online" and curr_status == "degraded":
        base = f"{prefix_icon} 🟢 在线 → 🟡 入口波动"
    elif curr_status in {"offline", "unstable", "error"} and pinned_lost and pinned_ip:
        return f"📌 {prev_tag} → {curr_tag}（含在用 IP {code(pinned_ip)}）"
    else:
        base = f"{prefix_icon} {prev_tag} → {curr_tag}"

    if curr_status in {"online", "degraded"} and pinned_lost and pinned_ip:
        parts = [f"在用 IP {code(pinned_ip)} 已失联"]
        if best_ip:
            parts.append(f"建议切换至当前最优 {code(best_ip)}")
        return f"{base}；{'，'.join(parts)}"
    return base


def build_notification_banner(current_events):
    kinds = set()
    for _, _, current, _, prev_key, meta in current_events:
        meta = meta or {}
        if not prev_key:
            kinds.add("mixed")
            continue
        prev_st = prev_key[0]
        curr_st = current[0]
        added = meta.get("added_ips") or []
        removed = meta.get("removed_ips") or []
        if meta.get("pinned_lost") and curr_st in {"online", "degraded"}:
            kinds.add("pinned_lost")
        elif prev_st == curr_st and curr_st in {"online", "degraded"} and (added or removed):
            if added and removed:
                kinds.add("ip_changed")
            elif added:
                kinds.add("ip_added")
            else:
                kinds.add("ip_removed")
        elif curr_st == "degraded":
            kinds.add("degraded")
        elif curr_st == "online" and prev_st in {"degraded", "offline", "unstable", "error"}:
            kinds.add("recovered")
        elif curr_st in {"offline", "unstable", "error"}:
            kinds.add("offline")
        else:
            kinds.add("mixed")
    if kinds == {"pinned_lost"}:
        return "🚨 <b>在用 IP 失联告警</b>"
    if "pinned_lost" in kinds:
        return "🚨 <b>在用 IP 失联及状态变更通知</b>"
    if kinds == {"ip_added"}:
        return "🆕 <b>入口新增可用 IP</b>"
    if kinds == {"ip_removed"}:
        return "⚠️ <b>入口部分 IP 离线</b>"
    if kinds == {"ip_changed"} or kinds <= {"ip_added", "ip_removed", "ip_changed"}:
        return "🔄 <b>入口可用 IP 变动</b>"
    if kinds == {"degraded"}:
        return "🟡 <b>入口波动告警</b>"
    if kinds == {"recovered"}:
        return "🟢 <b>入口恢复正常</b>"
    if kinds == {"offline"}:
        return "🔴 <b>入口离线告警</b>"
    return "🔔 <b>入口状态变更通知</b>"


def format_today_summary(summary, *, mode="status", curr_status="", prev_status=""):
    if not isinstance(summary, dict):
        return ""
    deg_cnt = int(summary.get("degraded_count", 0) or 0)
    deg_sec = int(summary.get("degraded_sec", 0) or 0)
    out_cnt = int(summary.get("outage_count", 0) or 0)
    out_sec = int(summary.get("downtime_sec", 0) or 0)
    if not (deg_cnt or deg_sec or out_cnt or out_sec):
        return ""

    def _part(kind, count, sec, *, ordinal=False, total_prefix=False):
        dur = format_elapsed_cn(sec) if sec > 0 else ""
        if ordinal and count > 0:
            if dur:
                return f"第 {count} 次{kind}（此前累计 {dur}）"
            return f"第 {count} 次{kind}"
        if count > 0:
            if dur:
                prefix = "共 " if total_prefix else ""
                return f"{kind} {count} 次（{prefix}{dur}）"
            return f"{kind} {count} 次"
        if dur:
            prefix = "共 " if total_prefix else ""
            return f"{kind} {prefix}{dur}"
        return ""

    if mode == "alert":
        entering_degraded = (
            curr_status in {"degraded", "unstable"}
            and prev_status not in {"degraded", "unstable"}
        )
        entering_offline = (
            curr_status in {"offline", "error"}
            and prev_status not in {"offline", "error"}
        )
        parts = []
        if entering_degraded:
            if deg_cnt or deg_sec:
                parts.append(_part("波动", deg_cnt, deg_sec, ordinal=True))
            if out_cnt or out_sec:
                parts.append(_part("离线", out_cnt, out_sec))
        elif entering_offline:
            if out_cnt or out_sec:
                parts.append(_part("离线", out_cnt, out_sec, ordinal=True))
            if deg_cnt or deg_sec:
                parts.append(_part("波动", deg_cnt, deg_sec))
        else:
            if deg_cnt or deg_sec:
                parts.append(_part("波动", deg_cnt, deg_sec, total_prefix=True))
            if out_cnt or out_sec:
                parts.append(_part("离线", out_cnt, out_sec, total_prefix=True))
        parts = [p for p in parts if p]
        return f"今日累计：{' · '.join(parts)}" if parts else ""

    parts = []
    if deg_cnt or deg_sec:
        parts.append(_part("波动", deg_cnt, deg_sec))
    if out_cnt or out_sec:
        parts.append(_part("离线", out_cnt, out_sec))
    parts = [p for p in parts if p]
    return f"今日：{' · '.join(parts)}" if parts else ""


def report_lines(
    label,
    result,
    *,
    enabled=True,
    name="",
    change_reason="",
    baseline_ms=None,
    incident_duration="",
    show_time=False,
    pinned_ip=None,
    new_ips=None,
    ring24h="",
    today_summary="",
):
    probe_time = datetime.fromisoformat(result["time"])
    beijing_time = probe_time.astimezone(BEIJING_TZ)
    status = result["status"]
    if not enabled:
        icon = "⏸"
    elif status == "online":
        icon = "🟢"
    elif status in {"degraded", "unstable"}:
        icon = "🟡"
    elif status == "error":
        icon = "⚠️"
    else:
        icon = "🔴"
    paused_tag = " <i>[已暂停]</i>" if not enabled else ""
    title = target_title_html(label, {"name": name})
    endpoint = code(f"{result['cidr']}:{result['port']}")
    ranked = result.get("ranked") or []
    count_tag = f" · {len(ranked)} IP" if status in {"online", "degraded"} and ranked else ""
    heading = f"{icon} {title}{paused_tag}  {endpoint}{count_tag}"
    lines = [heading]
    if change_reason:
        lines.append(f"├ {change_reason}")
    incident_suffix = f" · 已持续 {incident_duration}" if incident_duration else ""

    ring_bar = format_ring_12_emoji(ring24h)

    def finalize(body_lines):
        if ring_bar and len(body_lines) > 1:
            if body_lines[-1].startswith("└"):
                body_lines[-1] = "├" + body_lines[-1][1:]
            body_lines.append(f"└ 📈 近24h：{ring_bar}")
        if show_time and len(body_lines) > 1:
            if body_lines[-1].startswith("└"):
                body_lines[-1] = "├" + body_lines[-1][1:]
            body_lines.append(f"└ 🕒 上次探测：{beijing_time:%m-%d %H:%M}")
        return body_lines

    if status == "error":
        if today_summary:
            lines.append(f'├ ❗ 探测失败：{esc(result["error"])}{incident_suffix}')
            lines.append(f"└ 📅 {today_summary}")
        else:
            lines.append(f'└ ❗ 探测失败：{esc(result["error"])}{incident_suffix}')
        return finalize(lines)
    if not ranked:
        detail = ("❌ 全段未连通" if status == "offline" else "⚠️ 仅单次连通，复测未确认") + incident_suffix
        extra_lines = [detail]
        if today_summary:
            extra_lines.append(f"📅 {today_summary}")
        if pinned_ip:
            extra_lines.append(f"📌 在用 {code(_pinned_host_tag(pinned_ip))} 当前离线")
        history = result.get("history", [])
        if history:
            extra_lines.append("📜 历史参考：" + format_ip_list_html(history, limit=12))
        for idx, text in enumerate(extra_lines):
            branch = "└" if idx == len(extra_lines) - 1 else "├"
            lines.append(f"{branch} {text}")
        return finalize(lines)
    degraded_reason = result.get("degraded_reason", "").strip()
    if status == "degraded" and degraded_reason:
        lines.append(f"├ ⚠️ {esc(degraded_reason)}{incident_suffix}")
    best = best_ranked_item(ranked)
    effective_baseline = baseline_ms if baseline_ms is not None else result.get("baseline_ms")
    if (
        isinstance(effective_baseline, (int, float))
        and effective_baseline > 0
        and best is not None
        and (status == "online" or (status == "degraded" and "基线" not in degraded_reason))
    ):
        delta_pct = (best["ms"] - effective_baseline) / effective_baseline * 100
        delta_text = "持平" if abs(delta_pct) < 0.1 else f"当前 {delta_pct:+.1f}%"
        lines.append(f"├ 📊 基线 {effective_baseline:.2f} ms（{delta_text}）")
    if today_summary:
        lines.append(f"├ 📅 {today_summary}")

    display_items = sorted(ranked, key=lambda item: ip_sort_key(item["ip"]))
    best_ip = best["ip"] if best else None
    new_set = set(new_ips or ())
    ranked_ips = {item["ip"] for item in display_items}
    pinned_offline = bool(pinned_ip and pinned_ip not in ranked_ips)
    last_index = len(display_items) - 1
    for index, item in enumerate(display_items):
        branch = "└" if (index == last_index and not pinned_offline) else "├"
        ip = item["ip"]
        is_best = ip == best_ip
        is_pinned = bool(pinned_ip and ip == pinned_ip)
        is_new = ip in new_set
        if is_pinned and is_best:
            mark = "📌⚡"
            tag = "  <b>在用·最优</b>"
            ms_html = f'<b>{item["ms"]:.2f} ms</b>'
        elif is_pinned:
            mark = "📌"
            tag = "  <b>在用</b>"
            ms_html = f'<b>{item["ms"]:.2f} ms</b>'
        elif is_best:
            mark = "⚡"
            tag = "  <b>最优</b>"
            ms_html = f'<b>{item["ms"]:.2f} ms</b>'
        else:
            mark = "▫️"
            tag = ""
            ms_html = f'{item["ms"]:.2f} ms'
        new_badge = " 🆕" if is_new else ""
        lines.append(
            f'{branch} {mark} {code(ip)} · {ms_html} ({item["successes"]}/3){tag}{new_badge}'
        )
    if pinned_offline:
        lines.append(f"└ 📌 在用 {code(_pinned_host_tag(pinned_ip))} 当前离线")
    return finalize(lines)
