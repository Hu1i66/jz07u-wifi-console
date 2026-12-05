"""Read and apply JZ07U hotspot settings."""

import fcntl
import os
import re
import signal
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path

from jz_limits import device_mac
HOSTAPD = ("/usr/sbin/hostapd_cli", "-p", "/run/jz07u-hotspot/hostapd", "-i", "softap.0")
def command(args,timeout=3):
    try:
        result=subprocess.run(args,capture_output=True,text=True,timeout=timeout,errors="replace")
        return result.stdout if result.returncode==0 else None
    except (OSError,subprocess.TimeoutExpired):
        return None

def decode_wifi_name(value):
    if value is None: return None
    return re.sub(rb'\\x([a-fA-F0-9]{2})', lambda m: bytes.fromhex(m[1].decode()), value.encode()).decode(errors="replace")


CONFIG = Path("/etc/jz07u-radio/hostapd.conf")
TRIAL = Path("/run/jz07u-hotspot/active.conf")
PID = Path("/run/jz07u-hotspot/hostapd.pid")
DAEMON = "/usr/sbin/hostapd"
SSID = rb"(?m)^ssid(2?)=([^\r\n]*)"
AP_TX_POWER_LIMIT = 0x8BF6  # Qualcomm SoftAP setTxMaxPower, in dBm.
COVERAGE = {"wide": 20, "narrow": 10}


def radio_channels(output):
    channels = {}
    for frequency, number, flags in re.findall(r"(?m)^\s*\* (\d+) MHz \[(\d+)\]([^\n]*)", output):
        if any(flag in flags.lower() for flag in ("disabled", "no ir", "no-ir", "passive", "radar")):
            continue
        mhz = int(frequency)
        if 2412 <= mhz <= 2472:
            channels[int(number)] = "2.4 GHz"
        elif 5150 <= mhz <= 5895:
            channels[int(number)] = "5 GHz"
    return channels


def available_channels():
    return radio_channels(command(("/sbin/iw", "phy", "phy0", "info")) or "")


def wifi_settings(contents):
    matches = re.findall(SSID, contents)
    if len(matches) != 1:
        raise ValueError("找不到唯一热点名称")
    hex_name, name = matches[0]
    if hex_name:
        name = bytes.fromhex(name.decode("ascii"))
    channel = re.search(rb"(?m)^channel=(\d+)$", contents)
    limit = re.search(rb"(?m)^max_num_sta=(\d+)$", contents)
    hidden = re.search(rb"(?m)^ignore_broadcast_ssid=[12]$", contents)
    return dict(name=name.decode("utf-8"), channel=int(channel[1]) if channel else 0,
                max_devices=int(limit[1]) if limit else None, hidden=bool(hidden))


def set_option(contents, key, value):
    pattern = rb"(?m)^" + key + rb"=[^\r\n]*\r?\n?"
    if value is None:
        return re.sub(pattern, b"", contents)
    line = key + b"=" + str(value).encode("ascii") + b"\n"
    if re.search(pattern, contents):
        return re.sub(pattern, line, contents)
    return contents.rstrip(b"\r\n") + b"\n" + line


def wifi_config(previous, name, password, *, channel=None, max_devices=None, hidden=None, channels=None):
    current = wifi_settings(previous)
    if name is not None:
        encoded = name.encode("utf-8")
        if not 1 <= len(encoded) <= 32 or not name.strip() or any(ord(c) < 32 or ord(c) == 127 for c in name):
            raise ValueError("Wi-Fi 名称需要 1–32 字节，不能包含控制字符")
    if password and (not re.fullmatch(r"[ -~]{8,63}", password) or password != password.strip()):
        raise ValueError("密码需要 8–63 个可打印 ASCII 字符，首尾不能有空格")
    if not re.search(rb"(?m)^wpa=2\s*$", previous) or not re.search(rb"(?m)^wpa_key_mgmt=WPA-PSK\s*$", previous):
        raise ValueError("当前热点安全模式需要单独核实")
    result = previous
    if name is not None and name != current["name"]:
        result = re.sub(SSID, b"ssid2=" + encoded.hex().encode(), result)
    if password:
        result = re.sub(rb"(?m)^wpa_(?:passphrase|psk)=[^\r\n]*\r?\n?", b"", result)
        result = result.rstrip(b"\r\n") + b"\nwpa_passphrase=" + password.encode("ascii") + b"\n"
    if channel is not None:
        supported = {str(number): band for number, band in (channels or {}).items()}
        if channel not in supported:
            raise ValueError("所选信道当前不可用")
        if int(channel) != current["channel"]:
            mode = "g" if supported[channel] == "2.4 GHz" else "a"
            result = set_option(set_option(result, b"hw_mode", mode), b"channel", channel)
    if max_devices is not None:
        if max_devices and not re.fullmatch(r"[1-9]|[12][0-9]|3[0-2]", max_devices):
            raise ValueError("设备上限可填 1–32，留空使用默认上限")
        if max_devices != str(current["max_devices"] or ""):
            result = set_option(result, b"max_num_sta", max_devices or None)
    if hidden is not None:
        if hidden not in ("0", "1"):
            raise ValueError("隐藏名称参数无效")
        if (hidden == "1") != current["hidden"]:
            result = set_option(result, b"ignore_broadcast_ssid", hidden)
    return result


def atomic_write(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    sync_directory(path.parent)


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def hostapd_process_uses_config(pid):
    if pid <= 1:
        return False
    proc = Path("/proc") / str(pid)
    try:
        return (os.readlink(proc / "exe") == DAEMON
                and (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")[-1]
                in (os.fsencode(CONFIG), os.fsencode(TRIAL)))
    except FileNotFoundError:
        return False


def restart_hostapd(config):
    try:
        pid = int(PID.read_text())
    except FileNotFoundError:
        pid = 0
    if hostapd_process_uses_config(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 3
        while hostapd_process_uses_config(pid):
            if time.monotonic() >= deadline:
                raise OSError("hotspot process did not stop")
            time.sleep(0.1)
    subprocess.run((DAEMON, "-B", "-P", str(PID), "-f", "/run/jz07u-hotspot/ap.log", str(config)),
                   check=True, timeout=6, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def verify_hostapd(config):
    desired = wifi_settings(config.read_bytes())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = command(HOSTAPD + ("status",), timeout=1) or ""
        fields = dict(line.split("=", 1) for line in status.splitlines() if "=" in line)
        if (fields.get("state") == "ENABLED" and decode_wifi_name(fields.get("ssid[0]")) == desired["name"]
                and fields.get("channel") == str(desired["channel"])):
            address = command(("/sbin/ip", "-4", "-o", "addr", "show", "dev", "softap.0"), timeout=1) or ""
            sockets = command(("ss", "-lun"), timeout=1) or ""
            if "192.168.75.1/24" in address.split() and "192.168.75.1:53" in sockets.split():
                return True
        time.sleep(0.2)
    return False


class BlacklistError(Exception):
    pass


def hostapd_acl(*args):
    return command(HOSTAPD + ("deny_acl", *args), timeout=3)


class Hotspot:
    def __init__(self, config, reload, verify, channels=available_channels, trial=None, *, acl=hostapd_acl):
        self.config = Path(config)
        self.trial = Path(trial) if trial else self.config.with_suffix(".trial")
        self.lock = self.config.with_suffix(".lock")
        self.reload = reload
        self.verify = verify
        self.channels = channels
        self.acl = acl
        self.acl_files = (self.config.with_suffix(".deny-a"), self.config.with_suffix(".deny-b"))
        self.coverage_file = self.config.with_suffix(".coverage")
        self._coverage_applied = None

    def read(self):
        with self.lock.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_SH)
            settings = wifi_settings(self.config.read_bytes())
            mode = self._coverage_mode()
            settings["coverage"] = {
                "mode": mode,
                "applied": not self.coverage_file.exists() or self._coverage_applied == (mode, self._ap_instance()),
            }
        return {**settings, "channels": [{"number": number, "band": band} for number, band in self.channels().items()]}

    def _coverage_mode(self):
        try:
            mode = self.coverage_file.read_text().strip()
        except FileNotFoundError:
            mode = "wide"
        return mode if mode in COVERAGE else "wide"

    def _ap_instance(self):
        try:
            return PID.stat().st_mtime_ns
        except FileNotFoundError:
            return None

    def _apply_coverage(self, mode, instance):
        if instance is None:
            raise ValueError("热点尚未就绪")
        # One fixed-size private ioctl argument is passed inline in struct iwreq.
        request = struct.pack("=16si12x", b"softap.0", COVERAGE[mode])
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
                fcntl.ioctl(control, AP_TX_POWER_LIMIT, request)
        except OSError as exc:
            raise ValueError("热点驱动未接受发射功率设置") from exc
        self._coverage_applied = (mode, instance)

    def set_coverage(self, mode):
        if not isinstance(mode, str) or mode not in COVERAGE:
            raise ValueError("请选择大范围或小范围")
        with self.lock.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            previous = self._coverage_mode()
            instance = self._ap_instance()
            self._apply_coverage(mode, instance)
            if mode != previous:
                try:
                    atomic_write(self.coverage_file, (mode + "\n").encode("ascii"))
                except OSError:
                    self._apply_coverage(self._coverage_mode(), instance)
                    raise

    def sync_coverage(self):
        if not self.coverage_file.exists():
            return False
        with self.lock.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            mode = self._coverage_mode()
            instance = self._ap_instance()
            if instance is not None and self._coverage_applied != (mode, instance):
                self._apply_coverage(mode, instance)
                return True
            return False

    def _recover(self):
        if not self.trial.exists() or self.trial.read_bytes() == self.config.read_bytes():
            return False
        self.reload(self.config)
        if not self.verify(self.config):
            raise OSError("restored hotspot could not be verified")
        self.trial.unlink()
        return True

    def _saved_acl(self, contents):
        options = re.findall(rb"(?m)^\s*(macaddr_acl|accept_mac_file|deny_mac_file|bss)\s*=([^\r\n]*)", contents)
        files = [value.strip() for name, value in options if name == b"deny_mac_file"]
        if (any(key in {b"accept_mac_file", b"bss"} or key == b"macaddr_acl" and value.strip() != b"0"
                for key, value in options)
                or len(files) > 1 or files and files[0] not in map(os.fsencode, self.acl_files)):
            raise BlacklistError("当前热点使用外部接入规则，无法在管理台修改黑名单。")
        if not files:
            return None, set()
        path = Path(os.fsdecode(files[0]))
        rows = path.read_text(encoding="ascii").splitlines()
        if any(not device_mac(mac) for mac in rows):
            raise BlacklistError("已保存的黑名单格式有误。")
        return path, set(rows)

    def _live_acl(self):
        result = self.acl("SHOW")
        if result is None:
            raise BlacklistError("暂时无法读取热点黑名单。")
        macs = set()
        for line in result.splitlines():
            fields = line.split()
            if not fields:
                continue
            if not device_mac(fields[0]) or fields[1:] != ["VLAN_ID=0"]:
                raise BlacklistError("热点返回了无法确认的黑名单规则。")
            macs.add(fields[0])
        return macs

    def _sync_acl(self, desired):
        current = self._live_acl()
        for action, macs in (("DEL_MAC", current - desired), ("ADD_MAC", desired - current)):
            for mac in sorted(macs):
                if (self.acl(action, mac) or "").strip() != "OK":
                    raise BlacklistError("热点未接受黑名单变更。")
        if self._live_acl() != desired:
            raise BlacklistError("热点黑名单回读与预期不一致。")

    def read_blacklist(self):
        saved = set()
        try:
            with self.lock.open("a") as guard:
                fcntl.flock(guard, fcntl.LOCK_SH)
                _, saved = self._saved_acl(self.config.read_bytes())
                if self._live_acl() != saved:
                    raise BlacklistError("热点的实时黑名单与已保存记录不一致。")
        except BlacklistError as exc:
            return saved, str(exc)
        except (OSError, ValueError):
            return saved, "暂时无法读取已保存的热点黑名单。"
        return saved, None

    def set_blocked(self, mac, blocked):
        if not device_mac(mac) or type(blocked) is not bool:
            raise ValueError("黑名单参数无效。")
        with self.lock.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            self._recover()
            previous = self.config.read_bytes()
            active, saved = self._saved_acl(previous)
            if self._live_acl() != saved:
                raise BlacklistError("热点的实时黑名单与已保存记录不一致。")
            updated = saved | {mac} if blocked else saved - {mac}
            if updated == saved:
                return
            # Keep hostapd's SHOW reply within both daemon and CLI buffer limits.
            if len(updated) > 64:
                raise ValueError("黑名单最多可保存 64 台设备。")
            destination = next(path for path in self.acl_files if path != active)
            candidate = set_option(previous, b"deny_mac_file", str(destination))
            had_trial = self.trial.exists()
            atomic_write(destination, "".join(mac + "\n" for mac in sorted(updated)).encode("ascii"))
            try:
                self._sync_acl(updated)
                if had_trial:
                    atomic_write(self.trial, candidate)
                atomic_write(self.config, candidate)
            except (BlacklistError, OSError) as exc:
                try:
                    try:
                        if self.config.read_bytes() != previous:
                            atomic_write(self.config, previous)
                        if had_trial and self.trial.read_bytes() != previous:
                            atomic_write(self.trial, previous)
                    finally:
                        self._sync_acl(saved)
                except (BlacklistError, OSError) as recovery_error:
                    raise BlacklistError("黑名单恢复尚未确认，请检查热点状态。") from recovery_error
                raise BlacklistError("黑名单保存失败，原规则已恢复。") from exc

    def recover(self):
        with self.lock.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            recovered = self._recover()
            if any(path.exists() for path in self.acl_files):
                _, saved = self._saved_acl(self.config.read_bytes())
                self._sync_acl(saved)
            return recovered

    def apply(self, name=None, password="", *, channel=None, max_devices=None, hidden=None):
        with self.lock.open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            self._recover()
            previous = self.config.read_bytes()
            candidate = wifi_config(previous, name, password, channel=channel, max_devices=max_devices,
                                    hidden=hidden, channels=self.channels() if channel is not None else None)
            if candidate == previous:
                return True
            # Try the new AP from /run. On sudden power loss, boot still reads the last verified file.
            atomic_write(self.trial, candidate)
            try:
                self.reload(self.trial)
                ready = self.verify(self.trial)
            except (OSError, subprocess.SubprocessError):
                ready = False
            if not ready:
                self._recover()
                return False
            try:
                atomic_write(self.config, candidate)
            except OSError:
                # A directory sync can fail after replace, so restore the durable file as well.
                if self.config.read_bytes() != previous:
                    atomic_write(self.config, previous)
                self._recover()
                return False
            return True
