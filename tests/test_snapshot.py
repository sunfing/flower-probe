import copy
import json
from types import SimpleNamespace
import unittest
from datetime import datetime
from unittest.mock import patch

from flower_probe.state import StateStore
from flower_probe.stats import Statistics
from flower_probe.widget import WidgetService


class SnapshotFixture(WidgetService, Statistics):
    target_order_map = StateStore.target_order_map
    fast_interval = 300
    interval = 1800
    next_fast_at = None
    last_probe_at = None
    widget_push_token = "example-push"
    widget_api_token = "example-read"


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.widget = SnapshotFixture()
        self.widget.state = {
            "targets": {
                "OFF": {}, "Z": {"name": "节点一"}, "ERR": {}, "NEW": {}, "A": {},
                "BAD": {}, "UNS": {}, "HIDDEN": {"enabled": False},
            },
            "results": {
                "Z": {"status": "online", "ranked": [{"ip": "203.0.113.7", "ms": 18.5}],
                      "time": "2026-01-01T00:00:00+08:00"},
                "A": {"status": "online"}, "OFF": {"status": "offline"},
                "BAD": {"status": "degraded", "degraded_reason": "延迟高，丢包"},
                "ERR": {"status": "error"}, "UNS": {"status": "unstable"},
            },
            "baselines": {"Z": 17.8},
        }

    def test_schema_and_status_order(self):
        snap = self.widget.build_widget_snapshot()
        self.assertEqual(set(snap), set(
            "schema app version updated_at updated_at_iso fast_interval full_interval "
            "next_fast_at summary targets".split()
        ))
        self.assertEqual((snap["schema"], snap["app"], snap["version"]), (1, "flower-probe", "1.7.1"))
        for key in ("schema", "updated_at", "fast_interval", "full_interval"):
            self.assertIs(type(snap[key]), int)
        self.assertEqual((snap["fast_interval"], snap["full_interval"]), (300, 1800))
        self.assertIsNone(snap["next_fast_at"])
        stamp = datetime.fromisoformat(snap["updated_at_iso"])
        self.assertEqual(int(stamp.timestamp()), snap["updated_at"])
        self.assertEqual(snap["summary"], dict(online=2, degraded=2, offline=3, disabled=1, total=7))
        rows = snap["targets"]
        self.assertEqual([row["label"] for row in rows], ["Z", "A", "BAD", "UNS", "NEW", "ERR", "OFF"])
        self.assertEqual([row["status"] for row in rows],
                         ["online", "online", "degraded", "unstable", "pending", "error", "offline"])
        for row in rows:
            self.assertEqual(set(row), set(
                "label name display_name status best_ms baseline_ms delta_pct online_ips "
                "incident_sec reason ring24h probed_at".split()
            ))
            self.assertRegex(row["ring24h"], r"^[gyr-]{24}$")
            for key in ("label", "name", "display_name", "status", "reason"):
                self.assertIsInstance(row[key], str)
            for key in ("online_ips", "incident_sec", "probed_at"):
                self.assertIs(type(row[key]), int)
            for key in ("best_ms", "baseline_ms", "delta_pct"):
                self.assertIsInstance(row[key], (float, type(None)))
                self.assertIsNone(rows[4][key])
        self.assertEqual(rows[0]["display_name"], "节点一")
        self.assertEqual(rows[0]["delta_pct"], 3.9)
        self.assertEqual(rows[2]["reason"], "延迟高·丢包")

    def test_next_fast_timestamp(self):
        scheduled = datetime.fromisoformat("2026-01-01T00:05:00+08:00")
        self.widget.next_fast_at = scheduled
        self.assertEqual(self.widget.build_widget_snapshot()["next_fast_at"], int(scheduled.timestamp()))

    def test_ordinary_numbers_and_bandwidth_survive_projection(self):
        for name in ("节点1", "节点 1", "广州-1", "香港(2)", "电信100M", "节点 123",
                     "香港（１２）", "联通1000Mbps", "移动2.5G"):
            with self.subTest(name=name):
                self.widget.state["targets"]["Z"]["name"] = name
                self.widget.state["targets"]["NEW"]["name"] = name
                rows = self.widget.build_widget_snapshot()["targets"]
                for row in (rows[0], rows[4]):
                    self.assertEqual((row["name"], row["display_name"]), (name, name))

    def test_sensitive_contexts_still_fall_back(self):
        for name in ("节点 203.0.113.7/24", "节点.77", "Ｄ段 1", "尾号-2", "ID=12",
                     "节点：443", "端口 80", "port=22", "TCP/443", "8443",
                     "443端口", "节点443端口", "80port", "80 port", "443tcp", "443udp",
                     "群组 -100987654321", "entry。example。com", "例子.测试",
                     "Bearer abc", "aBc123Xyz456Pqr789Uv", "节点\n", "广州\x00-1",
                     "香港\u200b(2)", "节点\x7f"):
            with self.subTest(name=name):
                self.widget.state["targets"]["Z"]["name"] = name
                row = self.widget.build_widget_snapshot()["targets"][0]
                self.assertEqual((row["name"], row["display_name"]), ("", "Z"))

    def test_private_values_case_insensitive_and_context_sources(self):
        self.widget.widget_api_token = "AbCd12"
        self.widget.telegram = SimpleNamespace(
            token="TgSecret9",
            url="https://api.telegram.org/bot9988:UrlTok/",
            admin=45678,
            chats=[-1005566, 99],
        )
        self.widget.state["domains"] = ["Relay.Example.ORG"]
        self.widget.state["targets"]["Z"]["cidr"] = "198.51.100.0/24"

        for leaked in (
            "节点 abcd12",
            "节点 ABCD12",
            "节点 tgsecret9",
            "节点 9988:urltok",
            "节点 45678",
            "节点 -1005566",
            "节点 RELAY.EXAMPLE.ORG",
            "节点 198.51.100.0/24",
        ):
            with self.subTest(leaked=leaked):
                self.widget.state["targets"]["Z"]["name"] = leaked
                row = self.widget.build_widget_snapshot()["targets"][0]
                self.assertEqual((row["name"], row["display_name"]), ("", "Z"))

        for safe in ("电信100M", "节点1", "节点 1", "节点99"):
            with self.subTest(safe=safe):
                self.widget.state["targets"]["Z"]["name"] = safe
                row = self.widget.build_widget_snapshot()["targets"][0]
                self.assertEqual((row["name"], row["display_name"]), (safe, safe))

    def test_no_sensitive_display_or_raw_error(self):
        private = ("203.0.113.7", "203.0.113.0/24", ".77", "入口:8443", "entry.example.com",
                   "example-push", "example-read", "token=abc", "-100987654321", "2001:db8::1")
        state = self.widget.state
        state["results"]["BAD"]["degraded_reason"] = "丢包 " + " ".join(private)
        state["results"]["ERR"]["status"] = "entry.example.com"
        state["targets"]["example-push"] = {}
        for value in private:
            with self.subTest(value=value):
                state["targets"]["Z"]["name"] = value
                state["targets"]["NEW"]["name"] = value
                before = copy.deepcopy(state)
                snap = self.widget.build_widget_snapshot()
                self.assertEqual(state, before)
                self.assertEqual(snap["targets"][0]["display_name"], "Z")
                serialized = json.dumps(snap, ensure_ascii=False)
                for secret in private:
                    self.assertNotIn(secret, serialized)

    @patch("flower_probe.widget._WIDGET_PUSH_OPENER.open")
    def test_push_identity(self, opener_open):
        self.widget.widget_push_url = "https://entry.example.com/api/push"
        self.widget._post_widget_snapshot_sync(b"{}")
        request = opener_open.call_args.args[0]
        self.assertEqual(request.get_header("User-agent"), "FlowerProbe/1.7.1")
        self.assertEqual(request.get_header("Authorization"), "Bearer example-push")
