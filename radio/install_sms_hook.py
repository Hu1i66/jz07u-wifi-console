"""Install the passive SMS tap for the next dialer startup. Run on JZ07U."""
import ast
import os
import shutil
from pathlib import Path

p=Path('/usr/local/libexec/jz07u-cellular-dial.py')
s=p.read_text()
anchor='        if kind == 1 and token in NETWORK_EVENTS:'
if 'from ril_sms import accept as store_incoming_sms' not in s:
    if s.count(anchor)!=1:raise SystemExit('Unrecognized radio driver; left unchanged')
    hook='''        if kind == 1 and token == 1003:
            try:
                import sys
                if "/opt/jz07u-console" not in sys.path:
                    sys.path.insert(0, "/opt/jz07u-console")
                from ril_sms import accept as store_incoming_sms
                store_incoming_sms(self.conn, response[8:])
            except (OSError, ValueError, ImportError):
                pass
'''
    s=s.replace(anchor,hook+anchor);ast.parse(s)
    backup=p.with_suffix('.pre-console-sms.py')
    if not backup.exists():shutil.copy2(p,backup)
    tmp=p.with_suffix('.sms-new')
    tmp.write_text(s);shutil.copymode(p,tmp);os.replace(tmp,p)
