import errno
import json
import unittest
from unittest.mock import AsyncMock, patch

from flower_probe import network


class _FakeResponse:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    def test_is_public_ipv4_filters_fake_ip_and_private(self):
        self.assertTrue(network.is_public_ipv4("93.184.216.34"))
        self.assertTrue(network.is_public_ipv4("1.1.1.1"))
        self.assertFalse(network.is_public_ipv4("198.18.0.1"))
        self.assertFalse(network.is_public_ipv4("198.19.255.254"))
        self.assertFalse(network.is_public_ipv4("10.0.0.1"))
        self.assertFalse(network.is_public_ipv4("127.0.0.1"))
        self.assertFalse(network.is_public_ipv4("not-an-ip"))

    def test_doh_resolve_a_failover_on_invalid_or_empty_first_endpoint(self):
        bad_payloads = [
            {"Status": 3, "Answer": [{"type": 1, "data": "93.184.216.34"}]},
            {"Status": False, "Answer": [{"type": 1, "data": "93.184.216.34"}]},
            ["unexpected-list"],
            "unexpected-string",
            {"Status": 0, "Answer": None},
            {"Status": 0, "Answer": []},
            {"Status": 0},
        ]
        good_payload = {
            "Status": 0,
            "Answer": [
                {"type": 1, "data": "198.18.0.5"},
                {"type": 5, "data": "alias.example.com"},
                {"type": 1, "data": "93.184.216.34"},
            ],
        }
        for bad in bad_payloads:
            with self.subTest(bad=bad):
                seen_urls = []

                def fake_urlopen(req, timeout=5.0):
                    seen_urls.append(req.full_url)
                    if len(seen_urls) == 1:
                        return _FakeResponse(bad)
                    return _FakeResponse(good_payload)

                with patch("flower_probe.network.urllib.request.urlopen", side_effect=fake_urlopen):
                    ips = network.doh_resolve_a("entry.example.com")
                self.assertEqual(ips, ["93.184.216.34"])
                self.assertEqual(len(seen_urls), 2)
                self.assertTrue(seen_urls[0].startswith("https://223.5.5.5/resolve"))
                self.assertTrue(seen_urls[1].startswith("https://223.6.6.6/resolve"))

    def test_doh_resolve_a_filters_fake_ip_net(self):
        payload = {
            "Status": 0,
            "Answer": [
                {"type": 1, "data": "198.18.1.2"},
                {"type": 1, "data": "198.19.2.3"},
                {"type": 1, "data": "10.0.0.5"},
                {"type": 1, "data": "1.1.1.1"},
            ],
        }
        with patch("flower_probe.network.urllib.request.urlopen", return_value=_FakeResponse(payload)):
            self.assertEqual(network.doh_resolve_a("entry.example.com"), ["1.1.1.1"])

        only_fake = {
            "Status": 0,
            "Answer": [{"type": 1, "data": "198.18.1.2"}],
        }
        with patch("flower_probe.network.urllib.request.urlopen", return_value=_FakeResponse(only_fake)):
            self.assertEqual(network.doh_resolve_a("entry.example.com"), [])

    async def test_connect_ms_treats_enetunreach_and_econnaborted_as_unreachable(self):
        for err_name in ("ENETUNREACH", "ECONNABORTED"):
            err_code = getattr(errno, err_name, None)
            if err_code is None:
                continue
            with self.subTest(err_name=err_name):
                loop = network.asyncio.get_running_loop()
                with patch.object(
                    loop,
                    "sock_connect",
                    new=AsyncMock(side_effect=OSError(err_code, err_name)),
                ):
                    result = await network.connect_ms("203.0.113.1", 443, "0.0.0.0")
                self.assertIsNone(result)

        loop = network.asyncio.get_running_loop()
        with patch.object(
            loop,
            "sock_connect",
            new=AsyncMock(side_effect=OSError(errno.EACCES, "permission denied")),
        ):
            with self.assertRaises(OSError):
                await network.connect_ms("203.0.113.1", 443, "0.0.0.0")

    async def test_check_target_sanitizes_corrupt_history_and_ranks_ips(self):
        target = {
            "cidr": "203.0.113.0/24",
            "port": 443,
            "history": [-1, 0, 5, 255, 256, 9999, True, False, "bad", None, 10],
        }
        latencies = {
            "203.0.113.2": [30.0, 20.0, 25.0],
            "203.0.113.1": [15.0, 10.0, None],
            "203.0.113.3": [50.0, None, None],
        }
        calls = {}

        async def fake_connect(ip, port, source):
            idx = calls.get(ip, 0)
            calls[ip] = idx + 1
            seq = latencies.get(ip)
            if not seq or idx >= len(seq):
                return None
            return seq[idx]

        with patch("flower_probe.network.connect_ms", side_effect=fake_connect):
            res = await network.check_target(target, "0.0.0.0")

        self.assertEqual(res["status"], "online")
        self.assertEqual(
            res["ranked"],
            [
                {"ip": "203.0.113.1", "ms": 12.5, "successes": 2},
                {"ip": "203.0.113.2", "ms": 25.0, "successes": 3},
            ],
        )
        self.assertEqual(
            res["history"],
            ["203.0.113.0", "203.0.113.5", "203.0.113.10", "203.0.113.255"],
        )

    async def test_check_target_unstable_and_offline(self):
        target = {"cidr": "203.0.113.0/24", "port": 443, "history": []}
        seen = {}

        async def single_hit(ip, port, source):
            if ip == "203.0.113.9" and ip not in seen:
                seen[ip] = 1
                return 18.0
            return None

        with patch("flower_probe.network.connect_ms", side_effect=single_hit):
            unstable = await network.check_target(target, "0.0.0.0")
        self.assertEqual(unstable["status"], "unstable")
        self.assertEqual(unstable["ranked"], [])

        with patch("flower_probe.network.connect_ms", return_value=None):
            offline = await network.check_target(target, "0.0.0.0")
        self.assertEqual(offline["status"], "offline")
        self.assertEqual(offline["ranked"], [])

    async def test_recheck_online_ips_and_check_target_fast(self):
        target = {
            "cidr": "203.0.113.0/24",
            "port": 443,
            "history": [True, -5, 300, 7],
        }
        empty_ranked, empty_status = await network.recheck_online_ips(target, [], "0.0.0.0")
        self.assertEqual((empty_ranked, empty_status), ([], "offline"))

        latencies = {
            "203.0.113.7": [12.0, 14.0, 16.0],
            "203.0.113.8": [20.0, None, None],
        }
        counts = {}

        async def fake_connect(ip, port, source):
            i = counts.get(ip, 0)
            counts[ip] = i + 1
            seq = latencies.get(ip, [])
            return seq[i] if i < len(seq) else None

        with patch("flower_probe.network.connect_ms", side_effect=fake_connect):
            fast = await network.check_target_fast(
                target,
                ["203.0.113.7", "203.0.113.7", "203.0.113.8", "198.51.100.1", "invalid"],
                "0.0.0.0",
            )
        self.assertEqual(fast["status"], "online")
        self.assertEqual(fast["ranked"], [{"ip": "203.0.113.7", "ms": 14.0, "successes": 3}])
        self.assertEqual(fast["history"], ["203.0.113.7"])
