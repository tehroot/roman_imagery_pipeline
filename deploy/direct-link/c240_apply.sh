#!/bin/sh
# Run as root on the C240 after the cable is in. See README.md.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
. "$HERE/../local.env"  # git-ignored: RP_* values (template: deploy/local.env.example)
: "${RP_LINK_API:?}"
TS=$(date +%Y%m%d-%H%M%S)
# eno1 is up under the old DHCP stanza (dhcpcd, 169.254 address): take it down with that stanza.
ifdown eno1 2>/dev/null || true
cp /etc/network/interfaces /etc/network/interfaces.bak-direct-$TS
# Replace the old DHCP hotplug stanza for eno1 (no DHCP server on a direct link).
sed -i -e '/^allow-hotplug eno1$/d' -e '/^iface eno1 inet dhcp$/d' /etc/network/interfaces
cat > /etc/network/interfaces.d/direct-bigdumb <<IF
# Direct 10GBASE-T link to big-dumb (Roman pipeline data). 2026-12. See deploy/direct-link/README.md.
auto eno1
iface eno1 inet static
    address $RP_LINK_API
    mtu 9000
IF
# NetworkManager can take the port when the cable comes in first: hand it to ifupdown.
nmcli device set eno1 managed no 2>/dev/null || true
ifup eno1
ip -br addr show eno1
cat /sys/class/net/eno1/speed
