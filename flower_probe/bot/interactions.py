import asyncio
import ipaddress
import re
import time
import secrets

from ..config import (
    INPUT_TIMEOUT_SECONDS, IP_CHANGE_MODES, IP_CHANGE_MODE_LABELS, LATENCY_PRESETS,
    MAX_TARGETS, log,
)
from ..state import parse_domain, parse_target
from .formatting import (
    ACCESS_COMMANDS, ADMIN_STATUS_BUTTONS, CANCEL_BUTTON, READ_COMMANDS, cidr_fingerprint, code,
    domain_fingerprint, esc, format_interval, format_ports_html, guest_close_buttons, input_footer,
    target_title_html,
)


class Interactions:
    async def _answer_cb(self, callback_id, text=None, *, show_alert=False):
        kwargs = {"callback_query_id": callback_id}
        if text:
            kwargs["text"] = text
        if show_alert:
            kwargs["show_alert"] = True
        try:
            await self.core.telegram.call("answerCallbackQuery", **kwargs)
        except RuntimeError as exc:
            log("WARN", f"answerCallbackQuery failed (ignored): {exc}")

    async def confirm(
        self,
        action,
        label,
        target=None,
        *,
        is_edit=None,
        chat_id=None,
        edit_msg_id=None,
        reply_to=None,
    ):
        target_chat = self.core.telegram.admin if chat_id is None else chat_id
        nonce = secrets.token_hex(6)
        self.pending = {
            "step": "confirm", "nonce": nonce, "action": action,
            "label": label, "target": target, "is_edit": is_edit, "chat_id": target_chat,
            "expires": time.monotonic() + INPUT_TIMEOUT_SECONDS,
        }
        current = self.core.state["targets"].get(label)
        old = code(f'{current["cidr"]}:{current["port"]}') if current else "未配置"
        if action == "save":
            heading = "✏️ <b>确认修改入口</b>" if current else "➕ <b>确认新增入口</b>"
            new = code(f'{target["cidr"]}:{target["port"]}')
            display_target = target if (target and target.get("name")) else (current or target)
            title = f"{heading}\n{target_title_html(label, display_target)}\n{old} → {new}"
        elif action == "delete":
            title = (
                f"🗑 <b>确认删除入口</b>\n{target_title_html(label, current)}  {old}\n"
                "<i>删除后将记住该网段，自动发现不再加回（/domains → 忽略列表 可随时恢复）。</i>"
            )
        elif action == "deldom":
            title = f"🗑 <b>确认删除域名</b>\n{code(label)}"
        else:
            will_pause = current.get("enabled", True) if current else True
            heading = "⏸ <b>确认暂停入口</b>" if will_pause else "▶️ <b>确认启用入口</b>"
            title = f"{heading}\n{target_title_html(label, current)}  {old}"
        title += f"\n<i>⏱ 确认按钮 {INPUT_TIMEOUT_SECONDS // 60} 分钟内有效。</i>"
        await self.core.telegram.send_or_edit(
            title,
            [[
                {"text": "✅ 确认", "callback_data": f"confirm:{nonce}"},
                {"text": "✖️ 取消", "callback_data": "cancel"},
            ]],
            chat_id=target_chat,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def begin_input(self, pending_data, prompt_text, *, chat_id, is_group, reply_to=None):
        sent = await self.core.telegram.send(
            prompt_text + input_footer(is_group),
            buttons=CANCEL_BUTTON,
            chat_id=chat_id,
            reply_to=reply_to,
        )
        msg_ids = set()
        if isinstance(sent, dict) and isinstance(sent.get("message_id"), int):
            msg_ids.add(sent["message_id"])
        pending_data.update(
            {
                "chat_id": chat_id,
                "is_group": is_group,
                "prompt_msg_ids": msg_ids,
                "expires": time.monotonic() + INPUT_TIMEOUT_SECONDS,
            }
        )
        self.pending = pending_data

    async def send_input_error(self, pending, error_text, *, chat_id, is_group, reply_to=None):
        sent = await self.core.telegram.send(
            f"⚠️ {esc(error_text)}" + input_footer(is_group),
            buttons=CANCEL_BUTTON,
            chat_id=chat_id,
            reply_to=reply_to,
        )
        if isinstance(sent, dict) and isinstance(sent.get("message_id"), int):
            pending.setdefault("prompt_msg_ids", set()).add(sent["message_id"])

    async def callback(self, callback):
        cb_msg = callback.get("message") or {}
        chat = cb_msg.get("chat", {})
        chat_id = chat.get("id")
        chat_type = chat.get("type")
        from_id = callback.get("from", {}).get("id")
        is_admin = from_id == self.core.telegram.admin
        command, _, value = callback.get("data", "").partition(":")
        is_guest_close = command == "close" and bool(re.fullmatch(r"[1-9][0-9]{0,15}", value))
        if is_guest_close:
            if not (is_admin or from_id == int(value)):
                await self._answer_cb(
                    callback["id"],
                    "⛔ 仅发起人或管理员可关闭此消息",
                    show_alert=True,
                )
                return
        elif not is_admin:
            await self._answer_cb(
                callback["id"],
                "⛔ 仅管理员可操作管理按钮",
                show_alert=True,
            )
            return
        if chat_type not in {"private", "group", "supergroup"} or not isinstance(chat_id, int):
            await self._answer_cb(callback["id"], "⚠️ 不支持的会话类型")
            return
        is_group = chat_type in {"group", "supergroup"}
        edit_msg_id = cb_msg.get("message_id")
        origin_reply = (cb_msg.get("reply_to_message") or {}).get("message_id")
        reply_to = (origin_reply or edit_msg_id) if is_group else None
        answered = False
        toast = None
        if command in {"restore", "discover"} or (command == "probe" and value in self.core.state["targets"]):
            await self._answer_cb(callback["id"])
            answered = True
        try:
            if command == "close":
                if is_admin and self.pending and self.pending.get("chat_id") == chat_id:
                    self.pending = None
                deleted = await self.core.telegram.delete_message(chat_id, edit_msg_id)
                if not deleted and edit_msg_id is not None:
                    fallback_text = "✅ 状态卡片已关闭" if is_guest_close else "✅ 面板已关闭"
                    try:
                        await self.core.telegram.edit(chat_id, edit_msg_id, fallback_text, buttons=[])
                    except RuntimeError:
                        pass
                toast = "✅ 状态卡片已关闭" if is_guest_close else "✅ 面板已关闭"
            elif command in {"panel", "panel_refresh"}:
                self.pending = None
                await self.show_panel(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
                if command == "panel_refresh":
                    toast = "✅ 控制面板已刷新"
            elif command in {"status", "status_refresh"}:
                self.pending = None
                await self.show_status(
                    chat_id=chat_id,
                    edit_msg_id=edit_msg_id,
                    reply_to=reply_to,
                    buttons=ADMIN_STATUS_BUTTONS,
                )
                if command == "status_refresh":
                    toast = "✅ 已刷新最新状态"
            elif command == "probe_all":
                self.pending = None
                await self.start_probe_manual(chat_id=chat_id, reply_to=reply_to)
            elif command == "settings":
                self.pending = None
                await self.show_settings(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
            elif command in {
                "set_fast", "set_int", "set_disc", "set_lat", "weekly", "weekly_refresh",
                "toggle_weekly", "toggle_loss", "toggle_ip_mode", "reset_settings",
            }:
                toast = await self._settings_action(command, value, chat_id, edit_msg_id, reply_to)
            elif command in {"pin", "pin_alert", "unpin", "pinmenu"}:
                toast = await self._pin_action(command, value, cb_msg, chat_id, edit_msg_id, reply_to)
            elif command in {
                "domains", "discover", "adddom", "deldom_menu", "deldom", "ignored", "restore",
                "cand_ports", "edit_cand_ports", "reset_cand_ports",
            }:
                toast = await self._domain_action(command, value, chat_id, edit_msg_id, reply_to, is_group)
            elif command in {"view", "view_refresh", "rename", "edit", "delete", "toggle", "probe"}:
                if value in self.core.state["targets"]:
                    toast = await self._target_action(command, value, chat_id, edit_msg_id, reply_to, is_group)
                else:
                    toast = "⚠️ 入口已变更或按钮已过期，请刷新列表"
            else:
                toast = await self._management_action(command, value, chat_id, edit_msg_id, reply_to, is_group)
        finally:
            if not answered:
                await self._answer_cb(callback["id"], toast)

    async def _settings_action(self, command, value, chat_id, edit_msg_id, reply_to):
        toast = None
        if command == "set_fast":
            if not value.isdigit():
                return "⚠️ 按钮参数无效"
            self.pending = None
            try:
                self.core.update_settings(fast_interval_seconds=int(value))
                if self.core.fast_interval > 0:
                    notice = f"✅ 已知 IP 快检已设为每 <b>{format_interval(self.core.fast_interval)}</b> 并即时生效。"
                else:
                    notice = "✅ 已知 IP 快检已关闭并即时生效。"
            except ValueError as exc:
                notice = f"⚠️ {esc(exc)}"
            except OSError as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_settings(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
        elif command == "set_int":
            if not value.isdigit():
                return "⚠️ 按钮参数无效"
            self.pending = None
            try:
                self.core.update_settings(interval_seconds=int(value))
                notice = f"✅ 全段扫描已调整为每 <b>{format_interval(self.core.interval)}</b> 并即时生效。"
            except ValueError as exc:
                notice = f"⚠️ {esc(exc)}"
            except OSError as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_settings(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
        elif command == "set_disc":
            if not value.isdigit():
                return "⚠️ 按钮参数无效"
            self.pending = None
            try:
                self.core.update_settings(discover_interval_seconds=int(value))
                notice = f"✅ 域名发现已调整为每 <b>{format_interval(self.core.discover_interval)}</b> 并即时生效。"
            except ValueError as exc:
                notice = f"⚠️ {esc(exc)}"
            except OSError as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_settings(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
        elif command == "set_lat":
            if value not in LATENCY_PRESETS:
                return "⚠️ 按钮参数无效"
            self.pending = None
            try:
                self.core.update_settings(latency_profile=value)
                preset = LATENCY_PRESETS[value]
                notice = f"✅ 延迟波动告警已切换为 <b>{esc(preset['label'])}</b>（{esc(preset['desc'])}）。"
            except (ValueError, OSError) as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_settings(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
        elif command in {"weekly", "weekly_refresh"}:
            self.pending = None
            await self.show_weekly_stats(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
            if command == "weekly_refresh":
                toast = "✅ 已刷新周期统计"
        elif command == "toggle_weekly":
            self.pending = None
            try:
                self.core.update_settings(weekly_report=not self.core.weekly_report)
                notice = (
                    "✅ 每周总结推送已开启（每周一 09:00）。"
                    if self.core.weekly_report else "✅ 每周总结推送已关闭。"
                )
            except OSError as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_settings(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
        elif command == "toggle_loss":
            self.pending = None
            try:
                self.core.update_settings(loss_alert=not self.core.loss_alert)
                notice = f"✅ 全段丢包告警已{'开启' if self.core.loss_alert else '关闭'}。"
            except OSError as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_settings(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
        elif command == "toggle_ip_mode":
            self.pending = None
            idx = IP_CHANGE_MODES.index(self.core.ip_change_mode)
            next_mode = IP_CHANGE_MODES[(idx + 1) % len(IP_CHANGE_MODES)]
            try:
                self.core.update_settings(ip_change_mode=next_mode)
                notice = (
                    f"✅ IP 变动通知已切换为 <b>{IP_CHANGE_MODE_LABELS[next_mode]}</b>"
                    "（在用 IP 失联始终强提醒）。"
                )
            except (ValueError, OSError) as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_settings(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
        elif command == "reset_settings":
            self.pending = None
            try:
                self.core.update_settings(reset=True)
                notice = "✅ 已恢复推荐默认设置并即时生效。"
            except OSError as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_settings(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
        return toast

    async def _pin_action(self, command, value, cb_msg, chat_id, edit_msg_id, reply_to):
        if command in {"pin", "pin_alert"}:
            self.pending = None
            parts = value.split(":")
            if len(parts) not in (2, 3):
                return "⚠️ 入口已变更或按钮已过期，请刷新列表"
            pin_label, host_str = parts[0], parts[1]
            expected_fp = parts[2] if len(parts) == 3 else None
            target = self.core.state["targets"].get(pin_label)
            if not target or not host_str.isdigit():
                return "⚠️ 入口已变更或按钮已过期，请刷新列表"
            if expected_fp is not None and expected_fp != cidr_fingerprint(target.get("cidr", "")):
                return "⚠️ 入口网段已变更，按钮已过期，请刷新后重试"
            try:
                ip = self.core.set_pinned_ip(pin_label, host_str)
            except OSError as exc:
                if command == "pin":
                    await self.show_pin_menu(
                        pin_label,
                        chat_id=chat_id,
                        edit_msg_id=edit_msg_id,
                        reply_to=reply_to,
                        notice=f"⚠️ 保存状态失败：{esc(exc)}",
                    )
                return "⚠️ 保存状态失败"
            if not ip:
                return "⚠️ 无效的 IP 主机号"
            if command == "pin":
                await self.show_pin_menu(
                    pin_label,
                    chat_id=chat_id,
                    edit_msg_id=edit_msg_id,
                    reply_to=reply_to,
                    notice=f"✅ 已将 {code(ip)} 钉选为当前在用 IP。",
                )
                return "✅ 已更新在用 IP"
            if edit_msg_id is not None:
                old_kb = ((cb_msg.get("reply_markup") or {}).get("inline_keyboard")) or []
                new_kb = []
                for row in old_kb:
                    new_row = []
                    for btn in row:
                        if btn.get("callback_data") == f"pin_alert:{value}":
                            new_row.append({
                                "text": f"✅ 已改钉在用 {ip}",
                                "callback_data": f"pinmenu:{pin_label}",
                            })
                        else:
                            new_row.append(btn)
                    new_kb.append(new_row)
                if not new_kb:
                    new_kb = [[{"text": f"✅ 已改钉在用 {ip}", "callback_data": f"pinmenu:{pin_label}"}]]
                await self.core.telegram.edit_buttons(chat_id, edit_msg_id, new_kb)
            return "✅ 已更新在用 IP"
        if command == "unpin":
            self.pending = None
            if value not in self.core.state["targets"]:
                return "⚠️ 入口已变更或按钮已过期，请刷新列表"
            try:
                self.core.clear_pinned_ip(value)
                notice = "✅ 已取消在用 IP 钉选。"
                toast = None
            except OSError as exc:
                notice = f"⚠️ 保存状态失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_pin_menu(
                value,
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
                notice=notice,
            )
            return toast
        if command == "pinmenu":
            self.pending = None
            if value not in self.core.state["targets"]:
                return "⚠️ 入口已变更或按钮已过期，请刷新列表"
            await self.show_pin_menu(value, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
        return None

    async def _domain_action(self, command, value, chat_id, edit_msg_id, reply_to, is_group):
        if command == "domains":
            self.pending = None
            await self.show_domains(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
        elif command == "discover":
            self.pending = None
            await self.start_discover(chat_id=chat_id, reply_to=reply_to)
        elif command == "adddom":
            await self.begin_input(
                {"step": "add_domain"},
                "➕ 请发送要新增的域名（支持空格或换行分隔多个）\n"
                f"例如：{code('entry.example.com')}",
                chat_id=chat_id,
                is_group=is_group,
                reply_to=reply_to,
            )
        elif command == "deldom_menu":
            self.pending = None
            await self.show_delete_domains(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
        elif command == "deldom":
            domains = self.core.state.get("domains", [])
            domain = None
            if value.startswith("h:"):
                target_hash = value[2:]
                for candidate in domains:
                    if domain_fingerprint(candidate) == target_hash:
                        domain = candidate
                        break
            elif value.isdigit() and int(value) < len(domains):
                domain = domains[int(value)]
            if domain is None:
                return "⚠️ 该域名已变更或按钮已过期"
            await self.confirm(
                "deldom",
                domain,
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
        elif command == "ignored":
            self.pending = None
            await self.show_ignored(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
        elif command == "restore":
            self.pending = None
            await self.restore_ignored_cidr(
                value, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
            )
        elif command == "cand_ports":
            self.pending = None
            await self.show_candidate_ports(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
        elif command == "edit_cand_ports":
            current_ports = ", ".join(str(p) for p in self.core.candidate_ports)
            await self.begin_input(
                {"step": "set_candidate_ports"},
                "🔌 <b>修改发现候选端口</b>\n"
                f"当前列表：{code(current_ports)}\n"
                "请发送 1–16 个端口（1–65535，逗号或空格分隔，按顺序优先探测并自动去重）\n"
                f"例如：{code('443, 8443')}\n"
                "<i>仅影响后续自动发现与忽略网段恢复，已有入口沿用各自端口。</i>",
                chat_id=chat_id,
                is_group=is_group,
                reply_to=reply_to,
            )
        elif command == "reset_cand_ports":
            self.pending = None
            toast = None
            try:
                self.core.update_candidate_ports([443])
                notice = f"✅ 已恢复默认候选端口 {code(443)} 并即时生效。"
            except (ValueError, OSError) as exc:
                notice = f"⚠️ 保存失败：{esc(exc)}"
                toast = "⚠️ 保存状态失败"
            await self.show_candidate_ports(
                chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to, notice=notice
            )
            return toast
        return None

    async def _management_action(self, command, value, chat_id, edit_msg_id, reply_to, is_group):
        if command == "access":
            self.pending = None
            await self.show_access(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
        elif command == "targets":
            self.pending = None
            await self.show_targets(chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
        elif command == "reorder":
            self.pending = None
            page = int(value) if value.isdigit() else 0
            await self.show_reorder_targets(
                page=page, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
            )
        elif command in {"move_up", "move_down"}:
            self.pending = None
            move_label, _, page_str = value.partition(":")
            if move_label not in self.core.state["targets"]:
                return "⚠️ 入口已变更或按钮已过期，请刷新列表"
            page = int(page_str) if page_str.isdigit() else 0
            direction = -1 if command == "move_up" else 1
            try:
                moved = self.core.move_target_order(move_label, direction)
            except OSError as exc:
                await self.show_reorder_targets(
                    page=page,
                    chat_id=chat_id,
                    edit_msg_id=edit_msg_id,
                    reply_to=reply_to,
                    notice=f"⚠️ 保存状态失败：{esc(exc)}",
                )
                return "⚠️ 保存状态失败"
            if not moved:
                return "ℹ️ 已在当前分组边界"
            ordered_labels = [lbl for lbl, _ in self.core.ordered_target_items()]
            new_page = ordered_labels.index(move_label) // 15 if move_label in ordered_labels else page
            await self.show_reorder_targets(
                page=new_page, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
            )
        elif command == "noop":
            return None
        elif command == "revu":
            if not re.fullmatch(r"[1-9][0-9]{0,15}", value):
                return "⚠️ 按钮参数无效"
            self.pending = None
            await self.revoke_access_direct(
                "authorized_users", int(value), chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
            )
        elif command == "revg":
            if not re.fullmatch(r"-[1-9][0-9]{0,15}", value):
                return "⚠️ 按钮参数无效"
            self.pending = None
            await self.revoke_access_direct(
                "authorized_groups", int(value), chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
            )
        elif command == "cancel":
            self.pending = None
            await self.core.telegram.send_or_edit(
                "✖️ 已取消。",
                buttons=[[
                    {"text": "🏠 返回控制面板", "callback_data": "panel"},
                    {"text": "❌ 关闭", "callback_data": "close"},
                ]],
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
        elif command == "confirm":
            await self.apply_change(value, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to)
        elif command == "add":
            await self.begin_input(
                {"step": "input", "label": None},
                "➕ 请发送 <b>入口代号 网段 端口 [中文名]</b>\n"
                f"例如：{code('NODE1 203.0.113.0/24 443 节点一')}",
                chat_id=chat_id,
                is_group=is_group,
                reply_to=reply_to,
            )
        return None

    async def _target_action(self, command, value, chat_id, edit_msg_id, reply_to, is_group):
        if command in {"view", "view_refresh"}:
            self.pending = None
            enabled = self.core.state["targets"][value].get("enabled", True)
            toggle_label = "⏸ 暂停" if enabled else "▶️ 启用"
            pinned = self.core.state.get("pinned_ips", {}).get(value)
            pin_label = (
                f"📌 在用 .{int(ipaddress.IPv4Address(pinned)) % 256}"
                if pinned else "📌 设置在用 IP"
            )
            await self.show_status(
                value,
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
                buttons=[
                    [
                        {"text": "🔎 立即探测", "callback_data": f"probe:{value}"},
                        {"text": pin_label, "callback_data": f"pinmenu:{value}"},
                    ],
                    [
                        {"text": "🏷 重命名", "callback_data": f"rename:{value}"},
                        {"text": "✏️ 修改网段/端口", "callback_data": f"edit:{value}"},
                    ],
                    [
                        {"text": toggle_label, "callback_data": f"toggle:{value}"},
                        {"text": "🗑 删除并忽略", "callback_data": f"delete:{value}"},
                    ],
                    [
                        {"text": "🔄 刷新", "callback_data": f"view_refresh:{value}"},
                        {"text": "⬅️ 返回列表", "callback_data": "targets"},
                        {"text": "❌ 关闭", "callback_data": "close"},
                    ],
                ],
            )
            if command == "view_refresh":
                return "✅ 已刷新入口状态"
        elif command == "rename":
            title = target_title_html(value, self.core.state["targets"][value])
            await self.begin_input(
                {"step": "rename", "label": value},
                f"🏷 请发送 {title} 的新名称\n"
                f"• 仅改中文名：{code('节点一')}\n"
                f"• 同时改代号和中文名：{code('NODE1 节点一')}\n"
                "<i>提示：纯英文/数字开头的首词会被识别为新代号。</i>",
                chat_id=chat_id,
                is_group=is_group,
                reply_to=reply_to,
            )
        elif command == "edit":
            await self.begin_input(
                {"step": "input", "label": value},
                f"✏️ 请发送 <b>{esc(value)}</b> 的网段和端口\n"
                f"例如：{code('203.0.113.0/24 443')}",
                chat_id=chat_id,
                is_group=is_group,
                reply_to=reply_to,
            )
        elif command in {"delete", "toggle"}:
            await self.confirm(
                command, value, chat_id=chat_id, edit_msg_id=edit_msg_id, reply_to=reply_to
            )
        elif command == "probe":
            self.pending = None
            await self.start_probe_manual(value, chat_id=chat_id, reply_to=reply_to)
        return None

    async def handle_admin_input(self, text, chat_id, reply_to=None, *, is_group=False):
        pending = self.pending
        if not pending or pending.get("chat_id") != chat_id or pending.get("step") == "confirm":
            return
        if time.monotonic() > pending["expires"]:
            self.pending = None
            await self.core.telegram.send(
                "⏱ 当前输入操作已超时，请重新点击按钮发起操作。",
                chat_id=chat_id,
                reply_to=reply_to,
            )
            return
        step = pending["step"]
        if step == "rename":
            try:
                await self.apply_rename(pending["label"], text, chat_id=chat_id, reply_to=reply_to)
            except ValueError as exc:
                await self.send_input_error(
                    pending, str(exc), chat_id=chat_id, is_group=is_group, reply_to=reply_to
                )
            return
        if step == "set_candidate_ports":
            try:
                ports = self.core.update_candidate_ports(text)
            except ValueError as exc:
                await self.send_input_error(
                    pending, str(exc), chat_id=chat_id, is_group=is_group, reply_to=reply_to
                )
                return
            except OSError as exc:
                await self.send_input_error(
                    pending, f"保存状态失败：{exc}", chat_id=chat_id, is_group=is_group, reply_to=reply_to
                )
                return
            self.pending = None
            await self.core.telegram.send(
                f"✅ 发现候选端口已更新（共 {len(ports)} 个，按顺序优先探测）：\n"
                f"🔌 {format_ports_html(ports)}\n"
                "<i>已即时生效，仅影响后续自动发现与忽略网段恢复。</i>",
                [[
                    {"text": "🧭 立即发现", "callback_data": "discover"},
                    {"text": "🔌 候选端口", "callback_data": "cand_ports"},
                    {"text": "⬅️ 域名管理", "callback_data": "domains"},
                ]],
                chat_id=chat_id,
                reply_to=reply_to,
            )
            return
        if step == "add_domain":
            tokens = [item.strip() for item in re.split(r"[\s,，]+", text) if item.strip()]
            if not tokens:
                await self.send_input_error(
                    pending, "请输入至少一个域名。", chat_id=chat_id, is_group=is_group, reply_to=reply_to
                )
                return
            try:
                new_domains = [parse_domain(item) for item in tokens]
            except ValueError as exc:
                await self.send_input_error(
                    pending, str(exc), chat_id=chat_id, is_group=is_group, reply_to=reply_to
                )
                return
            try:
                added = self.core.add_domains(new_domains)
            except OSError as exc:
                self.pending = None
                await self.core.telegram.send(
                    f"⚠️ 保存状态失败：{esc(exc)}",
                    [[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                    chat_id=chat_id,
                    reply_to=reply_to,
                )
                return
            if added is None:
                self.pending = None
                await self.core.telegram.send(
                    "⚠️ 域名数量已达上限。",
                    [[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                    chat_id=chat_id,
                    reply_to=reply_to,
                )
                return
            self.pending = None
            if added:
                log("INFO", f"Added domain(s): {', '.join(added)}")
                summary = "、".join(code(d) for d in added)
                await self.core.telegram.send(
                    f"✅ 已新增域名：{summary}",
                    [[
                        {"text": "🧭 立即发现", "callback_data": "discover"},
                        {"text": "⬅️ 返回域名管理", "callback_data": "domains"},
                    ]],
                    chat_id=chat_id,
                    reply_to=reply_to,
                )
            else:
                await self.core.telegram.send(
                    "ℹ️ 这些域名已在监控列表中。",
                    [[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                    chat_id=chat_id,
                    reply_to=reply_to,
                )
            return
        if step == "input":
            editing = pending["label"]
            if editing:
                values = text.split()
                if len(values) != 2:
                    await self.send_input_error(
                        pending,
                        "格式有误，请发送：网段 端口。",
                        chat_id=chat_id,
                        is_group=is_group,
                        reply_to=reply_to,
                    )
                    return
                raw_label, raw_cidr, raw_port, raw_name = editing, values[0], values[1], ""
            else:
                values = text.split(maxsplit=3)
                if len(values) < 3:
                    await self.send_input_error(
                        pending,
                        "格式有误，请按提示填写：入口代号 网段 端口 [中文名]。",
                        chat_id=chat_id,
                        is_group=is_group,
                        reply_to=reply_to,
                    )
                    return
                raw_label, raw_cidr, raw_port = values[0], values[1], values[2]
                raw_name = values[3] if len(values) == 4 else ""
            try:
                label, target = parse_target(raw_label, raw_cidr, raw_port, raw_name)
                if not editing and label in self.core.state["targets"]:
                    raise ValueError("入口代号已存在，请从入口列表修改。")
                if not editing and len(self.core.state["targets"]) >= MAX_TARGETS:
                    raise ValueError("入口清单已达上限。")
            except ValueError as exc:
                await self.send_input_error(
                    pending, str(exc), chat_id=chat_id, is_group=is_group, reply_to=reply_to
                )
                return
            await self.confirm(
                "save",
                label,
                target,
                is_edit=bool(editing),
                chat_id=chat_id,
                reply_to=reply_to,
            )

    async def dispatch_admin_command(self, command, argument, message, chat_id, reply_to=None):
        if command == "/start":
            self.pending = None
            await self.show_panel(chat_id=chat_id, reply_to=reply_to)
        elif command == "/targets":
            self.pending = None
            await self.show_targets(chat_id=chat_id, reply_to=reply_to)
        elif command == "/status":
            self.pending = None
            log("INFO", f"Admin requested /status in {chat_id}")
            await self.show_status(chat_id=chat_id, reply_to=reply_to, buttons=ADMIN_STATUS_BUTTONS)
        elif command == "/help":
            self.pending = None
            await self.send_help(True, chat_id, reply_to=reply_to)
        elif command == "/domains":
            self.pending = None
            await self.show_domains(chat_id=chat_id, reply_to=reply_to)
        elif command == "/discover":
            self.pending = None
            await self.start_discover(chat_id=chat_id, reply_to=reply_to)
        elif command == "/probe":
            self.pending = None
            await self.start_probe_manual(chat_id=chat_id, reply_to=reply_to)
        elif command == "/access":
            self.pending = None
            await self.show_access(chat_id=chat_id, reply_to=reply_to)
        elif command == "/cancel":
            self.pending = None
            await self.core.telegram.send("✖️ 已取消。", chat_id=chat_id, reply_to=reply_to)
        elif command.startswith("/") and command[1:] in ACCESS_COMMANDS:
            self.pending = None
            reply = await self.set_access(command[1:], argument, message)
            await self.core.telegram.send(reply, chat_id=chat_id, reply_to=reply_to)
        else:
            return False
        return True

    async def message(self, message):
        self.core.remember_user(message.get("from"))
        replied = message.get("reply_to_message")
        if isinstance(replied, dict):
            self.core.remember_user(replied.get("from"))
            self.core.remember_user(replied.get("forward_from"))

        chat = message.get("chat", {})
        user_id = message.get("from", {}).get("id")
        chat_id = chat.get("id")
        chat_type = chat.get("type")
        is_group = chat_type in {"group", "supergroup"}
        is_admin = user_id == self.core.telegram.admin

        text = message.get("text", "").strip()
        if not text:
            return
        parts = text.split(maxsplit=1)
        raw_command = parts[0] if parts else ""
        argument = parts[1] if len(parts) > 1 else ""
        command, _, bot_mention = raw_command.partition("@")
        if bot_mention:
            if not self.bot_username:
                self.bot_username = (await self.core.telegram.call("getMe"))["username"]
            if bot_mention.casefold() != self.bot_username.casefold():
                return

        if is_group:
            reply_to = message.get("message_id")
            if chat_id in self.pending_group_sync and chat_id in self.core.state["authorized_groups"]:
                try:
                    await self.sync_group_commands(chat_id)
                    self.pending_group_sync.discard(chat_id)
                    log("INFO", f"Lazy-synced commands for group {chat_id}")
                except RuntimeError:
                    pass
            if is_admin:
                if command.startswith("/"):
                    handled = await self.dispatch_admin_command(
                        command, argument, message, chat_id, reply_to=reply_to
                    )
                    if handled:
                        return
                elif (
                    self.pending
                    and self.pending.get("chat_id") == chat_id
                    and self.pending.get("step") != "confirm"
                    and isinstance(replied, dict)
                    and replied.get("message_id") in self.pending.get("prompt_msg_ids", set())
                ):
                    await self.handle_admin_input(text, chat_id, reply_to=reply_to, is_group=True)
                    return
            if chat_id not in self.core.state["authorized_groups"]:
                return
            if command == "/status":
                log("INFO", f"Group {chat_id} user {user_id} requested /status")
                await self.show_status(
                    chat_id=chat_id,
                    reply_to=reply_to,
                    buttons=guest_close_buttons(user_id),
                )
            elif command == "/help":
                await self.send_help(False, chat_id, reply_to=reply_to)
            return

        if (chat_type != "private" or chat_id != user_id
                or not self.core.can_read(user_id)):
            return
        if message.get("sender_chat"):
            return
        if command == "/status" or (command == "/start" and argument == "status"):
            if is_admin:
                self.pending = None
            log("INFO", f"User {user_id} requested /status")
            await self.show_status(
                chat_id=chat_id,
                buttons=ADMIN_STATUS_BUTTONS if is_admin else guest_close_buttons(user_id),
            )
            return
        if command == "/help" or (command == "/start" and argument == "help"):
            if is_admin:
                self.pending = None
            await self.send_help(is_admin, chat_id)
            return
        if not is_admin:
            if command == "/start":
                await self.set_commands(chat_id, READ_COMMANDS)
                await self.send_help(False, chat_id)
            return
        if command.startswith("/"):
            await self.dispatch_admin_command(command, argument, message, chat_id)
        elif self.pending and self.pending.get("chat_id") == chat_id:
            await self.handle_admin_input(text, chat_id, is_group=False)

    async def poll(self):
        while True:
            try:
                updates = await self.core.telegram.call(
                    "getUpdates", offset=self.core.state["offset"], timeout=25,
                    allowed_updates=["message", "callback_query", "my_chat_member"])
                if updates:
                    for update in updates:
                        self.core.state["offset"] = update["update_id"] + 1
                        try:
                            if "callback_query" in update:
                                await self.callback(update["callback_query"])
                            elif "message" in update:
                                await self.message(update["message"])
                            elif "my_chat_member" in update:
                                await self.handle_my_chat_member(update["my_chat_member"])
                        except Exception as exc:
                            log(
                                "ERROR",
                                f"Update {update.get('update_id')} handler failed: {type(exc).__name__}: {exc}",
                            )
                    self.core.save()
            except RuntimeError as exc:
                log("WARN", f"Polling error: {exc}")
                await asyncio.sleep(10)
