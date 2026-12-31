import ipaddress
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path


APP_VERSION = "1.7.2"
BEIJING_TZ = timezone(timedelta(hours=8))
STATE = Path("/data/state.json")
DEFAULT_TARGETS = Path(__file__).resolve().parent.parent / "targets.json"
CHECK_TIMEOUT = 2.5
DEFAULT_CONCURRENCY = 64
MAX_TARGETS = 48
MAX_DOMAINS = 64
MAX_KNOWN_USERS = 500
INPUT_TIMEOUT_SECONDS = 300
DEFAULT_INTERVAL_SECONDS = 1800
DEFAULT_FAST_INTERVAL_SECONDS = 300
DEFAULT_DISCOVER_INTERVAL_SECONDS = 3600
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 1440
MAX_INTERVAL_SECONDS = MAX_INTERVAL_MINUTES * 60
MAX_FAST_INTERVAL_SECONDS = 3600
MAX_DISCOVER_INTERVAL_SECONDS = MAX_INTERVAL_MINUTES * 60
INTERVAL_PRESETS = (900, 1800, 3600, 7200)
FAST_INTERVAL_PRESETS = (0, 180, 300, 600)
DISCOVER_INTERVAL_PRESETS = (1800, 3600, 7200, 21600)
STALE_STATUS_SECONDS = 600
LATENCY_PRESETS = {
    "off": {
        "label": "关闭",
        "desc": "不推送延迟波动",
        "ratio": 0.0,
        "delta_ms": 0.0,
        "abs_ms": 0.0,
        "recover_ratio": 0.0,
        "recover_delta_ms": 0.0,
    },
    "sensitive": {
        "label": "灵敏",
        "desc": "1.8× / +20ms",
        "ratio": 1.8,
        "delta_ms": 20.0,
        "abs_ms": 120.0,
        "recover_ratio": 1.3,
        "recover_delta_ms": 12.0,
    },
    "balanced": {
        "label": "均衡",
        "desc": "2.0× / +30ms",
        "ratio": 2.0,
        "delta_ms": 30.0,
        "abs_ms": 150.0,
        "recover_ratio": 1.4,
        "recover_delta_ms": 15.0,
    },
    "conservative": {
        "label": "保守",
        "desc": "2.5× / +40ms",
        "ratio": 2.5,
        "delta_ms": 40.0,
        "abs_ms": 200.0,
        "recover_ratio": 1.5,
        "recover_delta_ms": 20.0,
    },
}
DEFAULT_LATENCY_PROFILE = "balanced"
DEFAULT_LOSS_ALERT = True
DEFAULT_WEEKLY_REPORT = True
IP_CHANGE_MODES = ("all", "offline_only", "off")
IP_CHANGE_MODE_LABELS = {
    "all": "全部通知",
    "offline_only": "仅离线",
    "off": "关闭",
}
DEFAULT_IP_CHANGE_MODE = "all"
WEEKLY_REPORT_WEEKDAY = 0  # Monday
WEEKLY_REPORT_HOUR = 9     # 09:00 UTC+8
DAILY_STATS_RETENTION_DAYS = 14
HOURLY_RING_HOURS = 24
HOURLY_RING_RETENTION_HOURS = 36
WIDGET_PUSH_TIMEOUT = 15
WIDGET_API_MAX_HEADER_BYTES = 8192
WIDGET_STATUS_SEVERITY = {"-": 0, "g": 1, "y": 2, "r": 3}
BASELINE_EMA_ALPHA = 0.2
BASELINE_EMA_ALPHA_FAST = 0.15
BASELINE_EMA_UP_ALPHA = 0.03
BASELINE_EMA_UP_ALPHA_FAST = 0.015
BASELINE_FREEZE_RATIO = 1.25
BASELINE_FREEZE_DELTA_MS = 8.0
RECHECK_DELAY_SECONDS = 12
DEGRADED_RECOVERY_CONFIRM_ROUNDS = 2
DOH_ENDPOINTS = (
    "https://223.5.5.5/resolve",
    "https://223.6.6.6/resolve",
)
ECS_SUBNETS = (
    "219.141.136.0/24",
    "123.125.81.0/24",
    "221.130.33.0/24",
    "211.161.45.0/24",
    "202.96.209.0/24",
    "210.22.70.0/24",
    "211.136.112.0/24",
    "202.96.128.0/24",
    "221.5.88.0/24",
    "211.136.192.0/24",
    "202.96.134.0/24",
    "210.21.196.0/24",
    "202.101.172.0/24",
    "221.12.1.0/24",
    "211.140.13.0/24",
    "218.2.135.0/24",
    "61.139.2.0/24",
    "202.116.64.0/24",
)
FAKE_IP_NET = ipaddress.IPv4Network("198.18.0.0/15")
DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
USERNAME_RE = re.compile(r"^@[A-Za-z][A-Za-z0-9_]{3,31}$")


def log(level, message):
    now = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] [{level}] {message}", flush=True)


def parse_concurrency(raw=None):
    if raw is None:
        raw = os.environ.get("PROBE_CONCURRENCY", "")
    text = str(raw).strip()
    if not text:
        return DEFAULT_CONCURRENCY
    try:
        value = int(text)
    except ValueError:
        log("WARN", f"Invalid PROBE_CONCURRENCY={raw!r}, falling back to {DEFAULT_CONCURRENCY}")
        return DEFAULT_CONCURRENCY
    return max(8, min(128, value))


CONCURRENCY = parse_concurrency()



def parse_candidate_ports(raw: str | list[int] | tuple[int, ...]) -> list[int]:
    if isinstance(raw, str):
        groups = raw.replace("，", ",").split(",")
        if any(not group.strip() for group in groups):
            raise ValueError("候选端口不能为空，请用逗号或空格分隔多个端口。")
        parts = [part for group in groups for part in group.split()]
        if any(not re.fullmatch(r"[0-9]{1,5}", part) for part in parts):
            raise ValueError("请填写 1–65535 的整数端口，用逗号或空格分隔。")
        raw = [int(part) for part in parts]
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("请至少填写一个候选端口。")
    if any(type(port) is not int or not 1 <= port <= 65535 for port in raw):
        raise ValueError("候选端口必须是 1–65535 的整数。")
    ports = list(dict.fromkeys(raw))
    if len(ports) > 16:
        raise ValueError("最多可设置 16 个不同的候选端口。")
    return ports


def default_domains(raw):
    domains = [part.strip().rstrip(".").lower() for part in raw.split(",") if part.strip()]
    if len(domains) > MAX_DOMAINS or any(not DOMAIN_RE.fullmatch(d) for d in domains):
        raise ValueError("Invalid PROBE_DEFAULT_DOMAINS")
    return list(dict.fromkeys(domains))


def parse_listen_address(raw):
    text = raw.strip()
    if not text:
        return None
    if text.startswith("["):
        host_part, sep, port_part = text[1:].partition("]:")
        if not sep:
            raise ValueError("WIDGET_API_LISTEN must be host:port or [ipv6]:port")
        host = host_part.strip() or "::1"
    elif ":" in text:
        if text.count(":") > 1:
            raise ValueError(
                "WIDGET_API_LISTEN IPv6 address must be enclosed in brackets, e.g. [::1]:18080"
            )
        host_part, port_part = text.rsplit(":", 1)
        host = host_part.strip() or "127.0.0.1"
    else:
        raise ValueError("WIDGET_API_LISTEN must be host:port (e.g. 127.0.0.1:18080)")
    try:
        port = int(port_part)
    except ValueError as exc:
        raise ValueError("WIDGET_API_LISTEN port must be an integer") from exc
    if not (1 <= port <= 65535):
        raise ValueError("WIDGET_API_LISTEN port must be between 1 and 65535")
    return host, port


class Configuration:
    def load_config(self):
        self.source = str(ipaddress.IPv4Address(os.getenv("PROBE_SOURCE_IP", "").strip() or "0.0.0.0"))
        env_interval = os.environ.get("PROBE_INTERVAL_SECONDS", "").strip()
        if env_interval:
            self.default_interval = int(env_interval)
            if self.default_interval < 60:
                raise ValueError("PROBE_INTERVAL_SECONDS must be at least 60")
            if self.default_interval > MAX_INTERVAL_SECONDS:
                log(
                    "WARN",
                    f"PROBE_INTERVAL_SECONDS={self.default_interval} exceeds max "
                    f"{MAX_INTERVAL_SECONDS}, clamping",
                )
                self.default_interval = MAX_INTERVAL_SECONDS
        else:
            self.default_interval = DEFAULT_INTERVAL_SECONDS
        env_fast = os.environ.get("PROBE_FAST_INTERVAL_SECONDS", "").strip()
        if env_fast:
            self.default_fast_interval = int(env_fast)
            if self.default_fast_interval != 0 and self.default_fast_interval < 60:
                raise ValueError("PROBE_FAST_INTERVAL_SECONDS must be 0 or at least 60")
            if self.default_fast_interval > MAX_FAST_INTERVAL_SECONDS:
                log(
                    "WARN",
                    f"PROBE_FAST_INTERVAL_SECONDS={self.default_fast_interval} exceeds max "
                    f"{MAX_FAST_INTERVAL_SECONDS}, clamping",
                )
                self.default_fast_interval = MAX_FAST_INTERVAL_SECONDS
        else:
            self.default_fast_interval = DEFAULT_FAST_INTERVAL_SECONDS
        env_discover = os.environ.get("PROBE_DISCOVER_INTERVAL_SECONDS", "").strip()
        if env_discover:
            self.default_discover_interval = int(env_discover)
            if self.default_discover_interval < 300:
                raise ValueError("PROBE_DISCOVER_INTERVAL_SECONDS must be at least 300")
            if self.default_discover_interval > MAX_DISCOVER_INTERVAL_SECONDS:
                log(
                    "WARN",
                    f"PROBE_DISCOVER_INTERVAL_SECONDS={self.default_discover_interval} exceeds max "
                    f"{MAX_DISCOVER_INTERVAL_SECONDS}, clamping",
                )
                self.default_discover_interval = MAX_DISCOVER_INTERVAL_SECONDS
        else:
            self.default_discover_interval = DEFAULT_DISCOVER_INTERVAL_SECONDS
        env_profile = os.environ.get("PROBE_LATENCY_PROFILE", "").strip().lower()
        if not env_profile:
            self.default_latency_profile = DEFAULT_LATENCY_PROFILE
        elif env_profile in LATENCY_PRESETS:
            self.default_latency_profile = env_profile
        else:
            log(
                "WARN",
                f"Invalid PROBE_LATENCY_PROFILE={env_profile!r}, falling back to {DEFAULT_LATENCY_PROFILE!r}",
            )
            self.default_latency_profile = DEFAULT_LATENCY_PROFILE
        env_loss = os.environ.get("PROBE_LOSS_ALERT", "").strip().lower()
        if env_loss in {"0", "false", "no", "off"}:
            self.default_loss_alert = False
        elif env_loss in {"1", "true", "yes", "on"}:
            self.default_loss_alert = True
        else:
            self.default_loss_alert = DEFAULT_LOSS_ALERT
        env_weekly = os.environ.get("PROBE_WEEKLY_REPORT", "").strip().lower()
        if env_weekly in {"0", "false", "no", "off"}:
            self.default_weekly_report = False
        elif env_weekly in {"1", "true", "yes", "on"}:
            self.default_weekly_report = True
        else:
            self.default_weekly_report = DEFAULT_WEEKLY_REPORT
        env_ip_mode = os.environ.get("PROBE_IP_CHANGE_MODE", "").strip().lower()
        if not env_ip_mode:
            self.default_ip_change_mode = DEFAULT_IP_CHANGE_MODE
        elif env_ip_mode in IP_CHANGE_MODES:
            self.default_ip_change_mode = env_ip_mode
        else:
            log(
                "WARN",
                f"Invalid PROBE_IP_CHANGE_MODE={env_ip_mode!r}, falling back to {DEFAULT_IP_CHANGE_MODE!r}",
            )
            self.default_ip_change_mode = DEFAULT_IP_CHANGE_MODE
        self.widget_push_url = os.environ.get("WIDGET_PUSH_URL", "").strip()
        if self.widget_push_url and not self.widget_push_url.startswith(("http://", "https://")):
            raise ValueError("WIDGET_PUSH_URL must start with http:// or https://")
        self.widget_push_token = os.environ.get("WIDGET_PUSH_TOKEN", "").strip()
        if self.widget_push_url and not self.widget_push_token:
            log("WARN", "WIDGET_PUSH_URL is set without WIDGET_PUSH_TOKEN")
        env_api_listen = os.environ.get("WIDGET_API_LISTEN", "").strip()
        self.widget_api_bind = parse_listen_address(env_api_listen) if env_api_listen else None
        self.widget_api_token = os.environ.get("WIDGET_API_TOKEN", "").strip()
        if self.widget_api_bind and not self.widget_api_token:
            raise ValueError("WIDGET_API_TOKEN must be set when WIDGET_API_LISTEN is enabled")
