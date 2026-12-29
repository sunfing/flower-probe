import unittest
from datetime import datetime, timedelta

from flower_probe.bot.weekly import WeeklyReport
from flower_probe.config import BEIJING_TZ
from flower_probe.stats import Statistics
from flower_probe.weekly import weekly_stats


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

    def test_prune_hourly_ring_keeps_at_most_36_buckets_and_naive_iso_uses_beijing_tz(self):
        stats = Statistics()
        stats.state = {}
        now = datetime(2026, 1, 3, 12, tzinfo=BEIJING_TZ)
        for age in range(36, -1, -1):
            stats.record_hourly_ring(
                "A",
                {"time": (now - timedelta(hours=age)).isoformat(), "status": "online"},
            )
        ring = stats.state["hourly_ring"]["A"]
        self.assertEqual(len(ring), 36)
        self.assertNotIn((now - timedelta(hours=36)).strftime("%Y-%m-%dT%H"), ring)
        self.assertIn((now - timedelta(hours=35)).strftime("%Y-%m-%dT%H"), ring)
        self.assertEqual(stats.build_hourly_ring_str("A", now), "g" * 24)

        stats.state["results"] = {
            "NAIVE": {"time": "2026-01-03T12:00:00"},
            "BAD_TYPE": {"time": 12345},
            "BAD_STR": {"time": "not-a-timestamp"},
        }
        expected_ts = int(datetime(2026, 1, 3, 12, 0, 0, tzinfo=BEIJING_TZ).timestamp())
        self.assertEqual(stats._infer_last_probe_at(), expected_ts)

    def test_daily_stats_transitions_ignore_stale_notified_and_manual_dt_gap(self):
        stats = Statistics()
        stats.interval = 1800
        stats.state = {"targets": {"A": {}}, "results": {}}
        t0 = datetime(2026, 1, 2, 9, 0, tzinfo=BEIJING_TZ)
        t1 = t0 + timedelta(minutes=5)
        t_manual = t1 + timedelta(seconds=250)
        t2 = t1 + timedelta(minutes=5)

        r0 = {"status": "online", "time": t0.isoformat(), "ranked": [{"ms": 15.0, "ip": "203.0.113.1"}]}
        r1 = {"status": "offline", "time": t1.isoformat()}
        r_manual = {"status": "offline", "time": t_manual.isoformat()}
        r2 = {"status": "offline", "time": t2.isoformat()}

        stats.record_daily_stats("A", r0, None, ["online"], None)
        # Simulate notification delivery failure: orig_previous stays ["online"] across both offline probes.
        stats.record_daily_stats("A", r1, ["online"], ["offline"], r0)
        # Simulate manual probe updating results["A"] to r_manual between scheduled probes.
        stats.record_daily_stats("A", r2, ["online"], ["offline"], r_manual)

        bucket = stats.state["daily_stats"]["2026-01-02"]["A"]
        self.assertEqual(bucket["outage_count"], 1)
        self.assertEqual(bucket["downtime_sec"], 600)

        # Legacy state compatibility without _last cursor falls back to prev_result.
        legacy = Statistics()
        legacy.interval = 1800
        legacy.state = {"targets": {"A": {}}, "results": {}}
        legacy.record_daily_stats("A", r1, None, ["offline"], r0)
        legacy_bucket = legacy.state["daily_stats"]["2026-01-02"]["A"]
        self.assertEqual((legacy_bucket["outage_count"], legacy_bucket["downtime_sec"]), (1, 300))

    def test_weekly_stats_separates_unstable_from_available(self):
        stats = Statistics()
        stats.interval = 1800
        stats.state = {
            "targets": {"U": {}, "OLD": {}},
            "results": {"U": {"status": "unstable"}, "OLD": {"status": "online"}},
            "daily_stats": {
                "2026-01-02": {
                    "OLD": {
                        "checks": 2,
                        "online": 2,
                        "degraded": 0,
                        "offline": 0,
                    }
                }
            },
        }
        now = datetime(2026, 1, 2, 10, tzinfo=BEIJING_TZ)
        u1 = {"status": "unstable", "time": (now - timedelta(minutes=5)).isoformat()}
        u2 = {"status": "unstable", "time": now.isoformat()}
        stats.record_daily_stats("U", u1, None, ["unstable"], None)
        stats.record_daily_stats("U", u2, None, ["unstable"], u1)

        bucket_u = stats.state["daily_stats"]["2026-01-02"]["U"]
        self.assertEqual(bucket_u["unstable"], 2)
        self.assertEqual(bucket_u["degraded"], 0)

        ws = weekly_stats(stats.state, ["2026-01-02"])
        by_label = {row[0]: row for row in ws.active_rows}
        self.assertEqual(by_label["U"][3], 0.0)
        self.assertEqual(by_label["OLD"][3], 100.0)
        self.assertEqual(ws.availability, 50.0)
