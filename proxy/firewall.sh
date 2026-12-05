#!/bin/sh
# Only packets forwarded from selected hotspot MACs enter these chains.
set -eu
ipt() { LD_LIBRARY_PATH=/system/vendor/lib:/system/lib /system/bin/iptables "$@"; }
ap=softap.0
gw=192.168.75.1
chain=JZ_PROXY
detach() {
    for table in nat mangle; do
        if ipt -t "$table" -C PREROUTING -i "$ap" -j "$chain" 2>/dev/null; then
            ipt -t "$table" -D PREROUTING -i "$ap" -j "$chain"
        fi
    done
}
# The proxy ports are for kernel-delivered packets, never explicit LAN connections.
for proto in tcp udp; do
    for port in 17853 17894; do
        guard() {
            ipt "$1" INPUT -i "$ap" -d "$gw" -p "$proto" --dport "$port" -m conntrack --ctorigdstport "$port" -j DROP
        }
        guard -C 2>/dev/null || guard -I
    done
done
detach
[ "$1" = on ] || exit 0
shift
for table in nat mangle; do
    ipt -t "$table" -N "$chain" 2>/dev/null || ipt -t "$table" -F "$chain"
done
ip route replace local 0.0.0.0/0 dev lo table 175
ip rule show | grep -q 'fwmark 0x7500/0xff00 lookup 175' || ip rule add pref 11750 fwmark 0x7500/0xff00 lookup 175
for net in 0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/4 240.0.0.0/4; do
    ipt -t mangle -A "$chain" -d "$net" -j RETURN
done
for proto in tcp udp; do
    ipt -t mangle -A "$chain" -p "$proto" --dport 53 -j RETURN
    for mac do
        ipt -t mangle -A "$chain" -s 192.168.75.0/24 -m mac --mac-source "$mac" -p "$proto" -j TPROXY --on-ip "$gw" --on-port 17894 --tproxy-mark 0x7500/0xff00
        ipt -t nat -A "$chain" -s 192.168.75.0/24 -m mac --mac-source "$mac" -p "$proto" --dport 53 -j REDIRECT --to-ports 17853
    done
done
ipt -t mangle -I PREROUTING 1 -i "$ap" -j "$chain"
ipt -t nat -I PREROUTING 1 -i "$ap" -j "$chain"
