from datetime import datetime, timedelta, timezone

from .config import (
    BEIJING_TZ,
    DAILY_STATS_RETENTION_DAYS,
    HOURLY_RING_HOURS,
    HOURLY_RING_RETENTION_HOURS,
    WIDGET_STATUS_SEVERITY,
)
from .health import best_ranked_item


def _parse_iso_dt(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BEIJING_TZ)
    return dt


def hourly_status_code(status):
    if status == "online":
        return "g"
    if status in {"degraded", "unstable"}:
        return "y"
    return "r"


class Statistics:
    def record_daily_stats(
        self, label, result, orig_previous, current, prev_result, *, ip_changed=False
    ):
        try:
            now_dt = _parse_iso_dt(result["time"])
        except (ValueError, KeyError, TypeError):
            now_dt = datetime.now(timezone.utc)
        now_bj = now_dt.astimezone(BEIJING_TZ)
        day_key = now_bj.strftime("%Y-%m-%d")
        if not self.state.get("stats_since"):
            self.state["stats_since"] = result.get("time") or now_dt.isoformat(timespec="seconds")
        daily = self.state.setdefault("daily_stats", {})
        day_map = daily.setdefault(day_key, {})
        bucket = day_map.setdefault(
            label,
            {
                "checks": 0,
                "online": 0,
                "degraded": 0,
                "unstable": 0,
                "offline": 0,
                "latency_sum": 0.0,
                "latency_count": 0,
                "min_ms": None,
                "max_ms": None,
                "outage_count": 0,
                "degraded_count": 0,
                "ip_changes": 0,
                "downtime_sec": 0,
                "degraded_sec": 0,
            },
        )
        bucket.setdefault("unstable", 0)
        bucket["checks"] += 1
        status = result.get("status", "offline")
        if status == "online":
            bucket["online"] += 1
        elif status == "degraded":
            bucket["degraded"] += 1
        elif status == "unstable":
            bucket["unstable"] = int(bucket.get("unstable", 0)) + 1
        else:
            bucket["offline"] += 1

        ranked = result.get("ranked") or []
        best = best_ranked_item(ranked)
        if status in {"online", "degraded"} and best is not None:
            ms = float(best["ms"])
            bucket["latency_sum"] = round(float(bucket.get("latency_sum", 0.0)) + ms, 2)
            bucket["latency_count"] = int(bucket.get("latency_count", 0)) + 1
            cur_min = bucket.get("min_ms")
            cur_max = bucket.get("max_ms")
            bucket["min_ms"] = round(ms if cur_min is None else min(float(cur_min), ms), 2)
            bucket["max_ms"] = round(ms if cur_max is None else max(float(cur_max), ms), 2)

        last_map = daily.get("_last")
        if not isinstance(last_map, dict):
            last_map = {}
            daily["_last"] = last_map
        last_scheduled = last_map.get(label) if isinstance(last_map.get(label), dict) else None

        prev_st = last_scheduled.get("status") if last_scheduled else None
        if not prev_st and isinstance(prev_result, dict):
            prev_st = prev_result.get("status")
        curr_st = current[0] if current else status
        if prev_st:
            if prev_st in {"online", "degraded", "unstable"} and curr_st in {"offline", "error"}:
                bucket["outage_count"] += 1
            elif prev_st == "online" and curr_st in {"degraded", "unstable"}:
                bucket["degraded_count"] += 1
        if ip_changed:
            bucket["ip_changes"] = int(bucket.get("ip_changes", 0)) + 1

        dt_sec = 0
        prev_time_str = last_scheduled.get("time") if last_scheduled else None
        if not prev_time_str and isinstance(prev_result, dict):
            prev_time_str = prev_result.get("time")
        if prev_time_str:
            try:
                prev_dt = _parse_iso_dt(prev_time_str)
                raw_dt = (now_dt - prev_dt).total_seconds()
                cap_sec = max(self.interval, 3600)
                if 0 < raw_dt <= cap_sec:
                    dt_sec = int(round(raw_dt))
            except (ValueError, TypeError):
                dt_sec = 0
        if dt_sec > 0 and prev_st:
            if prev_st in {"offline", "error"}:
                bucket["downtime_sec"] += dt_sec
            elif prev_st in {"degraded", "unstable"}:
                bucket["degraded_sec"] += dt_sec

        last_map[label] = {
            "status": curr_st,
            "time": result.get("time") or now_dt.isoformat(timespec="seconds"),
        }

        self.prune_daily_stats(now_bj)

    def today_summary(self, label, ref_bj=None):
        now_bj = ref_bj or datetime.now(BEIJING_TZ)
        day_key = now_bj.strftime("%Y-%m-%d")
        daily = self.state.get("daily_stats")
        if not isinstance(daily, dict):
            return None
        day_map = daily.get(day_key)
        if not isinstance(day_map, dict):
            return None
        bucket = day_map.get(label)
        if not isinstance(bucket, dict):
            return None
        summary = {
            "degraded_count": int(bucket.get("degraded_count", 0) or 0),
            "degraded_sec": int(bucket.get("degraded_sec", 0) or 0),
            "outage_count": int(bucket.get("outage_count", 0) or 0),
            "downtime_sec": int(bucket.get("downtime_sec", 0) or 0),
        }
        if not any(summary.values()):
            return None
        return summary

    def prune_daily_stats(self, ref_bj=None):
        daily = self.state.get("daily_stats")
        if not isinstance(daily, dict):
            return
        now_bj = ref_bj or datetime.now(BEIJING_TZ)
        cutoff = (now_bj.date() - timedelta(days=DAILY_STATS_RETENTION_DAYS)).strftime("%Y-%m-%d")
        for day_key in list(daily.keys()):
            if day_key.startswith("_"):
                continue
            if day_key < cutoff:
                daily.pop(day_key, None)

    def _infer_last_probe_at(self):
        latest = 0
        for res in self.state.get("results", {}).values():
            if not isinstance(res, dict):
                continue
            ts_str = res.get("time")
            if not ts_str:
                continue
            try:
                ts = int(_parse_iso_dt(ts_str).timestamp())
            except (ValueError, TypeError):
                continue
            if ts > latest:
                latest = ts
        return latest

    def record_hourly_ring(self, label, result, *, allow_existing=True):
        try:
            now_dt = _parse_iso_dt(result["time"])
        except (ValueError, KeyError, TypeError):
            now_dt = datetime.now(timezone.utc)
        now_bj = now_dt.astimezone(BEIJING_TZ)
        hour_key = now_bj.strftime("%Y-%m-%dT%H")
        ring_all = self.state.setdefault("hourly_ring", {})
        ring = ring_all.setdefault(label, {})
        code_char = hourly_status_code(result.get("status", "offline"))
        existing = ring.get(hour_key)
        if existing is None:
            ring[hour_key] = code_char
        elif allow_existing:
            if WIDGET_STATUS_SEVERITY.get(code_char, 0) > WIDGET_STATUS_SEVERITY.get(existing, 0):
                ring[hour_key] = code_char
        self.prune_hourly_ring(now_bj)

    def prune_hourly_ring(self, ref_bj=None):
        ring_all = self.state.get("hourly_ring")
        if not isinstance(ring_all, dict):
            return
        now_bj = (ref_bj or datetime.now(BEIJING_TZ)).astimezone(BEIJING_TZ)
        cutoff_key = (
            now_bj - timedelta(hours=HOURLY_RING_RETENTION_HOURS - 1)
        ).strftime("%Y-%m-%dT%H")
        for lbl in list(ring_all.keys()):
            ring = ring_all.get(lbl)
            if not isinstance(ring, dict):
                ring_all.pop(lbl, None)
                continue
            for hkey in list(ring.keys()):
                if hkey < cutoff_key:
                    ring.pop(hkey, None)
            if not ring:
                ring_all.pop(lbl, None)

    def build_hourly_ring_str(self, label, ref_bj=None):
        now_bj = (ref_bj or datetime.now(BEIJING_TZ)).astimezone(BEIJING_TZ)
        hour_start = now_bj.replace(minute=0, second=0, microsecond=0)
        ring = self.state.get("hourly_ring", {}).get(label)
        if not isinstance(ring, dict):
            ring = {}
        chars = []
        for offset in range(HOURLY_RING_HOURS - 1, -1, -1):
            key = (hour_start - timedelta(hours=offset)).strftime("%Y-%m-%dT%H")
            val = ring.get(key, "-")
            chars.append(val if val in WIDGET_STATUS_SEVERITY else "-")
        return "".join(chars)

    def weekly_period_days(self, mode="rolling", ref_time=None):
        now_bj = (ref_time or datetime.now(BEIJING_TZ)).astimezone(BEIJING_TZ)
        if mode == "scheduled":
            end_date = now_bj.date() - timedelta(days=1)
        else:
            end_date = now_bj.date()
        start_date = end_date - timedelta(days=6)
        days = [(start_date + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
        return start_date, end_date, days
