"""Run the local core on demand; detach hotspot forwarding before stopping it."""
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
sys.path.insert(0, '/opt/jz07u-console')
from cellular_traffic import save_json
from proxy_control import RUNTIME, prefs, register

ROOT = Path('/opt/jz07u-proxy')


def firewall(active, devices=()):
    subprocess.run(['/bin/sh', str(ROOT/'firewall.sh'), 'on' if active else 'off', *devices], check=True, timeout=12)


def probe():
    r = subprocess.run(['curl','-fsS','--noproxy','','--max-time','5','-x','http://127.0.0.1:17890',
                        'https://www.cloudflare.com/cdn-cgi/trace'],capture_output=True)
    return r.returncode == 0 and b'\nloc=' in r.stdout


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    core = last_status = None
    applied = None
    next_probe = next_register = 0
    healthy = False
    firewall(False)
    try:
        while True:
            now = time.monotonic()
            if now >= next_register:
                register()
                next_register = now + 10
            state = prefs()
            if core and core.poll() is not None:
                core = None
                healthy = False
            wanted = state['enabled']
            if wanted and core is None and now >= next_probe:
                core = subprocess.Popen([str(ROOT/'mihomo'), '-d',str(ROOT),'-f',str(ROOT/'config.yaml')],
                                        env=dict(os.environ,GOMAXPROCS='1',GOMEMLIMIT='36MiB'),
                                        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                time.sleep(.6)
            if wanted and core and now >= next_probe:
                healthy = probe()
                next_probe = now + (60 if healthy else 20)
            active = bool(wanted and core and healthy)
            selected = tuple(sorted(mac for mac,d in state['devices'].items() if d['proxy'])) if active else ()
            target = (active, selected)
            if applied != target:
                firewall(active, selected)
                applied = target
            if not wanted:
                if core:
                    core.terminate()
                    core.wait(timeout=8)
                    core = None
                healthy = False
                next_probe = 0
            result = {'active':active,'detail':'代理已就绪' if active else '出口探测中 · 暂时直连' if wanted else '直连'}
            if result != last_status:
                save_json(RUNTIME, result)
                last_status = result
            time.sleep(1)
    finally:
        firewall(False)
        save_json(RUNTIME, {'active': False, 'detail':'直连'})
        if core and core.poll() is None:
            core.terminate()

if __name__ == '__main__':
    main()
