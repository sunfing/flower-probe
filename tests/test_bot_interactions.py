"""Offline unit tests for Telegram Bot interactions, formatting, panels, and resilience."""

import asyncio
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from flower_probe.app import Service
from flower_probe.bot.formatting import (
    GROUP_ADMIN_COMMANDS,
    cidr_fingerprint,
    describe_change_reason,
    domain_fingerprint,
    report_lines,
)
from flower_probe.bot.weekly import _active_card
from flower_probe.config import MAX_DOMAINS
from test_state import ServiceCase


def _make_callback(data, *, user_id=1, chat_id=1, chat_type="private", msg_id=100, reply_markup=None):
    msg = {
        "message_id": msg_id,
        "chat": {"id": chat_id, "type": chat_type},
    }
    if reply_markup is not None:
        msg["reply_markup"] = reply_markup
    return {
        "id": "cb-1",
        "from": {"id": user_id},
        "message": msg,
        "data": data,
    }


def _last_answer_kwargs(call_mock):
    answers = [
        call.kwargs
        for call in call_mock.await_args_list
        if call.args and call.args[0] == "answerCallbackQuery"
    ]
    return answers[-1] if answers else None


class BotFormattingTests(unittest.TestCase):
    def test_group_admin_commands_no_double_space_or_emoji_split(self):
        for name, desc in GROUP_ADMIN_COMMANDS.items():
            self.assertNotIn("  ", desc, msg=f"double space in {name}: {desc!r}")
        self.assertTrue(GROUP_ADMIN_COMMANDS["targets"].startswith("⚙️ [管理] "))
        self.assertTrue(GROUP_ADMIN_COMMANDS["cancel"].startswith("✖️ [管理] "))
        self.assertTrue(GROUP_ADMIN_COMMANDS["status"].startswith("📡 [访客] "))

    def test_describe_change_reason_pinned_lost_and_non_pinned_icon(self):
        reason_transition = describe_change_reason(
            ["degraded", ["203.0.113.10"]],
            ["online", ["203.0.113.20"]],
            duration_text="5 分钟",
            meta={
                "pinned_ip": "203.0.113.10",
                "pinned_lost": True,
                "best_ip": "203.0.113.20",
            },
        )
        self.assertTrue(reason_transition.startswith("📌"))
        self.assertIn("203.0.113.10", reason_transition)
        self.assertIn("203.0.113.20", reason_transition)

        normal_first = describe_change_reason(None, ["online", ["203.0.113.1"]])
        self.assertTrue(normal_first.startswith("📝"))

        normal_added = describe_change_reason(
            ["online", ["203.0.113.1"]],
            ["online", ["203.0.113.1", "203.0.113.2"]],
            meta={"added_ips": ["203.0.113.2"], "truly_new_ips": ["203.0.113.2"]},
        )
        self.assertTrue(normal_added.startswith("📝"))
        self.assertNotIn("📌", normal_added)

        normal_degraded = describe_change_reason(
            ["online", ["203.0.113.1"]],
            ["degraded", ["203.0.113.1"]],
        )
        self.assertTrue(normal_degraded.startswith("📝"))

    def test_report_lines_combined_badge_offline_pinned_and_history_cap(self):
        res_online = {
            "status": "online",
            "cidr": "203.0.113.0/24",
            "port": 443,
            "time": "2026-12-26T00:00:00+00:00",
            "ranked": [
                {"ip": "203.0.113.10", "ms": 15.0, "successes": 3},
                {"ip": "203.0.113.11", "ms": 22.0, "successes": 3},
            ],
        }
        lines = report_lines("NODE1", res_online, name="节点一", pinned_ip="203.0.113.10")
        joined = "\n".join(lines)
        self.assertIn("📌⚡ <code>203.0.113.10</code>", joined)

        # Pinned IP exists but is offline while other IPs are online
        lines_off_pin = report_lines("NODE1", res_online, name="节点一", pinned_ip="203.0.113.99")
        self.assertIn("└ 📌 在用 <code>.99</code> 当前离线", lines_off_pin[-1])
        self.assertTrue(lines_off_pin[-2].startswith("├"))

        # All offline with large history (>12) and pinned IP
        res_offline = {
            "status": "offline",
            "cidr": "203.0.113.0/24",
            "port": 443,
            "time": "2026-12-26T00:00:00+00:00",
            "ranked": [],
            "history": [f"203.0.113.{i}" for i in range(1, 21)],
        }
        lines_down = report_lines("NODE1", res_offline, name="节点一", pinned_ip="203.0.113.7")
        text_down = "\n".join(lines_down)
        self.assertIn("📌 在用 <code>.7</code> 当前离线", text_down)
        self.assertIn("等 20 个", text_down)
        self.assertNotIn("203.0.113.13", text_down)

    def test_weekly_active_card_icon_and_unstable(self):
        acc = {
            "min_ms": 12.0,
            "max_ms": 20.0,
            "degraded_sec": 0,
            "downtime_sec": 0,
            "degraded_count": 0,
            "unstable": 3,
            "outage_count": 0,
            "ip_changes": 1,
        }
        card = _active_card("NODE1", {"name": "节点一", "enabled": True}, acc, 98.5, 15.0)
        self.assertIn("📊", card)
        self.assertNotIn("📌", card)
        self.assertIn("不稳定 3 次", card)


class BotInteractionsTests(ServiceCase):
    def _new_service(self):
        service = Service()
        service.telegram.call = AsyncMock(return_value={"message_id": 200})
        service.telegram.send = AsyncMock(return_value={"message_id": 201})
        service.telegram.send_or_edit = AsyncMock(return_value={"message_id": 202})
        service.telegram.edit = AsyncMock(return_value={"message_id": 203})
        service.telegram.edit_buttons = AsyncMock(return_value={"message_id": 204})
        service.telegram.delete_message = AsyncMock(return_value=True)
        return service

    async def test_show_empty_probe_stale_wording(self):
        service = self._new_service()
        await service.bot.show_empty_probe(1, 55, 3.2, stale=True)
        self.assertIn("期间目标配置已变更", service.telegram.edit.await_args.args[2])
        await service.bot.show_empty_probe(1, 55, 3.2, stale=False)
        self.assertIn("无有效结果", service.telegram.edit.await_args.args[2])

    async def test_confirm_preserves_chinese_name_and_delete_wording(self):
        service = self._new_service()
        service.state["targets"]["NODE1"] = {
            "name": "香港节点",
            "cidr": "203.0.113.0/24",
            "port": 443,
            "history": [],
            "enabled": True,
        }
        await service.bot.confirm(
            "save",
            "NODE1",
            {"cidr": "203.0.114.0/24", "port": 8443, "history": [], "enabled": True},
            is_edit=True,
        )
        save_text = service.telegram.send_or_edit.await_args.args[0]
        self.assertIn("香港节点", save_text)
        self.assertIn("NODE1", save_text)

        await service.bot.confirm("delete", "NODE1")
        del_text = service.telegram.send_or_edit.await_args.args[0]
        self.assertIn("/domains → 忽略列表", del_text)
        self.assertNotIn("/discover 可随时恢复", del_text)

    async def test_reorder_targets_pagination_icons_disambiguation_and_empty(self):
        service = self._new_service()
        # Empty state
        service.state["targets"] = {}
        await service.bot.show_reorder_targets()
        self.assertIn("暂无入口配置", service.telegram.send_or_edit.await_args.args[0])

        # Single item hint
        service.state["targets"] = {
            "ONLY1": {"name": "唯一节点", "cidr": "203.0.113.0/24", "port": 443, "enabled": True},
        }
        await service.bot.show_reorder_targets()
        self.assertIn("仅 1 个入口", service.telegram.send_or_edit.await_args.args[0])

        # 36 targets (> 33) with mixed statuses, duplicates and "待命名"
        targets = {}
        results = {}
        statuses = ["online", "degraded", "unstable", "offline", "error", None]
        for i in range(1, 37):
            lbl = f"N{i:02d}"
            if i == 1:
                name = "待命名"
            elif i in (2, 3):
                name = "重名节点"
            else:
                name = f"节点{i}"
            enabled = i <= 34
            targets[lbl] = {"name": name, "cidr": f"203.0.{i}.0/24", "port": 443, "enabled": enabled}
            if enabled:
                st = statuses[(i - 1) % len(statuses)]
                if st is not None:
                    results[lbl] = {"status": st}
        service.state["targets"] = targets
        service.state["results"] = results

        for page in (0, 1, 2):
            await service.bot.show_reorder_targets(page=page)
            buttons = service.telegram.send_or_edit.await_args.args[1]
            total_buttons = sum(len(row) for row in buttons)
            self.assertLess(total_buttons, 100)
            if page == 0:
                first_col = [row[0]["text"] for row in buttons[:6]]
                self.assertIn("🟢 待命名 (N01)", first_col[0])
                self.assertIn("🟡 重名节点 (N02)", first_col[1])
                self.assertIn("🟠 重名节点 (N03)", first_col[2])
                self.assertIn("🔴 节点4", first_col[3])
                self.assertIn("🔴 节点5", first_col[4])
                self.assertIn("⚪ 节点6", first_col[5])
                nav_cbs = [btn["callback_data"] for btn in buttons[-2]]
                self.assertIn("reorder:1", nav_cbs)
            if page == 2:
                paused_texts = [row[0]["text"] for row in buttons[:-2]]
                self.assertTrue(any("⏸ 节点35" in t for t in paused_texts))

        # Boundary move_up returns info toast
        service.telegram.call.reset_mock()
        await service.bot.callback(_make_callback("move_up:N01:0"))
        ans = _last_answer_kwargs(service.telegram.call)
        self.assertIn("边界", ans["text"])

    async def test_resolve_access_target_rejects_hidden_forward(self):
        service = self._new_service()
        # Case 1: legacy forward_sender_name (privacy-protected forward)
        msg1 = {
            "chat": {"id": -1001, "type": "supergroup"},
            "reply_to_message": {
                "from": {"id": 999, "first_name": "Forwarder"},
                "forward_sender_name": "Hidden Alice",
            },
        }
        uid, _, _, err = await service.bot.resolve_access_target("authorize", "", msg1)
        self.assertIsNone(uid)
        self.assertIn("隐私保护", err)

        # Case 2: Bot API 7.0+ forward_origin with hidden_user
        msg2 = {
            "chat": {"id": -1001, "type": "supergroup"},
            "reply_to_message": {
                "from": {"id": 999, "first_name": "Forwarder"},
                "forward_origin": {"type": "hidden_user", "sender_user_name": "Hidden Bob"},
            },
        }
        uid, _, _, err = await service.bot.resolve_access_target("authorize", "", msg2)
        self.assertIsNone(uid)
        self.assertIn("隐私保护", err)

        # Case 3: channel forward does not authorize forwarder
        msg3 = {
            "chat": {"id": -1001, "type": "supergroup"},
            "reply_to_message": {
                "from": {"id": 999, "first_name": "Forwarder"},
                "forward_origin": {"type": "channel", "chat": {"id": -10099}},
            },
        }
        uid, _, _, err = await service.bot.resolve_access_target("authorize", "", msg3)
        self.assertIsNone(uid)
        self.assertIsNotNone(err)

        # Case 4: normal non-forwarded reply still works
        msg4 = {
            "chat": {"id": -1001, "type": "supergroup"},
            "reply_to_message": {
                "from": {"id": 555, "first_name": "NormalUser"},
            },
        }
        uid, _, _, err = await service.bot.resolve_access_target("authorize", "", msg4)
        self.assertEqual(uid, 555)
        self.assertIsNone(err)

    async def test_pin_and_pin_alert_cidr_fingerprint_and_legacy_compat(self):
        service = self._new_service()
        old_cidr = "203.0.113.0/24"
        new_cidr = "198.51.100.0/24"
        service.state["targets"]["A"] = {
            "name": "节点一",
            "cidr": old_cidr,
            "port": 443,
            "history": [],
            "enabled": True,
        }
        service.state["results"]["A"] = {
            "status": "online",
            "cidr": old_cidr,
            "port": 443,
            "ranked": [{"ip": f"203.0.113.{i}", "ms": 10.0 + i, "successes": 3} for i in range(1, 28)],
        }
        # show_pin_menu shows truncation hint and embeds cidr_fingerprint
        await service.bot.show_pin_menu("A")
        menu_text = service.telegram.send_or_edit.await_args.args[0]
        menu_buttons = service.telegram.send_or_edit.await_args.kwargs["buttons"]
        self.assertIn("仅展示前 24 个在线 IP（共 27 个）", menu_text)
        old_fp = cidr_fingerprint(old_cidr)
        self.assertEqual(menu_buttons[0][0]["callback_data"], f"pin:A:1:{old_fp}")

        # Valid fingerprint succeeds
        await service.bot.callback(_make_callback(f"pin:A:5:{old_fp}"))
        self.assertEqual(service.state["pinned_ips"]["A"], "203.0.113.5")

        # Change CIDR; stale button with old fingerprint must be rejected without mutating state
        service.state["targets"]["A"]["cidr"] = new_cidr
        service.telegram.call.reset_mock()
        await service.bot.callback(_make_callback(f"pin:A:8:{old_fp}"))
        self.assertEqual(service.state["pinned_ips"]["A"], "203.0.113.5")
        ans = _last_answer_kwargs(service.telegram.call)
        self.assertIn("已过期", ans["text"])

        # Stale pin_alert also rejected without fake success toast
        service.telegram.call.reset_mock()
        await service.bot.callback(_make_callback(f"pin_alert:A:9:{old_fp}"))
        self.assertEqual(service.state["pinned_ips"]["A"], "203.0.113.5")
        ans = _last_answer_kwargs(service.telegram.call)
        self.assertIn("已过期", ans["text"])
        self.assertNotIn("已更新", ans["text"])

        # Legacy two-segment pin and pin_alert remain backward compatible
        await service.bot.callback(_make_callback("pin:A:12"))
        self.assertEqual(service.state["pinned_ips"]["A"], "198.51.100.12")
        await service.bot.callback(_make_callback("pin_alert:A:15"))
        self.assertEqual(service.state["pinned_ips"]["A"], "198.51.100.15")

    async def test_deldom_hash_prevents_index_shift_and_supports_legacy_index(self):
        service = self._new_service()
        service.state["domains"] = ["a.example.com", "b.example.com", "c.example.com"]
        await service.bot.show_delete_domains()
        buttons = service.telegram.send_or_edit.await_args.kwargs["buttons"]
        self.assertEqual(buttons[1][0]["callback_data"], f"deldom:h:{domain_fingerprint('b.example.com')}")
        # Close button present
        self.assertTrue(any(btn["callback_data"] == "close" for btn in buttons[-1]))

        # Concurrently remove first domain; hash for b.example.com still targets b.example.com
        service.state["domains"].pop(0)
        await service.bot.callback(_make_callback(f"deldom:h:{domain_fingerprint('b.example.com')}"))
        self.assertEqual(service.bot.pending["action"], "deldom")
        self.assertEqual(service.bot.pending["label"], "b.example.com")

        # Hash for already-removed domain triggers expired toast
        service.telegram.call.reset_mock()
        await service.bot.callback(_make_callback(f"deldom:h:{domain_fingerprint('a.example.com')}"))
        ans = _last_answer_kwargs(service.telegram.call)
        self.assertIn("已过期", ans["text"])

        # Legacy numeric index still works
        await service.bot.callback(_make_callback("deldom:1"))
        self.assertEqual(service.bot.pending["label"], "c.example.com")

        # show_ignored also has close button
        await service.bot.show_ignored()
        ign_buttons = service.telegram.send_or_edit.await_args.kwargs["buttons"]
        self.assertTrue(any(btn["callback_data"] == "close" for btn in ign_buttons[-1]))

    async def test_pending_cleanup_and_confirm_timeout_no_false_positive(self):
        service = self._new_service()
        service.state["targets"]["A"] = {
            "name": "节点一", "cidr": "203.0.113.0/24", "port": 443, "enabled": True,
        }
        # Navigation commands clear self.pending
        for cmd in ("/status", "/help", "/probe", "/access", "/authorize", "/allowgroup"):
            service.bot.pending = {"step": "rename", "label": "A", "chat_id": 1, "expires": time.monotonic() + 60}
            with patch.object(service.bot, "start_probe_manual", new=AsyncMock()):
                await service.bot.message({
                    "chat": {"id": 1, "type": "private"},
                    "from": {"id": 1},
                    "text": cmd,
                })
            self.assertIsNone(service.bot.pending, msg=f"{cmd} did not clear pending")

        # Buttons view / view_refresh / probe clear self.pending
        for cb_data in ("view:A", "view_refresh:A", "probe:A"):
            service.bot.pending = {"step": "rename", "label": "A", "chat_id": 1, "expires": time.monotonic() + 60}
            with patch.object(service.bot, "start_probe_manual", new=AsyncMock()):
                await service.bot.callback(_make_callback(cb_data))
            self.assertIsNone(service.bot.pending, msg=f"{cb_data} did not clear pending")

        # Expired confirm pending does NOT cause normal text to emit timeout warning
        service.telegram.send.reset_mock()
        service.bot.pending = {
            "step": "confirm",
            "nonce": "abc",
            "action": "delete",
            "label": "A",
            "chat_id": 1,
            "expires": time.monotonic() - 10,
        }
        await service.bot.message({
            "chat": {"id": 1, "type": "private"},
            "from": {"id": 1},
            "text": "hello normal chat",
        })
        service.telegram.send.assert_not_awaited()

        # add_domain reaching MAX_DOMAINS clears pending and provides back button
        service.state["domains"] = [f"d{i}.example.com" for i in range(MAX_DOMAINS)]
        service.bot.pending = {
            "step": "add_domain",
            "chat_id": 1,
            "expires": time.monotonic() + 60,
        }
        await service.bot.handle_admin_input("extra.example.com", 1)
        self.assertIsNone(service.bot.pending)
        send_args = service.telegram.send.await_args
        self.assertIn("已达上限", send_args.args[0])
        self.assertEqual(send_args.args[1][0][0]["callback_data"], "domains")

    async def test_concurrent_start_probe_and_discover_prevent_toctou(self):
        service = self._new_service()
        service.state["targets"]["A"] = {
            "name": "节点一", "cidr": "203.0.113.0/24", "port": 443, "enabled": True,
        }
        service.state["domains"] = ["entry.example.com"]

        gate = asyncio.Event()
        send_started = asyncio.Event()
        orig_send = AsyncMock(return_value={"message_id": 300})

        async def slow_send(text, *args, **kwargs):
            if "已开始" in text:
                send_started.set()
                await gate.wait()
            return await orig_send(text, *args, **kwargs)

        service.telegram.send = AsyncMock(side_effect=slow_send)

        probe_calls = 0

        async def fake_probe(*args, **kwargs):
            nonlocal probe_calls
            probe_calls += 1

        service.probe = fake_probe

        t1 = asyncio.create_task(service.bot.start_probe_manual(chat_id=1))
        await send_started.wait()
        # Second call arrives while first call is awaiting telegram.send
        await service.bot.start_probe_manual(chat_id=1)
        gate.set()
        await t1
        if service.probe_task:
            await service.probe_task
        self.assertEqual(probe_calls, 1)
        self.assertFalse(service._probe_starting)
        sent_texts = [c.args[0] for c in orig_send.await_args_list]
        self.assertTrue(any("仍在探测中" in t for t in sent_texts))

        # Now test start_discover TOCTOU guard
        gate.clear()
        send_started.clear()
        orig_send.reset_mock()
        discover_calls = 0

        async def fake_discover(*args, **kwargs):
            nonlocal discover_calls
            discover_calls += 1

        service.discover = fake_discover
        t2 = asyncio.create_task(service.bot.start_discover(chat_id=1))
        await send_started.wait()
        await service.bot.start_discover(chat_id=1)
        gate.set()
        await t2
        if service.discover_task:
            await service.discover_task
        self.assertEqual(discover_calls, 1)
        self.assertFalse(service._discover_starting)
        sent_texts = [c.args[0] for c in orig_send.await_args_list]
        self.assertTrue(any("仍在进行中" in t for t in sent_texts))

    async def test_oserror_friendly_feedback_across_write_flows(self):
        service = self._new_service()
        service.state["targets"]["A"] = {
            "name": "节点一", "cidr": "203.0.113.0/24", "port": 443, "enabled": True,
        }
        service.state["targets"]["B"] = {
            "name": "节点二", "cidr": "203.0.114.0/24", "port": 443, "enabled": True,
        }

        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            # Settings toggle
            await service.bot.callback(_make_callback("toggle_loss"))
            self.assertIn("保存状态失败", service.telegram.send_or_edit.await_args.args[0])

            # Pin IP
            fp = cidr_fingerprint("203.0.113.0/24")
            await service.bot.callback(_make_callback(f"pin:A:5:{fp}"))
            self.assertIn("保存状态失败", service.telegram.send_or_edit.await_args.args[0])

            # Reorder move_up
            await service.bot.callback(_make_callback("move_up:B:0"))
            self.assertIn("保存状态失败", service.telegram.send_or_edit.await_args.args[0])

            # Add domain
            service.bot.pending = {"step": "add_domain", "chat_id": 1, "expires": time.monotonic() + 60}
            await service.bot.handle_admin_input("new.example.com", 1)
            self.assertIn("保存状态失败", service.telegram.send.await_args.args[0])

            # Apply change (confirm delete)
            await service.bot.confirm("delete", "A")
            nonce = service.bot.pending["nonce"]
            await service.bot.apply_change(nonce)
            self.assertIn("保存状态失败", service.telegram.send_or_edit.await_args.args[0])

            # Apply rename
            service.bot.pending = {"step": "rename", "label": "A", "chat_id": 1, "expires": time.monotonic() + 60}
            await service.bot.apply_rename("A", "新节点名")
            self.assertIn("保存状态失败", service.telegram.send.await_args.args[0])
            self.assertIsNone(service.bot.pending)

    async def test_panel_settings_discovery_and_rename_ui_refinements(self):
        service = self._new_service()
        service.state["targets"]["A"] = {
            "name": "节点一", "cidr": "203.0.113.0/24", "port": 443, "enabled": True,
        }
        # show_panel uses 📦 instead of 📌
        await service.bot.show_panel()
        panel_text = service.telegram.send_or_edit.await_args.args[0]
        self.assertIn("📦 当前规模", panel_text)
        self.assertNotIn("📌 当前规模", panel_text)

        # show_settings uses 2+1 layout for toggle_loss / toggle_weekly / toggle_ip_mode
        await service.bot.show_settings()
        s_buttons = service.telegram.send_or_edit.await_args.kwargs["buttons"]
        self.assertEqual(len(s_buttons[4]), 2)
        self.assertEqual(len(s_buttons[5]), 1)
        self.assertEqual(s_buttons[5][0]["callback_data"], "toggle_ip_mode")

        # show_discovery formats existing_hits and ignored_hits via format_ip_list_html
        ips = [f"203.0.113.{i}" for i in range(1, 8)]
        await service.bot.show_discovery(
            added=[],
            manual=True,
            target_chat=1,
            reply_to=None,
            domains=["entry.example.com"],
            discovered={"203.0.113.0/24": {"ips": ips}, "198.51.100.0/24": {"ips": ips}},
            elapsed=1.2,
            existing_hits=[("203.0.113.0/24", "A", {"ips": ips})],
            ignored_hits=[("198.51.100.0/24", {"ips": ips})],
            overflow=[],
        )
        disc_text = service.telegram.send.await_args.args[0]
        self.assertEqual(disc_text.count("等 7 个"), 2)

        # apply_rename adds view button and clears pending when missing
        service.bot.pending = {"step": "rename", "label": "MISSING", "chat_id": 1, "expires": time.monotonic() + 60}
        await service.bot.apply_rename("MISSING", "新名")
        self.assertIsNone(service.bot.pending)

        with patch.object(service, "schedule_widget_push") as push_mock:
            await service.bot.apply_rename("A", "NODE1 新节点")
        push_mock.assert_called_once_with(reason="target:rename")
        rename_buttons = service.telegram.send.await_args.args[1]
        self.assertEqual(rename_buttons[0][0]["callback_data"], "view:NODE1")

        # Unsupported chat_type still answers callbackQuery
        service.telegram.call.reset_mock()
        await service.bot.callback(_make_callback("panel", chat_type="channel"))
        self.assertIsNotNone(_last_answer_kwargs(service.telegram.call))

        # Expired view_refresh answers with expired toast, not fake success
        service.telegram.call.reset_mock()
        await service.bot.callback(_make_callback("view_refresh:NOPE"))
        ans = _last_answer_kwargs(service.telegram.call)
        self.assertIn("已过期", ans["text"])
        self.assertNotIn("已刷新", ans["text"])

        # apply_change echoes target title + cidr:port on save, and rejects missing target on concurrent delete
        await service.bot.confirm(
            "save",
            "NODE1",
            {"cidr": "203.0.115.0/24", "port": 8443, "history": [], "enabled": True},
            is_edit=True,
        )
        await service.bot.apply_change(service.bot.pending["nonce"])
        saved_text = service.telegram.send_or_edit.await_args.args[0]
        self.assertIn("新节点", saved_text)
        self.assertIn("203.0.115.0/24:8443", saved_text)

        await service.bot.confirm("delete", "NODE1")
        del_nonce = service.bot.pending["nonce"]
        service.state["targets"].pop("NODE1")
        await service.bot.apply_change(del_nonce)
        self.assertIn("已不存在", service.telegram.send_or_edit.await_args.args[0])

    async def test_today_summary_rendering_in_alerts_and_status(self):
        from datetime import datetime
        from flower_probe.bot.formatting import format_today_summary
        from flower_probe.config import BEIJING_TZ
        from flower_probe.probing import ProbeEvent

        # Alert formatting: first fluctuation, second fluctuation, recovery
        self.assertEqual(
            format_today_summary(
                {"degraded_count": 1, "degraded_sec": 0, "outage_count": 0, "downtime_sec": 0},
                mode="alert",
                curr_status="degraded",
                prev_status="online",
            ),
            "今日累计：第 1 次波动",
        )
        self.assertEqual(
            format_today_summary(
                {"degraded_count": 2, "degraded_sec": 2100, "outage_count": 0, "downtime_sec": 0},
                mode="alert",
                curr_status="degraded",
                prev_status="online",
            ),
            "今日累计：第 2 次波动（此前累计 35 分钟）",
        )
        self.assertEqual(
            format_today_summary(
                {"degraded_count": 2, "degraded_sec": 2400, "outage_count": 0, "downtime_sec": 0},
                mode="alert",
                curr_status="online",
                prev_status="degraded",
            ),
            "今日累计：波动 2 次（共 40 分钟）",
        )
        self.assertEqual(format_today_summary(None, mode="status"), "")

        service = self._new_service()
        today_key = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
        service.state["targets"] = {
            "SHCU": {"name": "上海联通", "cidr": "203.0.113.0/24", "port": 443, "enabled": True},
            "CLEAN": {"name": "稳定节点", "cidr": "198.51.100.0/24", "port": 443, "enabled": True},
        }
        now_iso = datetime.now(BEIJING_TZ).isoformat(timespec="seconds")
        service.state["results"] = {
            "SHCU": {
                "status": "degraded",
                "cidr": "203.0.113.0/24",
                "port": 443,
                "degraded_reason": "延迟升高（基线 25.00 ms → 87.00 ms，3.5× / +62 ms）",
                "ranked": [{"ip": "203.0.113.150", "ms": 87.0, "successes": 3}],
                "time": now_iso,
            },
            "CLEAN": {
                "status": "online",
                "cidr": "198.51.100.0/24",
                "port": 443,
                "ranked": [{"ip": "198.51.100.10", "ms": 18.0, "successes": 3}],
                "time": now_iso,
            },
        }
        service.state["daily_stats"] = {
            today_key: {
                "SHCU": {
                    "degraded_count": 2,
                    "degraded_sec": 2100,
                    "outage_count": 0,
                    "downtime_sec": 0,
                },
                "CLEAN": {
                    "degraded_count": 0,
                    "degraded_sec": 0,
                    "outage_count": 0,
                    "downtime_sec": 0,
                },
            }
        }

        # /status shows today summary ONLY for entries with anomalies today
        await service.bot.show_status()
        status_text = service.telegram.send_or_edit.await_args.args[0]
        self.assertIn("📅 今日：波动 2 次（35 分钟）", status_text)
        self.assertEqual(status_text.count("📅 今日："), 1)

        # Alert delivery embeds alert-mode cumulative line
        event = ProbeEvent(
            label="SHCU",
            result=service.state["results"]["SHCU"],
            current=["degraded", ["203.0.113.150"]],
            previous=["online", ["203.0.113.150"]],
            recovered_seconds=None,
            meta={"today_summary": service.today_summary("SHCU")},
        )
        await service.bot.deliver_probe_events([event], False, 1.5, None, None, None)
        alert_text = service.telegram.send.await_args.args[0]
        self.assertIn("📅 今日累计：第 2 次波动（此前累计 35 分钟）", alert_text)
