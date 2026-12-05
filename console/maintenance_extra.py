"""Small persistent transition log, with boot-relative timestamps until time sync."""
import json
import time
from pathlib import Path

from cellular_traffic import save_json

PATH = Path('/var/lib/jz07u-console/maintenance-history.json')
NAMES = {'cell': ('蜂窝连接恢复','蜂窝连接中断'), 'wifi': ('热点开始广播','热点停止广播'),
         'power': ('接入外部电源','切换到电池供电'), 'proxy': ('代理出口可用','热点回到直连')}
state = None


def observe(snapshot, boot, proxy, offset):
    global state
    if state is None:
        try:
            state = json.loads(PATH.read_text())
        except FileNotFoundError:
            state = {'boot': '', 'values': {}, 'events': []}
    events = state['events']
    count = len(events)
    tick = time.monotonic()
    new_boot = boot != state['boot']

    def record(kind, title, detail='', at=tick):
        events.append(dict(kind=kind,title=title,detail=detail,boot=boot,tick=at,
                           time=int(offset+at) if offset is not None else None))

    if new_boot:
        state.update(boot=boot, values={})
        record('boot','设备启动',at=0)
    values = {'cell':snapshot['cellular']['online'], 'wifi':snapshot['wifi']['online'],
              'power':snapshot['battery']['usb_online'], 'proxy':proxy['active']}
    for key,value in values.items():
        if value is None: continue
        old = state['values'].get(key)
        if old != value:
            record(key,NAMES[key][0 if value else 1], '首次观测' if old is None else '')
            state['values'][key] = value
    anchored = False
    if offset is not None:
        for event in events:
            if event['boot']==boot and event['time'] is None:
                event['time']=int(offset+event['tick'])
                anchored=True
    if count != len(events) or anchored:
        state['events'] = events[-1024:]
        save_json(PATH,state)


def timeline(hours, offset):
    if hours not in (24,168):
        raise ValueError('请选择 24 小时或 7 天')
    since = offset + time.monotonic() - hours*3600 if offset is not None else None
    history = state or {'events':[],'values':{},'boot':''}
    rows = [e for e in reversed(history['events']) if
            (e['time'] is None and e['boot']==history['boot'])
            or (e['time'] is not None and (since is None or e['time']>=since))]
    return {'events': rows,'current':history['values'],'clock':{'synced':offset is not None}}
