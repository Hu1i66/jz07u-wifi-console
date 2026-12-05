"""JZ07U SIM records. The AT channel is separate from the dialer's RIL socket."""
import csv
import fcntl
import hashlib
import json
import os
import re
import select
import sqlite3
import termios
import threading
import time
import tty
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import comm_query
from cellular_traffic import save_json
from comm_bark import BarkNotifications
from comm_decode import BEIJING, _incoming, carrier_reading
from comm_store import CommunicationStore

BASE = Path('/var/lib/jz07u-console')
BARK = BASE / 'bark.json'
QUERY = BASE / 'carrier-query.json'
PORT = '/dev/smd7'
stop = threading.Event()
worker = store = bark = None
sources = {'sms': 'starting', 'calls': 'starting'}
current_sim = None
wall_time = time.time
clock_ready = lambda: False
latest_balance = None
radio = {}


@contextmanager
def at_port():
    fd = os.open(PORT, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        saved = termios.tcgetattr(fd)
        try:
            tty.setraw(fd, termios.TCSANOW)
            yield fd
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
    finally:
        os.close(fd)


def command(fd, cmd, timeout=2):
    termios.tcflush(fd, termios.TCIFLUSH)
    os.write(fd, (cmd + '\r').encode('ascii'))
    deadline = time.monotonic() + timeout
    buf = bytearray()
    while time.monotonic() < deadline and len(buf) < 128 * 1024:
        if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
            break
        part = os.read(fd, 4096)
        if not part:
            break
        buf.extend(part)
        if re.search(rb'(?:^|[\r\n])(?:OK|ERROR|\+CM[ES] ERROR:[^\r\n]*)\r?\n', buf):
            lines = buf.decode('ascii','replace').splitlines()
            if 'OK' not in map(str.strip, lines):
                raise RuntimeError('基带未接受读取指令')
            return [line.strip() for line in lines if line.strip() and line.strip() not in (cmd, 'OK')]
    raise TimeoutError('基带读取超时')


def card_id(fd):
    for line in command(fd, 'AT+ICCID'):
        digits = re.search(r'(?<!\d)\d{18,22}(?!\d)', line)
        if digits:
            return hashlib.sha256(digits[0].encode()).hexdigest()
    raise ValueError('SIM 暂未识别')


def records(fd):
    if not any(line.endswith(': 0') for line in command(fd, 'AT+CMGF?')):
        raise RuntimeError('短信编码模式暂不支持')
    line = next((line for line in command(fd, 'AT+CPMS?') if line.startswith('+CPMS:')), '')
    slots = re.findall(r'"([A-Z]+)"\s*,\s*(\d+)\s*,\s*\d+',line)
    if len(slots) != 3:
        raise RuntimeError('短信存储暂不可读')
    original = slots[0][0]
    output = []
    selected = original
    try:
        for mem in dict.fromkeys((original, slots[2][0])):
            if mem != selected:
                command(fd, f'AT+CPMS="{mem}"')
                selected = mem
            used = next(int(n) for slot, n in slots if slot == mem)
            if not used:
                continue
            lines = command(fd, 'AT+CMGL=4', 5)
            for header, data in zip(lines,lines[1:]):
                if not re.match(r'^\+CMGL:\s*\d+\s*,\s*[01]\s*,', header) or not re.fullmatch(r'(?:[0-9A-Fa-f]{2})+',data):
                    continue
                decoded = _incoming(bytes.fromhex(data))
                if decoded:
                    output.append(dict(decoded, storage=1 if mem=="ME" else 0))
    finally:
        if selected != original:
            command(fd, f'AT+CPMS="{original}"')
    return output


def calls(fd):
    result = []
    for line in command(fd, 'AT+CLCC'):
        if not line.startswith('+CLCC:'):
            continue
        fields = next(csv.reader([line.partition(':')[2]], skipinitialspace=True))
        if len(fields) < 5 or fields[1] != '1' or fields[3] != '0':
            continue
        state = {'4':'ringing','5':'ringing','0':'answered','1':'answered'}.get(fields[2])
        if state:
            result.append(dict(call_id=fields[0], state=state, number=fields[5] if len(fields)>5 else None))
    return result


def refresh_balance(sim):
    global latest_balance
    now = datetime.fromtimestamp(wall_time(),BEIJING)
    since = now.replace(day=1,hour=0,minute=0,second=0,microsecond=0)
    balance = unresolved = None
    for row in store.carrier_replies(sim,since):
        result = carrier_reading(row['text'], row['received_at'])
        if result:
            kind, amount_mb, when, _ = result
            if since <= when <= now:
                balance = {'bytes':round(amount_mb*1024**2),'observed_at':when.isoformat(),
                           'kind':kind,'id':row['id'],'sim':sim}
                comm_query.receipt(QUERY,sim,balance,row['received_at'])
                break
        elif unresolved is None:
            message = row['text']
            if '查询流量使用详情' in message and 'https://dx.10086.cn/' in message:
                unresolved = (row, 'link')
            elif '这个问题难倒' in message:
                unresolved = (row, 'unrecognized')
    if unresolved:
        comm_query.non_numeric_receipt(QUERY,sim,*unresolved)
    latest_balance = balance


def carrier_quota():
    balance = latest_balance
    if balance and balance['sim'] == current_sim:
        return balance.copy()


def radio_signal():
    if time.monotonic()-radio.get('sampled_monotonic',-1000) > 90:
        return {'dbm':None, 'operator':None, 'sampled_monotonic':0}
    return radio.copy()


def sample_radio(fd):
    result = {'dbm':None,'operator':None,'sampled_monotonic':time.monotonic()}
    try:
        reply = ' '.join(command(fd, 'AT$QCRSRP?'))
        value = re.search(r'"(-[0-9.]+)"', reply)
        if value and -156 <= float(value[1]) <= -30:
            result['dbm'] = round(float(value[1]))
        reply = ' '.join(command(fd, 'AT+COPS?'))
        operator = re.search(r'\+COPS:\s*\d+,\d+,"([^"]{1,64})"', reply)
        if operator:result['operator'] = ' '.join(operator[1].split())
    except (OSError,RuntimeError,ValueError):
        pass
    radio.update(result)


def import_pending(sim):
    for path in (BASE/'ril-sms').glob('*.pdu'):
        record = _incoming(path.read_bytes())
        if record:
            # The SIM identity at PDU receipt is unknown across reboot/SIM swap.
            # Only bind a recent PDU when the same SIM was sampled before receipt.
            received = path.stat().st_mtime
            observed = sim_observed_since
            owner = sim if observed and observed <= received else 'unknown'
            store.record_sms(owner, '当前 SIM' if owner==sim else 'SIM 未确认', [record])
        path.unlink()


sim_observed_since = None


def collect():
    global current_sim, sim_observed_since
    next_sms = 0
    continuous = False
    while not stop.is_set():
        try:
            with at_port() as fd:
                if time.monotonic() >= next_sms:
                    next_sms = time.monotonic()+30
                    sample_radio(fd)
                    try:
                        sim = card_id(fd)
                        if sim != current_sim:
                            continuous = False
                            sim_observed_since = time.time()
                        current_sim = sim
                        messages = records(fd)
                        store.record_sms(sim, '当前 SIM', messages,
                                         sim_observed_since=sim_observed_since + wall_time()-time.time())
                        import_pending(sim)
                        refresh_balance(sim)
                        sources['sms'] = 'ready'
                    except (ValueError, RuntimeError, OSError):
                        sources['sms'] = 'unavailable'
                        current_sim = None
                samples = calls(fd)
                if current_sim:
                    store.record_calls(current_sim, '当前 SIM', samples, datetime.fromtimestamp(wall_time(),timezone.utc), continuous=continuous)
                    continuous = True
                sources['calls'] = 'ready' if current_sim else 'unavailable'
            if clock_ready() and current_sim and current_sim == comm_query.state(QUERY).get('sim'):
                comm_query.request(QUERY,current_sim,at_port,card_id,command,automatic=True)
            for event in store.pending_notices():
                bark.notify(event['id'], event['kind'], event['sim_name'],
                            datetime.fromtimestamp(event['received'],timezone.utc), number=event['number'])
                store.notice_handed_off(event['kind'],event['id'])
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            sources['calls'] = 'busy' if isinstance(error, BlockingIOError) else 'unavailable'
            continuous = False
        stop.wait(3)


def start(clock=None, synced=None):
    global worker,store,bark,wall_time,clock_ready
    clock_ready = synced or (lambda: False)
    wall_time = clock or time.time
    comm_query.wall_time = wall_time
    if worker and worker.is_alive():
        return
    BASE.mkdir(mode=0o700,parents=True,exist_ok=True)
    store = CommunicationStore(BASE/'communication.sqlite')
    bark = BarkNotifications(BASE/'bark.sqlite', BARK)
    bark.start()
    stop.clear()
    worker = threading.Thread(target=collect, name='sim-events', daemon=True)
    worker.start()


def close():
    stop.set()
    if worker:
        worker.join(timeout=8)
    if bark:
        bark.close()


def get(path,query=None):
    if not store:
        raise ValueError('通信采集尚未启动')
    if path == '/api/communication':
        return {'sources': dict(sources), 'bark': bark.status(), 'balance':carrier_quota(),
                'query':comm_query.status(QUERY,current_sim)}
    if path in ('/api/communication/sms','/api/communication/calls'):
        params = query or {}
        def value(key,default):
            field = params.get(key,default)
            return field[0] if isinstance(field,list) else field
        phrase = str(value('query',''))[:128]
        page = int(value('page',1))
        if not 1 <= page <= 10000:raise ValueError('页码无效')
        return store.list_events('sms' if path.endswith('sms') else 'call',phrase,page,25)
    if path.startswith('/api/communication/sms/') and re.fullmatch('[0-9a-f]{64}',path.rsplit('/',1)[1]):
        result = store.sms_detail(path.rsplit('/',1)[1])
        if result:return result
    raise KeyError(path)


def post(path,body):
    if path == '/api/communication/quota/query':
        return comm_query.request(QUERY,current_sim,at_port,card_id,command)
    if path == '/api/communication/quota/daily':
        return comm_query.schedule(QUERY,current_sim,body.get('enabled'))
    if path == '/api/communication/sms/read':
        return {'is_read':store.mark_read(body.get('id',''))}
    if path == '/api/communication/bark/settings':
        result,data = bark.set_enabled(body.get('kind'),body.get('enabled'))
    elif path == '/api/communication/bark/test':
        result,data = bark.test()
    elif path == '/api/communication/bark/config':
        match = re.fullmatch(r'https://api\.day\.app/([A-Za-z0-9_-]{10,128})/?', body.get('url',''))
        if not match: raise ValueError('请输入手机 Bark 中的 api.day.app 推送地址')
        with bark.config_lock:
            save_json(BARK,{'server_url':'https://api.day.app','device_key':match[1],
                            'sms_enabled':False,'call_enabled':False})
        return bark.status()
    else:raise KeyError(path)
    if result>=400:raise ValueError(data.get('error','操作未完成'))
    return data
