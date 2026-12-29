"""Application assembly and ownership of asynchronous tasks."""

import asyncio
import signal
import time

from .administration import Administration
from .bot import Bot
from .config import APP_VERSION, CONCURRENCY, Configuration, log
from .discovery import Discovery
from .probing import ProbeService
from .scheduler import Scheduler
from .stats import Statistics
from .telegram import Telegram
from .widget import WidgetService


class Service(Configuration, Administration, Statistics, Discovery, ProbeService, Scheduler, WidgetService):
    def __init__(self):
        self.telegram = Telegram()
        self.load_config()
        self.load_state()
        self.bot = Bot(self)
        self.stop_requested = asyncio.Event()
        self.probe_task = None
        self.discover_task = None
        self._probe_starting = False
        self._discover_starting = False
        self.discover_lock = asyncio.Lock()
        self.started_at = time.monotonic()
        self.next_schedule_at = None
        self.next_fast_at = None
        self.next_full_at = None
        self.next_discover_at = None
        self.schedule_event = asyncio.Event()
        self.widget_push_lock = asyncio.Lock()
        self.widget_push_task = None
        self.widget_push_dirty = False
        self.widget_api_server = None
        self.last_probe_at = self._infer_last_probe_at()

    def _signals(self):
        loop = asyncio.get_running_loop()
        previous = {}

        def request_stop(signum, frame):
            try:
                loop.call_soon_threadsafe(self.stop_requested.set)
            except RuntimeError:
                pass

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                previous[sig] = signal.signal(sig, request_stop)
            except ValueError:  # Embedded use outside the main thread.
                break
        return previous

    async def _shutdown(self, tasks):
        self.stop_requested.set()
        tasks.update(t for t in (self.probe_task, self.discover_task, self.widget_push_task) if t)
        for task in tasks:
            task.cancel()
        try:
            await self.stop_widget_api_server()
        finally:
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                self.save()
            except OSError as exc:
                log("ERROR", f"Failed to save state during shutdown: {exc}")

    async def run(self):
        widget_push_state = "on" if self.widget_push_url else "off"
        widget_api_state = (
            f"{self.widget_api_bind[0]}:{self.widget_api_bind[1]}" if self.widget_api_bind else "off"
        )
        log(
            "INFO",
            f"Flower Probe v{APP_VERSION} starting | source={self.source} "
            f"concurrency={CONCURRENCY} fast={self.fast_interval}s "
            f"full={self.interval}s discover={self.discover_interval}s "
            f"latency_profile={self.latency_profile} loss_alert={self.loss_alert} "
            f"widget_push={widget_push_state} widget_api={widget_api_state} "
            f"notify_chats={self.telegram.chats} "
            f"targets={len(self.state['targets'])} domains={len(self.state['domains'])} "
            f"ignored={len(self.state['ignored_cidrs'])} "
            f"users={len(self.state['authorized_users'])} groups={len(self.state['authorized_groups'])}",
        )
        previous = self._signals()
        tasks = set()
        try:
            if self.widget_api_bind:
                await self.start_widget_api_server()
            if self.widget_push_url and self.state.get("results"):
                self.schedule_widget_push(reason="startup")
            stop = asyncio.create_task(self.stop_requested.wait())
            tasks = {stop, asyncio.create_task(self.bot.poll()), asyncio.create_task(self.schedule()),
                     asyncio.create_task(self.bot.register_commands())}
            pending = tasks.copy()
            while pending - {stop}:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                if stop in done:
                    break
        finally:
            try:
                await self._shutdown(tasks)
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
