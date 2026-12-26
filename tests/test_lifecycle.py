import asyncio
import signal
from unittest.mock import AsyncMock, patch

from flower_probe.app import Service
from test_state import ServiceCase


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
