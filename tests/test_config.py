import os
import unittest
from unittest.mock import patch

from flower_probe.config import Configuration, default_domains, parse_candidate_ports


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
