"""Reduce processor heat on the JZ07U while keeping the radio services running."""

import argparse
import fcntl
import json
import signal
from pathlib import Path
from threading import Event

THERMAL = Path("/sys/class/thermal")
BATTERY = Path("/sys/class/power_supply/battery/temp")
CPU = Path("/sys/devices/system/cpu/cpu0/cpufreq")
INTERVAL = 5
CAPS = (None, 533_333, 400_000)


def read_int(path):
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def temperatures(sensors):
    # The legacy TSENS driver reports whole degrees. The battery reports tenths.
    chip = [t for path in sensors if (t := read_int(path)) is not None and 0 < t <= 150]
    battery = read_int(BATTERY)
    return max(chip, default=None), battery / 10 if battery is not None and -300 <= battery <= 1000 else None


class Policy:
    def __init__(self):
        self.level = 0
        self.warm = 0
        self.cool = 0

    def update(self, chip, battery):
        hot = (chip is not None and chip >= 80) or (battery is not None and battery >= 45)
        warm = (chip is not None and chip >= 72) or (battery is not None and battery >= 42)
        self.warm = self.warm + 1 if warm else 0
        if hot or (self.level == 0 and self.warm >= 2):
            self.level = 2 if hot else 1
            self.cool = 0
        elif self.level:
            chip_limit, battery_limit = (75, 42) if self.level == 2 else (68, 39)
            ready = chip is not None and chip <= chip_limit and battery is not None and battery <= battery_limit
            self.cool = self.cool + 1 if ready else 0
            if self.cool >= 6:
                self.level -= 1
                self.cool = 0
        return self.level


class CpuLimit:
    def __init__(self):
        self.path = CPU / "scaling_max_freq"
        self.baseline = self.applied = self.current()
        available = {int(x) for x in (CPU / "scaling_available_frequencies").read_text().split()}
        if not set(CAPS[1:]).issubset(available):
            raise ValueError("Unrecognized JZ07U CPU profile")

    def current(self):
        return int(self.path.read_text())

    def set(self, cap):
        current = self.current()
        if current != self.applied:
            self.baseline = self.applied = current
        target = self.baseline if cap is None else min(cap, self.baseline)
        if target != current:
            self.path.write_text(f"{target}\n")
            self.applied = self.current()
        return self.applied


def run(apply, once):
    sensors = [p / "temp" for p in THERMAL.glob("thermal_zone*")
               if (p / "type").read_text().startswith("tsens_tz_sensor")]
    if not sensors:
        raise SystemExit("JZ07U TSENS sensors not found")
    limiter = CpuLimit() if apply else None
    policy = Policy()
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    previous = None
    try:
        while not stop.is_set():
            chip, battery = temperatures(sensors)
            level = policy.update(chip, battery)
            error = None
            try:
                cap = limiter.set(CAPS[level]) if limiter else read_int(CPU / "scaling_max_freq")
            except (OSError, ValueError) as exc:
                cap, error = None, str(exc)
            state = (level, chip is not None, battery is not None, cap, error)
            if state != previous:
                print(json.dumps(dict(chip_c=chip, battery_c=battery, level=level, cap_khz=cap,
                                      apply=apply, error=error)), flush=True)
                previous = state
            if once or stop.wait(INTERVAL):
                break
    finally:
        if limiter:
            limiter.set(None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Actuate the verified CPU frequency cap")
    parser.add_argument("--once", action="store_true", help="Read one sample without changing hardware")
    args = parser.parse_args()
    if args.apply and args.once:
        parser.error("--once is read-only")
    if args.apply:
        with open("/run/jz07u-thermal.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(True, False)
    else:
        run(False, args.once)
