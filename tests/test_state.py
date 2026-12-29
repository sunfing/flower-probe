import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from flower_probe.app import Service


class ServiceCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = directory / "state.json"
        self.defaults = directory / "targets.json"
        self.defaults.write_text("{}", encoding="utf-8")
        self.enterContext(patch("flower_probe.state.STATE", self.path))
        self.enterContext(patch("flower_probe.state.DEFAULT_TARGETS", self.defaults))
        self.enterContext(patch.dict(os.environ, {
            "TG_BOT_TOKEN": "1:dummy", "TG_CHAT_ID": "1", "TG_ADMIN_ID": "1",
            "PROBE_DEFAULT_DOMAINS": "entry.example.com", "PROBE_CANDIDATE_PORTS": "8443,443",
        }, clear=True))


class StateTests(ServiceCase):
    def test_first_start_without_targets_file(self):
        missing = self.defaults.parent / "missing" / "targets.json"
        os.environ.pop("PROBE_DEFAULT_DOMAINS")
        os.environ.pop("PROBE_CANDIDATE_PORTS")
        with patch("flower_probe.state.DEFAULT_TARGETS", missing):
            service = Service()
            self.assertEqual(service.state["targets"], {})
            saved = json.loads(self.path.read_text("utf-8"))
            self.assertEqual(saved["targets"], {})
            self.assertEqual(saved["domains"], [])
            self.assertEqual(saved["settings"]["candidate_ports"], [443])
            self.assertFalse(missing.exists())

    def test_candidate_ports_first_start(self):
        os.environ.pop("PROBE_CANDIDATE_PORTS")
        self.assertEqual(Service().candidate_ports, [443])
        self.assertEqual(json.loads(self.path.read_text("utf-8"))["settings"]["candidate_ports"], [443])

    def test_candidate_ports_upgrade_and_hot_update(self):
        self.path.write_text('{"targets":{"A":{"port":80}},"settings":{"interval_seconds":900}}',
                             encoding="utf-8")
        service = Service()
        self.assertEqual(service.candidate_ports, [8443, 443])
        os.environ["PROBE_CANDIDATE_PORTS"] = "invalid"
        self.assertEqual(Service().candidate_ports, [8443, 443])
        with patch("flower_probe.administration.log") as log:
            updated = service.update_candidate_ports("443 8080,443")
            log.assert_called_once()
        self.assertEqual(updated, [443, 8080])
        updated.clear()
        service.candidate_ports.clear()
        self.assertEqual(service.candidate_ports, [443, 8080])
        restarted = Service()
        self.assertEqual(restarted.candidate_ports, [443, 8080])
        self.assertEqual(restarted.interval, 900)
        self.assertEqual(restarted.state["targets"]["A"]["port"], 80)

    def test_candidate_ports_failure_does_not_change_state(self):
        service = Service()
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            service.update_candidate_ports(" ")
        with patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
            service.update_candidate_ports([80])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(service.candidate_ports, [8443, 443])

    async def test_restore_uses_latest_candidates(self):
        service = Service()
        service.update_candidate_ports([8080, 443, 8080])
        service.state["ignored_cidrs"].append("203.0.113.0/24")
        with patch("flower_probe.discovery.detect_port", return_value=(8080, True)) as detect:
            await service.restore_target("203.0.113.0/24")
        self.assertEqual(detect.await_args.args[2], [8080, 443])

    def test_upgrade_preserves_config_and_order(self):
        saved = {"targets": {"Z": {"port": 80}, "A": {}}, "domains": [],
                 "settings": {"interval_seconds": 900}, "unknown": {"x": 1},
                 "notified": {"Z": ["online", "203.0.113.1"]}, "results": {}, "offset": 25}
        for domains in ([], ["old.example.com"]):
            saved["domains"] = domains
            self.path.write_text(json.dumps(saved), encoding="utf-8")
            service = Service()
            service.save()
            restored = Service().state
            for key in ("targets", "domains", "unknown", "offset"):
                self.assertEqual(restored[key], saved[key])
            self.assertEqual(list(restored["targets"]), ["Z", "A"])
            self.assertEqual(service.interval, 900)
            self.assertEqual(restored["notified"]["Z"], ["online", ["203.0.113.1"]])
            self.assertFalse(self.path.with_suffix(".tmp").exists())

    def test_failed_commit_preserves_file_and_memory(self):
        service = Service()
        service.save()
        before = self.path.read_bytes()
        with patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
            service.remove_domain("entry.example.com")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(service.state["domains"], ["entry.example.com"])

    async def test_discovery_preserves_concurrent_edits(self):
        service = Service()
        service.update_candidate_ports("8443 8080")
        service.telegram.send = AsyncMock()
        info = {"ips": ["203.0.113.1"], "domains": ["entry.example.com"]}

        async def detect(ips, source, ports):
            self.assertEqual(ports, [8443, 8080])
            service.change_access("authorized_users", 2, "grant")
            return 8443, True

        with patch("flower_probe.discovery.discover_cidrs", return_value={"203.0.113.0/24": info}), \
                patch("flower_probe.discovery.detect_port", side_effect=detect):
            await service.discover()
        self.assertEqual(Service().state["authorized_users"], [2])
        self.assertEqual(service.state["targets"]["AUTO01"]["port"], 8443)

    async def test_atomic_target_management_and_permissions(self):
        service = Service()
        target = {"cidr": "203.0.113.0/24", "port": 443, "history": []}
        service.change_target("Z", "save", target)
        service.state["hourly_ring"]["Z"] = {"2026-01-01T00": "g"}
        service.rename_target("Z", "A", "节点一")
        self.assertIn("A", Service().state["hourly_ring"])
        service.telegram.call = AsyncMock()
        service.telegram.send_or_edit = AsyncMock()
        callback = {"id": "1", "from": {"id": 2}, "message": {"chat": {"type": "private", "id": 2}},
                    "data": "panel"}
        await service.bot.callback(callback)
        service.telegram.send_or_edit.assert_not_awaited()
        callback["from"]["id"] = 1
        await service.bot.callback(callback)
        service.telegram.send_or_edit.assert_awaited_once()
        service.change_target("A", "delete")
        self.assertNotIn("A", Service().state["hourly_ring"])

    def test_save_state_cleans_up_tmp_on_replace_or_write_failure(self):
        service = Service()
        tmp = self.path.with_suffix(".tmp")
        with patch.object(Path, "replace", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            service.save()
        self.assertFalse(tmp.exists())

        service.state["bad"] = object()
        with self.assertRaises(TypeError):
            service.save()
        self.assertFalse(tmp.exists())

    def test_bool_values_rejected_in_settings_and_defaults(self):
        self.path.write_text(
            json.dumps({
                "targets": {
                    "A": {"cidr": "203.0.113.0/24", "port": 443, "history": [], "enabled": True},
                    "B": {"cidr": "203.0.114.0/24", "port": 443, "history": [], "enabled": True},
                },
                "settings": {
                    "interval_seconds": True,
                    "fast_interval_seconds": False,
                    "discover_interval_seconds": True,
                },
            }),
            encoding="utf-8",
        )
        service = Service()
        self.assertEqual(service.interval, 1800)
        self.assertEqual(service.fast_interval, 300)
        self.assertEqual(service.discover_interval, 3600)
        with self.assertRaises(ValueError):
            service.update_settings(interval_seconds=True)
        with self.assertRaises(ValueError):
            service.update_settings(fast_interval_seconds=False)
        with self.assertRaises(ValueError):
            service.update_settings(discover_interval_seconds=True)
        self.assertFalse(service.move_target_order("A", True))
        self.assertIsNone(service.set_pinned_ip("A", True))

    def test_known_ips_prioritizes_active_and_caps_history_fallback(self):
        service = Service()
        target = {"cidr": "203.0.113.0/24", "port": 443, "history": list(range(1, 31))}
        service.state["targets"]["A"] = target
        service.state["pinned_ips"]["A"] = "203.0.113.99"
        service.state["results"]["A"] = {
            "status": "online",
            "ranked": [{"ip": "203.0.113.100", "ms": 12.0}, {"ip": "203.0.113.99", "ms": 15.0}],
        }
        self.assertEqual(
            service.known_ips_for_target("A", target),
            ["203.0.113.99", "203.0.113.100"],
        )

        service.state["pinned_ips"].pop("A")
        service.state["results"]["A"] = {"status": "offline", "ranked": []}
        fallback = service.known_ips_for_target("A", target)
        self.assertEqual(len(fallback), service.MAX_FAST_HISTORY_IPS)
        self.assertEqual(fallback[0], "203.0.113.15")
        self.assertEqual(fallback[-1], "203.0.113.30")
