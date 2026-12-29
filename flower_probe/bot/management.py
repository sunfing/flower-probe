import asyncio
import re
import time
from ..config import MAX_TARGETS, USERNAME_RE, log
from ..state import validate_label, validate_name, validate_note
from .formatting import (
    ACCESS_COMMANDS,
    code,
    esc,
    estimate_discover_seconds,
    format_duration,
    format_eta,
    format_ip_list_html,
    format_user_display,
    target_title_html,
)


class Management:
    async def lookup_chat_note(self, entity_id):
        try:
            info = await self.core.telegram.call("getChat", chat_id=entity_id)
        except RuntimeError:
            return ""
        if not isinstance(info, dict):
            return ""
        if info.get("title"):
            return str(info["title"]).strip()[:32]
        return format_user_display(info)

    async def resolve_access_target(self, command, argument, message=None):
        collection, usage = ACCESS_COMMANDS[command]
        is_user = collection == "authorized_users"
        parts = argument.strip().split(maxsplit=1) if argument.strip() else []
        first = parts[0] if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        chat = (message or {}).get("chat", {})
        chat_type = chat.get("type", "")
        replied = (message or {}).get("reply_to_message") or {}

        if is_user and replied and (not first or (not re.fullmatch(r"[1-9][0-9]{0,15}", first) and not USERNAME_RE.fullmatch(first))):
            target_user = replied.get("forward_from")
            if not target_user:
                forward_origin = replied.get("forward_origin")
                is_hidden_forward = bool(replied.get("forward_sender_name")) or (
                    isinstance(forward_origin, dict) and forward_origin.get("type") != "user"
                )
                if is_hidden_forward:
                    return (
                        None,
                        "",
                        "",
                        "⚠️ 无法从转发消息获取用户 ID（对方可能开启了转发隐私保护或来源非个人账号），请直接提供数字 ID。",
                    )
                if isinstance(forward_origin, dict) and forward_origin.get("type") == "user":
                    target_user = forward_origin.get("sender_user")
                else:
                    target_user = replied.get("from")
            if not isinstance(target_user, dict) or not isinstance(target_user.get("id"), int):
                return None, "", "", "⚠️ 无法从引用消息获取用户 ID（对方可能开启了转发隐私保护），请直接提供数字 ID。"
            if target_user.get("is_bot"):
                return None, "", "", "⚠️ 不能授权机器人账号。"
            self.core.remember_user(target_user)
            return target_user["id"], argument.strip(), format_user_display(target_user), None

        if not is_user and chat_type in {"group", "supergroup"} and (
            not first or (not re.fullmatch(r"-[1-9][0-9]{0,15}", first) and not USERNAME_RE.fullmatch(first))
        ):
            gid = chat.get("id")
            if isinstance(gid, int) and gid < 0:
                return gid, argument.strip(), str(chat.get("title", "")).strip()[:32], None

        if not first:
            return None, "", "", f"ℹ️ {esc(usage)}"

        id_pattern = r"[1-9][0-9]{0,15}" if is_user else r"-[1-9][0-9]{0,15}"
        if re.fullmatch(id_pattern, first):
            return int(first), rest, "", None

        if USERNAME_RE.fullmatch(first):
            uname = first[1:].lower()
            if is_user:
                uid = self.core.state.get("known_users", {}).get(uname)
                if uid:
                    return uid, rest, first, None
                return (
                    None,
                    "",
                    "",
                    f"⚠️ 未记录 {code(first)} 的用户 ID（Telegram 限制 Bot 无法直接按用户名反查未互动过的用户）。\n"
                    "请改用数字 ID，或在群内引用回复对方消息发送 /authorize。",
                )
            try:
                info = await self.core.telegram.call("getChat", chat_id=first)
            except RuntimeError as exc:
                return None, "", "", f"⚠️ 无法解析群组 {code(first)}：{esc(exc)}"
            gid = info.get("id") if isinstance(info, dict) else None
            if not isinstance(gid, int) or gid >= 0:
                return None, "", "", f"⚠️ {code(first)} 不是有效的群组。"
            title = str(info.get("title", "")).strip()[:32]
            return gid, rest, title or first, None

        return None, "", "", f"ℹ️ {esc(usage)}"

    async def set_access(self, command, argument, message=None):
        collection, _ = ACCESS_COMMANDS[command]
        entity, explicit_note, auto_note, err = await self.resolve_access_target(
            command, argument, message
        )
        if err:
            return err
        if entity == self.core.telegram.admin:
            return "ℹ️ 管理员由 <code>TG_ADMIN_ID</code> 指定。"
        try:
            explicit_note = validate_note(explicit_note) if explicit_note else ""
            auto_note = validate_note(auto_note) if auto_note else ""
        except ValueError as exc:
            return f"⚠️ {esc(exc)}"

        already_allowed = entity in self.core.state.get(collection, [])
        if already_allowed and not explicit_note:
            action = "revoke"
            note = self.core.state.get("access_notes", {}).get(str(entity), "")
        elif already_allowed and explicit_note:
            action = "rename_note"
            note = explicit_note
        else:
            action = "grant"
            note = explicit_note or auto_note or await self.lookup_chat_note(entity)

        try:
            self.core.change_access(collection, entity, action, note)
        except OSError as exc:
            return f"⚠️ 保存状态失败：{esc(exc)}"

        display = f"<b>{esc(note)}</b> ({code(entity)})" if note else code(entity)
        log("INFO", f"Access {command} ({action}): entity={entity} note={note!r}")
        if action == "rename_note":
            return f"✅ 已更新备注：{display}。"
        reply = f"✅ 已{'授权' if action == 'grant' else '撤销授权'} {display}。"
        if collection == "authorized_groups":
            try:
                await self.sync_group_commands(entity)
                self.pending_group_sync.discard(entity)
            except RuntimeError as exc:
                err_text = str(exc)
                log("WARN", f"Group {entity} command sync deferred: {err_text}")
                if action == "grant" and (
                    "chat not found" in err_text.lower()
                    or "kicked" in err_text.lower()
                    or "forbidden" in err_text.lower()
                    or "HTTP 400" in err_text
                ):
                    self.pending_group_sync.add(entity)
                    reply = (
                        f"✅ 已预授权群组 {display}。\n"
                        "ℹ️ Bot 当前尚未加入该群，拉 Bot 进群后会自动同步命令菜单（也可进群后重试 /allowgroup）。"
                    )
                else:
                    reply += f"\n⚠️ 群命令菜单同步失败：{esc(err_text)}"
        return reply

    async def revoke_access_direct(self, collection, entity, *, chat_id=None, edit_msg_id=None, reply_to=None):
        if entity not in self.core.state.get(collection, []):
            await self.show_access(
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
                notice=f"ℹ️ {code(entity)} 当前不在授权列表中。",
            )
            return
        note = self.core.state.get("access_notes", {}).get(str(entity), "")
        try:
            self.core.change_access(collection, entity, "revoke")
        except OSError as exc:
            await self.show_access(
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
                notice=f"⚠️ 保存状态失败：{esc(exc)}",
            )
            return
        self.pending_group_sync.discard(entity)
        display = f"<b>{esc(note)}</b> ({code(entity)})" if note else code(entity)
        log("INFO", f"Access quick revoke ({collection}): entity={entity} note={note!r}")
        if collection == "authorized_groups":
            try:
                await self.sync_group_commands(entity)
            except RuntimeError as exc:
                log("WARN", f"Group {entity} menu delete failed: {exc}")
        await self.show_access(
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
            notice=f"✅ 已撤销授权 {display}。",
        )

    async def no_domains(self, target_chat, reply_to):
        await self.core.telegram.send(
            "ℹ️ 当前没有配置发现域名，请先在 /domains 中添加。",
            chat_id=target_chat,
            reply_to=reply_to,
        )

    async def show_discovery(self, added, manual, target_chat, reply_to, domains,
                             discovered, elapsed, existing_hits, ignored_hits, overflow):

        if added:
            blocks = ["🆕 <b>发现新入口网段</b>  <i>(已自动占位入库)</i>"]
            buttons = []
            for label, target, info, detected in added:
                port_note = "已连通确认" if detected else "默认端口·待确认"
                endpoint = code(f"{target['cidr']}:{target['port']}")
                sample_ips = format_ip_list_html(info["ips"], limit=6)
                doms = "、".join(code(d) for d in info["domains"][:3])
                extra_dom = f" 等 {len(info['domains'])} 个" if len(info["domains"]) > 3 else ""
                blocks.append(
                    f"🆕 {target_title_html(label, target)}  {endpoint}\n"
                    f"├ 🔌 端口：{port_note}\n"
                    f"├ 🌐 解析 IP：{sample_ips}\n"
                    f"└ 🔗 来源：{doms}{extra_dom}"
                )
                buttons.append([
                    {"text": f"🏷 重命名 {label}", "callback_data": f"rename:{label}"},
                    {"text": f"🗑 删除并忽略 {label}", "callback_data": f"delete:{label}"},
                ])
            buttons.append([{"text": "⚙️ 打开入口管理", "callback_data": "targets"}])
            try:
                await self.core.telegram.send(
                    "\n\n".join(blocks),
                    buttons=buttons,
                    chat_id=target_chat,
                    reply_to=reply_to if manual else None,
                )
            except RuntimeError as exc:
                log("ERROR", f"Failed to send new-cidr alert: {exc}")

        if manual:
            blocks = [
                "🌐 <b>域名发现结果</b>\n"
                f"共查询 {len(domains)} 个域名 · 发现 {len(discovered)} 个 /24（耗时 {format_duration(elapsed)}）\n"
                f"🟢 已监控 {len(existing_hits)} · 🆕 新增 {len(added)} · 🚫 已忽略 {len(ignored_hits)}"
            ]
            if existing_hits:
                lines = ["<b>已监控网段</b>"]
                for cidr, label, info in sorted(existing_hits, key=lambda item: item[1]):
                    title = target_title_html(label, self.core.state["targets"].get(label))
                    ips = format_ip_list_html(info["ips"], limit=4)
                    suffix = f" · {ips}" if ips else ""
                    lines.append(f"├ {title}  {code(cidr)}{suffix}")
                lines[-1] = "└" + lines[-1][1:]
                blocks.append("\n".join(lines))
            if ignored_hits:
                lines = ["<b>已忽略但重新解析到的网段</b>"]
                for cidr, info in ignored_hits:
                    ips = format_ip_list_html(info["ips"], limit=4)
                    suffix = f" · {ips}" if ips else ""
                    lines.append(f"├ 🚫 {code(cidr)}{suffix}")
                lines[-1] = "└" + lines[-1][1:]
                blocks.append("\n".join(lines))
            if overflow:
                lines = ["⚠️ <b>超出入口上限未入库</b>"]
                for cidr, _ in overflow:
                    lines.append(f"└ {code(cidr)}")
                blocks.append("\n".join(lines))
            buttons = [
                [{"text": f"♻️ 恢复监控 {cidr}", "callback_data": f"restore:{cidr}"}]
                for cidr, _ in ignored_hits
            ]
            buttons.append([
                {"text": "🌐 域名管理", "callback_data": "domains"},
                {"text": "⚙️ 入口管理", "callback_data": "targets"},
            ])
            await self.core.telegram.send(
                "\n\n".join(blocks), buttons=buttons, chat_id=target_chat, reply_to=reply_to
            )


    async def start_discover(self, *, chat_id=None, reply_to=None):
        target_chat = self.core.telegram.admin if chat_id is None else chat_id
        if self.core.is_discover_busy():
            await self.core.telegram.send("⏳ 上一轮域名发现仍在进行中，请稍候。", chat_id=target_chat, reply_to=reply_to)
            return
        domain_count = len(self.core.state.get("domains", []))
        if not domain_count:
            await self.core.telegram.send("ℹ️ 当前没有配置发现域名，请先在 /domains 中添加。", chat_id=target_chat, reply_to=reply_to)
            return
        self.core._discover_starting = True
        try:
            eta = format_eta(estimate_discover_seconds(domain_count))
            await self.core.telegram.send(
                f"🌐 已开始通过 DoH+ECS 发现入口网段（共 {domain_count} 个域名，预计{eta}），完成后将发送结果。",
                chat_id=target_chat,
                reply_to=reply_to,
            )
            self.core.discover_task = asyncio.create_task(
                self.core.discover(manual=True, reply_chat_id=target_chat, reply_to=reply_to)
            )
            self.core.discover_task.add_done_callback(self.core.task_finished)
        finally:
            self.core._discover_starting = False

    async def restore_ignored_cidr(self, cidr, *, chat_id=None, edit_msg_id=None, reply_to=None):
        if cidr not in self.core.state.get("ignored_cidrs", []):
            await self.core.telegram.send_or_edit(
                f"ℹ️ {code(cidr)} 不在忽略列表中。",
                buttons=[[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        if any(target["cidr"] == cidr for target in self.core.state["targets"].values()):
            try:
                self.core.unignore(cidr)
            except OSError as exc:
                await self.core.telegram.send_or_edit(
                    f"⚠️ 保存状态失败：{esc(exc)}",
                    buttons=[[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                    chat_id=chat_id,
                    edit_msg_id=edit_msg_id,
                    reply_to=reply_to,
                )
                return
            await self.core.telegram.send_or_edit(
                f"ℹ️ {code(cidr)} 已在监控列表中，已从忽略列表移除。",
                buttons=[[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        if len(self.core.state["targets"]) >= MAX_TARGETS:
            await self.core.telegram.send_or_edit(
                "⚠️ 入口清单已达上限，请先清理后再恢复。",
                buttons=[[{"text": "⚙️ 打开入口管理", "callback_data": "targets"}]],
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        try:
            label, port = await self.core.restore_target(cidr)
        except (ValueError, OSError) as exc:
            await self.core.telegram.send_or_edit(
                f"⚠️ 恢复监控失败：{esc(exc)}",
                buttons=[[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                chat_id=chat_id,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        await self.core.telegram.send_or_edit(
            f"♻️ 已恢复监控 {target_title_html(label, self.core.state['targets'][label])}  "
            f"{code(f'{cidr}:{port}')}",
            buttons=[
                [
                    {"text": f"🏷 重命名 {label}", "callback_data": f"rename:{label}"},
                    {"text": "🔎 立即探测", "callback_data": f"probe:{label}"},
                ],
                [{"text": "⚙️ 打开入口管理", "callback_data": "targets"}],
            ],
            chat_id=chat_id,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def apply_change(self, nonce, *, chat_id=None, edit_msg_id=None, reply_to=None):
        target_chat = self.core.telegram.admin if chat_id is None else chat_id
        pending = self.pending
        if (not pending or pending["step"] != "confirm"
                or pending["nonce"] != nonce or time.monotonic() > pending["expires"]):
            self.pending = None
            await self.core.telegram.send_or_edit(
                "⚠️ 确认已过期，请重新发起操作。",
                buttons=[[{"text": "⚙️ 返回入口列表", "callback_data": "targets"}]],
                chat_id=target_chat,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        self.pending = None
        label, action = pending["label"], pending["action"]

        if action == "deldom":
            try:
                removed = self.core.remove_domain(label)
            except OSError as exc:
                await self.core.telegram.send_or_edit(
                    f"⚠️ 保存状态失败：{esc(exc)}",
                    [[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                    chat_id=target_chat,
                    edit_msg_id=edit_msg_id,
                    reply_to=reply_to,
                )
                return
            if not removed:
                await self.core.telegram.send_or_edit(
                    f"⚠️ 域名 {code(label)} 已不存在或已被删除。",
                    [[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                    chat_id=target_chat,
                    edit_msg_id=edit_msg_id,
                    reply_to=reply_to,
                )
                return
            log("INFO", f"Removed domain: {label}")
            await self.core.telegram.send_or_edit(
                f"✅ 已删除域名 {code(label)}。",
                [[{"text": "⬅️ 返回域名管理", "callback_data": "domains"}]],
                chat_id=target_chat,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return

        targets = self.core.state["targets"]
        is_edit = pending.get("is_edit")
        if action in {"delete", "toggle"} and label not in targets:
            await self.core.telegram.send_or_edit(
                "⚠️ 入口已不存在或已变更，请刷新列表后重试。",
                [[{"text": "⚙️ 返回入口列表", "callback_data": "targets"}]],
                chat_id=target_chat,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        if action == "save" and is_edit is True and label not in targets:
            await self.core.telegram.send_or_edit(
                "⚠️ 入口已不存在或已变更，请刷新列表后重试。",
                [[{"text": "⚙️ 返回入口列表", "callback_data": "targets"}]],
                chat_id=target_chat,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return
        if action == "save" and is_edit is False and label in targets:
            await self.core.telegram.send_or_edit(
                f"⚠️ 入口代号 <b>{esc(label)}</b> 已存在，请刷新列表后重试。",
                [[{"text": "⚙️ 返回入口列表", "callback_data": "targets"}]],
                chat_id=target_chat,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return

        try:
            self.core.change_target(label, action, pending.get("target"))
        except OSError as exc:
            await self.core.telegram.send_or_edit(
                f"⚠️ 保存状态失败：{esc(exc)}",
                [[{"text": "⬅️ 返回入口列表", "callback_data": "targets"}]],
                chat_id=target_chat,
                edit_msg_id=edit_msg_id,
                reply_to=reply_to,
            )
            return

        saved = self.core.state["targets"].get(label)
        buttons = []
        if action == "save" and saved:
            endpoint = code(f"{saved['cidr']}:{saved['port']}")
            result_text = f"✅ 已保存 {target_title_html(label, saved)}  {endpoint}。"
            buttons.append([
                {"text": "🔎 立即探测", "callback_data": f"probe:{label}"},
                {"text": "⬅️ 返回入口列表", "callback_data": "targets"},
            ])
        elif action == "toggle" and saved:
            state_word = "启用" if saved.get("enabled", True) else "暂停"
            result_text = f"✅ {target_title_html(label, saved)} 已{state_word}。"
            buttons.append([{"text": "⬅️ 返回入口列表", "callback_data": "targets"}])
        elif action == "delete":
            result_text = f"✅ <b>{esc(label)}</b> 已删除并加入忽略列表。"
            buttons.append([{"text": "⬅️ 返回入口列表", "callback_data": "targets"}])
        else:
            result_text = f"✅ <b>{esc(label)}</b> 已更新。"
            buttons.append([{"text": "⬅️ 返回入口列表", "callback_data": "targets"}])
        await self.core.telegram.send_or_edit(
            result_text,
            buttons,
            chat_id=target_chat,
            edit_msg_id=edit_msg_id,
            reply_to=reply_to,
        )

    async def apply_rename(self, old_label, text, *, chat_id=None, reply_to=None):
        target_chat = self.core.telegram.admin if chat_id is None else chat_id
        if old_label not in self.core.state["targets"]:
            self.pending = None
            await self.core.telegram.send(
                "⚠️ 入口不存在，请从 /targets 重新选择。",
                chat_id=target_chat,
                reply_to=reply_to,
            )
            return
        parts = text.split(maxsplit=1)
        if len(parts) == 2 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,11}", parts[0]):
            new_label = validate_label(parts[0])
            new_name = validate_name(parts[1])
        elif len(parts) == 1 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,11}", parts[0]):
            new_label = validate_label(parts[0])
            new_name = self.core.state["targets"][old_label].get("name", "")
        else:
            new_label = old_label
            new_name = validate_name(text)
        if new_label != old_label and new_label in self.core.state["targets"]:
            raise ValueError(f"入口代号 {new_label} 已存在，请换一个代号。")
        try:
            self.core.rename_target(old_label, new_label, new_name)
        except ValueError as exc:
            if old_label not in self.core.state["targets"]:
                self.pending = None
            await self.core.telegram.send(
                f"⚠️ 重命名失败：{esc(exc)}",
                [[{"text": "⬅️ 返回入口列表", "callback_data": "targets"}]],
                chat_id=target_chat,
                reply_to=reply_to,
            )
            return
        except OSError as exc:
            self.pending = None
            await self.core.telegram.send(
                f"⚠️ 保存状态失败：{esc(exc)}",
                [[{"text": "⬅️ 返回入口列表", "callback_data": "targets"}]],
                chat_id=target_chat,
                reply_to=reply_to,
            )
            return
        self.pending = None
        log("INFO", f"Renamed target {old_label} -> {new_label} (name={new_name!r})")
        title = target_title_html(new_label, self.core.state["targets"][new_label])
        await self.core.telegram.send(
            f"✅ 已更新为 {title}。",
            [[
                {"text": "🔍 查看入口", "callback_data": f"view:{new_label}"},
                {"text": "⬅️ 返回入口列表", "callback_data": "targets"},
            ]],
            chat_id=target_chat,
            reply_to=reply_to,
        )
