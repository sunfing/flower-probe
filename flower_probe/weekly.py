from dataclasses import dataclass


@dataclass
class WeeklyStats:
    active_rows: list
    long_offline_rows: list
    availability: float | None
    degraded_events: int
    outage_events: int
    ip_changes: int
    total_checks: int


def _aggregate_days(daily, targets, day_keys):
    agg = {}
    total_checks = 0
    for day_key in day_keys:
        day_map = daily.get(day_key)
        if not isinstance(day_map, dict):
            continue
        for label, item in day_map.items():
            if label not in targets or not isinstance(item, dict):
                continue
            checks = int(item.get("checks", 0))
            if checks <= 0:
                continue
            total_checks += checks
            acc = agg.setdefault(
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
            acc["checks"] += checks
            acc["online"] += int(item.get("online", 0))
            acc["degraded"] += int(item.get("degraded", 0))
            acc["unstable"] += int(item.get("unstable", 0))
            acc["offline"] += int(item.get("offline", 0))
            acc["latency_sum"] += float(item.get("latency_sum", 0.0))
            acc["latency_count"] += int(item.get("latency_count", 0))
            if item.get("min_ms") is not None:
                val = float(item["min_ms"])
                acc["min_ms"] = val if acc["min_ms"] is None else min(acc["min_ms"], val)
            if item.get("max_ms") is not None:
                val = float(item["max_ms"])
                acc["max_ms"] = val if acc["max_ms"] is None else max(acc["max_ms"], val)
            acc["outage_count"] += int(item.get("outage_count", 0))
            acc["degraded_count"] += int(item.get("degraded_count", 0))
            acc["ip_changes"] += int(item.get("ip_changes", 0))
            acc["downtime_sec"] += int(item.get("downtime_sec", 0))
            acc["degraded_sec"] += int(item.get("degraded_sec", 0))
    return agg, total_checks


def weekly_stats(state, day_keys):
    targets = state.get("targets", {})
    results = state.get("results", {})
    agg, total_checks = _aggregate_days(state.get("daily_stats", {}), targets, day_keys)

    active_rows = []
    long_offline_rows = []
    sum_active_checks = 0
    sum_active_avail = 0
    sum_degraded_events = 0
    sum_outage_events = 0
    sum_ip_change_events = 0

    for label, target in targets.items():
        acc = agg.get(label)
        if not acc:
            continue
        checks = acc["checks"]
        avail_checks = acc["online"] + acc["degraded"]
        cur_status = (results.get(label) or {}).get("status", "")
        if avail_checks == 0 and cur_status in {"offline", "error", ""}:
            long_offline_rows.append((label, target, acc))
            continue
        avail_pct = avail_checks / checks * 100.0
        avg_ms = (
            acc["latency_sum"] / acc["latency_count"]
            if acc["latency_count"] > 0 else None
        )
        sum_active_checks += checks
        sum_active_avail += avail_checks
        sum_degraded_events += acc["degraded_count"]
        sum_outage_events += acc["outage_count"]
        sum_ip_change_events += acc["ip_changes"]
        active_rows.append((label, target, acc, avail_pct, avg_ms))

    active_rows.sort(
        key=lambda row: (
            -row[3],
            row[2]["degraded_sec"],
            row[4] if row[4] is not None else 999999.0,
            row[0],
        )
    )
    long_offline_rows.sort(key=lambda row: row[0])
    return WeeklyStats(
        active_rows, long_offline_rows,
        sum_active_avail / sum_active_checks * 100.0 if sum_active_checks else None,
        sum_degraded_events, sum_outage_events, sum_ip_change_events, total_checks,
    )
