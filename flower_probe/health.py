import ipaddress

from .config import (
    BASELINE_EMA_ALPHA,
    BASELINE_EMA_UP_ALPHA,
    BASELINE_FREEZE_DELTA_MS,
    BASELINE_FREEZE_RATIO,
    DEFAULT_LATENCY_PROFILE,
    LATENCY_PRESETS,
)


def evaluate_degradation(ranked, baseline_ms, profile_name, loss_alert, was_degraded=False):
    if not ranked:
        return False, ""
    top_ms = ranked[0]["ms"]
    preset = LATENCY_PRESETS.get(profile_name, LATENCY_PRESETS[DEFAULT_LATENCY_PROFILE])
    reasons = []
    if profile_name != "off":
        if was_degraded:
            recovered = top_ms < preset["abs_ms"] and (
                baseline_ms is None
                or (
                    top_ms <= baseline_ms * preset["recover_ratio"]
                    and (top_ms - baseline_ms) <= preset["recover_delta_ms"]
                )
            )
            latency_bad = not recovered
        else:
            latency_bad = top_ms >= preset["abs_ms"] or (
                baseline_ms is not None
                and top_ms >= baseline_ms * preset["ratio"]
                and (top_ms - baseline_ms) >= preset["delta_ms"]
            )
        if latency_bad:
            if baseline_ms is not None and baseline_ms > 0:
                ratio_val = top_ms / baseline_ms
                delta_val = top_ms - baseline_ms
                detail_tag = (
                    f"{ratio_val:.1f}× / +{delta_val:.0f} ms"
                    if delta_val > 0
                    else f"{ratio_val:.1f}×"
                )
                reasons.append(f"延迟升高（基线 {baseline_ms:.2f} ms → {top_ms:.2f} ms，{detail_tag}）")
            else:
                reasons.append(f"延迟偏高（{top_ms:.2f} ms ≥ {preset['abs_ms']:.0f} ms）")
    if loss_alert and all(item.get("successes", 0) < 3 for item in ranked):
        reasons.append("全段丢包（全部在线 IP 仅 2/3 连通）")
    return bool(reasons), "；".join(reasons)


def update_baseline_ema(
    old_baseline,
    current_ms,
    alpha=BASELINE_EMA_ALPHA,
    up_alpha=BASELINE_EMA_UP_ALPHA,
):
    cur = float(current_ms)
    if old_baseline is None or old_baseline <= 0:
        return round(cur, 2)
    old = float(old_baseline)
    if cur <= old:
        return round(old * (1.0 - alpha) + cur * alpha, 2)
    if cur > old * BASELINE_FREEZE_RATIO and (cur - old) > BASELINE_FREEZE_DELTA_MS:
        return round(old, 2)
    return round(old * (1.0 - up_alpha) + cur * up_alpha, 2)


def ip_sort_key(ip_str):
    try:
        return int(ipaddress.IPv4Address(ip_str))
    except ValueError:
        return 0


def best_ranked_item(ranked):
    if not ranked:
        return None
    return min(ranked, key=lambda item: (item["ms"], ip_sort_key(item["ip"])))


def notified_ips(entry):
    if not entry or len(entry) < 2 or not entry[1]:
        return []
    raw = entry[1]
    if isinstance(raw, list):
        return sorted({str(ip) for ip in raw if ip}, key=ip_sort_key)
    if isinstance(raw, str):
        return [raw]
    return []


def result_key(result):
    if not result:
        return None
    ranked = result.get("ranked") or []
    ips = sorted({item["ip"] for item in ranked if item.get("ip")}, key=ip_sort_key)
    return result["status"], ips
