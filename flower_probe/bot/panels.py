import asyncio
import ipaddress
import time
from datetime import datetime, timezone

from ..config import (
    APP_VERSION, BEIJING_TZ, DEFAULT_LATENCY_PROFILE, DISCOVER_INTERVAL_PRESETS,
    FAST_INTERVAL_PRESETS, INTERVAL_PRESETS, IP_CHANGE_MODE_LABELS, LATENCY_PRESETS,
    STALE_STATUS_SECONDS, log,
)
from ..health import best_ranked_item, ip_sort_key
from ..state import status_sort_key
from .formatting import (
    ADMIN_COMMANDS, GROUP_ADMIN_COMMANDS, READ_COMMANDS, cidr_fingerprint, code,
    domain_fingerprint, esc, format_interval, format_interval_short, format_ports_html,
    format_today_summary, format_uptime, report_lines, target_title_html, target_title_plain,
)


class Panels:
    def access_summary(self):
        notes = self.core.state.get("access_notes", {})
        users = self.core.state.get("authorized_users", [])
        groups = self.core.state.get("authorized_groups", [])
        blocks = ["🔐 <b>访问权限</b>"]

        if users:
            lines = [f"👤 <b>只读用户 ({len(users)})</b>"]
            for idx, uid in enumerate(users):
                branch = "└" if idx == len(users) - 1 else "├"
                note = notes.get(str(uid), "").strip()
                label = f"<b>{esc(note)}</b> · {code(uid)}" if note else code(uid)
                lines.append(f"{branch} {label}")
            blocks.append("\n".join(lines))
        else:
            blocks.append("👤 <b>只读用户</b>：无")

        if groups:
            lines = [f"👥 <b>授权群组 ({len(groups)})</b>"]
            for idx, gid in enumerate(groups):
                branch = "└" if idx == len(groups) - 1 else "├"
                note = notes.get(str(gid), "").strip()
                pending_tag = " <i>[待进群同步菜单]</i>" if gid in self.pending_group_sync else ""
                label = f"<b>{esc(note)}</b> · {code(gid)}" if note else code(gid)
                lines.append(f"{branch} {label}{pending_tag}")
            blocks.append("\n".join(lines))
        else:
            blocks.append("👥 <b>授权群组</b>：无")

        return "\n\n".join(blocks)

    async def show_access(self, *, chat_id=None, edit_msg_id=None, reply_to=None, notice=""):
        notes = self.core.state.get("access_notes", {})
        buttons = []
        for uid in self.core.state.get("authorized_users", []):
            name = notes.get(str(uid), "").strip() or str(uid)
            buttons.append([{"text": f"🚫 撤销用户 {name}", "callback_data": f"revu:{uid}"}])
        for gid in self.core.state.get("authorized_groups", []):
            name = notes.get(str(gid), "").strip() or str(gid)
            buttons.append([{"text": f"🚷 撤销群组 {name}", "callback_data": f"revg:{gid}"}])
        buttons.append([
            {"text": "🏠 返回控制面板", "callback_data": "panel"},
            {"text": "❌ 关闭", "callback_data": "close"},
        ])
        text = self.access_summary()
        if notice:
            text = f"{notice}\n\n{text}"
        await self.core.telegram.send_or_edit(
            text, buttons=buttons, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
        )

    async def send_help(self, is_admin, chat_id, *, reply_to=None):
        if not is_admin:
            lines = [
                "📖 <b>Flower Probe · 命令说明</b>",
                "",
                f"/status — {esc(READ_COMMANDS['status'])}",
                f"/help — {esc(READ_COMMANDS['help'])}",
            ]
            await self.core.telegram.send("\n".join(lines), chat_id=chat_id, reply_to=reply_to)
            return
        blocks = [
            f"📖 <b>Flower Probe v{APP_VERSION} · 命令说明</b>",
            "<b>常用探测</b>\n"
            f"├ /status — [访客] {esc(ADMIN_COMMANDS['status'])}\n"
            f"├ /probe — [管理] {esc(ADMIN_COMMANDS['probe'])}\n"
            f"└ /discover — [管理] {esc(ADMIN_COMMANDS['discover'])}",
            "<b>入口、域名与设置</b>\n"
            f"├ /start — [管理] {esc(ADMIN_COMMANDS['start'])}（运行概览与系统设置）\n"
            f"├ /targets — [管理] {esc(ADMIN_COMMANDS['targets'])}\n"
            f"└ /domains — [管理] {esc(ADMIN_COMMANDS['domains'])}",
            "<b>访问权限（无备注=授权/撤销切换，带备注=授权或改备注）</b>\n"
            f"├ /access — [管理] {esc(ADMIN_COMMANDS['access'])}\n"
            f"├ /authorize — [管理] {esc(ADMIN_COMMANDS['authorize'])}（<code>ID/@用户名 [备注]</code> 或群内引用回复）\n"
            f"└ /allowgroup — [管理] {esc(ADMIN_COMMANDS['allowgroup'])}（<code>ID/@群名 [备注]</code> 或群内直发）",
            "<b>其他</b>\n"
            f"├ /cancel — [管理] {esc(ADMIN_COMMANDS['cancel'])}\n"
            f"└ /help — [访客] {esc(ADMIN_COMMANDS['help'])}",
        ]
        await self.core.telegram.send("\n\n".join(blocks), chat_id=chat_id, reply_to=reply_to)

    async def set_commands(self, chat_id, commands, *, user_id=None):
        scope = (
            {"type": "chat_member", "chat_id": chat_id, "user_id": user_id}
            if user_id is not None else
            {"type": "chat", "chat_id": chat_id}
        )
        await self.core.telegram.call(
            "setMyCommands",
            scope=scope,
            commands=[
                {"command": name, "description": description}
                for name, description in commands.items()
            ],
        )

    async def sync_group_commands(self, chat_id):
        async with self.group_commands_lock:
            if chat_id in self.core.state["authorized_groups"]:
                await self.set_commands(chat_id, READ_COMMANDS)
                try:
                    await self.set_commands(chat_id, GROUP_ADMIN_COMMANDS, user_id=self.core.telegram.admin)
                except RuntimeError as exc:
                    log("WARN", f"Group {chat_id} admin-member menu sync skipped: {exc}")
            else:
                await self.core.telegram.call("deleteMyCommands", scope={"type": "chat", "chat_id": chat_id})
                try:
                    await self.core.telegram.call(
                        "deleteMyCommands",
                        scope={"type": "chat_member", "chat_id": chat_id, "user_id": self.core.telegram.admin},
                    )
                except RuntimeError:
                    pass

    async def register_commands(self):
        for chat_id in list(self.core.state["authorized_groups"]):
            try:
                await self.sync_group_commands(chat_id)
                self.pending_group_sync.discard(chat_id)
                log("INFO", f"Synced group commands for {chat_id}")
            except RuntimeError as exc:
                self.pending_group_sync.add(chat_id)
                log("WARN", f"Group {chat_id} command sync failed (will auto-sync on join): {exc}")
        while True:
            try:
                await self.set_commands(self.core.telegram.admin, ADMIN_COMMANDS)
                log("INFO", f"Registered {len(ADMIN_COMMANDS)} admin commands for {self.core.telegram.admin}")
                return
            except RuntimeError as exc:
                log("WARN", f"Admin command registration failed, retrying in 60s: {exc}")
                await asyncio.sleep(60)

    async def handle_my_chat_member(self, event):
        chat = event.get("chat") or {}
        chat_id = chat.get("id")
        chat_type = chat.get("type")
        new_status = (event.get("new_chat_member") or {}).get("status", "")
        old_status = (event.get("old_chat_member") or {}).get("status", "")
        title = str(chat.get("title", "")).strip()
        if chat_type not in {"group", "supergroup"} or not isinstance(chat_id, int):
            return
        log("INFO", f"my_chat_member chat={chat_id} ({title}) {old_status} -> {new_status}")
        if new_status in {"member", "administrator"} and chat_id in self.core.state.get("authorized_groups", []):
            if title and not self.core.state.get("access_notes", {}).get(str(chat_id)):
                self.core.record_group_title(chat_id, title)
            try:
                await self.sync_group_commands(chat_id)
                self.pending_group_sync.discard(chat_id)
                log("INFO", f"Auto-synced commands after joining authorized group {chat_id} ({title})")
            except RuntimeError as exc:
                log("WARN", f"Auto-sync failed after joining group {chat_id}: {exc}")

    async def show_weekly_stats(self, *, chat_id=None, edit_msg_id=None, reply_to=None):
        text, _ = self.build_weekly_report(mode="rolling")
        buttons = [[
            {"text": "🔄 刷新", "callback_data": "weekly_refresh"},
            {"text": "🏠 控制面板", "callback_data": "panel"},
            {"text": "❌ 关闭", "callback_data": "close"},
        ]]
        await self.core.telegram.send_or_edit(
            text,
            buttons=buttons,
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def show_panel(self, *, chat_id=None, edit_msg_id=None, reply_to=None):
        targets = self.core.state["targets"]
        enabled_count = sum(1 for target in targets.values() if target.get("enabled", True))
        domains_count = len(self.core.state.get("domains", []))
        ports_count = len(self.core.candidate_ports)
        users_count = len(self.core.state.get("authorized_users", []))
        groups_count = len(self.core.state.get("authorized_groups", []))
        preset = LATENCY_PRESETS.get(self.core.latency_profile, LATENCY_PRESETS[DEFAULT_LATENCY_PROFILE])
        loss_text = "丢包告警开" if self.core.loss_alert else "丢包告警关"
        ip_mode_text = IP_CHANGE_MODE_LABELS[self.core.ip_change_mode]
        weekly_text = "每周一 09:00" if self.core.weekly_report else "已关闭"
        uptime = format_uptime(time.monotonic() - self.core.started_at)
        fast_next = f"（下次 {self.core.next_fast_at:%H:%M}）" if self.core.next_fast_at is not None else ""
        full_next = f"（下次 {self.core.next_full_at:%H:%M}）" if self.core.next_full_at is not None else ""
        disc_next = f"（下次 {self.core.next_discover_at:%H:%M}）" if self.core.next_discover_at is not None else ""
        fast_line = (
            f"每 {format_interval(self.core.fast_interval)}{fast_next}"
            if self.core.fast_interval > 0 else "已关闭"
        )
        widget_modes = []
        if self.core.widget_push_url:
            widget_modes.append("推送已启用")
        if self.core.widget_api_bind:
            widget_modes.append(f"API {self.core.widget_api_bind[0]}:{self.core.widget_api_bind[1]}")
        widget_line = f"├ 📱 小组件：{' · '.join(widget_modes)}\n" if widget_modes else ""
        blocks = [
            f"🏠 <b>Flower Probe 控制面板</b>  <i>v{APP_VERSION}</i>",
            "📊 <b>运行状态</b>\n"
            f"├ ⏱ 运行时长：{uptime}\n"
            f"├ ⚡ 已知 IP 快检：{fast_line}\n"
            f"├ 🔍 全段扫描：每 {format_interval(self.core.interval)}{full_next}\n"
            f"├ 🌐 域名发现：每 {format_interval(self.core.discover_interval)}{disc_next}"
            f" · {ports_count} 个候选端口\n"
            f"├ 🟡 波动告警：{preset['label']} ({preset['desc']}) · {loss_text}\n"
            f"├ 🧩 IP 变动：{ip_mode_text} · 周报：{weekly_text}\n"
            f"{widget_line}"
            f"└ 📦 当前规模：{enabled_count}/{len(targets)} 入口 · {domains_count} 域名 · "
            f"{users_count} 用户 / {groups_count} 群组",
        ]
        buttons = [
            [
                {"text": "📡 入口状态", "callback_data": "status"},
                {"text": "🔎 立即探测", "callback_data": "probe_all"},
            ],
            [
                {"text": "⚙️ 入口管理", "callback_data": "targets"},
                {"text": "🌐 域名发现", "callback_data": "domains"},
            ],
            [
                {"text": "📊 周期统计", "callback_data": "weekly"},
                {"text": "🎛 系统设置", "callback_data": "settings"},
            ],
            [
                {"text": "🔐 访问权限", "callback_data": "access"},
                {"text": "🔄 刷新", "callback_data": "panel_refresh"},
                {"text": "❌ 关闭", "callback_data": "close"},
            ],
        ]
        await self.core.telegram.send_or_edit(
            "\n\n".join(blocks),
            buttons=buttons,
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def show_settings(self, *, chat_id=None, edit_msg_id=None, reply_to=None, notice=""):
        preset = LATENCY_PRESETS.get(self.core.latency_profile, LATENCY_PRESETS[DEFAULT_LATENCY_PROFILE])
        latency_detail = (
            f"{preset['label']} ({preset['desc']}，兜底 ≥{preset['abs_ms']:.0f}ms)"
            if self.core.latency_profile != "off"
            else f"{preset['label']}（{preset['desc']}）"
        )
        loss_status = "已开启" if self.core.loss_alert else "已关闭"
        ip_mode_status = f"{IP_CHANGE_MODE_LABELS[self.core.ip_change_mode]}（在用失联始终提醒）"
        weekly_status = "已开启（每周一 09:00）" if self.core.weekly_report else "已关闭"
        fast_text = (
            f"每 {format_interval(self.core.fast_interval)}"
            if self.core.fast_interval > 0 else "已关闭"
        )
        lines = [
            "🎛 <b>系统设置</b>  <i>(修改即时生效)</i>",
            "",
            f"├ ⚡ 已知 IP 快检：{fast_text}",
            f"├ 🔍 全段扫描：每 {format_interval(self.core.interval)}",
            f"├ 🌐 域名发现：每 {format_interval(self.core.discover_interval)}",
            f"├ 🟡 延迟波动：{latency_detail}",
            f"├ 📉 全段丢包（全部 2/3）：{loss_status}",
            f"├ 🧩 IP 变动通知：{ip_mode_status}",
            f"└ 📈 每周总结推送：{weekly_status}",
        ]
        if notice:
            lines.extend(["", notice])
        fast_row = [
            {
                "text": f"{'✅ ' if self.core.fast_interval == sec else '⚡'}{format_interval_short(sec)}",
                "callback_data": f"set_fast:{sec}",
            }
            for sec in FAST_INTERVAL_PRESETS
        ]
        interval_row = [
            {
                "text": f"{'✅ ' if self.core.interval == sec else '🔍'}{format_interval_short(sec)}",
                "callback_data": f"set_int:{sec}",
            }
            for sec in INTERVAL_PRESETS
        ]
        discover_row = [
            {
                "text": f"{'✅ ' if self.core.discover_interval == sec else '🌐'}{format_interval_short(sec)}",
                "callback_data": f"set_disc:{sec}",
            }
            for sec in DISCOVER_INTERVAL_PRESETS
        ]
        latency_row = [
            {
                "text": f"{'✅ ' if self.core.latency_profile == key else '🟡'}{cfg['label']}",
                "callback_data": f"set_lat:{key}",
            }
            for key, cfg in LATENCY_PRESETS.items()
        ]
        buttons = [
            fast_row,
            interval_row,
            discover_row,
            latency_row,
            [
                {
                    "text": f"📉 丢包：{'开' if self.core.loss_alert else '关'}",
                    "callback_data": "toggle_loss",
                },
                {
                    "text": f"📈 周报：{'开' if self.core.weekly_report else '关'}",
                    "callback_data": "toggle_weekly",
                },
            ],
            [
                {
                    "text": f"🧩 IP变动：{IP_CHANGE_MODE_LABELS[self.core.ip_change_mode]}",
                    "callback_data": "toggle_ip_mode",
                },
            ],
            [
                {"text": "🔄 恢复默认", "callback_data": "reset_settings"},
                {"text": "🏠 控制面板", "callback_data": "panel"},
                {"text": "❌ 关闭", "callback_data": "close"},
            ],
        ]
        await self.core.telegram.send_or_edit(
            "\n".join(lines),
            buttons=buttons,
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def show_reorder_targets(self, *, page=0, chat_id=None, edit_msg_id=None, reply_to=None, notice=""):
        ordered = self.core.ordered_target_items()
        if not ordered:
            lines = [
                "↕️ <b>调整入口排序</b>",
                "ℹ️ 当前暂无入口配置，请先新增入口或通过域名发现添加。",
            ]
            if notice:
                lines.append(notice)
            buttons = [[
                {"text": "⬅️ 返回列表", "callback_data": "targets"},
                {"text": "❌ 关闭", "callback_data": "close"},
            ]]
            await self.core.telegram.send_or_edit(
                "\n\n".join(lines),
                buttons,
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return

        page_size = 15
        total = len(ordered)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(int(page), total_pages - 1))
        start = page * page_size
        page_items = ordered[start:start + page_size]

        enabled_labels = [lbl for lbl, tgt in ordered if tgt.get("enabled", True)]
        paused_labels = [lbl for lbl, tgt in ordered if not tgt.get("enabled", True)]
        results = self.core.state.get("results", {})
        name_counts = {}
        for _, tgt in ordered:
            n = (tgt.get("name") or "").strip()
            if n:
                name_counts[n] = name_counts.get(n, 0) + 1

        title_line = (
            f"↕️ <b>调整入口排序</b>（第 {page + 1}/{total_pages} 页，共 {total} 个）"
            if total_pages > 1
            else "↕️ <b>调整入口排序</b>"
        )
        lines = [
            title_line,
            "<i>同状态组内将严格按此顺序展示（同步入口管理、/status、探测结果与桌面小组件）</i>",
        ]
        if total == 1:
            lines.append("<i>当前仅 1 个入口，无需调整顺序。</i>")
        if notice:
            lines.append(notice)

        buttons = []
        for idx, (label, target) in enumerate(page_items, start + 1):
            enabled = bool(target.get("enabled", True))
            group = enabled_labels if enabled else paused_labels
            pos = group.index(label)
            if not enabled:
                icon = "⏸"
            elif label not in results:
                icon = "⚪"
            else:
                st = results[label].get("status")
                if st == "online":
                    icon = "🟢"
                elif st == "degraded":
                    icon = "🟡"
                elif st == "unstable":
                    icon = "🟠"
                else:
                    icon = "🔴"
            raw_name = (target.get("name") or "").strip()
            if not raw_name:
                short_title = label
            elif raw_name == "待命名" or name_counts.get(raw_name, 0) > 1:
                short_title = f"{raw_name} ({label})"
            else:
                short_title = raw_name
            row = [
                {"text": f"{idx}. {icon} {short_title}", "callback_data": "noop"},
                (
                    {"text": "⬆️", "callback_data": f"move_up:{label}:{page}"}
                    if pos > 0
                    else {"text": "·", "callback_data": "noop"}
                ),
                (
                    {"text": "⬇️", "callback_data": f"move_down:{label}:{page}"}
                    if pos < len(group) - 1
                    else {"text": "·", "callback_data": "noop"}
                ),
            ]
            buttons.append(row)
        if total_pages > 1:
            buttons.append([
                {"text": "⬅️ 上一页", "callback_data": f"reorder:{page - 1}"}
                if page > 0
                else {"text": "·", "callback_data": "noop"},
                {"text": f"{page + 1}/{total_pages}", "callback_data": "noop"},
                {"text": "下一页 ➡️", "callback_data": f"reorder:{page + 1}"}
                if page < total_pages - 1
                else {"text": "·", "callback_data": "noop"},
            ])
        buttons.append([
            {"text": "✅ 完成并返回", "callback_data": "targets"},
            {"text": "❌ 关闭", "callback_data": "close"},
        ])
        await self.core.telegram.send_or_edit(
            "\n\n".join(lines),
            buttons,
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def show_targets(self, *, chat_id=None, edit_msg_id=None, reply_to=None):
        targets = self.core.state["targets"]
        results = self.core.state.get("results", {})
        enabled_count = sum(1 for target in targets.values() if target.get("enabled", True))
        paused_count = len(targets) - enabled_count
        summary_parts = [f"共 {len(targets)} 个", f"🟢 {enabled_count} 启用"]
        if paused_count:
            summary_parts.append(f"⏸ {paused_count} 暂停")
        header = f"⚙️ <b>入口管理</b>\n{' · '.join(summary_parts)}"
        buttons = [[
            {"text": "➕ 新增入口", "callback_data": "add"},
            {"text": "↕️ 排序", "callback_data": "reorder"},
            {"text": "🌐 域名发现", "callback_data": "domains"},
        ]]
        for label in self._status_labels():
            target = targets[label]
            if not target.get("enabled", True):
                icon = "⏸"
            elif label not in results:
                icon = "⚪"
            else:
                st = results[label].get("status")
                if st == "online":
                    icon = "🟢"
                elif st in {"degraded", "unstable"}:
                    icon = "🟡"
                elif st == "error":
                    icon = "⚠️"
                else:
                    icon = "🔴"
            title = target_title_plain(label, target)
            buttons.append([{"text": f'{icon} {title} · {target["cidr"]}:{target["port"]}',
                             "callback_data": f"view:{label}"}])
        buttons.append([
            {"text": "🏠 返回控制面板", "callback_data": "panel"},
            {"text": "❌ 关闭", "callback_data": "close"},
        ])
        await self.core.telegram.send_or_edit(
            header, buttons, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
        )

    async def show_pin_menu(self, label, *, chat_id=None, edit_msg_id=None, reply_to=None, notice=""):
        target = self.core.state.get("targets", {}).get(label)
        if not target:
            await self.show_targets(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
            return
        pinned = self.core.state.get("pinned_ips", {}).get(label)
        res = self.core.state.get("results", {}).get(label) or {}
        ranked = res.get("ranked") or []
        best = best_ranked_item(ranked)
        best_ip = best["ip"] if best else None
        online_map = {item["ip"]: item for item in ranked}
        online_ips = sorted(online_map, key=ip_sort_key)
        if pinned and pinned not in online_map:
            candidate_ips = online_ips[:23] + [pinned]
            shown_online = len(online_ips[:23])
        else:
            candidate_ips = online_ips[:24]
            if pinned and pinned in online_map and pinned not in candidate_ips:
                candidate_ips = online_ips[:23] + [pinned]
            shown_online = len(candidate_ips)

        title = target_title_html(label, target)
        lines = [
            f"📌 <b>设置在用 IP</b> · {title}",
            f"当前在用：{code(pinned) if pinned else '<i>未设置</i>'}",
            "<i>设置后，该 IP 失联将始终触发强提醒，并在告警卡提供一键改钉最优 IP。</i>",
        ]
        if len(online_ips) > shown_online:
            lines.append(f"<i>仅展示前 {shown_online} 个在线 IP（共 {len(online_ips)} 个）</i>")
        if notice:
            lines.extend(["", notice])
        cidr_fp = cidr_fingerprint(target.get("cidr", ""))
        buttons = []
        row = []
        for ip in candidate_ips:
            host = int(ipaddress.IPv4Address(ip)) % 256
            info = online_map.get(ip)
            is_pinned = ip == pinned
            is_best = ip == best_ip
            if is_pinned and is_best:
                prefix = "📌⚡ "
            elif is_pinned:
                prefix = "📌 "
            elif is_best:
                prefix = "⚡ "
            else:
                prefix = ""
            suffix = f" ({info['ms']:.1f}ms)" if info else " (离线)"
            row.append({"text": f"{prefix}.{host}{suffix}", "callback_data": f"pin:{label}:{host}:{cidr_fp}"})
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        if not candidate_ips:
            lines.append("\n<i>暂无可选 IP，请先执行一次探测。</i>")
        if pinned:
            buttons.append([{"text": "🔓 取消钉选", "callback_data": f"unpin:{label}"}])
        buttons.append([
            {"text": "⬅️ 返回入口", "callback_data": f"view:{label}"},
            {"text": "❌ 关闭", "callback_data": "close"},
        ])
        await self.core.telegram.send_or_edit(
            "\n".join(lines),
            buttons=buttons,
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def show_domains(self, *, chat_id=None, edit_msg_id=None, reply_to=None):
        domains = self.core.state.get("domains", [])
        ignored = self.core.state.get("ignored_cidrs", [])
        ports = self.core.candidate_ports
        blocks = [
            "🌐 <b>域名与发现管理</b>\n"
            f"监控域名 {len(domains)} 个 · 候选端口 {len(ports)} 个 · 忽略网段 {len(ignored)} 个\n"
            f"🔌 候选端口：{format_ports_html(ports)}"
        ]
        if domains:
            lines = ["<b>当前监控域名</b>"]
            for idx, domain in enumerate(domains, 1):
                branch = "└" if idx == len(domains) else "├"
                lines.append(f"{branch} {idx}. {code(domain)}")
            blocks.append("\n".join(lines))
        else:
            blocks.append("<i>暂无监控域名</i>")
        buttons = [
            [
                {"text": "🧭 立即发现", "callback_data": "discover"},
                {"text": "➕ 新增域名", "callback_data": "adddom"},
            ],
            [
                {"text": "🔌 候选端口", "callback_data": "cand_ports"},
                {"text": f"🚫 忽略列表 ({len(ignored)})", "callback_data": "ignored"},
            ],
            [
                {"text": "🗑 删除域名", "callback_data": "deldom_menu"},
                {"text": "⚙️ 入口管理", "callback_data": "targets"},
            ],
            [
                {"text": "🏠 控制面板", "callback_data": "panel"},
                {"text": "❌ 关闭", "callback_data": "close"},
            ],
        ]
        await self.core.telegram.send_or_edit(
            "\n\n".join(blocks), buttons=buttons, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
        )

    async def show_candidate_ports(self, *, chat_id=None, edit_msg_id=None, reply_to=None, notice=""):
        ports = self.core.candidate_ports
        lines = [
            "🔌 <b>发现候选端口</b>",
            f"当前列表（共 {len(ports)} 个，按顺序优先探测）：",
        ]
        for idx, port in enumerate(ports, 1):
            branch = "└" if idx == len(ports) else "├"
            lines.append(f"{branch} {idx}. {code(port)}")
        lines.extend([
            "",
            "<i>仅影响后续自动发现与忽略网段恢复，已有入口沿用各自端口。</i>",
        ])
        if notice:
            lines.extend(["", notice])
        action_row = [{"text": "✏️ 修改候选端口", "callback_data": "edit_cand_ports"}]
        if ports != [443]:
            action_row.append({"text": "🔄 恢复默认 (443)", "callback_data": "reset_cand_ports"})
        buttons = [
            action_row,
            [
                {"text": "⬅️ 返回域名管理", "callback_data": "domains"},
                {"text": "❌ 关闭", "callback_data": "close"},
            ],
        ]
        await self.core.telegram.send_or_edit(
            "\n".join(lines),
            buttons=buttons,
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def show_delete_domains(self, *, chat_id=None, edit_msg_id=None, reply_to=None):
        domains = self.core.state.get("domains", [])
        if not domains:
            await self.core.telegram.send_or_edit(
                "ℹ️ 当前没有可删除的域名。",
                buttons=[[
                    {"text": "⬅️ 返回域名管理", "callback_data": "domains"},
                    {"text": "❌ 关闭", "callback_data": "close"},
                ]],
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        buttons = [
            [{"text": f"🗑 {domain}", "callback_data": f"deldom:h:{domain_fingerprint(domain)}"}]
            for domain in domains
        ]
        buttons.append([
            {"text": "⬅️ 返回域名管理", "callback_data": "domains"},
            {"text": "❌ 关闭", "callback_data": "close"},
        ])
        await self.core.telegram.send_or_edit(
            "🗑 <b>选择要删除的域名</b>",
            buttons=buttons,
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def show_ignored(self, *, chat_id=None, edit_msg_id=None, reply_to=None):
        ignored = self.core.state.get("ignored_cidrs", [])
        if not ignored:
            await self.core.telegram.send_or_edit(
                "🚫 <b>忽略网段列表</b>\n当前没有已忽略的网段。",
                buttons=[[
                    {"text": "⬅️ 返回域名管理", "callback_data": "domains"},
                    {"text": "❌ 关闭", "callback_data": "close"},
                ]],
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        lines = ["🚫 <b>忽略网段列表</b>", "<i>自动发现会跳过以下网段；点击按钮可恢复监控：</i>", ""]
        for cidr in ignored:
            lines.append(f"• {code(cidr)}")
        buttons = [
            [{"text": f"♻️ 恢复监控 {cidr}", "callback_data": f"restore:{cidr}"}]
            for cidr in ignored
        ]
        buttons.append([
            {"text": "⬅️ 返回域名管理", "callback_data": "domains"},
            {"text": "❌ 关闭", "callback_data": "close"},
        ])
        await self.core.telegram.send_or_edit(
            "\n".join(lines), buttons=buttons, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
        )

    def _status_labels(self):
        targets = self.core.state["targets"]
        results = self.core.state["results"]
        order_map = self.core.target_order_map()

        def sort_key(label):
            if not targets[label].get("enabled", True):
                return 6, order_map[label], label
            status = results[label].get("status") if label in results else "pending"
            return status_sort_key(status, label, order_map)

        return sorted(targets, key=sort_key)

    async def show_status(self, label=None, *, chat_id=None, edit_msg_id=None, reply_to=None, buttons=None):
        results = self.core.state["results"]
        targets = self.core.state["targets"]
        if label:
            items = [label]
        else:
            items = self._status_labels()
        if not items:
            await self.core.telegram.send_or_edit(
                "ℹ️ 暂无入口配置。",
                buttons=buttons,
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        blocks = []
        if label is None:
            counts = {"online": 0, "fluctuating": 0, "offline": 0, "error": 0, "paused": 0, "pending": 0}
            for name in items:
                target = targets.get(name, {})
                if not target.get("enabled", True):
                    counts["paused"] += 1
                elif name not in results:
                    counts["pending"] += 1
                else:
                    status = results[name]["status"]
                    if status == "online":
                        counts["online"] += 1
                    elif status in {"degraded", "unstable"}:
                        counts["fluctuating"] += 1
                    elif status == "error":
                        counts["error"] += 1
                    else:
                        counts["offline"] += 1
            badges = [
                part for part in (
                    f"🟢 在线 {counts['online']}" if counts["online"] else "",
                    f"🟡 波动 {counts['fluctuating']}" if counts["fluctuating"] else "",
                    f"🔴 离线 {counts['offline']}" if counts["offline"] else "",
                    f"⚠️ 异常 {counts['error']}" if counts["error"] else "",
                    f"⏸ 暂停 {counts['paused']}" if counts["paused"] else "",
                    f"⚪ 待测 {counts['pending']}" if counts["pending"] else "",
                ) if part
            ]
            summary = " · ".join(badges) if badges else "暂无数据"
            if self.core.next_fast_at is not None and (
                self.core.next_full_at is None or self.core.next_fast_at <= self.core.next_full_at
            ):
                next_tag = f" · 下次快检 {self.core.next_fast_at:%H:%M}"
            elif self.core.next_full_at is not None:
                next_tag = f" · 下次全扫 {self.core.next_full_at:%H:%M}"
            elif self.core.next_schedule_at is not None:
                next_tag = f" · 下次 {self.core.next_schedule_at:%H:%M}"
            else:
                next_tag = ""
            blocks.append(f"📡 <b>Flower Probe · 入口状态</b>\n{summary}{next_tag}")
        baselines = self.core.state.get("baselines", {})
        pinned_ips = self.core.state.get("pinned_ips", {})
        now_utc = datetime.now(timezone.utc)
        latest_dt = None
        for name in items:
            if name in results and targets.get(name, {}).get("enabled", True):
                try:
                    dt = datetime.fromisoformat(results[name]["time"])
                    if latest_dt is None or dt > latest_dt:
                        latest_dt = dt
                except (KeyError, ValueError):
                    pass
        if latest_dt is None:
            for name in items:
                if name in results:
                    try:
                        dt = datetime.fromisoformat(results[name]["time"])
                        if latest_dt is None or dt > latest_dt:
                            latest_dt = dt
                    except (KeyError, ValueError):
                        pass
        for name in items:
            target = targets.get(name, {})
            enabled = target.get("enabled", True)
            if name in results:
                res = results[name]
                stale = False
                if label is None:
                    if not enabled:
                        stale = True
                    elif latest_dt is not None:
                        try:
                            dt = datetime.fromisoformat(res["time"])
                            stale = (latest_dt - dt).total_seconds() > STALE_STATUS_SECONDS
                        except (KeyError, ValueError):
                            stale = False
                inc_dur = (
                    self.incident_duration_text(name, ref_time=now_utc)
                    if res.get("status") in {"degraded", "unstable", "offline", "error"}
                    else ""
                )
                ring24h = (
                    self.core.build_hourly_ring_str(name, ref_bj=now_utc.astimezone(BEIJING_TZ))
                    if label is not None
                    else ""
                )
                raw_today = (
                    self.core.today_summary(name, ref_bj=now_utc.astimezone(BEIJING_TZ))
                    if hasattr(self.core, "today_summary")
                    else None
                )
                today_text = format_today_summary(raw_today, mode="status")
                blocks.append("\n".join(report_lines(
                    name,
                    res,
                    enabled=enabled,
                    name=target.get("name", ""),
                    baseline_ms=baselines.get(name),
                    incident_duration=inc_dur,
                    show_time=stale,
                    pinned_ip=pinned_ips.get(name),
                    ring24h=ring24h,
                    today_summary=today_text,
                )))
            else:
                icon = "⚪" if enabled else "⏸"
                paused_tag = "" if enabled else " <i>[已暂停]</i>"
                if "cidr" in target and "port" in target:
                    endpoint = "  " + code(f"{target['cidr']}:{target['port']}")
                else:
                    endpoint = ""
                title = target_title_html(name, target)
                blocks.append(f"{icon} {title}{paused_tag}{endpoint}\n└ 暂无探测结果")
        footer_dt = (latest_dt or now_utc).astimezone(BEIJING_TZ)
        blocks.append(f"🕒 <i>{footer_dt:%Y-%m-%d %H:%M:%S} (UTC+8)</i>")
        await self.core.telegram.send_or_edit(
            "\n\n".join(blocks),
            buttons=buttons,
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )
