import unittest
from unittest.mock import AsyncMock

from flower_probe.state import status_sort_key
from flower_probe.app import Service
from test_state import ServiceCase


class OrderingTests(ServiceCase):
    def test_consistent_order_after_move(self):
        service = Service()
        service.state["targets"] = {"Q": {}, "Z": {}, "A": {}, "X": {"enabled": False}}
        service.state["results"] = {k: {"status": "online"} for k in ["A", "Z"]}
        self.assertEqual(service.bot._status_labels(), ["Z", "A", "Q", "X"])
        self.assertTrue(service.move_target_order("A", -1))
        self.assertEqual(service.bot._status_labels(), ["A", "Z", "Q", "X"])
        snap = Service().build_widget_snapshot()
        self.assertEqual([t["label"] for t in snap["targets"]], ["A", "Z", "Q"])
        self.assertEqual(list(Service().state["targets"]), ["Q", "A", "Z", "X"])
        self.assertLess(status_sort_key("offline", "A", {}), status_sort_key("offline", "Z", {}))


class PinMenuTests(ServiceCase, unittest.IsolatedAsyncioTestCase):
    async def test_pin_menu_icons_precision_and_online_filter(self):
        service = Service()
        service.telegram.send_or_edit = AsyncMock()
        service.state["targets"] = {
            "NODE1": {
                "cidr": "203.0.113.0/24",
                "port": 443,
                "name": "节点一",
                "enabled": True,
                "history": [150, 151, 152, 153, 156, 157],
            }
        }
        service.state["results"] = {
            "NODE1": {
                "status": "online",
                "ranked": [
                    {"ip": "203.0.113.153", "ms": 28.64, "successes": 3},
                    {"ip": "203.0.113.152", "ms": 29.12, "successes": 3},
                    {"ip": "203.0.113.151", "ms": 29.38, "successes": 3},
                    {"ip": "203.0.113.150", "ms": 31.04, "successes": 3},
                ],
            }
        }
        service.state["pinned_ips"] = {"NODE1": "203.0.113.150"}

        await service.bot.show_pin_menu("NODE1")
        buttons = service.telegram.send_or_edit.await_args.kwargs["buttons"]
        texts = [btn["text"] for row in buttons for btn in row]
        self.assertEqual(
            texts[:4],
            ["📌 .150 (31.0ms)", ".151 (29.4ms)", ".152 (29.1ms)", "⚡ .153 (28.6ms)"],
        )
        self.assertFalse(any(".156" in text or ".157" in text for text in texts))
        self.assertIn("🔓 取消钉选", texts)

    async def test_pin_menu_combined_badge_and_offline_pinned_only(self):
        service = Service()
        service.telegram.send_or_edit = AsyncMock()
        service.state["targets"] = {
            "NODE2": {
                "cidr": "203.0.113.0/24",
                "port": 443,
                "name": "节点二",
                "enabled": True,
                "history": [184, 185, 186, 187, 188],
            }
        }
        service.state["results"] = {
            "NODE2": {
                "status": "online",
                "ranked": [
                    {"ip": "203.0.113.186", "ms": 41.02, "successes": 3},
                    {"ip": "203.0.113.184", "ms": 44.18, "successes": 3},
                    {"ip": "203.0.113.187", "ms": 44.36, "successes": 3},
                ],
            }
        }
        service.state["pinned_ips"] = {"NODE2": "203.0.113.186"}

        await service.bot.show_pin_menu("NODE2")
        buttons = service.telegram.send_or_edit.await_args.kwargs["buttons"]
        texts = [btn["text"] for row in buttons for btn in row]
        self.assertEqual(
            texts[:3],
            [".184 (44.2ms)", "📌⚡ .186 (41.0ms)", ".187 (44.4ms)"],
        )
        self.assertFalse(any(".185" in text or ".188" in text for text in texts))

        # 当已钉选 IP 离线时，仅附带该离线已钉选 IP，不展示其余历史离线 IP
        service.state["pinned_ips"] = {"NODE2": "203.0.113.185"}
        await service.bot.show_pin_menu("NODE2")
        buttons = service.telegram.send_or_edit.await_args.kwargs["buttons"]
        texts = [btn["text"] for row in buttons for btn in row]
        self.assertEqual(
            texts[:4],
            [".184 (44.2ms)", "⚡ .186 (41.0ms)", ".187 (44.4ms)", "📌 .185 (离线)"],
        )
        self.assertFalse(any(".188" in text for text in texts))

