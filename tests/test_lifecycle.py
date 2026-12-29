import asyncio
import signal
from unittest.mock import AsyncMock, MagicMock, patch

from flower_probe.app import Service
from flower_probe.config import MAX_TARGETS
try:
    from test_state import ServiceCase
except ImportError:
    from tests.test_state import ServiceCase


class LifecycleTests(ServiceCase):
    async def test_stop_signals_cancel_tasks_and_save(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig):
                service = Service()
                service.widget_api_bind = ("127.0.0.1", 0)
                started = asyncio.Event()

                async def poll():
                    started.set()
                    await asyncio.Event().wait()

                service.bot.poll = poll
                service.bot.register_commands = AsyncMock()
                service.schedule = asyncio.Event().wait
                jobs = [asyncio.create_task(asyncio.Event().wait()) for _ in range(3)]
                service.probe_task, service.discover_task, service.widget_push_task = jobs
                handlers = {}
                with patch("flower_probe.app.signal.signal", side_effect=lambda s, h: handlers.update({s: h})):
                    running = asyncio.create_task(service.run())
                    await asyncio.wait_for(started.wait(), 2)
                    server = service.widget_api_server
                    self.assertTrue(server.is_serving())
                    service.state["offset"] += 1
                    handlers[sig](sig, None)
                    await asyncio.wait_for(running, 2)
                self.assertTrue(all(t.cancelled() for t in jobs))
                self.assertFalse(server.is_serving())
                self.assertIsNone(service.widget_api_server)
                self.assertEqual(Service().state["offset"], service.state["offset"])

    async def test_start_widget_api_failure_not_masked_by_shutdown_save_error(self):
        service = Service()
        service.widget_api_bind = ("127.0.0.1", 18080)
        service.start_widget_api_server = AsyncMock(side_effect=OSError("address in use"))
        service.save = MagicMock(side_effect=OSError("disk full"))
        original_handlers = {}
        restored = []

        def fake_signal(sig, handler):
            if sig not in original_handlers:
                sentinel = object()
                original_handlers[sig] = sentinel
                return sentinel
            restored.append((sig, handler))
            return None

        with patch("flower_probe.app.signal.signal", side_effect=fake_signal):
            with self.assertRaisesRegex(OSError, "address in use"):
                await service.run()
        service.save.assert_called_once()
        self.assertEqual(
            {sig: h for sig, h in restored},
            original_handlers,
        )

    async def test_signal_handler_ignores_closed_loop_runtime_error(self):
        service = Service()
        handlers = {}
        loop = asyncio.get_running_loop()
        with patch("flower_probe.app.signal.signal", side_effect=lambda s, h: handlers.update({s: h})):
            service._signals()
        with patch.object(loop, "call_soon_threadsafe", side_effect=RuntimeError("Event loop is closed")):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
        self.assertFalse(service.stop_requested.is_set())

    async def test_service_init_busy_flags_and_is_discover_busy(self):
        service = Service()
        self.assertFalse(service._probe_starting)
        self.assertFalse(service._discover_starting)
        self.assertFalse(service.is_discover_busy())
        service._discover_starting = True
        self.assertTrue(service.is_discover_busy())
        service._discover_starting = False
        service.discover_task = asyncio.create_task(asyncio.sleep(10))
        try:
            self.assertTrue(service.is_discover_busy())
        finally:
            service.discover_task.cancel()
            await asyncio.gather(service.discover_task, return_exceptions=True)
        self.assertFalse(service.is_discover_busy())

    async def test_discover_triggers_widget_push_and_counts_detect_elapsed(self):
        service = Service()
        service.telegram.send = AsyncMock()
        service.schedule_widget_push = MagicMock()
        service.bot.show_discovery = AsyncMock()
        info = {"ips": ["203.0.113.1"], "domains": ["entry.example.com"]}

        monotonic_values = [100.0, 107.5]

        with patch("flower_probe.discovery.discover_cidrs", new=AsyncMock(return_value={"203.0.113.0/24": info})), \
                patch("flower_probe.discovery.detect_port", new=AsyncMock(return_value=(443, True))), \
                patch("flower_probe.discovery.time.monotonic", side_effect=monotonic_values):
            added = await service.discover(manual=False)

        self.assertEqual(added, ["AUTO01"])
        service.schedule_widget_push.assert_called_once_with(reason="discover")
        elapsed_arg = service.bot.show_discovery.await_args.args[6]
        self.assertAlmostEqual(elapsed_arg, 7.5, places=3)

    async def test_restore_target_locking_revalidation_and_push(self):
        service = Service()
        service.schedule_widget_push = MagicMock()

        # Non-/24 rejected
        with self.assertRaisesRegex(ValueError, "/24"):
            await service.restore_target("203.0.113.0/25")

        # Not in ignored_cidrs rejected
        with self.assertRaisesRegex(ValueError, "不在忽略列表中"):
            await service.restore_target("203.0.113.0/24")

        # Happy path: save -> delete (adds to ignored) -> restore
        service.change_target("N1", "save", {"cidr": "203.0.113.0/24", "port": 443, "history": []})
        service.change_target("N1", "delete")
        service.schedule_widget_push.reset_mock()

        # Verify discover_lock is held during restore_target
        lock_held = []

        async def check_lock_detect(ips, source, ports):
            lock_held.append(service.discover_lock.locked())
            return 8443, True

        with patch("flower_probe.discovery.detect_port", side_effect=check_lock_detect):
            label, port = await service.restore_target("203.0.113.0/24")
        self.assertEqual(lock_held, [True])
        self.assertEqual((label, port), ("AUTO01", 8443))
        service.schedule_widget_push.assert_called_once_with(reason="target:restore")

        # Post-detect_port re-validation: removed from ignored while detect_port in flight
        service.change_target("AUTO01", "delete")

        async def unignore_during_detect(ips, source, ports):
            service.unignore("203.0.113.0/24")
            return 443, True

        with patch("flower_probe.discovery.detect_port", side_effect=unignore_during_detect):
            with self.assertRaisesRegex(ValueError, "不在忽略列表中"):
                await service.restore_target("203.0.113.0/24")

        # Post-detect_port re-validation: already added to targets while detect_port in flight
        service.state["ignored_cidrs"].append("203.0.113.0/24")

        async def add_target_during_detect(ips, source, ports):
            service.state["targets"]["DUP"] = {
                "cidr": "203.0.113.0/24", "port": 443, "history": [], "enabled": True
            }
            return 443, True

        with patch("flower_probe.discovery.detect_port", side_effect=add_target_during_detect):
            with self.assertRaisesRegex(ValueError, "已在监控列表中"):
                await service.restore_target("203.0.113.0/24")

        # Post-detect_port re-validation: MAX_TARGETS reached while detect_port in flight
        service.state["targets"].clear()
        service.state["ignored_cidrs"] = ["198.51.100.0/24"]

        async def fill_targets_during_detect(ips, source, ports):
            for idx in range(MAX_TARGETS):
                service.state["targets"][f"T{idx:02d}"] = {
                    "cidr": f"10.0.{idx}.0/24", "port": 443, "history": [], "enabled": True
                }
            return 443, True

        with patch("flower_probe.discovery.detect_port", side_effect=fill_targets_during_detect):
            with self.assertRaisesRegex(ValueError, "上限"):
                await service.restore_target("198.51.100.0/24")

    def test_rename_target_validation_and_widget_push(self):
        service = Service()
        service.change_target("A", "save", {"cidr": "203.0.113.0/24", "port": 443, "history": []})
        service.change_target("B", "save", {"cidr": "198.51.100.0/24", "port": 443, "history": []})
        service.schedule_widget_push = MagicMock()

        with self.assertRaisesRegex(ValueError, "原入口不存在"):
            service.rename_target("MISSING", "C", "节点")
        with self.assertRaisesRegex(ValueError, "目标代号已存在"):
            service.rename_target("A", "B", "节点")
        service.schedule_widget_push.assert_not_called()

        service.rename_target("A", "A", "仅改名")
        self.assertEqual(service.state["targets"]["A"]["name"], "仅改名")
        service.schedule_widget_push.assert_called_once_with(reason="target:rename")

        service.schedule_widget_push.reset_mock()
        service.rename_target("A", "C", "新代号")
        self.assertNotIn("A", service.state["targets"])
        self.assertEqual(service.state["targets"]["C"]["name"], "新代号")
        service.schedule_widget_push.assert_called_once_with(reason="target:rename")

    def test_domain_noop_skips_commit(self):
        service = Service()
        with patch.object(service, "commit", wraps=service.commit) as commit_mock:
            added = service.add_domains(["entry.example.com"])
            self.assertEqual(added, [])
            commit_mock.assert_not_called()

            removed = service.remove_domain("nonexistent.example.com")
            self.assertFalse(removed)
            commit_mock.assert_not_called()

            added2 = service.add_domains(["new.example.com"])
            self.assertEqual(added2, ["new.example.com"])
            commit_mock.assert_called_once()

            commit_mock.reset_mock()
            removed2 = service.remove_domain("new.example.com")
            self.assertTrue(removed2)
            commit_mock.assert_called_once()

    def test_remember_user_capacity_evicts_oldest_non_authorized(self):
        service = Service()
        service.change_access("authorized_users", 200, "grant")
        with patch("flower_probe.administration.MAX_KNOWN_USERS", 4):
            service.remember_user({"id": 1, "username": "admin_user"})
            service.remember_user({"id": 101, "username": "guest1"})
            service.remember_user({"id": 200, "username": "auth_user"})
            service.remember_user({"id": 102, "username": "guest2"})
            service.remember_user({"id": 103, "username": "guest3"})
            service.remember_user({"id": 104, "username": "guest4"})
            # Bool uid ignored
            service.remember_user({"id": True, "username": "bool_user"})

        known = service.state["known_users"]
        self.assertEqual(len(known), 4)
        self.assertIn("admin_user", known)
        self.assertIn("auth_user", known)
        self.assertNotIn("guest1", known)
        self.assertNotIn("guest2", known)
        self.assertIn("guest3", known)
        self.assertIn("guest4", known)
        self.assertNotIn("bool_user", known)
