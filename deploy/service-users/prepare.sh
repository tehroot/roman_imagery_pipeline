#!/bin/sh
# Service users for the Roman pipeline units (README.md in this folder). Run as root on the C240:
#     sudo sh prepare.sh <main login user>
# Idempotent. Changes: group roman; users roman-api, roman-worker (no login shell, no other
# groups); the main user joins group roman; ACLs on /tank/roman; /etc/roman (secrets);
# /var/lib/roman-worker/.ssh (its own tunnel-only key for big-dumb); /opt/roman-pipeline (empty, owned by the
# main user). It does not touch the running units.
set -eu
MAIN=${1:?usage: prepare.sh <main login user>}
MH=$(getent passwd "$MAIN" | cut -d: -f6)
[ -d "$MH" ] || { echo "no home for $MAIN"; exit 1; }

getent group roman >/dev/null || groupadd --system roman
usermod -aG roman "$MAIN"

# big-dumb: the Host block of the main user's ssh config, with the key path moved; its host key.
BD_HOST=$(awk '/^Host /{p=($2=="big-dumb")} p && $1=="HostName"{print $2}' "$MH/.ssh/config")
[ -n "$BD_HOST" ] || { echo "no 'Host big-dumb' with HostName in $MH/.ssh/config"; exit 1; }
# known_hosts holds the host key under HostKeyAlias when the block sets one.
BD_KEYNAME=$(awk '/^Host /{p=($2=="big-dumb")} p && $1=="HostKeyAlias"{print $2}' "$MH/.ssh/config")
BD_KEYNAME=${BD_KEYNAME:-$BD_HOST}

for u in roman-api roman-worker; do
    id "$u" >/dev/null 2>&1 || useradd --system --gid roman --home-dir "/var/lib/$u" --create-home \
        --shell /usr/sbin/nologin "$u"
    [ "$(id -nG "$u")" = "roman" ] || { echo "$u has other groups: $(id -nG "$u")"; exit 1; }
    chmod 700 "/var/lib/$u"
    # Only roman-worker (GPU tunnel) uses SSH; the LAN-facing API gets no key to big-dumb.
    if [ "$u" = roman-api ]; then rm -rf "/var/lib/$u/.ssh"; continue; fi
    install -d -m 700 -o "$u" -g roman "/var/lib/$u/.ssh"
    # Its own tunnel-only key (big-dumb accepts it only as roman-gpu, only a forward to
    # 127.0.0.1:8771, no shell: deploy/gpu-daemon/README.md). Not the main user's roman_pipeline key.
    [ -f "/var/lib/$u/.ssh/roman_tunnel" ] || ssh-keygen -q -t ed25519 -N "" -C roman-tunnel@c240 -f "/var/lib/$u/.ssh/roman_tunnel"
    chown "$u:roman" "/var/lib/$u/.ssh/roman_tunnel" "/var/lib/$u/.ssh/roman_tunnel.pub"
    chmod 600 "/var/lib/$u/.ssh/roman_tunnel"
    awk '/^Host /{p=($2=="big-dumb")} p' "$MH/.ssh/config" \
        | sed -E "s#^([[:space:]]*IdentityFile[[:space:]]+).*#\1/var/lib/$u/.ssh/roman_tunnel#; s#^([[:space:]]*User[[:space:]]+).*#\1roman-gpu#" \
        > "/var/lib/$u/.ssh/config"
    printf '    BatchMode yes\n    StrictHostKeyChecking yes\n' >> "/var/lib/$u/.ssh/config"
    ssh-keygen -F "$BD_KEYNAME" -f "$MH/.ssh/known_hosts" | grep -v "^#" > "/var/lib/$u/.ssh/known_hosts" || true
    [ -s "/var/lib/$u/.ssh/known_hosts" ] || { echo "no known_hosts entry for big-dumb"; exit 1; }
    chown "$u:roman" "/var/lib/$u/.ssh/config" "/var/lib/$u/.ssh/known_hosts"
    chmod 600 "/var/lib/$u/.ssh/config" "/var/lib/$u/.ssh/known_hosts"
done

# Data: group roman reads and writes /tank/roman. Default ACLs keep new files group-writable,
# whatever the umask of the process (main-user CLI runs included).
setfacl -R -m g:roman:rwX /tank/roman
find /tank/roman -xdev -type d -exec setfacl -m d:u::rwX,d:g::rX,d:g:roman:rwX,d:o::rX {} +

# Secrets: root only; systemd reads them for the units (EnvironmentFile).
install -d -m 700 -o root -g root /etc/roman
if [ ! -f /etc/roman/cloud-worker.env ]; then
    install -m 600 -o root -g root "$MH/.config/roman-cloud-worker.env" /etc/roman/cloud-worker.env
fi
if [ ! -f /etc/roman/api.env ]; then
    (umask 077; python3 -c 'import secrets; print("RP_API_TOKEN=" + secrets.token_urlsafe(32))' > /etc/roman/api.env)
fi
chmod 600 /etc/roman/*.env

# Deploy directory: the main user owns and deploys it; the services only read it.
install -d -m 755 -o "$MAIN" -g "$MAIN" /opt/roman-pipeline
echo "prepare.sh: done"
