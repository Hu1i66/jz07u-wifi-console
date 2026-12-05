#!/usr/bin/env python3
import sys
sys.path.insert(0, "/opt/jz07u-console")
from proxy_control import change, status
import fcntl
import os
from pathlib import Path
import select
import stat
import struct
import subprocess
import time

EV_KEY, KEY_POWER = 1, 116
SHUTDOWN_HOLD = 3.0
INPUT_EVENT = struct.Struct("@llHHi")
LEDS = Path("/sys/class/leds")
BATTERY = Path("/sys/class/power_supply/battery")
USB_ONLINE = BATTERY.parent / "usb/online"
# Physical colors confirmed through the case.
POWER_GREEN, POWER_RED = "red", "red_sec"
RUN = Path("/run/jz07u-panel")


def power_device():
    for event in Path("/sys/class/input").glob("event*"):
        if (event / "device/name").read_text().strip() != "qpnp_pon":
            continue
        major, minor = map(int, (event / "dev").read_text().split(":"))
        node = Path("/dev/input") / event.name
        node.parent.mkdir(exist_ok=True, mode=0o755)
        if not node.exists():
            os.mknod(node, stat.S_IFCHR | 0o600, os.makedev(major, minor))
        info = node.stat()
        if stat.S_ISCHR(info.st_mode) and info.st_rdev == os.makedev(major, minor):
            return os.open(node, os.O_RDONLY | os.O_NONBLOCK)
    raise RuntimeError("Qualcomm power key was not found")


def running(pid_file, comm):
    try:
        pid = int(Path(pid_file).read_text())
        return Path(f"/proc/{pid}/comm").read_text().strip() == comm
    except (OSError, ValueError):
        return False


def cellular_route():
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        fields = line.split()
        if fields[0].startswith("rmnet") and fields[1] == "00000000" and int(fields[3], 16) & 1:
            return True
    return False


def write_led(name, lit):
    path = LEDS / name / "brightness"
    value = (LEDS / name / "max_brightness").read_text().strip() if lit else "0"
    if path.read_text().strip() != value:
        path.write_text(value + "\n")


def usb_power_online():
    try:
        return USB_ONLINE.read_text().strip() == "1"
    except OSError:
        return None


def battery_light_pattern():
    try:
        if (BATTERY / "present").read_text().strip() != "1":
            return (), None
        if (BATTERY / "status").read_text().strip() == "Charging":
            return (POWER_GREEN,), (800, 800)
        capacity = int((BATTERY / "capacity").read_text())
    except (OSError, ValueError):
        return (), None
    if not 0 <= capacity <= 100:
        return (), None
    if capacity >= 75:
        return (POWER_GREEN,), None
    if capacity >= 50:
        return (POWER_GREEN, POWER_RED), None
    if capacity >= 25:
        return (POWER_RED,), None
    if capacity >= 10:
        return (POWER_RED,), (500, 1500)
    return (POWER_RED,), (250, 250)


def set_battery_light(pattern):
    lit, blink = pattern
    for power_led in (POWER_GREEN, POWER_RED):
        (LEDS / power_led / "trigger").write_text("none\n")
        write_led(power_led, power_led in lit)
    if blink is not None:
        name, = lit
        on, off = blink
        led = LEDS / name
        (led / "trigger").write_text("timer\n")
        (led / "delay_on").write_text(f"{on}\n")
        (led / "delay_off").write_text(f"{off}\n")


def update_network_lights():
    write_led("blue", running("/run/jz07u-hotspot/hostapd.pid", "hostapd"))



def run():
    RUN.mkdir(parents=True, exist_ok=True)
    with (RUN / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        fd = power_device()
        (RUN / "pid").write_text(f"{os.getpid()}\n")
        print("Power key ready; hold three seconds to shut down", flush=True)
        pressed_at = None
        taps = []
        route_active = None
        signal_steps = 0
        signal_at = float("inf")
        cell_up = False
        active_pattern = None
        battery_pattern = (), None
        power_online = usb_power_online()
        power_at = lights_at = time.monotonic()
        flash_at = float("inf")
        flash_step = 0
        flash_pattern = None
        while True:
            next_update = min(lights_at, power_at, flash_at, signal_at)
            if pressed_at is not None:
                next_update = min(next_update, pressed_at + SHUTDOWN_HOLD)
            timeout = max(0, next_update - time.monotonic())
            readable, _, _ = select.select([fd], [], [], timeout)
            if readable:
                data = os.read(fd, INPUT_EVENT.size * 16)
                for _, _, kind, code, value in INPUT_EVENT.iter_unpack(data):
                    if (kind, code) != (EV_KEY, KEY_POWER):
                        continue
                    if value == 1 and pressed_at is None:
                        pressed_at = time.monotonic()
                        print("Power key pressed", flush=True)
                    elif value == 0 and pressed_at is not None:
                        held = time.monotonic() - pressed_at
                        if held >= SHUTDOWN_HOLD:
                            break
                        pressed_at = None
                        released = time.monotonic()
                        taps = [t for t in taps if released - t <= 1.6] if held <= 0.6 else []
                        if 0.025 <= held <= 0.6:
                            taps.append(released)
                            if len(taps) == 3:
                                change("toggle")
                                taps.clear()
                        print(f"Power key released after {held:.2f}s", flush=True)
            now = time.monotonic()
            if pressed_at is not None and now >= pressed_at + SHUTDOWN_HOLD:
                print(f"Power key held {now - pressed_at:.2f}s: requesting shutdown", flush=True)
                subprocess.run(["/usr/local/sbin/jz07u-poweroff"], check=True)
                return
            if now >= power_at:
                online = usb_power_online()
                if online is True and power_online is False:
                    flash_step = 0
                    flash_at = now
                    print("External power connected: three green flashes", flush=True)
                elif online is False and power_online is True:
                    flash_pattern = None
                    flash_at = float("inf")
                if online is not None:
                    power_online = online
                power_at = now + 0.5

            if now >= flash_at:
                if flash_step < 6:
                    lit = (POWER_GREEN,) if flash_step % 2 == 0 else ()
                    flash_pattern = lit, None
                    flash_step += 1
                    flash_at = now + 0.30
                else:
                    flash_pattern = None
                    flash_at = float("inf")

            if now >= lights_at:
                battery_pattern = battery_light_pattern()
                update_network_lights()
                cell_up = cellular_route()
                active = status()["active"]
                if route_active is not None and active != route_active:
                    signal_steps = 6
                    signal_at = now
                route_active = active
                if not signal_steps and signal_at == float("inf"):
                    write_led("green", cell_up)
                    write_led("green_sec", active and cell_up)
                lights_at = now + 2.0

            if now >= signal_at:
                if signal_steps:
                    lit = signal_steps % 2 == 0
                    write_led("green", lit)
                    write_led("green_sec", lit)
                    signal_steps -= 1
                    signal_at = now + 0.23
                else:
                    write_led("green", cell_up)
                    write_led("green_sec", route_active and cell_up)
                    signal_at = float("inf")

            pattern = flash_pattern if flash_pattern is not None else battery_pattern
            if pattern != active_pattern:
                try:
                    set_battery_light(pattern)
                except OSError as error:
                    print(f"Battery LED: {error}", flush=True)
                else:
                    active_pattern = pattern


if __name__ == "__main__":
    run()
