#!/bin/sh
set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
cd /opt/jz07u-console
/usr/bin/python3 -B thermal_control.py --apply </dev/null >>/run/jz07u-thermal.log 2>&1 &
while :; do
    if ip -4 addr show dev softap.0 2>/dev/null | grep -q 'inet 192\.168\.75\.1/'; then
        /usr/bin/python3 -B server.py || :
    fi
    sleep 10
done
