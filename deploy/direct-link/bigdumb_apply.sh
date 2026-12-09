#!/bin/sh
# Run as root on big-dumb after the cable is in. See README.md.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
. "$HERE/../local.env"  # git-ignored: RP_* values (template: deploy/local.env.example)
: "${RP_LINK_GPU:?}" "${RP_LINK_API:?}" "${RP_API_HOST:?}" "${RP_USER:?}"
TS=$(date +%Y%m%d-%H%M%S)
cat > /etc/network/interfaces.d/direct-c240 <<IF
# Direct 10GBASE-T link to the C240 (Roman pipeline data). 2026-12. See deploy/direct-link/README.md.
auto eth0
iface eth0 inet static
    address $RP_LINK_GPU
    mtu 9000
IF
# NetworkManager can take the port when the cable comes in first: hand it to ifupdown.
nmcli device set eth0 managed no 2>/dev/null || true
ifup eth0
ip -br addr show eth0
cat /sys/class/net/eth0/speed
AK=/home/$RP_USER/.ssh/authorized_keys
LINK_API=${RP_LINK_API%/*}
cp $AK $AK.bak-direct-$TS
sed -i "s/^from=\"$RP_API_HOST\",\(.*roman-pipeline@vector-store\)\$/from=\"$RP_API_HOST,$LINK_API\",\1/" $AK
grep roman-pipeline $AK | cut -c1-60
