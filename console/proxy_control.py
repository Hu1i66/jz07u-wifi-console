"""Local proxy preferences. The panel and the console share the same file lock."""
import fcntl
import json
import os
from pathlib import Path
from cellular_traffic import save_json

BASE = Path('/var/lib/jz07u-console')
PREFS = BASE / 'proxy.json'
RUNTIME = Path('/run/jz07u-proxy-status.json')
LEASES = Path('/run/jz07u-hotspot/leases')
HOSTS = BASE / 'dhcp-hosts'


def prefs():
    if not PREFS.exists():
        return {'enabled': False, 'devices': {}}
    return json.loads(PREFS.read_text())


def change(action, value=None):
    with (BASE / 'proxy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = prefs()
        if action == 'toggle':
            data['enabled'] = not data['enabled']
        elif action == 'enabled':
            data['enabled'] = value
        elif action in data['devices']:
            data['devices'][action]['proxy'] = value
        else:
            raise ValueError('设备尚未登记')
        save_json(PREFS, data)


def register():
    import ipaddress
    import re
    try:
        lines = LEASES.read_text().splitlines()
    except FileNotFoundError:
        return
    with (BASE / 'proxy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = prefs()
        clients = data['devices']
        taken = {item['ip'] for item in clients.values()}
        changed = False
        for line in lines:
            parts = line.split()
            if len(parts) < 4:
                continue
            mac, ip, name = parts[1].lower(), parts[2], parts[3]
            if not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac):
                continue
            if mac in clients or ip in taken or ipaddress.ip_address(ip) not in ipaddress.ip_network('192.168.75.0/24'):
                continue
            clients[mac] = {'ip': ip, 'name': name if name != '*' else '', 'proxy': False}
            taken.add(ip)
            changed = True
        if changed:
            save_json(PREFS, data)
        content = ''.join(f"{mac},{item['ip']}\n" for mac, item in clients.items())
        if not HOSTS.exists() or HOSTS.read_text() != content:
            tmp = HOSTS.with_suffix('.new')
            tmp.write_text(content)
            os.replace(tmp, HOSTS)
            import signal
            pidfile = Path('/run/jz07u-hotspot/dnsmasq.pid')
            if pidfile.exists():
                pid = int(pidfile.read_text())
                if Path(f'/proc/{pid}/comm').read_text().strip() == 'dnsmasq':
                    os.kill(pid, signal.SIGHUP)


def status():
    data = prefs()
    try:
        runtime = json.loads(RUNTIME.read_text())
    except (OSError, ValueError):
        runtime = {}
    return dict(data, active=runtime.get('active', False), detail=runtime.get('detail', '直连'))
