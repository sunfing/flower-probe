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
