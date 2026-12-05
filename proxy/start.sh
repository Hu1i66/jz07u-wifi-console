#!/bin/sh
cd /opt/jz07u-proxy || exit 1
while :; do
    /usr/bin/python3 -B worker.py
    sleep 4
done
