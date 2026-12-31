"""Probe orchestration, confirmation and notification bookkeeping."""

import asyncio
import copy
import ipaddress
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .config import BEIJING_TZ, DEGRADED_RECOVERY_CONFIRM_ROUNDS, RECHECK_DELAY_SECONDS, log
from .health import (
    best_ranked_item, evaluate_degradation, ip_sort_key, notified_ips,
    result_key, update_baseline_ema,
)
from .network import check_target, check_target_fast, recheck_online_ips
from .state import save_state, status_sort_key


@dataclass(frozen=True)
class ProbeEvent:
    label: str
    result: dict
    current: list
    previous: list | None
    recovered_seconds: float | None
    meta: dict


class ProbeService:
    @staticmethod
    def _probe_signature(target):
        if not isinstance(target, dict):
            return None
        return (target.get("cidr"), target.get("port"), bool(target.get("enabled", True)))

    def _target_probe_changed(self, label, target):
        current = self.state.get("targets", {}).get(label)
        return current is None or self._probe_signature(current) != self._probe_signature(target)

    def is_probe_busy(self):
        task = getattr(self, "probe_task", None)
        return bool(getattr(self, "_probe_starting", False) or (task and not task.done()))

    async def probe(
        self,
        labels,
        manual,
        *,
        mode="full",
        reply_chat_id=None,
        reply_to=None,
        progress_msg_id=None,
    ):
        started = time.monotonic()
        total = len(labels)
        kind_label = "manual" if manual else ("fast" if mode == "fast" else "scheduled full")
        log("INFO", f"Starting {kind_label} probe for {total} target(s): {', '.join(labels)}")
        events = []
        completed = []
        rates = (self.ema_alpha, self.ema_up_alpha)
        for idx, label in enumerate(labels, 1):
            live_target = self.state.get("targets", {}).get(label)
            if live_target is None:
                continue
            target = copy.deepcopy(live_target)
            previous = self.state["notified"].get(label)
            prior = self.state["results"].get(label)
            result = await self._probe_target(label, target, previous, prior, manual, mode, rates)
            if result is None:
                continue

            if self._target_probe_changed(label, target):
                log("INFO", f"Target {label} changed before recording, skipping result")
                continue
            event = self._record_result(label, target, result, previous, prior, manual)
            if event:
                events.append(event)
            try:
                save_state(self.state)
            except OSError as exc:
                log("ERROR", f"Save state failed after probing {label}: {type(exc).__name__}: {exc}")
            if manual and progress_msg_id and idx < total:
                completed.append((label, result["status"]))
                await self.bot.show_probe_progress(
                    reply_chat_id, progress_msg_id, labels, idx, completed, time.monotonic() - started
                )

        elapsed = time.monotonic() - started
        self.last_probe_at = int(time.time())
        self.schedule_widget_push(reason=f"probe:{kind_label}")
        current_events = [
            event for event in events if self.state["results"].get(event.label) == event.result
        ]
        if not current_events:
            if manual and progress_msg_id:
                await self.bot.show_empty_probe(reply_chat_id, progress_msg_id, elapsed, bool(events))
            log("INFO", f"Probe ({kind_label}) finished in {elapsed:.1f}s: no current events")
            return

        order = self.target_order_map()
        current_events.sort(key=lambda e: status_sort_key(e.result["status"], e.label, order))
        delivered = await self.bot.deliver_probe_events(
            current_events, manual, elapsed, reply_chat_id, progress_msg_id, reply_to
        )
        if not manual and delivered:
            for event in current_events:
                if self.state["results"].get(event.label) == event.result:
                    self.state["notified"][event.label] = event.current
            try:
                save_state(self.state)
            except OSError as exc:
                log("ERROR", f"Save state failed after notification delivery: {type(exc).__name__}: {exc}")
        log("INFO", f"Probe ({kind_label}) round completed in {elapsed:.1f}s")

    async def _probe_target(self, label, target, previous, prev_result, manual, mode, rates):
        was_degraded = bool(
            (previous and previous[0] == "degraded")
            or (manual and prev_result and prev_result.get("status") == "degraded")
        )
        was_active = bool(
            (previous and previous[0] in {"online", "degraded"})
            or (prev_result and prev_result.get("status") in {"online", "degraded"})
        )
        try:
            if not manual and mode == "fast":
                known_ips = self.known_ips_for_target(label, target)
                if not known_ips:
                    log("INFO", f"Fast probe {label}: no known IPs yet, skipping until full scan")
                    return None
                result = await check_target_fast(target, known_ips, self.source)
                if was_active and result["status"] in {"offline", "unstable"}:
                    log(
                        "INFO",
                        f"Fast probe {label}: all {len(known_ips)} known IP(s) failed, escalating to full /24 scan",
                    )
                    result = await check_target(target, self.source)
            else:
                result = await check_target(target, self.source)
        except OSError as exc:
            result = {
                "status": "error", "error": exc.strerror or f"errno {exc.errno}",
                "cidr": target["cidr"], "port": target["port"],
                "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        if self._target_probe_changed(label, target):
            log("INFO", f"Target {label} changed during probe, skipping result")
            return None

        if result["status"] != "online":
            if not manual:
                self.state.setdefault("recovery_streak", {}).pop(label, None)
            if result["status"] == "error":
                log("WARN", f"Probe {label}: error ({result['error']})")
            else:
                log("INFO", f"Probe {label}: {result['status']}")
            return result

        baseline_ms = self.state.get("baselines", {}).get(label)
        is_degraded, reason = evaluate_degradation(
            result["ranked"], baseline_ms, self.latency_profile, self.loss_alert,
            was_degraded=was_degraded,
        )
        was_down = bool(previous and previous[0] in {"offline", "unstable", "error"})
        if not manual:
            if was_down or (is_degraded and not was_degraded):
                is_degraded, reason = await self._confirm_transition(
                    label, target, result, previous, baseline_ms, was_down, is_degraded, reason
                )
            elif previous and previous[0] in {"online", "degraded"}:
                is_degraded, reason = await self._confirm_members(
                    label, target, result, previous, baseline_ms, was_degraded, is_degraded, reason
                )
            if self._target_probe_changed(label, target):
                log("INFO", f"Target {label} changed during recheck, skipping result")
                return None

        recheck_error = result.pop("_recheck_error", False)
        if not manual:
            streaks = self.state.setdefault("recovery_streak", {})
            if result["status"] != "online" or is_degraded:
                streaks.pop(label, None)
            elif (
                was_degraded
                and DEGRADED_RECOVERY_CONFIRM_ROUNDS > 1
                and (self.latency_profile != "off" or self.loss_alert)
            ):
                streak = int(streaks.get(label, 0) or 0) + 1
                if streak < DEGRADED_RECOVERY_CONFIRM_ROUNDS:
                    streaks[label] = streak
                    is_degraded = True
                    reason = f"波动缓解待确认（{streak}/{DEGRADED_RECOVERY_CONFIRM_ROUNDS}）"
                    top = result["ranked"][0]
                    log(
                        "INFO",
                        f"Probe {label}: degradation recovery pending "
                        f"({streak}/{DEGRADED_RECOVERY_CONFIRM_ROUNDS}) "
                        f"best={top['ip']} {top['ms']:.2f}ms",
                    )
                else:
                    streaks.pop(label, None)
            else:
                streaks.pop(label, None)
        if result["status"] == "online":
            # Reacquire after await: a concurrent edit can replace the entire state.
            baselines = self.state.setdefault("baselines", {})
            alpha, up_alpha = rates
            live_history = self.state["targets"][label].get("history", [])
            history = sorted(
                {int(ipaddress.IPv4Address(item["ip"])) % 256 for item in result["ranked"]}
                | set(live_history)
            )
            self.state["targets"][label]["history"] = history
            top = result["ranked"][0]
            if is_degraded:
                result["status"] = "degraded"
                result["degraded_reason"] = reason
                if baseline_ms is not None:
                    result["baseline_ms"] = baseline_ms
                log("WARN", f"Probe {label}: degraded ({reason}) best={top['ip']} {top['ms']:.2f}ms")
            else:
                if not recheck_error and (not manual or baseline_ms is None):
                    baselines[label] = update_baseline_ema(
                        baseline_ms, top["ms"], alpha=alpha, up_alpha=up_alpha
                    )
                log(
                    "INFO",
                    f"Probe {label}: online ({len(result['ranked'])} IPs) "
                    f"best={top['ip']} {top['ms']:.2f}ms (baseline={baselines.get(label)})",
                )
        else:
            log("INFO", f"Probe {label}: {result['status']}")
        return result

    async def _confirm_transition(
        self, label, target, result, previous, baseline_ms, need_recovery_recheck, is_degraded, reason
    ):
        if need_recovery_recheck:
            log(
                "INFO",
                f"Probe {label}: suspected recovery from {previous[0]}; rechecking in {RECHECK_DELAY_SECONDS}s",
            )
        else:
            log("INFO", f"Probe {label}: suspected degradation ({reason}); rechecking in {RECHECK_DELAY_SECONDS}s")
        await asyncio.sleep(RECHECK_DELAY_SECONDS)
        if self._target_probe_changed(label, target):
            log("INFO", f"Target {label} changed during recheck, skipping result")
            return False, ""
        recheck_candidates = list(result["ranked"])
        if not need_recovery_recheck and previous and previous[0] == "online":
            curr_ips = {item["ip"] for item in recheck_candidates if item.get("ip")}
            removed_ips = [ip for ip in notified_ips(previous) if ip not in curr_ips]
            if removed_ips:
                recheck_candidates.extend({"ip": ip} for ip in removed_ips)
        try:
            re_ranked, re_status = await recheck_online_ips(target, recheck_candidates, self.source)
        except OSError as exc:
            result["_recheck_error"] = True
            if need_recovery_recheck:
                prev_status = previous[0] if previous else "offline"
                result["status"] = prev_status
                result["ranked"] = []
                if prev_status == "error":
                    result["error"] = exc.strerror or f"errno {exc.errno}"
                log(
                    "WARN",
                    f"Probe {label} recovery recheck OSError ({exc}), reverting to {prev_status}",
                )
                return False, ""
            if previous and previous[0] == "online":
                log(
                    "WARN",
                    f"Probe {label} degradation recheck OSError ({exc}), suppressing unconfirmed degradation",
                )
                return False, ""
            log("WARN", f"Probe {label} recheck OSError ({exc}), keeping initial sample")
        else:
            re_ranked = sorted(re_ranked, key=lambda e: (e["ms"], ip_sort_key(e["ip"])))
            result["ranked"] = re_ranked
            result["status"] = re_status
            result["time"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if re_status == "online":
                is_degraded, reason = evaluate_degradation(
                    re_ranked,
                    baseline_ms,
                    self.latency_profile,
                    self.loss_alert,
                    was_degraded=False,
                )
                if need_recovery_recheck:
                    log(
                        "INFO",
                        f"Probe {label}: recovery confirmed ({len(re_ranked)} IP(s), best={re_ranked[0]['ms']:.2f}ms"
                        + (f", degraded={reason})" if is_degraded else ")"),
                    )
                elif not is_degraded:
                    log(
                        "INFO",
                        f"Probe {label}: recheck recovered ({re_ranked[0]['ms']:.2f}ms), suppressing transient spike",
                    )
            else:
                is_degraded, reason = False, ""
                if need_recovery_recheck:
                    log(
                        "INFO",
                        f"Probe {label}: recovery recheck fell back to {re_status}, suppressing false recovery",
                    )
                else:
                    log("INFO", f"Probe {label}: recheck transitioned to {re_status}")
        return is_degraded, reason

    async def _confirm_members(
        self, label, target, result, previous, baseline_ms, was_degraded, is_degraded, reason
    ):
        prev_ip_set = set(notified_ips(previous))
        curr_ip_map = {item["ip"]: item for item in result["ranked"]}
        raw_added = sorted(set(curr_ip_map) - prev_ip_set, key=ip_sort_key)
        raw_removed = sorted(prev_ip_set - set(curr_ip_map), key=ip_sort_key)
        if raw_added or raw_removed:
            delta_ips = sorted(set(raw_added) | set(raw_removed), key=ip_sort_key)
            log(
                "INFO",
                f"Probe {label}: member IP delta (+{len(raw_added)}/-{len(raw_removed)}); "
                f"rechecking {len(delta_ips)} IP(s) in {RECHECK_DELAY_SECONDS}s",
            )
            await asyncio.sleep(RECHECK_DELAY_SECONDS)
            if self._target_probe_changed(label, target):
                log("INFO", f"Target {label} changed during member recheck, skipping result")
                return False, ""
            try:
                re_delta_ranked, _ = await recheck_online_ips(
                    target, [{"ip": ip} for ip in delta_ips], self.source
                )
            except OSError as exc:
                log("WARN", f"Probe {label} member recheck OSError ({exc}), keeping initial sample")
            else:
                re_delta_map = {item["ip"]: item for item in re_delta_ranked}
                for ip in raw_added:
                    if ip in re_delta_map:
                        curr_ip_map[ip] = re_delta_map[ip]
                    else:
                        curr_ip_map.pop(ip, None)
                for ip in raw_removed:
                    if ip in re_delta_map:
                        curr_ip_map[ip] = re_delta_map[ip]
                merged_ranked = sorted(
                    curr_ip_map.values(),
                    key=lambda e: (e["ms"], ip_sort_key(e["ip"])),
                )
                result["ranked"] = merged_ranked
                result["time"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                if merged_ranked:
                    is_degraded, reason = evaluate_degradation(
                        merged_ranked,
                        baseline_ms,
                        self.latency_profile,
                        self.loss_alert,
                        was_degraded=was_degraded,
                    )
                else:
                    result["status"] = "unstable"
                    is_degraded, reason = False, ""
        return is_degraded, reason

    def _update_incident(self, label, result):
        incidents = self.state.setdefault("incident_since", {})
        if result["status"] == "online":
            since = incidents.pop(label, None)
            if since:
                try:
                    duration = datetime.fromisoformat(result["time"]) - datetime.fromisoformat(since)
                    return max(0.0, duration.total_seconds())
                except ValueError:
                    pass
        elif result["status"] in {"degraded", "unstable", "offline", "error"}:
            incidents.setdefault(label, result["time"])
        return None

    def _record_result(self, label, target, result, previous, prev_result, manual):
        recovered = None if manual else self._update_incident(label, result)
        prev_history_hosts = set(target.get("history", []))
        self.state["results"][label] = result
        current = list(result_key(result))
        prev_ip_set = set(notified_ips(previous))
        curr_ip_set = set(notified_ips(current))
        added_ips = sorted(curr_ip_set - prev_ip_set, key=ip_sort_key)
        removed_ips = sorted(prev_ip_set - curr_ip_set, key=ip_sort_key)
        truly_new_ips = [
            ip for ip in added_ips if (int(ipaddress.IPv4Address(ip)) % 256) not in prev_history_hosts
        ]
        pinned_ip = self.state.get("pinned_ips", {}).get(label)
        pinned_lost = bool(pinned_ip and pinned_ip in prev_ip_set and pinned_ip not in curr_ip_set)
        best_item = best_ranked_item(result.get("ranked") or [])
        best_ip = best_item["ip"] if best_item else None
        member_changed = bool(
            previous
            and previous[0] in {"online", "degraded"}
            and current[0] in {"online", "degraded"}
            and (added_ips or removed_ips)
        )
        event_meta = {
            "added_ips": added_ips,
            "removed_ips": removed_ips,
            "truly_new_ips": truly_new_ips,
            "pinned_ip": pinned_ip,
            "pinned_lost": pinned_lost,
            "best_ip": best_ip,
        }
        if not manual:
            self.record_daily_stats(
                label, result, previous, current, prev_result, ip_changed=member_changed
            )
        if hasattr(self, "today_summary"):
            try:
                ref_bj = datetime.fromisoformat(result["time"]).astimezone(BEIJING_TZ)
            except (KeyError, ValueError, TypeError):
                ref_bj = None
            event_meta["today_summary"] = self.today_summary(label, ref_bj=ref_bj)
        self.record_hourly_ring(label, result, allow_existing=(not manual))
        if not manual and self._silent_change(label, previous, current, event_meta):
            self.state["notified"][label] = current
            return None
        if manual or current != previous:
            return ProbeEvent(label, result, current, previous, recovered, event_meta)
        return None

    def _silent_change(self, label, previous, current, meta):
        if not previous:
            return False
        if current[0] == previous[0] and current[0] in {"online", "degraded"}:
            added_ips, removed_ips = meta["added_ips"], meta["removed_ips"]
            if not added_ips and not removed_ips:
                return True
            if not meta["pinned_lost"]:
                mode_cfg = self.ip_change_mode
                if mode_cfg == "off" or (mode_cfg == "offline_only" and not removed_ips):
                    log(
                        "INFO",
                        f"Silent member IP delta for {label} (mode={mode_cfg}): "
                        f"+{len(added_ips)}/-{len(removed_ips)}",
                    )
                    return True
        elif current[0] in {"offline", "unstable"} and previous[0] in {"offline", "unstable"}:
            if current[0] != previous[0]:
                log(
                    "INFO",
                    f"Silent down-state transition for {label}: {previous[0]} -> {current[0]}",
                )
            return True
        return False

    def start_probe_background(self, label=None, *, mode="full", labels=None):
        if self.is_probe_busy():
            return False
        if labels is not None:
            target_labels = list(labels)
        elif label:
            target_labels = [label]
        else:
            target_labels = [
                name for name, target in self.state["targets"].items()
                if target.get("enabled", True)
            ]
        if not target_labels:
            return False
        self.probe_task = asyncio.create_task(self.probe(target_labels, manual=False, mode=mode))
        self.probe_task.add_done_callback(self.task_finished)
        return True

    @staticmethod
    def task_finished(task):
        if not task.cancelled() and task.exception():
            exc = task.exception()
            log("ERROR", f"Background task failed: {type(exc).__name__}: {exc}")
