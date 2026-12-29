import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from flower_probe.app import Service
from flower_probe.config import BEIJING_TZ
try:
    from test_state import ServiceCase
except ImportError:
    from tests.test_state import ServiceCase


class SchedulerTests(ServiceCase):
    async def test_cross_year_iso_week_weekly_report(self):
        service = Service()
        service.bot.build_weekly_report = MagicMock(return_value=("weekly text", 12))
        service.telegram.send = AsyncMock()

        # 2025-12-29 is Monday and belongs to ISO week 2026-W01.
        cross_year_monday = datetime(2025, 12, 29, 9, 5, tzinfo=BEIJING_TZ)
        self.assertEqual(service.seconds_until_weekly_report(cross_year_monday), 0.0)
        delivered = await service.maybe_send_weekly_report(cross_year_monday)
        self.assertTrue(delivered)
        self.assertEqual(service.state["last_weekly_report"], "2026-W01")
        # Once sent for 2026-W01, next due is next Monday 09:00 (> 6 days away).
        remaining = service.seconds_until_weekly_report(cross_year_monday)
        self.assertGreater(remaining, 6 * 86400)

        # Before 09:00 on Monday returns positive seconds until 09:00.
        before_nine = datetime(2025, 12, 29, 8, 30, tzinfo=BEIJING_TZ)
        self.assertAlmostEqual(service.seconds_until_weekly_report(before_nine), 1800.0, delta=1.0)

    async def test_weekly_report_failure_exponential_backoff_and_recovery(self):
        service = Service()
        service.bot.build_weekly_report = MagicMock(return_value=("weekly text", 5))
        service.telegram.send = AsyncMock(side_effect=RuntimeError("network down"))
        monday = datetime(2026, 3, 2, 9, 10, tzinfo=BEIJING_TZ)

        expected_backoffs = [300, 600, 1200, 1800, 1800]
        now_mono = 1000.0
        for idx, expected in enumerate(expected_backoffs, 1):
            with patch("flower_probe.scheduler.time.monotonic", return_value=now_mono):
                delivered = await service.maybe_send_weekly_report(monday)
            self.assertFalse(delivered)
            self.assertEqual(service.state["last_weekly_report"], "")
            self.assertEqual(service._weekly_fail_count, idx)
            self.assertEqual(service._weekly_retry_mono, now_mono + expected)

        # Succeeding resets fail count and backoff timestamp.
        service.telegram.send = AsyncMock(return_value={"message_id": 1})
        delivered = await service.maybe_send_weekly_report(monday)
        self.assertTrue(delivered)
        self.assertEqual(service._weekly_fail_count, 0)
        self.assertIsNone(service._weekly_retry_mono)
        self.assertEqual(service.state["last_weekly_report"], "2026-W10")

    async def test_schedule_weekly_failure_does_not_busy_loop(self):
        service = Service()
        service.update_settings(
            interval_seconds=1800,
            fast_interval_seconds=0,
            discover_interval_seconds=3600,
            weekly_report=True,
        )
        service.discover = AsyncMock(return_value=[])
        service.start_probe_background = MagicMock(return_value=False)
        service.bot.build_weekly_report = MagicMock(return_value=("weekly text", 5))
        service.telegram.send = AsyncMock(side_effect=RuntimeError("temporary error"))

        monday = datetime(2026, 3, 2, 9, 10, tzinfo=BEIJING_TZ)
        observed_timeouts = []
        stop_after = asyncio.Event()

        async def fake_wait_for(coro, timeout):
            coro.close()
            observed_timeouts.append(timeout)
            stop_after.set()
            raise asyncio.CancelledError()

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return monday

        # First loop iteration has weekly_wait == 0.0 -> calls maybe_send_weekly_report (fails -> sets 300s backoff).
        # Second loop iteration must wait ~300s instead of busy-looping at 0s.
        with patch("flower_probe.scheduler.datetime", _FixedDatetime), \
                patch("flower_probe.scheduler.asyncio.wait_for", side_effect=fake_wait_for):
            with self.assertRaises(asyncio.CancelledError):
                await service.schedule()

        self.assertEqual(service.telegram.send.await_count, 1)
        self.assertEqual(len(observed_timeouts), 1)
        self.assertGreaterEqual(observed_timeouts[0], 295.0)
        self.assertLessEqual(observed_timeouts[0], 305.0)

    async def test_scheduled_full_probe_preempted_defers_instead_of_swallowing_cycle(self):
        service = Service()
        service.update_settings(
            interval_seconds=300,
            fast_interval_seconds=0,
            discover_interval_seconds=3600,
            weekly_report=False,
        )
        service.discover = AsyncMock(return_value=[])

        # Startup call -> True; 1st scheduled full due -> False (preempted); retry after 5s -> True.
        start_results = [True, False, True]
        start_calls = []

        def fake_start_probe(*args, **kwargs):
            start_calls.append(kwargs)
            return start_results.pop(0)

        service.start_probe_background = MagicMock(side_effect=fake_start_probe)

        clock = [1000.0]

        def fake_monotonic():
            return clock[0]

        wait_timeouts = []

        async def fake_wait_for(coro, timeout):
            coro.close()
            wait_timeouts.append(timeout)
            if len(wait_timeouts) == 1:
                clock[0] += 300.0
                raise TimeoutError
            if len(wait_timeouts) == 2:
                clock[0] += 5.0
                raise TimeoutError
            raise asyncio.CancelledError()

        with patch("flower_probe.scheduler.time.monotonic", side_effect=fake_monotonic), \
                patch("flower_probe.scheduler.asyncio.wait_for", side_effect=fake_wait_for):
            with self.assertRaises(asyncio.CancelledError):
                await service.schedule()

        # 1st wait = 300s (full interval), 2nd wait = 5s (deferred retry), 3rd wait = 300s (full cycle reset).
        self.assertEqual(wait_timeouts, [300.0, 5.0, 300.0])
        self.assertEqual(len(start_calls), 3)
        self.assertTrue(all(c.get("mode") == "full" for c in start_calls))

    async def test_startup_with_existing_targets_does_not_block_on_discover(self):
        service = Service()
        service.change_target(
            "A",
            "save",
            {"cidr": "203.0.113.0/24", "port": 443, "history": [], "name": "节点一"},
        )
        discover_started = asyncio.Event()
        discover_release = asyncio.Event()
        probe_started = asyncio.Event()

        async def slow_discover(manual=False):
            discover_started.set()
            await discover_release.wait()
            return []

        def fake_start_probe(*args, **kwargs):
            probe_started.set()
            return True

        service.discover = slow_discover
        service.start_probe_background = MagicMock(side_effect=fake_start_probe)

        task = asyncio.create_task(service.schedule())
        try:
            await asyncio.wait_for(probe_started.wait(), timeout=1.0)
            await asyncio.wait_for(discover_started.wait(), timeout=1.0)
            self.assertIsNotNone(service.discover_task)
            self.assertFalse(service.discover_task.done())
            self.assertTrue(service.is_discover_busy())
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            if service.discover_task:
                await asyncio.gather(service.discover_task, return_exceptions=True)
        self.assertTrue(service.discover_task.cancelled())

    async def test_startup_without_targets_awaits_discover_before_probe(self):
        service = Service()
        events = []

        async def fake_discover(manual=False):
            events.append("discover")
            return []

        def fake_start_probe(*args, **kwargs):
            events.append("probe")
            return False

        service.discover = fake_discover
        service.start_probe_background = MagicMock(side_effect=fake_start_probe)

        async def stop_wait(coro, timeout):
            coro.close()
            raise asyncio.CancelledError()

        with patch("flower_probe.scheduler.asyncio.wait_for", side_effect=stop_wait):
            with self.assertRaises(asyncio.CancelledError):
                await service.schedule()

        self.assertEqual(events, ["discover", "probe"])
