import unittest
from datetime import datetime, timedelta

from flower_probe.bot.weekly import WeeklyReport
from flower_probe.config import BEIJING_TZ
from flower_probe.stats import Statistics


class RingTests(unittest.TestCase):
    def test_window_and_retention(self):
        stats = Statistics()
        stats.state = {}
        now = datetime(2026, 1, 1, 1, tzinfo=BEIJING_TZ)
        for age, status in [(37, "online"), (24, "offline"), (23, "online"),
                            (1, "unstable"), (0, "offline"), (0, "online")]:
            stats.record_hourly_ring("A", {"time": (now - timedelta(hours=age)).isoformat(),
                                           "status": status})
        self.assertEqual(stats.build_hourly_ring_str("A", now), "g" + "-" * 21 + "yr")
        self.assertEqual(len(stats.state["hourly_ring"]["A"]), 4)
        self.assertEqual(stats.build_hourly_ring_str("B", now), "-" * 24)

    def test_daily_and_weekly_aggregation(self):
        stats = Statistics()
        stats.interval = 1800
        stats.state = {"targets": {"A": {}}, "results": {}}
        now = datetime(2026, 1, 2, 9, tzinfo=BEIJING_TZ)
        before = {"status": "online", "time": (now - timedelta(minutes=5)).isoformat(),
                  "ranked": [{"ms": 18.5, "ip": "203.0.113.1"}]}
        after = {"status": "offline", "time": now.isoformat()}
        stats.record_daily_stats("A", before, None, ["online"], None)
        stats.record_daily_stats("A", after, ["online"], ["offline"], before)
        bucket = stats.state["daily_stats"]["2026-01-02"]["A"]
        self.assertEqual((bucket["outage_count"], bucket["downtime_sec"]), (1, 300))
        report = WeeklyReport()
        report.core = stats
        text, count = report.build_weekly_report(ref_time=now)
        self.assertEqual(count, 2)
        self.assertIn("50.0%", text)
        self.assertEqual(report.build_weekly_report("scheduled", now)[1], 0)
