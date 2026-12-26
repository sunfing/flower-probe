"""Exercise probe rounds with only synthetic network and Telegram responses."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from flower_probe import probing
from flower_probe.bot.results import ProbePresentation


class ProbeHarness(probing.ProbeService):
    source = "0.0.0.0"
    ema_alpha = 0.2
    ema_up_alpha = 0.1
    latency_profile = "off"
    loss_alert = True
    ip_change_mode = "off"

    def target_order_map(self):
        return {label: i for i, label in enumerate(self.state["targets"])}


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = service = ProbeHarness()
        self.target = {"history": [], "cidr": "203.0.113.0/24", "port": 443}
        service.state = {"targets": {"A": self.target}, "results": {}, "notified": {}}
        service.record_daily_stats = Mock()
        service.record_hourly_ring = Mock()
        service.schedule_widget_push = Mock()
        service.telegram = SimpleNamespace(
            admin=1, chats=[1], send=AsyncMock(), send_or_edit=AsyncMock(), edit=AsyncMock()
        )
        service.bot = ProbePresentation()
        service.bot.core = service
        self.ip = "203.0.113.5"
        self.sample = {
            "status": "online", "cidr": self.target["cidr"], "port": 443,
            "ranked": [{"ip": self.ip, "ms": 10, "successes": 3}],
            "time": "2026-12-23T11:00:00+00:00",
        }
        self.full = self.enterContext(patch.object(probing, "check_target", return_value=self.sample))
        self.fast = self.enterContext(patch.object(probing, "check_target_fast"))
        self.recheck = self.enterContext(patch.object(probing, "recheck_online_ips"))
        self.save = self.enterContext(patch.object(probing, "save_state"))
        self.enterContext(patch.object(probing, "RECHECK_DELAY_SECONDS", 0))
        self.enterContext(patch.object(probing, "log"))
        self.enterContext(patch("flower_probe.bot.results.log"))

    async def test_manual_preserves_baseline_and_does_not_acknowledge(self):
        self.service.state["baselines"] = {"A": 20}
        await self.service.probe(["A"], manual=True, progress_msg_id=42)
        self.assertEqual(self.service.state["baselines"]["A"], 20)
        self.assertEqual(self.service.state["notified"], {})
        self.service.record_daily_stats.assert_not_called()
        self.service.record_hourly_ring.assert_called_once_with("A", self.sample, allow_existing=False)
        call = self.service.telegram.send_or_edit.await_args
        self.assertEqual(call.kwargs["edit_msg_id"], 42)
        self.assertEqual(call.kwargs["buttons"][0][0]["callback_data"], "probe:A")

    async def test_fast_failure_escalates_and_suppresses_transient_loss(self):
        self.service.state["notified"]["A"] = ["online", [self.ip]]
        self.service.known_ips_for_target = Mock(return_value=[self.ip])
        self.fast.return_value = {"status": "offline"}
        self.sample["ranked"][0]["successes"] = 2
        self.recheck.return_value = ([{"ip": self.ip, "ms": 11, "successes": 3}], "online")
        await self.service.probe(["A"], manual=False, mode="fast")
        self.full.assert_awaited_once()
        self.recheck.assert_awaited_once()
        self.assertEqual(self.service.state["baselines"]["A"], 11)
        self.service.telegram.send.assert_not_awaited()

    async def test_changed_target_during_recheck_discards_result(self):
        self.service.state["notified"]["A"] = ["offline", []]

        async def change(*args):
            self.target["port"] = 8443
            return self.sample["ranked"], "online"

        self.recheck.side_effect = change
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["results"], {})
        self.assertEqual(self.target["history"], [])
        self.save.assert_not_called()

    async def test_pinned_loss_not_silenced_or_promoted_above_custom_order(self):
        previous = "203.0.113.9"
        state = self.service.state
        state["targets"] = {"B": dict(self.target), "A": self.target}
        state["notified"]["A"] = ["online", [previous]]
        state["pinned_ips"] = {"A": previous}
        self.recheck.return_value = (self.sample["ranked"], "online")
        await self.service.probe(["A", "B"], manual=False)
        call = self.service.telegram.send.await_args
        self.assertEqual(call.kwargs["buttons"][0][0]["callback_data"], "pin_alert:A:5")
        self.assertLess(call.args[0].index("<code>B</code>"), call.args[0].index("<code>A</code>"))
        self.assertEqual(state["notified"]["A"], ["online", [self.ip]])

    async def test_failed_delivery_keeps_notification_pending(self):
        self.service.telegram.send.side_effect = RuntimeError("unavailable")
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["notified"], {})
        self.assertEqual(self.service.state["results"]["A"], self.sample)
        self.assertEqual(self.target["history"], [5])
