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
