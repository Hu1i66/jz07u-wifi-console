"""JZ07U AP rate policies, keyed by a directly associated client's MAC."""

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from decimal import Decimal
from pathlib import Path

TC = "/sbin/tc"
HANDLE = "a970:"
MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.ASCII)
RATE = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3})?", re.ASCII)


def device_mac(value):
    return (isinstance(value, str) and MAC.fullmatch(value) is not None
            and value != "00:00:00:00:00:00" and not (int(value[:2], 16) & 1))


class LimitError(Exception):
    pass


def _rate(value):
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or not RATE.fullmatch(value.strip()):
        raise ValueError("限速请输入 0.001–100 MB/s，最多三位小数。")
    number = Decimal(value.strip())
    if not Decimal("0.001") <= number <= 100:
        raise ValueError("限速范围为 0.001–100 MB/s。")
    return float(number)


def _bytes_per_second(rate):
    return int(Decimal(str(rate)) * 1_000_000)


def _run(command, data=None):
    try:
        result = subprocess.run(command, input=data, capture_output=True,
                                text=True, timeout=8, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LimitError(f"无法运行 {Path(command[0]).name}。") from exc
    if result.returncode:
        raise LimitError(f"{Path(command[0]).name} 执行失败（退出码 {result.returncode}）。")
    return result.stdout


class KernelRules:
    def __init__(self, interface, run=_run):
        self.interface = interface
        self.run = run
        self.buckets = {}
        self.bucket_lock = threading.Lock()
        self.refill_thread = None

    def down_root(self):
        output = self.run([TC, "qdisc", "show", "dev", self.interface])
        qdiscs = [line.split() for line in output.splitlines() if " root " in (" " + line.strip() + " ")]
        if (len(qdiscs) == 1 and qdiscs[0][0] == "qdisc"
                and qdiscs[0][1] in {"mq", "pfifo_fast", "noqueue"}
                and qdiscs[0][2:4] == ["0:", "root"]):
            return "default"
        if (len(qdiscs) == 1 and qdiscs[0][:4] == ["qdisc", "htb", HANDLE, "root"]):
            return "owned"
        raise LimitError("热点接口有其他队列规则，限速未修改。")

    def apply_down(self, rates):
        root = self.down_root()
        commands = []
        if root == "owned":
            commands.append(f"qdisc del dev {self.interface} root handle {HANDLE}")
        if rates:
            commands.append(f"qdisc replace dev {self.interface} root handle {HANDLE} htb")
        for index, (mac, rate) in enumerate(sorted(rates.items()), start=1):
            classid = f"{HANDLE}{index:x}"
            bitrate = f"{_bytes_per_second(rate) * 8}bit"
            commands.append(f"class add dev {self.interface} parent {HANDLE} "
                            f"classid {classid} htb rate {bitrate} ceil {bitrate}")
            address = mac.replace(":", "")
            # u32 aligns the Ethernet destination MAC to the IPv4/IPv6 network header.
            commands.append(f"filter add dev {self.interface} parent {HANDLE} "
                            f"protocol all pref {index} u32 "
                            f"match u16 0x{address[:4]} 0xffff at -14 "
                            f"match u32 0x{address[4:]} 0xffffffff at -12 flowid {classid}")
        if commands:
            self.run([TC, "-batch", "-"], "\n".join([*commands, ""]))

    def _rule(self, *args, check=True):
        env = dict(os.environ, LD_LIBRARY_PATH="/system/vendor/lib:/system/lib")
        result = subprocess.run(["/system/bin/iptables", "-t", "raw", *args], env=env, capture_output=True, timeout=5)
        if check and result.returncode:
            raise LimitError("热点内核未接受上行限速规则。")
        return result.returncode == 0

    def refill(self):
        while True:
            with self.bucket_lock:
                if not self.buckets:
                    self.refill_thread = None
                    return
                now = time.monotonic()
                for bucket in self.buckets.values():
                    path, allowance, period, due = bucket
                    if now >= due:
                        try:
                            path.write_text(str(allowance))
                        except OSError:
                            continue
                        bucket[3] = now + period
                wait = max(.02, min(row[3] for row in self.buckets.values()) - time.monotonic())
            time.sleep(min(wait, .25))

    def apply_up(self, rates):
        chain = "JZ_UPLOAD_CAP"
        hook = ("PREROUTING", "-i", self.interface, "-j", chain)
        with self.bucket_lock:
            if self._rule("-C", *hook, check=False):
                self._rule("-D", *hook)
            present = self._rule("-S", chain, check=False)
            if present:
                self._rule("-F", chain)
            self.buckets.clear()
            if not rates:
                return
            if not present:
                self._rule("-N",chain)
            self._rule("-A",chain,"-d","192.168.75.0/24","-j","RETURN")
            for mac, rate in sorted(rates.items()):
                bandwidth = _bytes_per_second(rate)
                # At low rates a window still admits one full packet.
                period = max(.12, 2048 / bandwidth)
                allowance = round(period * bandwidth)
                name = "ju" + mac.replace(":", "")
                self._rule("-A",chain,"-m","mac","--mac-source",mac,"-m","quota2",
                           "--name",name,"!","--quota",str(allowance),"-j","DROP")
                path = Path("/proc/net/xt_quota") / name
                if not path.is_file():
                    raise LimitError("内核未创建上行限速计数器。")
                self.buckets[mac] = [path, allowance, period, time.monotonic() + period]
            self._rule("-I",hook[0],"1",*hook[1:])
            if self.refill_thread is None:
                self.refill_thread = threading.Thread(target=self.refill,daemon=True,name="client-upload-cap")
                self.refill_thread.start()

    def changes(self, old, new, force=False):
        for key,setter in (("down_mb_s",self.apply_down),("up_mb_s",self.apply_up)):
            before = {mac:v[key] for mac,v in old.items() if v[key] is not None}
            after = {mac:v[key] for mac,v in new.items() if v[key] is not None}
            if before != after or force:
                yield setter,before,after


class DeviceLimits:
    def __init__(self, path="/var/lib/jz07u-console/device-limits.json",
                 interface="softap.0", *, kernel=None):
        self.path = Path(path)
        self.kernel = kernel if kernel is not None else KernelRules(interface)
        self.lock = threading.Lock()
        self.limits = {}
        self.error = "设备限速正在初始化。"

    def _result(self, error=None):
        return {"available": self.error is None,
                "limits": {mac: dict(value) for mac, value in self.limits.items()}
                if self.error is None else {},
                "error": error or self.error}

    def _load(self):
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or len(data) > 256:
            raise ValueError
        for mac, value in data.items():
            if not MAC.fullmatch(mac) or not isinstance(value, dict) or value.keys() != {
                "down_mb_s", "up_mb_s"
            }:
                raise ValueError
            if all(rate is None for rate in value.values()):
                raise ValueError
            for rate in value.values():
                if rate is not None and (type(rate) not in (float, int) or _rate(str(rate)) != rate):
                    raise ValueError
        return data

    def _save(self, limits):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent,
                                             delete=False) as file:
                temporary = Path(file.name)
                json.dump(limits, file, sort_keys=True)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _apply(self, old, new, *, force=False):
        applied = []
        try:
            for setter, before, after in self.kernel.changes(old, new, force):
                applied.append((setter, before))
                setter(after)
            if not force:
                self._save(new)
        except (OSError, LimitError) as exc:
            for setter, before in reversed(applied):
                try:
                    setter(before)
                except (OSError, LimitError):
                    self.error = "设备限速回退未完成，请重新加载管理台服务。"
            if isinstance(exc, LimitError):
                raise
            raise LimitError("无法保存设备限速。") from exc

    def restore(self):
        with self.lock:
            try:
                limits = self._load()
                # A process restart or link reset may have cleared the kernel rules.
                self._apply(self.limits, limits, force=True)
            except (OSError, ValueError):
                self.error = "无法读取已保存的设备限速。"
            except LimitError as exc:
                self.error = str(exc)
            else:
                self.limits = limits
                self.error = None
            return self._result()

    def read(self):
        with self.lock:
            return self._result()

    def set(self, mac, down_mb_s, up_mb_s):
        with self.lock:
            if self.error:
                return 503, self._result()
            try:
                mac = mac.lower()
                if not device_mac(mac):
                    raise ValueError("设备 MAC 地址无效。")
                down, up = _rate(down_mb_s), _rate(up_mb_s)
            except AttributeError:
                return 400, self._result("设备 MAC 地址无效。")
            except ValueError as exc:
                return 400, self._result(str(exc))
            updated = self.limits.copy()
            if down is None and up is None:
                updated.pop(mac, None)
            else:
                updated[mac] = {"down_mb_s": down, "up_mb_s": up}
            if len(updated) > 256:
                return 400, self._result("已达到设备限速数量上限。")
            if updated != self.limits:
                try:
                    self._apply(self.limits, updated)
                except LimitError as exc:
                    if self.error:
                        return 503, self._result()
                    return 503, self._result(str(exc))
                self.limits = updated
            return 200, self._result()
