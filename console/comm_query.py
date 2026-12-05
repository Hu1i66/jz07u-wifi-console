"""An opt-in quota query, bound to the SIM that returned a numeric CMCC receipt."""
import json
import os
import select
import threading
import time

from cellular_traffic import save_json

lock = threading.Lock()
sending = False
wall_time = time.time
REPLY_WINDOW = 1800
PENDING = {'sending', 'waiting', 'unconfirmed', 'link', 'unrecognized'}


def state(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}


def status(path, sim):
    record = state(path)
    if not sim or record.get('sim') != sim:
        return {}
    result = record.get('result')
    if result in {'sending', 'waiting', 'unconfirmed'} and wall_time()-record.get('at',0) > REPLY_WINDOW:
        result = 'timeout'
    return {'daily':bool(record.get('daily')), 'verified':bool(record.get('verified')), 'result':result}


def read_until(fd, end, timeout):
    deadline = time.monotonic()+timeout
    data = bytearray()
    while len(data)<8192 and time.monotonic()<deadline:
        if not select.select([fd],[],[],max(0,deadline-time.monotonic()))[0]:break
        piece = os.read(fd,1024)
        if not piece:break
        data.extend(piece)
        if end in data:return bytes(data)
        if b'ERROR' in data:break
    raise RuntimeError('短信提交结果未确认')


def send(fd):
    # SMS-SUBMIT, destination 10086, GSM-7 encoded CXLL; 14 octets excluding SMSC.
    bits = sum(ord(char) << (i*7) for i,char in enumerate('CXLL'))
    pdu = bytes.fromhex('00 01 00 05 81 01 80 f6 00 00 04') + bits.to_bytes(4,'little')
    os.write(fd, f'AT+CMGS={len(pdu)-1}\r'.encode())
    try:
        read_until(fd,b'>',3)
        os.write(fd,pdu.hex().upper().encode()+b'\x1a')
        reply=read_until(fd,b'\r\nOK\r\n',30)
        if b'+CMGS:' not in reply:raise RuntimeError('短信网关未返回编号')
    finally:
        # ESC also exits an outstanding prompt after a transport interruption.
        os.write(fd,b'\x1b')


def request(path, sim, at_port, card_id, command, *, automatic=False):
    global sending
    if sim is None:raise ValueError('SIM 暂未识别')
    with lock:
        record=state(path)
        if record.get('sim')!=sim:record={'sim':sim}
        if sending:
            if automatic:return
            raise ValueError('查询正在发送')
        if automatic and not (record.get('daily') and record.get('verified')):return
        now=int(wall_time())
        if now-record.get('at',0)<(86400 if automatic else 300):
            if automatic:return
            raise ValueError('近期已请求查询，请稍后查看回执')
        # Persist the attempt before transmitting; a timeout or restart never resends it.
        record.update(at=now,result='sending',prior_id=record.get('latest_id'))
        save_json(path,record)
        sending=True
    def run():
        global sending
        try:
            with at_port() as fd:
                if card_id(fd)!=sim or not any(line.endswith(': 0') for line in command(fd,'AT+CMGF?')):
                    raise RuntimeError('SIM 或短信模式发生变化')
                imsi=command(fd,'AT+CIMI')
                if not any(s.startswith(('46000','46002','46004','46007','46008','46013')) and s.isdigit() for s in imsi):
                    raise RuntimeError('当前 SIM 非中国移动')
                send(fd)
            outcome='waiting'
        except (OSError,RuntimeError,ValueError):
            outcome='unconfirmed'
        finally:
            with lock:
                sending=False
                latest=state(path)
                if latest.get('sim')==sim and latest.get('at')==now and latest.get('result')=='sending':
                    latest['result']=outcome
                    save_json(path,latest)
    threading.Thread(target=run,daemon=True,name='cmcc-query').start()
    return {'result':'sending'}


def receipt(path,sim,balance,received_at):
    with lock:
        record=state(path)
        if record.get('sim') not in (None,sim):record={}
        if record.get('latest_id')==balance['id'] and not matches_query(record,balance['id'],received_at):return
        record.update(sim=sim,latest_id=balance['id'])
        if matches_query(record,balance['id'],received_at):
            record.update(result='received',verified=True)
        save_json(path,record)


def matches_query(record, identity, received_at):
    return (record.get('result') in PENDING and identity != record.get('prior_id')
            and 0 <= int(received_at.timestamp()) - int(record.get('at',0)) <= REPLY_WINDOW)


def non_numeric_receipt(path, sim, row, result):
    with lock:
        record = state(path)
        if (record.get('sim') == sim and matches_query(record,row['id'],row['received_at'])
                and record.get('reply_id') != row['id']):
            record.update(result=result,reply_id=row['id'])
            save_json(path,record)


def schedule(path,sim,enabled):
    with lock:
        record=state(path)
        if not sim or sim!=record.get('sim') or type(enabled) is not bool:
            raise ValueError('SIM 或开关无效')
        if enabled and not record.get('verified'):raise ValueError('请先查询一次并收到数值回执')
        record['daily']=enabled
        save_json(path,record)
    return {'daily':enabled}
