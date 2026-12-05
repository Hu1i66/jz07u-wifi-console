"""Persist unsolicited RIL SMS before acknowledging to the modem; no new RIL socket."""
import hashlib
import os
import struct
import time
from pathlib import Path

SPOOL = Path('/var/lib/jz07u-console/ril-sms')


def accept(conn, payload):
    if len(payload)<6:return
    count,=struct.unpack_from('<i',payload)
    if count<2 or count>1024 or count%2 or len(payload)<4+2*count:return
    try:
        pdu=bytes.fromhex(payload[4:4+2*count].decode('utf-16-le'))
    except (ValueError,UnicodeError):
        return
    if len(pdu)*2!=count:return
    SPOOL.mkdir(parents=True,mode=0o700,exist_ok=True)
    stem=hashlib.sha256(pdu).hexdigest()
    path=SPOOL/(stem+'.pdu')
    if not path.exists():
        tmp=SPOOL/(stem+'.part')
        with open(tmp,'wb',opener=lambda filename, flags:os.open(filename,flags,0o600)) as f:
            f.write(pdu);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
        d=os.open(SPOOL,os.O_DIRECTORY)
        try:os.fsync(d)
        finally:os.close(d)
    # Use an independent serial; never change the dialer's outstanding transaction.
    serial=0x70000000|(time.monotonic_ns()&0x0fffffff)
    parcel=struct.pack('<iiiii',37,serial,2,1,0)
    conn.sendall(struct.pack('>I',len(parcel))+parcel)
