"""Local JZ07U console. Linux counters and read-only hostapd queries."""

import communication_extra
import maintenance_extra
import network_extra
import proxy_extra
from urllib.parse import parse_qs, urlsplit
import proxy_control
import ipaddress
import json
import re
import secrets
import signal
import subprocess
import socket
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from cellular_traffic import CellularTraffic, counter_delta


ADDRESS = "192.168.75.1"
NETWORK = ipaddress.ip_network("192.168.75.0/24")
ROOT = Path(__file__).resolve().parent
WIFI = Path("/run/jz07u-hotspot")
RADIO = Path("/sys/class/net/rmnet0")
POWER = Path("/sys/class/power_supply")
MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.I)
SAMPLE_INTERVAL = 10
RATE_INTERVAL = 2
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/console.css": ("console.css", "text/css; charset=utf-8"),
    "/console.js": ("console.js", "text/javascript; charset=utf-8"),
}


def read(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""


def number(path):
    try:
        return int(read(path))
    except ValueError:
        return None


def cellular_counters():
    return {"ifindex": number(RADIO / "ifindex"), "down_bytes": number(RADIO / "statistics/rx_bytes"),
            "up_bytes": number(RADIO / "statistics/tx_bytes")}


def fields(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def hotspot():
    leases = {}
    for line in read(WIFI / "leases").splitlines():
        parts = line.split()
        if len(parts) >= 4:
            leases[parts[1].lower()] = {"ip": parts[2], "name": parts[3] if parts[3] != "*" else None}

    config = fields(read("/etc/jz07u-radio/hostapd.conf"))
    data = {"name": config.get("ssid"), "channel": config.get("channel"), "online": None, "clients": None}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as control:
            control.bind("\0jz07u-console-" + secrets.token_hex(8))
            control.settimeout(0.25)
            control.connect(str(WIFI / "hostapd/softap.0"))

            def query(command):
                control.send(command.encode())
                return control.recv(8192).decode(errors="replace").splitlines()

            status = fields("\n".join(query("STATUS")))
            data.update(name=status.get("ssid[0]", data["name"]), channel=status.get("channel", data["channel"]),
                        online=status["state"] == "ENABLED" if "state" in status else None)
            clients = []
            station = query("STA-FIRST")
            for _ in range(64):
                if not station or not MAC.fullmatch(station[0]):
                    break
                mac = station[0].lower()
                info = fields("\n".join(station[1:]))
                if "[ASSOC]" in info.get("flags", ""):
                    clients.append({"mac": mac, **leases.get(mac, {})})
                station = query("STA-NEXT " + mac)
            if data["online"] is not None:
                data["clients"] = clients
    except OSError:
        pass
    return data


def system_metrics(previous):
    stat = read("/proc/stat").splitlines()[0].split()
    ticks = [int(value) for value in stat[1:9]]
    cpu = (sum(ticks), ticks[3] + ticks[4])
    busy = None
    if previous is not None and cpu[0] > previous[0]:
        busy = round(100 * (1 - (cpu[1] - previous[1]) / (cpu[0] - previous[0])))
    memory = {line.split(":")[0]: int(line.split()[1]) for line in read("/proc/meminfo").splitlines()}
    total = memory["MemTotal"]
    available = memory.get("MemAvailable", sum(memory.get(k, 0) for k in ("MemFree", "Buffers", "Cached")))
    sensors = [number(zone / "temp") for zone in Path("/sys/class/thermal").glob("thermal_zone*")
               if read(zone / "type").startswith("tsens_")]
    soc = max((v for v in sensors if v is not None), default=None)
    uptime = int(float(read("/proc/uptime").split()[0]))
    return cpu, {"cpu_percent": busy, "memory_used_mib": round(max(0, total - available) / 1024),
                 "memory_total_mib": round(total / 1024),
                 "soc_c": soc / 1000 if soc is not None and soc > 1000 else soc, "uptime_s": uptime}


class Monitor:
    def __init__(self):
        state = Path("/var/lib/jz07u-console")
        state.mkdir(mode=0o700, exist_ok=True)
        self.ledger = CellularTraffic(state / "traffic.json")
        self.boot_id = read("/proc/sys/kernel/random/boot_id")
        self.radio = None
        self.rates = None
        self.rate_sampled = 0
        self.cpu = None
        self.snapshot = None
        self.sampled = 0

    def cellular_rate(self):
        now = time.monotonic()
        if self.rates is not None and now - self.rate_sampled < RATE_INTERVAL:
            return self.rates
        cell = cellular_counters()
        online = any(line.split()[:2] == ["rmnet0", "00000000"]
                     for line in read("/proc/net/route").splitlines()[1:])
        down_rate = up_rate = None
        if online and all(value is not None for value in cell.values()):
            current = (cell["ifindex"], cell["down_bytes"], cell["up_bytes"], now)
            if self.radio and current[0] == self.radio[0] and now - self.radio[3] <= 8:
                down_rate, up_rate = [round(counter_delta(current[i], self.radio[i], True) /
                                            (now - self.radio[3]) / 1_000_000, 5) for i in (1, 2)]
            self.radio = current
        else:
            self.radio = None
        self.rates = {"online": online, "down_mb_s": down_rate, "up_mb_s": up_rate}
        self.rate_sampled = now
        return self.rates

    def refresh(self, force=False):
        rates = self.cellular_rate()
        now = time.monotonic()
        if not force and self.snapshot is not None and now - self.sampled < SAMPLE_INTERVAL:
            return
        battery = POWER / "battery"
        temp = number(battery / "temp")
        cap = number(battery / "capacity")
        cell = cellular_counters()
        if force:
            self.ledger.next_save = 0
        self.ledger.update(self.boot_id, cell, now)
        self.cpu, system = system_metrics(self.cpu)
        self.snapshot = {
            "cellular": {**cell, **rates},
            "battery": {"percent": cap if cap is not None and 0 <= cap <= 100 else None,
                        "temperature_c": temp / 10 if temp is not None else None,
                        "status": read(battery / "status") or None,
                        "usb_online": number(POWER / "usb/online") == 1},
            "wifi": hotspot(), "system": system,
        }
        self.sampled = now
        try:
            network_extra.sample(self.snapshot)
            maintenance_extra.observe(self.snapshot, self.boot_id, proxy_control.status(), network_extra.clock_offset)
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
            print("Extended sampling:", type(exc).__name__, flush=True)


class ConsoleServer(HTTPServer):
    def get_request(self):
        client, address = super().get_request()
        client.settimeout(2)
        return client, address

    def verify_request(self, request, address):
        return ipaddress.ip_address(address[0]) in NETWORK

    def service_actions(self):
        self.monitor.refresh()


class ConsoleHandler(BaseHTTPRequestHandler):
    def send_bytes(self, status, body, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-src 'self' http://192.0.2.10:18772; object-src 'none'; frame-ancestors 'self'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, status, data):
        self.send_bytes(status,json.dumps(data,ensure_ascii=False).encode(),"application/json; charset=utf-8")

    def serve(self, write):
        request = urlsplit(self.path)
        path = request.path
        if self.headers.get("Host") not in (ADDRESS, f"{ADDRESS}:8772"):
            return self.json(403,{"error":"无效的管理地址"})
        if write and self.headers.get("Origin") != f"http://{ADDRESS}:8772":
            return self.json(403,{"error":"请从控制台提交"})
        if self.headers.get("Sec-Fetch-Site") == "cross-site" and (write or path.startswith("/api/communication")):
            return self.json(403,{"error":"请从控制台访问"})
        if not write and path in self.server.assets:
            body,mime = self.server.assets[path]
            return self.send_bytes(200,body,mime)
        try:
            query = parse_qs(request.query,max_num_fields=12)
            if write:
                length = int(self.headers.get("Content-Length",0))
                if not 0 < length <= 16384:
                    raise ValueError("请求大小无效")
                item = json.loads(self.rfile.read(length))
                if not isinstance(item,dict):
                    raise ValueError("请求格式无效")
                if path == "/api/proxy":
                    action=item.get("action")
                    if type(item.get("value")) is not bool or not isinstance(action,str) or not (action=="enabled" or MAC.fullmatch(action)):
                        raise ValueError("设备选择无效")
                    proxy_control.change(action,item["value"])
                    result={"ok":True}
                elif path.startswith("/api/communication"):
                    result=communication_extra.post(path,item)
                elif path=="/api/proxy-plus":
                    result=proxy_extra.post(path,item)
                else:
                    if path=="/api/device-settings" and item.get("action")=="block" and item.get("blocked"):
                        device=proxy_control.prefs()["devices"].get(item.get("mac"),{})
                        if device.get("ip")==self.client_address[0]:
                            raise ValueError("请从其他管理设备操作")
                    result=network_extra.post(path,item)
            elif path == "/api/status":
                self.server.monitor.refresh()
                result=dict(self.server.monitor.snapshot,proxy=proxy_control.status(),viewer_ip=self.client_address[0])
                result["cellular"] = {**result["cellular"], **self.server.monitor.rates}
            elif path == "/api/cellular-rate":
                result = self.server.monitor.cellular_rate()
                if query.get("devices") == ["1"]:
                    result = {**result, "devices": network_extra.live_device_rates()}
            elif path == "/api/maintenance":
                result=maintenance_extra.timeline(int(query.get("hours",["24"])[0]),network_extra.clock_offset)
            elif path.startswith("/api/communication"):
                result=communication_extra.get(path,query)
            elif path=="/api/proxy-plus":
                result=proxy_extra.get(path,query)
            else:
                result=network_extra.get(path,query)
                if path=="/api/network-extra":
                    result["radio"]=communication_extra.radio_signal()
            self.json(200,result)
        except KeyError:
            self.json(404,{"error":"接口或记录不存在"})
        except (ValueError,TypeError,network_extra.ap.BlacklistError) as exc:
            self.json(400,{"error":str(exc)[:160]})
        except (OSError,subprocess.SubprocessError):
            self.json(503,{"error":"设备暂时未响应"})

    def do_GET(self):
        self.serve(False)

    def do_POST(self):
        self.serve(True)

    def log_message(self, *_):
        pass


def main():
    assets = {url: ((ROOT / name).read_bytes(), mime) for url, (name, mime) in ASSETS.items()}

    mime_types = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".png": "image/png"}
    for file in ROOT.iterdir():
        if file.suffix in mime_types:
            assets["/"+file.name]=(file.read_bytes(),mime_types[file.suffix])

    def stop(*_):
        raise SystemExit

    signal.signal(signal.SIGTERM, stop)
    with ConsoleServer((ADDRESS, 8772), ConsoleHandler) as server:
        monitor = Monitor()
        monitor.refresh()
        communication_extra.start(lambda: time.monotonic()+network_extra.clock_offset if network_extra.clock_offset is not None else time.time(),
                                  lambda: network_extra.clock_offset is not None)
        server.monitor = monitor
        server.assets = assets
        try:
            server.serve_forever(poll_interval=2)
        finally:
            monitor.refresh(force=True)
            network_extra.checkpoint()
            communication_extra.close()


if __name__ == "__main__":
    main()
