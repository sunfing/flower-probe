"""Persistent target and access changes. Never retain a stale state reference."""

import copy

from .config import MAX_DOMAINS, MAX_KNOWN_USERS, log, parse_candidate_ports
from .state import StateStore


class Administration(StateStore):
    def update_candidate_ports(self, raw_or_ports: str | list[int] | tuple[int, ...]) -> list[int]:
        ports = parse_candidate_ports(raw_or_ports)
        previous = self.candidate_ports
        if ports != previous:
            proposed = copy.deepcopy(self.state)
            proposed["settings"]["candidate_ports"] = ports
            self.commit(proposed)
            log("INFO", f"Discovery candidate ports updated: {previous} -> {ports}")
        return self.candidate_ports

    def remember_user(self, user):
        if not isinstance(user, dict):
            return
        uid = user.get("id")
        username = (user.get("username") or "").strip().lower()
        if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0 and username:
            known = self.state.setdefault("known_users", {})
            if known.get(username) != uid:
                known.pop(username, None)
                known[username] = uid
            if len(known) > MAX_KNOWN_USERS:
                protected = set(self.state.get("authorized_users", []))
                admin_id = getattr(getattr(self, "telegram", None), "admin", None)
                if isinstance(admin_id, int):
                    protected.add(admin_id)
                for uname in list(known):
                    if len(known) <= MAX_KNOWN_USERS:
                        break
                    if known[uname] not in protected:
                        known.pop(uname, None)

    def can_read(self, user_id):
        return user_id == self.telegram.admin or user_id in self.state["authorized_users"]

    def change_access(self, collection, entity, action, note=""):
        proposed = copy.deepcopy(self.state)
        allowed = set(proposed[collection])
        notes = proposed.setdefault("access_notes", {})
        key = str(entity)
        if action == "revoke":
            allowed.discard(entity)
            notes.pop(key, None)
        else:
            allowed.add(entity)
            if note:
                notes[key] = note
        proposed[collection] = sorted(allowed)
        self.commit(proposed)

    def record_group_title(self, chat_id, title):
        proposed = copy.deepcopy(self.state)
        proposed["access_notes"][str(chat_id)] = title[:32]
        self.commit(proposed)

    def unignore(self, cidr):
        proposed = copy.deepcopy(self.state)
        proposed["ignored_cidrs"] = [c for c in proposed["ignored_cidrs"] if c != cidr]
        self.commit(proposed)

    def add_domains(self, domains):
        proposed = copy.deepcopy(self.state)
        existing = proposed["domains"]
        added = []
        for domain in domains:
            if domain not in existing:
                if len(existing) >= MAX_DOMAINS:
                    return None
                existing.append(domain)
                added.append(domain)
        if added:
            self.commit(proposed)
        return added

    def remove_domain(self, label):
        proposed = copy.deepcopy(self.state)
        remaining = [d for d in proposed["domains"] if d != label]
        if len(remaining) == len(proposed["domains"]):
            return False
        proposed["domains"] = remaining
        self.commit(proposed)
        return True

    def change_target(self, label, action, target=None):
        proposed = copy.deepcopy(self.state)
        targets = proposed["targets"]
        if action == "delete":
            removed = targets.pop(label, None)
            if removed and removed.get("cidr"):
                ignored = set(proposed.get("ignored_cidrs", []))
                ignored.add(removed["cidr"])
                proposed["ignored_cidrs"] = sorted(ignored)
            log("INFO", f"Deleted target {label} (ignored {removed.get('cidr') if removed else None})")
        elif action == "toggle":
            if label in targets:
                targets[label]["enabled"] = not targets[label].get("enabled", True)
                log("INFO", f"Toggled target {label}: enabled={targets[label]['enabled']}")
        else:
            current = targets.get(label)
            if current and current["cidr"] == target["cidr"]:
                target["history"] = current["history"]
            if current:
                target["enabled"] = current.get("enabled", True)
                if "name" not in target and current.get("name"):
                    target["name"] = current["name"]
            targets[label] = target
            proposed["ignored_cidrs"] = [
                c for c in proposed.get("ignored_cidrs", []) if c != target["cidr"]
            ]
            log("INFO", f"Saved target {label}: {target['cidr']}:{target['port']}")
        if action != "toggle":
            proposed["results"].pop(label, None)
            proposed["notified"].pop(label, None)
            proposed.setdefault("baselines", {}).pop(label, None)
            proposed.setdefault("incident_since", {}).pop(label, None)
            proposed.setdefault("recovery_streak", {}).pop(label, None)
            proposed.setdefault("pinned_ips", {}).pop(label, None)
            for day_map in proposed.get("daily_stats", {}).values():
                if isinstance(day_map, dict):
                    day_map.pop(label, None)
            proposed.setdefault("hourly_ring", {}).pop(label, None)
        self.commit(proposed)
        self.schedule_widget_push(reason=f"target:{action}")

    def rename_target(self, old_label, new_label, new_name):
        proposed = copy.deepcopy(self.state)
        if old_label not in proposed["targets"]:
            raise ValueError("原入口不存在")
        if new_label != old_label and new_label in proposed["targets"]:
            raise ValueError("目标代号已存在")
        if new_label != old_label:
            new_targets = {}
            for key, value in proposed["targets"].items():
                if key == old_label:
                    if new_name:
                        value["name"] = new_name
                    else:
                        value.pop("name", None)
                    new_targets[new_label] = value
                else:
                    new_targets[key] = value
            proposed["targets"] = new_targets
            if old_label in proposed["results"]:
                proposed["results"][new_label] = proposed["results"].pop(old_label)
            if old_label in proposed["notified"]:
                proposed["notified"][new_label] = proposed["notified"].pop(old_label)
            if old_label in proposed.get("baselines", {}):
                proposed["baselines"][new_label] = proposed["baselines"].pop(old_label)
            if old_label in proposed.get("incident_since", {}):
                proposed["incident_since"][new_label] = proposed["incident_since"].pop(old_label)
            if old_label in proposed.get("recovery_streak", {}):
                proposed["recovery_streak"][new_label] = proposed["recovery_streak"].pop(old_label)
            if old_label in proposed.get("pinned_ips", {}):
                proposed["pinned_ips"][new_label] = proposed["pinned_ips"].pop(old_label)
            for day_map in proposed.get("daily_stats", {}).values():
                if isinstance(day_map, dict) and old_label in day_map:
                    day_map[new_label] = day_map.pop(old_label)
            if old_label in proposed.get("hourly_ring", {}):
                proposed["hourly_ring"][new_label] = proposed["hourly_ring"].pop(old_label)
        else:
            if new_name:
                proposed["targets"][old_label]["name"] = new_name
            else:
                proposed["targets"][old_label].pop("name", None)
        self.commit(proposed)
        self.schedule_widget_push(reason="target:rename")
