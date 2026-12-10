#!/bin/sh
# Check the running services from their own view of the file system (/proc/<pid>/root is the
# service's mount namespace). Run as root:  sudo sh verify.sh
# Prints FAIL lines and exits 1 on a problem; prints nothing secret.
set -u
rc=0
fail() { echo "FAIL $*"; rc=1; }

for unit in roman-skybox-api roman-cloud-worker roman-gpu-tunnel; do
    pid=$(systemctl show -p MainPID --value "$unit")
    [ "$pid" -gt 0 ] 2>/dev/null || { fail "$unit is not running"; continue; }
    user=$(ps -o user= -p "$pid")
    groups=$(id -nG "$user")
    echo "$unit: pid $pid user $user groups [$groups]"
    case "$user" in roman-api|roman-worker) ;; *) fail "$unit runs as $user" ;; esac
    [ "$groups" = "roman" ] || fail "$unit user has groups: $groups"
    r=/proc/$pid/root
    [ -z "$(ls -A "$r/home" 2>/dev/null)" ] || fail "$unit sees /home"
    [ -z "$(ls -A "$r/root" 2>/dev/null)" ] || fail "$unit sees /root"
    ls "$r/srv" >/dev/null 2>&1 && [ -n "$(ls -A "$r/srv" 2>/dev/null)" ] && fail "$unit sees /srv"
    tank=$(ls -A "$r/tank" 2>/dev/null | tr '\n' ' ')
    case "$unit" in
        roman-gpu-tunnel) [ -z "$tank" ] || fail "$unit sees /tank: $tank" ;;
        *) [ "$tank" = "roman " ] || fail "$unit sees /tank: [$tank]" ;;
    esac
    grep -q '^NoNewPrivs:[[:space:]]*1' "/proc/$pid/status" || fail "$unit without NoNewPrivs"
    grep -q '^CapEff:[[:space:]]*0000000000000000' "/proc/$pid/status" || fail "$unit has capabilities"
done
for f in /etc/roman/api.env /etc/roman/cloud-worker.env; do
    [ "$(stat -c '%U:%G %a' "$f")" = "root:root 600" ] || fail "$f: $(stat -c '%U:%G %a' "$f")"
done
for u in roman-api roman-worker; do
    runuser -u "$u" -- test -r /etc/roman/cloud-worker.env && fail "$u can read the worker key file"
done
for unit in roman-skybox-api roman-cloud-worker roman-gpu-tunnel roman-inventory; do
    systemd-analyze security "$unit" 2>/dev/null | tail -1
done
[ $rc -eq 0 ] && echo "verify.sh: all checks passed"
exit $rc
