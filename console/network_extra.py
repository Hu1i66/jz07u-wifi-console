"""JZ07U network policy and low-frequency usage checkpoints."""
import datetime as dt
import email.utils
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request
import urllib.error
from pathlib import Path

import jz_hotspot as ap
from jz_limits import DeviceLimits, device_mac
from jz_speed import SpeedTest
from cellular_traffic import counter_wrapped, counter_delta, save_json
from proxy_control import BASE, prefs

BJ = dt.timezone(dt.timedelta(hours=8))
MODEL = 'rmnet0'
LEDGER = BASE / 'network-ledger.json'
QUOTA = BASE / 'sim-quota.json'
PROFILES = BASE / 'sim-profiles.json'
NAMES = BASE / 'device-names.json'
hotspot = ap.Hotspot(ap.CONFIG, ap.restart_hostapd, ap.verify_hostapd, trial=ap.TRIAL)
limits = DeviceLimits()
speed = SpeedTest()
ledger = None
snapshot = {}
rates = {}
clock_offset = None
latency_ms = None
next_probe = next_clock = next_save = 0
probing = False
tracked = None
recheck = 0
usage_error = None
settings_error = None
ap_cache = {}
cache_until = 0
counter_sample = None
DEVICE_RATE_INTERVAL = 2
chains = ('JZ_USE_DOWN', 'JZ_USE_UP')
boot = None


def read_json(file, default):
    try:
        return json.loads(file.read_text())
    except FileNotFoundError:
        return default


def ipt(*args, check=True):
    env = dict(os.environ, LD_LIBRARY_PATH='/system/vendor/lib:/system/lib')
    r = subprocess.run(['/system/bin/iptables', '-t', 'mangle', *args], env=env,
                       capture_output=True, text=True, timeout=3)
    if check and r.returncode:
        raise OSError('蜂窝分设备计数规则不可用')
    return r


def counters(devices, now):
    global tracked, recheck
    addresses = {str(ipaddress.IPv4Address(v['ip'])): m for m, v in devices.items() if device_mac(m)}
    if addresses != tracked or now >= recheck:
        for chain in chains:
            if ipt('-S', chain, check=False).returncode:
                ipt('-N', chain)
        def ensure(chain, *rule):
            if ipt('-C', chain, *rule, check=False).returncode:
                ipt('-I', chain, '1', *rule)
        for chain,rule in [
                ('FORWARD',['-i',MODEL,'-o','softap.0','-j',chains[0]]),
                ('FORWARD',['-i','softap.0','-o',MODEL,'-j',chains[1]]),
                ('INPUT',['-i','softap.0','-m','mark','--mark','0x7500/0xff00','-j',chains[1]]),
                ('OUTPUT',['-o','softap.0','!','-s','192.168.75.0/24','-j',chains[0]])]:
            ensure(chain,*rule)
        for ip in addresses:
            ensure(chains[0], '-d', ip, '-j', 'RETURN')
            ensure(chains[1], '-s', ip, '-j', 'RETURN')
        tracked = addresses
        recheck = now + 600
    return read_device_counters(addresses, now)


def read_device_counters(addresses, now):
    global counter_sample, rates
    if counter_sample is not None and addresses == counter_sample[0] and now - counter_sample[1] < DEVICE_RATE_INTERVAL:
        return counter_sample[2]

    # One read-only query returns both counting chains with the same sample boundary.
    raw = {}
    direction = None
    seen = set()
    for row in ipt('-n','-v','-x','-L').stdout.splitlines():
        fields = row.split()
        if len(fields) >= 2 and fields[0] == 'Chain':
            direction = chains.index(fields[1]) if fields[1] in chains else None
            if direction is not None:
                seen.add(direction)
        elif direction is not None and len(fields) >= 9 and fields[2] == 'RETURN':
            ip = fields[8 if direction == 0 else 7]
            if ip in addresses:
                raw.setdefault(addresses[ip],[None,None])[direction] = int(fields[1])
    if len(seen) != len(chains):
        raise OSError('分设备计数链暂不可读')
    raw = {mac: pair for mac,pair in raw.items() if None not in pair}
    rates = {}
    if counter_sample is not None:
        old_addresses, old_tick, old_raw = counter_sample
        elapsed = now - old_tick
        if 0 < elapsed <= 60:
            for ip, mac in addresses.items():
                if old_addresses.get(ip) != mac or mac not in raw or mac not in old_raw:
                    continue
                rates[mac] = [counter_delta(v, p, True) / elapsed / 1e6
                              if v >= p or counter_wrapped(v,p) else None
                              for v,p in zip(raw[mac],old_raw[mac])]
    counter_sample = (addresses, now, raw)
    return raw


def live_device_rates():
    if not tracked:
        return {}
    try:
        read_device_counters(tracked, time.monotonic())
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    return rates


def probe(clock):
    global clock_offset, latency_ms, probing, next_clock
    try:
        start = time.monotonic()
        with socket.create_connection(('223.5.5.5',443),timeout=2):
            latency_ms = round((time.monotonic()-start)*1000)
    except OSError:
        latency_ms = None
    try:
        if clock:
            req = urllib.request.Request('https://www.cloudflare.com/cdn-cgi/trace',method='HEAD',
                                         headers={'Cache-Control':'no-cache'})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                response = opener.open(req,timeout=5)
            except urllib.error.HTTPError as error:
                response = error
            with response as r:
                stamp = email.utils.parsedate_to_datetime(r.headers['Date']).timestamp()
            if stamp > 1704067200:
                clock_offset = stamp-time.monotonic()
                next_clock = time.monotonic()+1800
    except (OSError, TypeError, ValueError):
        pass
    finally:
        probing = False


def sample(data):
    global snapshot, ledger, boot, next_save, next_probe, probing, usage_error, settings_error
    global cache_until
    snapshot = data
    tick = time.monotonic()
    if not probing and tick >= next_probe:
        probing = True
        next_probe = tick+30
        threading.Thread(target=probe,args=(tick>=next_clock,),daemon=True).start()
    if ledger is None:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        ledger = read_json(LEDGER, {'days':{},'base':None,'raw':{},'boot':boot,'all':{}})
        limits.restore()
        try: hotspot.recover()
        except (ValueError,OSError,ap.BlacklistError) as exc: settings_error = str(exc)
    if data.get('wifi',{}).get('online'):
        try:
            if hotspot.sync_coverage(): cache_until = 0
        except (ValueError,OSError): pass
    devices = prefs()['devices']
    try:
        raw = counters(devices,tick)
        usage_error = None
    except (OSError,subprocess.SubprocessError,ValueError):
        raw = None
        usage_error = '分设备计数暂不可读'
    if clock_offset is None:
        return
    stamp = tick+clock_offset
    day = dt.datetime.fromtimestamp(stamp,BJ).date().isoformat()
    cell = data['cellular']
    total = [cell.get('down_bytes'),cell.get('up_bytes')]
    if None in total or cell.get('traffic_status')=='unavailable': return
    from communication_extra import current_sim
    sim_record = None
    if current_sim:
        sim_record = ledger.setdefault('sims',{}).setdefault(current_sim,{'total':0,'points':[]})
    if sim_record and current_sim == ledger.get('sim') and ledger['base']:
        sim_record['total'] += sum(max(0,n-old) for n,old in zip(total,ledger['base']))
    ledger['sim'] = current_sim
    if sim_record:
        sim_points=sim_record['points']
        if not sim_points or stamp-sim_points[-1][0] >= 300:
            sim_points.append([int(stamp),sim_record['total']])
            sim_record['points']=[point for point in sim_points if point[0]>stamp-7*86400]
    entry = ledger['days'].setdefault(day,{'date':day,'down':0,'up':0,'devices':{}})
    # A long sampling gap straddling midnight cannot be attributed to either day.
    allocate = ledger.get('date') == day or 0 <= stamp-ledger.get('stamp',0) <= 60
    if ledger['base'] is not None and allocate:
        for i,field in enumerate(('down','up')):
            entry[field] += max(0,total[i]-ledger['base'][i])
    if raw is not None:
        same = ledger.get('boot') == boot
        for mac,val in raw.items():
            previous = ledger['raw'].get(mac,[0,0])
            pair = [v-p if same and v>=p else v for v,p in zip(val,previous)]
            lifetime = ledger['all'].setdefault(mac,[0,0])
            daily = entry['devices'].setdefault(mac,[0,0])
            for i in (0,1):
                lifetime[i] += pair[i]
                if allocate: daily[i] += pair[i]
        ledger.update(raw=raw,boot=boot)
    ledger.update(base=total,date=day,stamp=stamp)
    if tick >= next_save:
        save_json(LEDGER,ledger)
        next_save = tick + 60


def checkpoint():
    if ledger is not None and ledger.get('base') is not None: save_json(LEDGER,ledger)


def summary():
    global ap_cache,cache_until
    if not ledger: raise ValueError('正在采样')
    day = ledger.get('date')
    entries = ledger['days']
    today = entries.get(day)
    month = None
    if today:
        month={'date':day[:7],'down':0,'up':0,'devices':{}}
        for date, row in entries.items():
            if not date.startswith(day[:7]): continue
            for field in ('down','up'): month[field]+=row[field]
            for mac, pair in row['devices'].items():
                val=month['devices'].setdefault(mac,[0,0])
                for i in (0,1): val[i]+=pair[i]
    from communication_extra import current_sim
    profiles=read_json(PROFILES,{})
    profile=profiles.get(current_sim,{})
    display={k:v for k,v in profile.items() if k!='phone'}
    if profile.get('phone'):display['phone_mask']=profile['phone'][:3]+'****'+profile['phone'][-4:]
    display['identified']=bool(current_sim)
    sim_record=ledger.get('sims',{}).get(current_sim,{})
    quota=read_json(QUOTA,{}).get(current_sim,{})
    if not day or quota.get('month')!=day[:7]: quota={}
    try:
        from communication_extra import carrier_quota
        receipt=carrier_quota()
    except (ImportError,OSError,ValueError):
        receipt=None
    if receipt and day:
        stamp=dt.datetime.fromisoformat(receipt['observed_at'].replace('Z','+00:00')).timestamp()
        if dt.datetime.fromtimestamp(stamp,BJ).strftime('%Y-%m')==day[:7] and stamp>quota.get('at',0):
            points=sim_record.get('points',[])
            prior=[p for p in points if p[0]<=stamp]
            point=prior[-1] if prior else (points[0] if points else None)
            quota={'source':'运营商回执','kind':receipt['kind'],'bytes':receipt['bytes'],'at':stamp,
                   'partial':not prior,'anchor':point[1] if point else sim_record.get('total',0)}
    if quota and ledger.get('base'):
        quota['estimated']=max(0,quota['bytes']-max(0,sim_record.get('total',0)-quota['anchor']))
    names=read_json(NAMES,{})
    clients=prefs()['devices']
    if time.monotonic() >= cache_until:
        blocked, err=hotspot.read_blacklist()
        ap_cache={'blocked':blocked,'error':err,'hotspot':hotspot.read()}
        cache_until=time.monotonic()+30
    blocked,err=ap_cache['blocked'],ap_cache['error']
    online={x['mac'] for x in (snapshot.get('wifi',{}).get('clients') or [])}
    from communication_extra import radio_signal
    radio=radio_signal()
    devices={}
    for mac, item in clients.items():
        pair=ledger['all'].get(mac,[0,0]); rate=rates.get(mac,[None,None])
        devices[mac]=dict(item,online=mac in online,name=names.get(mac) or item.get('name'),down=pair[0],up=pair[1],
                          down_mb_s=rate[0],up_mb_s=rate[1],blocked=mac in blocked,
                          limits=limits.read()['limits'].get(mac,{}))
    return dict(today=today,month=month,days=[entries[d] for d in sorted(entries,reverse=True)[:7]],
                devices=devices,quota=quota,profile=display,hotspot=ap_cache['hotspot'],latency_ms=latency_ms,radio=radio,
                usage_error=usage_error or (None if day else '正在校准设备时间'),acl_error=err or settings_error)


def get(path,query=None):
    if path=='/api/network-extra':return summary()
    if path=='/api/speed-test':return speed.read()
    raise KeyError(path)


def post(path,body):
    global cache_until
    if path in ('/api/speed-test','/api/speed-test/cancel'):
        status,data=speed.start(body.get('path')) if path=='/api/speed-test' else speed.cancel()
        if status>=400:raise ValueError(data.get('error','测速未执行'))
        return data
    if path in ('/api/sim-quota','/api/sim-quota/website'):
        value=float(body['gb'])
        if not math.isfinite(value) or not 0<=value<=100000:raise ValueError('请输入有效余量')
        if not ledger or ledger.get('base') is None: raise ValueError('请等待首次有效采样')
        from communication_extra import current_sim
        if not current_sim or ledger.get('sim')!=current_sim:raise ValueError('正在读取当前 SIM，请稍后再试')
        usage=ledger['sims'][current_sim]
        quotas=read_json(QUOTA,{})
        entry={'month':ledger['date'][:7],'source':'手动录入','at':ledger['stamp'],
               'bytes':round(value*1024**3),'anchor':usage['total']}
        if path.endswith('/website'):
            phone=read_json(PROFILES,{}).get(current_sim,{}).get('phone')
            if not phone or body.get('account') != phone[:2]+'******'+phone[-3:]:
                raise ValueError('官网账户与当前 SIM 档案不一致')
            shared=float(body['shared_gb'])
            observed=dt.datetime.fromisoformat(body['observed_at'])
            if observed.tzinfo is None or not 0 <= shared <= value:
                raise ValueError('官网余量来源信息无效')
            stamp=observed.timestamp()
            if (observed.astimezone(BJ).strftime('%Y-%m') != entry['month']
                    or not -30 <= ledger['stamp']-stamp <= 1800):
                raise ValueError('请刷新官网后再同步最新余量')
            if stamp <= quotas.get(current_sim,{}).get('at',0):
                raise ValueError('管理台已有同时间或更新的余量')
            prior=next((point for point in reversed(usage['points']) if point[0]<=stamp),None)
            if stamp >= ledger['stamp']-10:
                prior=[ledger['stamp'],usage['total']]
            if prior is None:
                raise ValueError('当前 SIM 的用量基准暂未覆盖官网查询时间')
            entry.update(source='运营商官网',kind='general_shared' if shared else 'general',
                         at=stamp,anchor=prior[1],shared_bytes=round(shared*1024**3))
        quotas[current_sim]=entry
        save_json(QUOTA,quotas)
    elif path=='/api/sim-profile':
        from communication_extra import current_sim
        if not current_sim:raise ValueError('当前 SIM 暂未识别')
        name=body.get('name','').strip()
        phone=body.get('phone','').strip()
        if len(name)>40 or any(ord(c)<32 for c in name):raise ValueError('请输入有效名称')
        if phone and not re.fullmatch(r'\+?\d{6,16}',phone):raise ValueError('请输入有效号码')
        profiles=read_json(PROFILES,{})
        item=profiles.setdefault(current_sim,{})
        item['name']=name
        if phone:item['phone']=phone
        save_json(PROFILES,profiles)
    elif path=='/api/hotspot':
        if not hotspot.apply(name=body.get('name'),password=body.get('password',''),channel=body.get('channel'),
                             max_devices=body.get('max_devices'),hidden=body.get('hidden')):
            raise ValueError('热点设置未通过实机回读，已尝试恢复原配置')
    elif path=='/api/hotspot/coverage':
        hotspot.set_coverage(body.get('mode'))
    elif path=='/api/device-settings':
        mac=body.get('mac')
        if not device_mac(mac) or mac not in prefs()['devices']:raise ValueError('未登记的设备')
        action=body.get('action')
        if action=='block': hotspot.set_blocked(mac,body.get('blocked'))
        elif action=='limits':
            code,r=limits.set(mac,body.get('down_mb_s'),body.get('up_mb_s'))
            if code>=400:raise ValueError(r['error'])
        elif action=='name':
            name=body.get('name')
            if not isinstance(name,str) or len(name)>64 or any(ord(c)<32 for c in name):raise ValueError('设备名称无效')
            names=read_json(NAMES,{});names[mac]=name.strip();save_json(NAMES,names)
        else:raise ValueError('未知设备操作')
    else:raise KeyError(path)
    cache_until=0
    return {'ok':True}
