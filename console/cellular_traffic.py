"""Checkpoint the cellular cumulative counters from the slow collector."""

import json
import os
import tempfile
from pathlib import Path

CHECKPOINT_INTERVAL = 60
DIRECTIONS = ("down_bytes", "up_bytes")
COUNTER_LIMIT = 1 << 32


def valid_identity(boot_id, ifindex):
    return isinstance(boot_id, str) and bool(boot_id) and type(ifindex) is int and ifindex > 0


def valid_counter(value):
    return type(value) is int and value >= 0


def counter_wrapped(raw, previous):
    # The SP970 modem exposes 32-bit byte counters on a stable interface.
    return (0 <= raw < COUNTER_LIMIT // 4 and COUNTER_LIMIT * 3 // 4 <= previous < COUNTER_LIMIT
            and COUNTER_LIMIT - previous + raw <= COUNTER_LIMIT // 4)


def counter_delta(raw, previous, same_interface):
    if not same_interface:
        return raw
    if raw >= previous:
        return raw - previous
    if counter_wrapped(raw, previous):
        return COUNTER_LIMIT - previous + raw
    return raw


def save_json(path, record):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(record, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = None
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class CellularTraffic:
    def __init__(self, path):
        self.path = path
        self.record = None
        self.saved = None
        self.loaded = False
        self.next_save = 0

    def load(self):
        try:
            record = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.loaded = True
            return
        if not isinstance(record, dict):
            raise ValueError("Invalid cellular traffic state")
        recovered = record.get("recovered_bytes", {})
        if (not isinstance(recovered, dict) or set(recovered) - set(DIRECTIONS)
                or any(not valid_counter(value) for value in recovered.values())
                or not valid_identity(record["boot_id"], record["ifindex"])
                or any(not valid_counter(raw) or not valid_counter(total) or total < raw
                       for raw, total in (record[key] for key in DIRECTIONS))):
            raise ValueError("Invalid cellular traffic state")
        self.saved = self.record = record
        self.loaded = True

    def save(self, record):
        save_json(self.path, record)

    def update(self, boot_id, cell, now):
        try:
            if not self.loaded:
                self.load()
        except (OSError, ValueError, KeyError, TypeError):
            cell.update(down_bytes=None, up_bytes=None, traffic_status="unavailable")
            return

        ifindex = cell.get("ifindex")
        valid_sample = valid_identity(boot_id, ifindex) and all(
            valid_counter(cell.get(key)) for key in DIRECTIONS)
        if valid_sample:
            record = dict(boot_id=boot_id, ifindex=ifindex)
            previous = self.record
            if previous and "recovered_bytes" in previous:
                record["recovered_bytes"] = previous["recovered_bytes"]
            same_interface = (previous is not None and previous["boot_id"] == boot_id
                              and previous["ifindex"] == ifindex)
            if not same_interface:
                self.next_save = 0
            for key in DIRECTIONS:
                raw = cell[key]
                old_raw, old_total = previous[key] if previous else (0, 0)
                delta = counter_delta(raw, old_raw, same_interface)
                if not same_interface or raw < old_raw:
                    self.next_save = 0
                record[key] = [raw, old_total + delta]
            self.record = record

        status = "tracking" if valid_sample else "unavailable"
        if self.record != self.saved and now >= self.next_save:
            try:
                self.save(self.record)
            except OSError:
                status = "pending"
            else:
                self.saved = self.record
                self.next_save = now + CHECKPOINT_INTERVAL

        recovered = self.record.get("recovered_bytes", {}) if self.record else {}
        for key in DIRECTIONS:
            cell[key] = self.record[key][1] + recovered.get(key, 0) if self.record is not None else None
        cell["recovered_bytes"] = sum(recovered.values())
        cell["traffic_status"] = status
