import asyncio
import time
from datetime import datetime, timedelta

from .config import BEIJING_TZ, WEEKLY_REPORT_HOUR, WEEKLY_REPORT_WEEKDAY, log
from .state import save_state


class Scheduler:
    def seconds_until_weekly_report(self, now_bj):
        if not self.weekly_report:
            return None
        iso_year, iso_week, _ = now_bj.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"
        if (
            now_bj.weekday() == WEEKLY_REPORT_WEEKDAY
            and now_bj.hour >= WEEKLY_REPORT_HOUR
            and self.state.get("last_weekly_report") != week_key
        ):
            return 0.0
        days_ahead = (WEEKLY_REPORT_WEEKDAY - now_bj.weekday()) % 7
        target_dt = (now_bj + timedelta(days=days_ahead)).replace(
            hour=WEEKLY_REPORT_HOUR, minute=0, second=0, microsecond=0
        )
        if target_dt <= now_bj:
            target_dt += timedelta(days=7)
        return max(0.0, (target_dt - now_bj).total_seconds())

    async def maybe_send_weekly_report(self, now_bj=None):
        if not self.weekly_report:
            return False
        now_bj = now_bj or datetime.now(BEIJING_TZ)
        if now_bj.weekday() != WEEKLY_REPORT_WEEKDAY or now_bj.hour < WEEKLY_REPORT_HOUR:
            return False
        iso_year, iso_week, _ = now_bj.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"
        if self.state.get("last_weekly_report") == week_key:
            return False
        text, total_checks = self.bot.build_weekly_report(mode="scheduled", ref_time=now_bj)
        if total_checks == 0:
            self.state["last_weekly_report"] = week_key
            save_state(self.state)
            log("INFO", f"Weekly report {week_key} skipped: no stats recorded in period")
            return False
        delivered = False
        for recipient in list(self.telegram.chats):
            try:
                await self.telegram.send(text, chat_id=recipient)
                delivered = True
                log("INFO", f"Sent weekly report {week_key} to {recipient}")
            except RuntimeError as exc:
                log("ERROR", f"Send weekly report {week_key} to {recipient} failed: {exc}")
        if delivered:
            self.state["last_weekly_report"] = week_key
            save_state(self.state)
        return delivered

    async def schedule(self):
        try:
            await self.discover(manual=False)
        except Exception as exc:
            log("ERROR", f"Initial auto discover failed: {type(exc).__name__}: {exc}")
        self.start_probe_background(mode="full")

        now_mono = time.monotonic()
        last_discover_mono = now_mono
        last_full_mono = now_mono
        last_fast_mono = now_mono
        prev_intervals = (self.interval, self.fast_interval, self.discover_interval)

        while True:
            now_mono = time.monotonic()
            now_bj = datetime.now(BEIJING_TZ)
            full_iv = self.interval
            fast_iv = self.fast_interval
            disc_iv = self.discover_interval

            next_full_mono = last_full_mono + full_iv
            next_disc_mono = last_discover_mono + disc_iv
            next_fast_mono = (last_fast_mono + fast_iv) if fast_iv > 0 else None
            weekly_wait = self.seconds_until_weekly_report(now_bj)
            next_weekly_mono = (now_mono + weekly_wait) if weekly_wait is not None else None

            due_candidates = [next_full_mono, next_disc_mono]
            if next_fast_mono is not None:
                due_candidates.append(next_fast_mono)
            if next_weekly_mono is not None:
                due_candidates.append(next_weekly_mono)
            next_due = min(due_candidates)

            self.next_full_at = now_bj + timedelta(seconds=max(0.0, next_full_mono - now_mono))
            self.next_discover_at = now_bj + timedelta(seconds=max(0.0, next_disc_mono - now_mono))
            self.next_fast_at = (
                now_bj + timedelta(seconds=max(0.0, next_fast_mono - now_mono))
                if next_fast_mono is not None else None
            )
            probe_next_mono = min(
                x for x in (next_full_mono, next_fast_mono) if x is not None
            )
            self.next_schedule_at = now_bj + timedelta(seconds=max(0.0, probe_next_mono - now_mono))

            wait_sec = next_due - now_mono
            if wait_sec > 0:
                self.schedule_event.clear()
                try:
                    await asyncio.wait_for(self.schedule_event.wait(), timeout=wait_sec)
                    curr_intervals = (self.interval, self.fast_interval, self.discover_interval)
                    if prev_intervals[1] == 0 and curr_intervals[1] > 0:
                        last_fast_mono = time.monotonic()
                    prev_intervals = curr_intervals
                    log(
                        "INFO",
                        f"Schedule woken by settings update "
                        f"(fast={self.fast_interval}s, "
                        f"full={self.interval}s, "
                        f"discover={self.discover_interval}s)",
                    )
                    continue
                except TimeoutError:
                    pass

            now_mono = time.monotonic()
            try:
                await self.maybe_send_weekly_report(datetime.now(BEIJING_TZ))
            except Exception as exc:
                log("ERROR", f"Weekly report check failed: {type(exc).__name__}: {exc}")

            if now_mono >= last_discover_mono + self.discover_interval:
                last_discover_mono = now_mono
                try:
                    added_labels = await self.discover(manual=False)
                except Exception as exc:
                    added_labels = []
                    log("ERROR", f"Auto discover failed: {type(exc).__name__}: {exc}")
                if added_labels and now_mono < last_full_mono + self.interval:
                    if not self.start_probe_background(labels=added_labels, mode="full"):
                        log("INFO", f"New target(s) {added_labels} will be probed in next cycle")

            now_mono = time.monotonic()
            if now_mono >= last_full_mono + self.interval:
                if self.probe_task and not self.probe_task.done():
                    log("INFO", "Scheduled full probe waiting for active probe to finish")
                    try:
                        await asyncio.shield(self.probe_task)
                    except Exception:
                        pass
                    await asyncio.sleep(2)
                self.start_probe_background(mode="full")
                last_full_mono = time.monotonic()
                if self.fast_interval > 0:
                    last_fast_mono = last_full_mono
            elif self.fast_interval > 0 and now_mono >= last_fast_mono + self.fast_interval:
                last_fast_mono = now_mono
                if not self.start_probe_background(mode="fast"):
                    if self.probe_task and not self.probe_task.done():
                        log("INFO", "Fast probe skipped: another probe is already running")
