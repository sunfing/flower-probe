import unittest

from flower_probe.health import evaluate_degradation, update_baseline_ema


class HealthTests(unittest.TestCase):
    def test_balanced_hysteresis(self):
        for ms, previous, expected in [
            (59, False, False), (60, False, True), (50, True, True),
            (42, True, False), (42.01, True, True),
        ]:
            with self.subTest(ms=ms):
                bad, _ = evaluate_degradation([{"ms": ms}], 30, "balanced", False, previous)
                self.assertEqual(bad, expected)

    def test_absolute_and_loss(self):
        check = evaluate_degradation
        self.assertTrue(check([{"ms": 150}], None, "balanced", False)[0])
        self.assertFalse(check([{"ms": 149}], None, "balanced", False)[0])
        self.assertTrue(check([{"ms": 15, "successes": 2}], None, "off", True)[0])
        self.assertFalse(check([{"ms": 15, "successes": 3}], None, "off", True)[0])

    def test_asymmetric_ema_and_freeze(self):
        self.assertEqual(update_baseline_ema(None, 20), 20)
        self.assertEqual(update_baseline_ema(40, 30), 38)
        self.assertEqual(update_baseline_ema(40, 50), 40.3)
        self.assertEqual(update_baseline_ema(40, 50.01), 40)
        self.assertEqual(update_baseline_ema(20, 28), 20.24)
        self.assertEqual(update_baseline_ema(20, 29), 20)
