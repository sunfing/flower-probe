import copy
import ipaddress
import time

from .config import MAX_TARGETS, log
from .state import next_auto_label
from .network import detect_port, discover_cidrs


class Discovery:
    async def discover(self, manual=False, *, reply_chat_id=None, reply_to=None):
        async with self.discover_lock:
            target_chat = self.telegram.admin if reply_chat_id is None else reply_chat_id
            domains = list(self.state.get("domains", []))
            if not domains:
                if manual:
                    await self.bot.no_domains(target_chat, reply_to)
                return []
            started = time.monotonic()
            log("INFO", f"Starting {'manual' if manual else 'scheduled'} domain discovery ({len(domains)} domains)")
            discovered = await discover_cidrs(domains)
            elapsed = time.monotonic() - started
            existing_by_cidr = {
                target["cidr"]: label
                for label, target in self.state["targets"].items()
            }
            ignored = set(self.state.get("ignored_cidrs", []))
            existing_hits = []
            ignored_hits = []
            new_candidates = []
            for cidr, info in discovered.items():
                if cidr in existing_by_cidr:
                    existing_hits.append((cidr, existing_by_cidr[cidr], info))
                elif cidr in ignored:
                    ignored_hits.append((cidr, info))
                else:
                    new_candidates.append((cidr, info))

            added = []
            overflow = []
            if new_candidates:
                # Wait for network I/O before copying state: Bot edits and probe
                # results can arrive while detection is in flight.
                ports = {}
                for cidr, info in new_candidates:
                    if len(self.state["targets"]) + len(ports) >= MAX_TARGETS:
                        break
                    ports[cidr] = await detect_port(info["ips"], self.source, self.candidate_ports)

                proposed = copy.deepcopy(self.state)
                targets = proposed["targets"]
                existing = {target["cidr"] for target in targets.values()}
                for cidr, info in new_candidates:
                    if cidr in existing or cidr in proposed.get("ignored_cidrs", []):
                        continue
                    if cidr not in ports or len(targets) >= MAX_TARGETS:
                        overflow.append((cidr, info))
                        continue
                    port, detected = ports[cidr]
                    label = next_auto_label(targets)
                    history = sorted(
                        {int(ipaddress.IPv4Address(ip)) % 256 for ip in info["ips"]}
                    )
                    targets[label] = {
                        "name": "待命名",
                        "cidr": cidr,
                        "port": port,
                        "history": history,
                        "enabled": True,
                        "source_domains": info["domains"],
                    }
                    added.append((label, targets[label], info, detected))
                if added:
                    self.commit(proposed)

            log(
                "INFO",
                f"Discovery done in {elapsed:.2f}s: total={len(discovered)} "
                f"existing={len(existing_hits)} added={len(added)} ignored={len(ignored_hits)}",
            )

            await self.bot.show_discovery(
                added, manual, target_chat, reply_to, domains, discovered, elapsed,
                existing_hits, ignored_hits, overflow,
            )
            return [label for label, _, _, _ in added]

    async def restore_target(self, cidr):
        network = ipaddress.IPv4Network(cidr)
        sample_ips = [str(network.network_address + host) for host in (1, 2, 5, 10)]
        port, _ = await detect_port(sample_ips, self.source, self.candidate_ports)
        proposed = copy.deepcopy(self.state)
        proposed["ignored_cidrs"] = [c for c in proposed["ignored_cidrs"] if c != cidr]
        label = next_auto_label(proposed["targets"])
        proposed["targets"][label] = {
            "name": "待命名",
            "cidr": cidr,
            "port": port,
            "history": [],
            "enabled": True,
        }
        self.commit(proposed)
        log("INFO", f"Restored ignored CIDR {cidr} as {label}:{port}")
        return label, port
