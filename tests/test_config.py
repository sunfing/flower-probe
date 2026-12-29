import os
import unittest
from unittest.mock import patch

from flower_probe.config import (
    Configuration,
    DEFAULT_CONCURRENCY,
    MAX_DISCOVER_INTERVAL_SECONDS,
    MAX_FAST_INTERVAL_SECONDS,
    MAX_INTERVAL_SECONDS,
    default_domains,
    parse_candidate_ports,
    parse_concurrency,
    parse_listen_address,
)


class ConfigTests(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_public_defaults(self):
        config = Configuration()
        config.load_config()
        self.assertEqual(config.source, "0.0.0.0")
        self.assertEqual(default_domains(""), [])
        self.assertFalse(config.widget_api_bind)
        self.assertFalse(config.widget_push_url)

    def test_candidate_ports_normalization(self):
        self.assertEqual(parse_candidate_ports(" 8443,443，8443\t1\n65535 "), [8443, 443, 1, 65535])
        self.assertEqual(parse_candidate_ports((443, 80, 443)), [443, 80])
        ports = list(range(1, 17))
        self.assertEqual(parse_candidate_ports(ports + ports), ports)

    def test_invalid_candidate_ports(self):
        for raw in ["", "  ", "0", "-50", "65536", "443,,80", "tcp", "443 1.5",
                    [], [True], [443.0], [0], [65536], list(range(1, 18)), None]:
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "端口"):
                parse_candidate_ports(raw)

    def test_domain_validation(self):
        self.assertEqual(default_domains("ENTRY.example.com.,entry.example.com"), ["entry.example.com"])
        with self.assertRaises(ValueError):
            default_domains("invalid+domain")

    @patch.dict(os.environ, {"WIDGET_API_LISTEN": "127.0.0.1:8080"}, clear=True)
    def test_listen_requires_token(self):
        with self.assertRaisesRegex(ValueError, "WIDGET_API_TOKEN"):
            Configuration().load_config()

    def test_parse_concurrency_fallbacks_and_bounds(self):
        self.assertEqual(parse_concurrency(""), DEFAULT_CONCURRENCY)
        self.assertEqual(parse_concurrency("   "), DEFAULT_CONCURRENCY)
        self.assertEqual(parse_concurrency("3"), 8)
        self.assertEqual(parse_concurrency("32"), 32)
        self.assertEqual(parse_concurrency("999"), 128)
        with patch("flower_probe.config.log") as log_mock:
            self.assertEqual(parse_concurrency("not-a-number"), DEFAULT_CONCURRENCY)
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[0], "WARN")

    @patch.dict(
        os.environ,
        {
            "PROBE_LATENCY_PROFILE": "balnced",
            "PROBE_IP_CHANGE_MODE": "ofline_only",
        },
        clear=True,
    )
    def test_profile_and_ip_mode_typos_warn_and_fallback(self):
        config = Configuration()
        with patch("flower_probe.config.log") as log_mock:
            config.load_config()
        self.assertEqual(config.default_latency_profile, "balanced")
        self.assertEqual(config.default_ip_change_mode, "all")
        warn_msgs = [call.args[1] for call in log_mock.call_args_list if call.args[0] == "WARN"]
        self.assertTrue(any("PROBE_LATENCY_PROFILE" in msg for msg in warn_msgs))
        self.assertTrue(any("PROBE_IP_CHANGE_MODE" in msg for msg in warn_msgs))

    @patch.dict(
        os.environ,
        {
            "PROBE_INTERVAL_SECONDS": "99999999999999",
            "PROBE_FAST_INTERVAL_SECONDS": "99999999999999",
            "PROBE_DISCOVER_INTERVAL_SECONDS": "99999999999999",
        },
        clear=True,
    )
    def test_interval_env_upper_bounds_are_clamped(self):
        config = Configuration()
        with patch("flower_probe.config.log") as log_mock:
            config.load_config()
        self.assertEqual(config.default_interval, MAX_INTERVAL_SECONDS)
        self.assertEqual(config.default_fast_interval, MAX_FAST_INTERVAL_SECONDS)
        self.assertEqual(config.default_discover_interval, MAX_DISCOVER_INTERVAL_SECONDS)
        self.assertEqual(
            sum(1 for call in log_mock.call_args_list if call.args[0] == "WARN"),
            3,
        )

    def test_parse_listen_address_rejects_unbracketed_ipv6(self):
        self.assertEqual(parse_listen_address("[::1]:18080"), ("::1", 18080))
        self.assertEqual(parse_listen_address("127.0.0.1:18080"), ("127.0.0.1", 18080))
        for raw in ("::1:18080", "fe80::1:8080", "::1"):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "brackets"):
                parse_listen_address(raw)
