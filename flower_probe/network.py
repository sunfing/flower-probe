import asyncio
import errno
import ipaddress
import json
import socket
import statistics
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .config import CHECK_TIMEOUT, CONCURRENCY, DOH_ENDPOINTS, ECS_SUBNETS, FAKE_IP_NET

_UNREACHABLE_ERRNOS = frozenset(
    code
    for name in (
        "ECONNREFUSED",
        "ETIMEDOUT",
        "ECONNRESET",
        "EHOSTUNREACH",
        "ENETUNREACH",
        "ECONNABORTED",
    )
    if (code := getattr(errno, name, None)) is not None
)


def _historical_ips(network, history):
    valid_hosts = sorted(
        {
            host
            for host in (history or ())
            if isinstance(host, int) and not isinstance(host, bool) and 0 <= host <= 255
        }
    )
    return [str(network.network_address + host) for host in valid_hosts]


def is_public_ipv4(value):
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return addr.is_global and addr not in FAKE_IP_NET


def doh_resolve_a(domain, ecs=None, timeout=5.0):
    params = {"name": domain, "type": "1"}
    if ecs:
        params["edns_client_subnet"] = ecs
    query = urllib.parse.urlencode(params)
    for endpoint in DOH_ENDPOINTS:
        req = urllib.request.Request(
            f"{endpoint}?{query}",
            headers={"Accept": "application/dns-json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        status = payload.get("Status")
        if isinstance(status, bool) or status != 0:
            continue
        answers = payload.get("Answer")
        if not isinstance(answers, list) or not answers:
            continue
        ips = []
        for answer in answers:
            if isinstance(answer, dict) and answer.get("type") == 1:
                data = str(answer.get("data", "")).strip()
                if is_public_ipv4(data):
                    ips.append(data)
        if ips:
            return ips
    return []


async def discover_cidrs(domains):
    limit = asyncio.Semaphore(16)

    async def query_one(domain, ecs):
        async with limit:
            ips = await asyncio.to_thread(doh_resolve_a, domain, ecs)
            return domain, ips

    jobs = [
        query_one(domain, ecs)
        for domain in domains
        for ecs in (None, *ECS_SUBNETS)
    ]
    results = await asyncio.gather(*jobs)
    found = {}
    for domain, ips in results:
        for ip in ips:
            cidr = str(ipaddress.IPv4Network(f"{ip}/24", strict=False))
            entry = found.setdefault(cidr, {"ips": set(), "domains": set()})
            entry["ips"].add(ip)
            entry["domains"].add(domain)
    return {
        cidr: {
            "ips": sorted(info["ips"], key=lambda addr: int(ipaddress.IPv4Address(addr))),
            "domains": sorted(info["domains"]),
        }
        for cidr, info in sorted(found.items())
    }


async def connect_ms(address, port, source):
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setblocking(False)
        sock.bind((source, 0))
        started = loop.time()
        try:
            await asyncio.wait_for(loop.sock_connect(sock, (address, port)), CHECK_TIMEOUT)
        except TimeoutError:
            return None
        except OSError as exc:
            if exc.errno in _UNREACHABLE_ERRNOS:
                return None
            raise
        return (loop.time() - started) * 1000


async def detect_port(ips, source, ports):
    sample_ips = ips[:4]
    for port in ports:
        outcomes = await asyncio.gather(
            *(connect_ms(ip, port, source) for ip in sample_ips),
            return_exceptions=True,
        )
        if any(isinstance(item, (int, float)) for item in outcomes):
            return port, True
    return ports[0], False


async def check_target(target, source):
    network = ipaddress.IPv4Network(target["cidr"])
    port = target["port"]
    limit = asyncio.Semaphore(CONCURRENCY)

    async def measure(address):
        async with limit:
            return await connect_ms(address, port, source)

    addresses = [str(ip) for ip in network.hosts()]
    samples = {address: [] for address in addresses}

    async def run_pass(candidates):
        outcomes = await asyncio.gather(*(measure(ip) for ip in candidates),
                                        return_exceptions=True)
        for address, outcome in zip(candidates, outcomes):
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None:
                samples[address].append(outcome)

    await run_pass(addresses)
    await run_pass(addresses)
    candidates = [ip for ip in addresses if samples[ip]]
    await run_pass(candidates)
    ranked = [
        {"ip": ip, "ms": round(statistics.median(samples[ip]), 2),
         "successes": len(samples[ip])}
        for ip in candidates if len(samples[ip]) >= 2
    ]
    ranked.sort(key=lambda entry: (entry["ms"], int(ipaddress.IPv4Address(entry["ip"]))))
    status = "online" if ranked else "unstable" if candidates else "offline"
    historical = _historical_ips(network, target.get("history", []))
    return {
        "status": status, "ranked": ranked, "history": historical,
        "cidr": target["cidr"], "port": port,
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


async def recheck_online_ips(target, ranked, source):
    port = target["port"]
    ips = [item["ip"] for item in ranked]
    if not ips:
        return [], "offline"
    limit = asyncio.Semaphore(CONCURRENCY)

    async def measure(address):
        async with limit:
            return await connect_ms(address, port, source)

    samples = {ip: [] for ip in ips}
    for _ in range(3):
        outcomes = await asyncio.gather(*(measure(ip) for ip in ips), return_exceptions=True)
        for ip, outcome in zip(ips, outcomes):
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None:
                samples[ip].append(outcome)
    re_ranked = [
        {
            "ip": ip,
            "ms": round(statistics.median(samples[ip]), 2),
            "successes": len(samples[ip]),
        }
        for ip in ips
        if len(samples[ip]) >= 2
    ]
    re_ranked.sort(key=lambda entry: (entry["ms"], int(ipaddress.IPv4Address(entry["ip"]))))
    any_hit = any(samples[ip] for ip in ips)
    status = "online" if re_ranked else "unstable" if any_hit else "offline"
    return re_ranked, status


async def check_target_fast(target, known_ips, source):
    network = ipaddress.IPv4Network(target["cidr"])
    port = target["port"]
    ips = []
    seen = set()
    for raw_ip in known_ips:
        if raw_ip in seen:
            continue
        try:
            addr = ipaddress.IPv4Address(raw_ip)
        except ValueError:
            continue
        if addr in network:
            seen.add(raw_ip)
            ips.append(raw_ip)
    re_ranked, status = await recheck_online_ips(
        target, [{"ip": ip} for ip in ips], source
    )
    historical = _historical_ips(network, target.get("history", []))
    return {
        "status": status,
        "ranked": re_ranked,
        "history": historical,
        "cidr": target["cidr"],
        "port": port,
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
