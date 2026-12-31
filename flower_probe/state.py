import copy
import ipaddress
import json
import os
import re

from .config import (
    BASELINE_EMA_ALPHA,
    BASELINE_EMA_ALPHA_FAST,
    BASELINE_EMA_UP_ALPHA,
    BASELINE_EMA_UP_ALPHA_FAST,
    DEFAULT_DISCOVER_INTERVAL_SECONDS,
    DEFAULT_FAST_INTERVAL_SECONDS,
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_IP_CHANGE_MODE,
    DEFAULT_LATENCY_PROFILE,
    DEFAULT_LOSS_ALERT,
    DEFAULT_TARGETS,
    DEFAULT_WEEKLY_REPORT,
    DOMAIN_RE,
    IP_CHANGE_MODES,
    LATENCY_PRESETS,
    MAX_INTERVAL_MINUTES,
    MIN_INTERVAL_MINUTES,
    STATE,
    default_domains,
    log,
    parse_candidate_ports,
)
from .health import ip_sort_key


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(state):
    temp = STATE.with_suffix(".tmp")
    try:
        with temp.open("w", encoding="utf-8") as file:
            json.dump(state, file, ensure_ascii=False, indent=2)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(STATE)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def validate_label(label):
    label = label.upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_-]{0,11}", label):
        raise ValueError("入口代号用 1–12 位英文字母、数字、下划线或连字符，首位须为字母。")
    return label


def validate_name(name):
    name = " ".join(name.split()).strip()
    if len(name) > 24:
        raise ValueError("名称最多 24 个字符。")
    return name


def validate_note(note):
    note = " ".join(note.split()).strip()
    if len(note) > 32:
        raise ValueError("备注最多 32 个字符。")
    return note


def parse_domain(raw):
    domain = raw.strip().rstrip(".").lower()
    if not DOMAIN_RE.fullmatch(domain):
        raise ValueError("请输入有效的域名，例如 entry.example.com。")
    return domain


def parse_target(label, cidr, port, name=""):
    label = validate_label(label)
    name = validate_name(name)
    try:
        if isinstance(port, bool):
            raise ValueError
        network = ipaddress.IPv4Network(cidr)
        port = int(port)
    except (ValueError, TypeError):
        raise ValueError("请输入有效的 IPv4 网段和 TCP 端口。") from None
    if network.prefixlen != 24 or not 1 <= port <= 65535:
        raise ValueError("网段须为 /24，端口须在 1–65535 之间。")
    target = {"cidr": str(network), "port": port, "history": [], "enabled": True}
    if name:
        target["name"] = name
    return label, target


def next_auto_label(existing_labels):
    index = 1
    while f"AUTO{index:02d}" in existing_labels:
        index += 1
    return f"AUTO{index:02d}"



STATUS_PRIORITY = {
    "online": 0, "degraded": 1, "unstable": 2,
    "pending": 3, "error": 4, "offline": 5,
}


def status_sort_key(status, label, order_map):
    return (STATUS_PRIORITY.get(status, 5), order_map.get(label, 10**6), label)


class StateStore:
    def save(self):
        save_state(self.state)

    def commit(self, proposed):
        save_state(proposed)
        self.state = proposed

    def load_state(self):
        defaults = load_json(DEFAULT_TARGETS) if DEFAULT_TARGETS.exists() else {}
        self.state = load_json(STATE) if STATE.exists() else {
            "targets": defaults, "results": {},
            "notified": {}, "offset": 0,
        }
        self.ensure_state_defaults(defaults)
        settings = self.state["settings"]
        saved = settings.get("candidate_ports")
        if "candidate_ports" in settings:
            ports = parse_candidate_ports(saved)
        else:
            ports = parse_candidate_ports(os.getenv("PROBE_CANDIDATE_PORTS", "").strip() or "443")
        if ports != saved:
            settings["candidate_ports"] = ports
            self.save()

    @property
    def candidate_ports(self) -> list[int]:
        return self.state["settings"]["candidate_ports"].copy()

    @property
    def interval(self):
        return int(self.state["settings"]["interval_seconds"])

    @property
    def fast_interval(self):
        return int(self.state["settings"]["fast_interval_seconds"])

    @property
    def discover_interval(self):
        return int(self.state["settings"]["discover_interval_seconds"])

    @property
    def latency_profile(self):
        return self.state["settings"]["latency_profile"]

    @property
    def loss_alert(self):
        return bool(self.state["settings"]["loss_alert"])

    @property
    def weekly_report(self):
        return bool(self.state["settings"].get("weekly_report", DEFAULT_WEEKLY_REPORT))

    @property
    def ip_change_mode(self):
        val = self.state["settings"].get("ip_change_mode", DEFAULT_IP_CHANGE_MODE)
        return val if val in IP_CHANGE_MODES else DEFAULT_IP_CHANGE_MODE

    @property
    def ema_alpha(self):
        return BASELINE_EMA_ALPHA_FAST if 0 < self.fast_interval <= 600 else BASELINE_EMA_ALPHA

    @property
    def ema_up_alpha(self):
        return BASELINE_EMA_UP_ALPHA_FAST if 0 < self.fast_interval <= 600 else BASELINE_EMA_UP_ALPHA

    def ensure_state_defaults(self, defaults=None):
        self.state.setdefault("authorized_users", [])
        self.state.setdefault("authorized_groups", [])
        self.state.setdefault("access_notes", {})
        self.state.setdefault("known_users", {})
        if "domains" not in self.state:
            self.state["domains"] = default_domains(os.getenv("PROBE_DEFAULT_DOMAINS", ""))
        self.state.setdefault("ignored_cidrs", [])
        self.state.setdefault("baselines", {})
        self.state.setdefault("incident_since", {})
        self.state.setdefault("recovery_streak", {})
        self.state.setdefault("pinned_ips", {})
        self.state.setdefault("daily_stats", {})
        self.state.setdefault("hourly_ring", {})
        self.state.setdefault("stats_since", "")
        self.state.setdefault("last_weekly_report", "")
        settings = self.state.setdefault("settings", {})
        if type(settings.get("interval_seconds")) is not int or settings["interval_seconds"] < 60:
            settings["interval_seconds"] = self.default_interval
        fast_val = settings.get("fast_interval_seconds")
        if type(fast_val) is not int or (fast_val != 0 and fast_val < 60):
            settings["fast_interval_seconds"] = self.default_fast_interval
        disc_val = settings.get("discover_interval_seconds")
        if type(disc_val) is not int or disc_val < 300:
            settings["discover_interval_seconds"] = self.default_discover_interval
        if settings.get("latency_profile") not in LATENCY_PRESETS:
            settings["latency_profile"] = self.default_latency_profile
        if "loss_alert" not in settings:
            settings["loss_alert"] = self.default_loss_alert
        else:
            settings["loss_alert"] = bool(settings["loss_alert"])
        if "weekly_report" not in settings:
            settings["weekly_report"] = self.default_weekly_report
        else:
            settings["weekly_report"] = bool(settings["weekly_report"])
        if settings.get("ip_change_mode") not in IP_CHANGE_MODES:
            settings["ip_change_mode"] = self.default_ip_change_mode
        # Seamless migration from v1.4.x notified format [status, top_ip] to v1.5.0 [status, [ips...]]
        notified = self.state.setdefault("notified", {})
        results = self.state.get("results", {})
        for lbl, entry in list(notified.items()):
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            if isinstance(entry[1], list):
                continue
            st = entry[0]
            res = results.get(lbl)
            if st in {"online", "degraded"} and isinstance(res, dict) and res.get("ranked"):
                migrated_ips = sorted(
                    {item["ip"] for item in res["ranked"] if item.get("ip")},
                    key=ip_sort_key,
                )
                notified[lbl] = [st, migrated_ips]
            elif isinstance(entry[1], str) and entry[1]:
                notified[lbl] = [st, [entry[1]]]
            else:
                notified[lbl] = [st, []]
        if defaults:
            for label, target in self.state.get("targets", {}).items():
                if "name" not in target and label in defaults and defaults[label].get("name"):
                    target["name"] = defaults[label]["name"]

    MAX_FAST_HISTORY_IPS = 16

    def known_ips_for_target(self, label, target):
        ips = []
        seen = set()
        pinned = self.state.get("pinned_ips", {}).get(label)
        if pinned:
            seen.add(pinned)
            ips.append(pinned)
        prev_res = self.state.get("results", {}).get(label)
        if isinstance(prev_res, dict):
            for item in prev_res.get("ranked", []):
                ip = item.get("ip")
                if ip and ip not in seen:
                    seen.add(ip)
                    ips.append(ip)
        if ips:
            return ips
        try:
            network = ipaddress.IPv4Network(target["cidr"])
        except (ValueError, KeyError, TypeError):
            return ips
        valid_hosts = []
        seen_hosts = set()
        for host in target.get("history", []):
            if type(host) is int and 0 <= host <= 255 and host not in seen_hosts:
                seen_hosts.add(host)
                valid_hosts.append(host)
        for host in valid_hosts[-self.MAX_FAST_HISTORY_IPS:]:
            ip = str(network.network_address + host)
            if ip not in seen:
                seen.add(ip)
                ips.append(ip)
        return ips

    def update_settings(
        self,
        *,
        interval_seconds=None,
        fast_interval_seconds=None,
        discover_interval_seconds=None,
        latency_profile=None,
        loss_alert=None,
        weekly_report=None,
        ip_change_mode=None,
        reset=False,
    ):
        proposed = copy.deepcopy(self.state)
        settings = proposed.setdefault("settings", {})
        schedule_changed = False
        if reset:
            old_tuple = (
                settings.get("interval_seconds"),
                settings.get("fast_interval_seconds"),
                settings.get("discover_interval_seconds"),
                settings.get("weekly_report"),
            )
            settings["interval_seconds"] = DEFAULT_INTERVAL_SECONDS
            settings["fast_interval_seconds"] = DEFAULT_FAST_INTERVAL_SECONDS
            settings["discover_interval_seconds"] = DEFAULT_DISCOVER_INTERVAL_SECONDS
            settings["latency_profile"] = DEFAULT_LATENCY_PROFILE
            settings["loss_alert"] = DEFAULT_LOSS_ALERT
            settings["weekly_report"] = DEFAULT_WEEKLY_REPORT
            settings["ip_change_mode"] = DEFAULT_IP_CHANGE_MODE
            schedule_changed = old_tuple != (
                DEFAULT_INTERVAL_SECONDS,
                DEFAULT_FAST_INTERVAL_SECONDS,
                DEFAULT_DISCOVER_INTERVAL_SECONDS,
                DEFAULT_WEEKLY_REPORT,
            )
        else:
            if interval_seconds is not None:
                if isinstance(interval_seconds, bool):
                    raise ValueError(
                        f"全段扫描间隔须在 {MIN_INTERVAL_MINUTES}–{MAX_INTERVAL_MINUTES} 分钟之间。"
                    )
                interval_seconds = int(interval_seconds)
                if not MIN_INTERVAL_MINUTES * 60 <= interval_seconds <= MAX_INTERVAL_MINUTES * 60:
                    raise ValueError(
                        f"全段扫描间隔须在 {MIN_INTERVAL_MINUTES}–{MAX_INTERVAL_MINUTES} 分钟之间。"
                    )
                if settings.get("interval_seconds") != interval_seconds:
                    settings["interval_seconds"] = interval_seconds
                    schedule_changed = True
            if fast_interval_seconds is not None:
                if isinstance(fast_interval_seconds, bool):
                    raise ValueError("快检间隔须为 0（关闭）或 1–60 分钟。")
                fast_interval_seconds = int(fast_interval_seconds)
                if fast_interval_seconds != 0 and not 60 <= fast_interval_seconds <= 3600:
                    raise ValueError("快检间隔须为 0（关闭）或 1–60 分钟。")
                if settings.get("fast_interval_seconds") != fast_interval_seconds:
                    settings["fast_interval_seconds"] = fast_interval_seconds
                    schedule_changed = True
            if discover_interval_seconds is not None:
                if isinstance(discover_interval_seconds, bool):
                    raise ValueError("域名发现间隔须在 5–1440 分钟之间。")
                discover_interval_seconds = int(discover_interval_seconds)
                if not 300 <= discover_interval_seconds <= 86400:
                    raise ValueError("域名发现间隔须在 5–1440 分钟之间。")
                if settings.get("discover_interval_seconds") != discover_interval_seconds:
                    settings["discover_interval_seconds"] = discover_interval_seconds
                    schedule_changed = True
            if latency_profile is not None:
                if latency_profile not in LATENCY_PRESETS:
                    raise ValueError("无效的延迟波动档位。")
                settings["latency_profile"] = latency_profile
            if loss_alert is not None:
                settings["loss_alert"] = bool(loss_alert)
            if weekly_report is not None:
                new_weekly = bool(weekly_report)
                if settings.get("weekly_report") != new_weekly:
                    settings["weekly_report"] = new_weekly
                    schedule_changed = True
            if ip_change_mode is not None:
                if ip_change_mode not in IP_CHANGE_MODES:
                    raise ValueError("无效的 IP 变动通知档位。")
                settings["ip_change_mode"] = ip_change_mode
        self.commit(proposed)
        if schedule_changed:
            self.schedule_event.set()
        log("INFO", f"Settings updated: {self.state['settings']}")

    def target_order_map(self):
        return {label: idx for idx, label in enumerate(self.state.get("targets", {}).keys())}

    def ordered_target_items(self):
        targets = self.state.get("targets", {})
        order_map = self.target_order_map()
        return sorted(
            targets.items(),
            key=lambda item: (0 if item[1].get("enabled", True) else 1, order_map.get(item[0], 10**6)),
        )

    def move_target_order(self, label, direction):
        targets = self.state.get("targets", {})
        if label not in targets or type(direction) is not int or direction not in (-1, 1):
            return False
        enabled_flag = bool(targets[label].get("enabled", True))
        group_labels = [
            lbl for lbl, tgt in targets.items() if bool(tgt.get("enabled", True)) == enabled_flag
        ]
        if label not in group_labels:
            return False
        pos = group_labels.index(label)
        swap_pos = pos + direction
        if not (0 <= swap_pos < len(group_labels)):
            return False
        other_label = group_labels[swap_pos]
        keys = list(targets.keys())
        i, j = keys.index(label), keys.index(other_label)
        keys[i], keys[j] = keys[j], keys[i]
        proposed = copy.deepcopy(self.state)
        proposed["targets"] = {k: proposed["targets"][k] for k in keys}
        self.commit(proposed)
        log("INFO", f"Reordered target {label} ({'up' if direction < 0 else 'down'}) swapped with {other_label}")
        self.schedule_widget_push(reason="target:reorder")
        return True

    def set_pinned_ip(self, label, host_num):
        target = self.state.get("targets", {}).get(label)
        if not target:
            return None
        try:
            if isinstance(host_num, bool):
                return None
            host = int(host_num)
            if not 0 <= host <= 255:
                return None
            network = ipaddress.IPv4Network(target["cidr"])
            ip = str(network.network_address + host)
        except (ValueError, TypeError):
            return None
        proposed = copy.deepcopy(self.state)
        proposed.setdefault("pinned_ips", {})[label] = ip
        self.commit(proposed)
        log("INFO", f"Pinned active IP for {label}: {ip}")
        return ip

    def clear_pinned_ip(self, label):
        if label not in self.state.get("pinned_ips", {}):
            return False
        proposed = copy.deepcopy(self.state)
        proposed.setdefault("pinned_ips", {}).pop(label, None)
        self.commit(proposed)
        log("INFO", f"Cleared pinned active IP for {label}")
        return True
