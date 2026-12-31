"""Exercise probe rounds with only synthetic network and Telegram responses."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from flower_probe import probing
from flower_probe.bot.formatting import cidr_fingerprint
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
        self.assertEqual(
            call.kwargs["buttons"][0][0]["callback_data"],
            f"pin_alert:A:5:{cidr_fingerprint(self.target['cidr'])}",
        )
        self.assertLess(call.args[0].index("<code>B</code>"), call.args[0].index("<code>A</code>"))
        self.assertEqual(state["notified"]["A"], ["online", [self.ip]])

    async def test_failed_delivery_keeps_notification_pending(self):
        self.service.telegram.send.side_effect = RuntimeError("unavailable")
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["notified"], {})
        self.assertEqual(self.service.state["results"]["A"], self.sample)
        self.assertEqual(self.target["history"], [5])

    async def test_is_probe_busy_and_start_probe_background_guard(self):
        self.assertFalse(self.service.is_probe_busy())
        self.service._probe_starting = True
        self.assertTrue(self.service.is_probe_busy())
        self.assertFalse(self.service.start_probe_background("A"))
        self.service._probe_starting = False
        self.assertFalse(self.service.is_probe_busy())

        self.service.probe_task = SimpleNamespace(done=lambda: False)
        self.assertTrue(self.service.is_probe_busy())
        self.assertFalse(self.service.start_probe_background("A"))

        self.service.probe_task = SimpleNamespace(done=lambda: True)
        self.assertFalse(self.service.is_probe_busy())

    async def test_save_state_oserror_does_not_abort_round_or_delivery(self):
        self.service.state["targets"]["B"] = {"history": [], "cidr": "203.0.114.0/24", "port": 443}
        sample_b = {
            "status": "online", "cidr": "203.0.114.0/24", "port": 443,
            "ranked": [{"ip": "203.0.114.7", "ms": 12, "successes": 3}],
            "time": "2026-12-23T11:00:01+00:00",
        }
        self.full.side_effect = [self.sample, sample_b]
        self.save.side_effect = OSError("read-only filesystem")

        await self.service.probe(["A", "B"], manual=False)

        self.assertEqual(self.service.state["results"]["A"], self.sample)
        self.assertEqual(self.service.state["results"]["B"], sample_b)
        self.service.telegram.send.assert_awaited_once()
        self.assertEqual(self.service.state["notified"]["A"], ["online", [self.ip]])
        self.assertEqual(self.service.state["notified"]["B"], ["online", ["203.0.114.7"]])
        error_logs = [c.args for c in probing.log.call_args_list if c.args and c.args[0] == "ERROR"]
        self.assertGreaterEqual(len(error_logs), 2)

    async def test_renaming_target_name_during_probe_keeps_result(self):
        self.target["name"] = "旧名称"

        async def rename_during_check(*args):
            self.target["name"] = "新名称"
            return self.sample

        self.full.side_effect = rename_during_check
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["results"]["A"], self.sample)
        self.service.telegram.send.assert_awaited_once()
        sent_text = self.service.telegram.send.await_args.args[0]
        self.assertIn("新名称", sent_text)
        self.assertNotIn("旧名称", sent_text)

    async def test_recovery_recheck_oserror_reverts_to_previous_status(self):
        self.service.state["notified"]["A"] = ["offline", []]
        self.service.state["incident_since"] = {"A": "2026-12-23T10:00:00+00:00"}
        self.recheck.side_effect = OSError("network unreachable")

        await self.service.probe(["A"], manual=False)

        self.assertEqual(self.service.state["results"]["A"]["status"], "offline")
        self.assertEqual(self.service.state["results"]["A"]["ranked"], [])
        self.assertEqual(self.service.state["notified"]["A"], ["offline", []])
        self.assertEqual(self.target["history"], [])
        self.assertIn("A", self.service.state["incident_since"])
        self.service.telegram.send.assert_not_awaited()

    async def test_degradation_recheck_oserror_suppresses_unconfirmed_degradation(self):
        self.service.latency_profile = "balanced"
        self.service.state["notified"]["A"] = ["online", [self.ip]]
        self.service.state["baselines"] = {"A": 15.0}
        self.sample["ranked"] = [{"ip": self.ip, "ms": 200.0, "successes": 3}]
        self.recheck.side_effect = OSError("socket error")

        await self.service.probe(["A"], manual=False)

        self.assertEqual(self.service.state["results"]["A"]["status"], "online")
        self.assertEqual(self.service.state["baselines"]["A"], 15.0)
        self.service.telegram.send.assert_not_awaited()

    async def test_degradation_recheck_also_rechecks_dropped_previous_ip(self):
        self.service.latency_profile = "balanced"
        old_ip = "203.0.113.1"
        slow_new_ip = "203.0.113.2"
        self.service.state["notified"]["A"] = ["online", [old_ip]]
        self.service.state["baselines"] = {"A": 15.0}
        self.sample["ranked"] = [{"ip": slow_new_ip, "ms": 180.0, "successes": 3}]
        self.recheck.return_value = (
            [
                {"ip": slow_new_ip, "ms": 180.0, "successes": 3},
                {"ip": old_ip, "ms": 15.0, "successes": 3},
            ],
            "online",
        )

        await self.service.probe(["A"], manual=False)

        rechecked_ips = [item["ip"] for item in self.recheck.await_args.args[1]]
        self.assertEqual(rechecked_ips, [slow_new_ip, old_ip])
        self.assertEqual(self.service.state["results"]["A"]["status"], "online")
        self.assertEqual(
            [item["ip"] for item in self.service.state["results"]["A"]["ranked"]],
            [old_ip, slow_new_ip],
        )

    async def test_probe_log_uses_best_instead_of_main(self):
        await self.service.probe(["A"], manual=False)
        messages = [c.args[1] for c in probing.log.call_args_list if len(c.args) >= 2]
        self.assertTrue(any("best=203.0.113.5" in msg for msg in messages))
        self.assertFalse(any("main=" in msg for msg in messages))

    async def test_degraded_recovery_requires_two_consecutive_normal_rounds(self):
        self.service.latency_profile = "balanced"
        self.service.state["notified"]["A"] = ["degraded", [self.ip]]
        self.service.state["baselines"] = {"A": 25.0}
        self.service.state["incident_since"] = {"A": "2026-12-31T06:00:00+00:00"}

        normal_1 = {
            "status": "online", "cidr": self.target["cidr"], "port": 443,
            "ranked": [{"ip": self.ip, "ms": 26.0, "successes": 3}],
            "time": "2026-12-31T06:05:00+00:00",
        }
        spike = {
            "status": "online", "cidr": self.target["cidr"], "port": 443,
            "ranked": [{"ip": self.ip, "ms": 90.0, "successes": 3}],
            "time": "2026-12-31T06:10:00+00:00",
        }
        normal_2 = {
            "status": "online", "cidr": self.target["cidr"], "port": 443,
            "ranked": [{"ip": self.ip, "ms": 26.0, "successes": 3}],
            "time": "2026-12-31T06:15:00+00:00",
        }
        normal_3 = {
            "status": "online", "cidr": self.target["cidr"], "port": 443,
            "ranked": [{"ip": self.ip, "ms": 25.5, "successes": 3}],
            "time": "2026-12-31T06:20:00+00:00",
        }
        self.full.side_effect = [normal_1, spike, normal_2, normal_3]

        # Round 1: first normal reading stays degraded pending 1/2 confirmation
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["results"]["A"]["status"], "degraded")
        self.assertIn("1/2", self.service.state["results"]["A"]["degraded_reason"])
        self.assertEqual(self.service.state["recovery_streak"].get("A"), 1)
        self.assertEqual(self.service.state["baselines"]["A"], 25.0)
        self.assertIn("A", self.service.state["incident_since"])
        self.service.telegram.send.assert_not_awaited()

        # Round 2: spikes again -> resets streak, still no false recovery/re-alert spam
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["results"]["A"]["status"], "degraded")
        self.assertNotIn("A", self.service.state["recovery_streak"])
        self.service.telegram.send.assert_not_awaited()

        # Round 3: first normal reading again -> 1/2 pending
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["results"]["A"]["status"], "degraded")
        self.assertEqual(self.service.state["recovery_streak"].get("A"), 1)
        self.service.telegram.send.assert_not_awaited()

        # Round 4: second consecutive normal reading -> confirmed recovery!
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["results"]["A"]["status"], "online")
        self.assertNotIn("A", self.service.state["recovery_streak"])
        self.assertNotIn("A", self.service.state["incident_since"])
        self.assertEqual(self.service.state["notified"]["A"], ["online", [self.ip]])
        self.service.telegram.send.assert_awaited_once()
        self.assertIn("恢复正常", self.service.telegram.send.await_args.args[0])

    async def test_pending_recovery_streak_does_not_delay_offline_or_manual_mutation(self):
        self.service.latency_profile = "balanced"
        self.service.state["notified"]["A"] = ["degraded", [self.ip]]
        self.service.state["baselines"] = {"A": 25.0}
        self.service.state["recovery_streak"] = {"A": 1}

        # Manual normal probe must not consume or alter recovery_streak
        manual_sample = {
            "status": "online", "cidr": self.target["cidr"], "port": 443,
            "ranked": [{"ip": self.ip, "ms": 25.0, "successes": 3}],
            "time": "2026-12-31T06:06:00+00:00",
        }
        offline_sample = {
            "status": "offline", "cidr": self.target["cidr"], "port": 443,
            "ranked": [], "history": [5],
            "time": "2026-12-31T06:10:00+00:00",
        }
        self.full.side_effect = [manual_sample, offline_sample]

        await self.service.probe(["A"], manual=True)
        self.assertEqual(self.service.state["recovery_streak"].get("A"), 1)

        # Scheduled offline probe immediately clears streak and alerts
        await self.service.probe(["A"], manual=False)
        self.assertEqual(self.service.state["results"]["A"]["status"], "offline")
        self.assertNotIn("A", self.service.state["recovery_streak"])
        self.service.telegram.send.assert_awaited_once()
