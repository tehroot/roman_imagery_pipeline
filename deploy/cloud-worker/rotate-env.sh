#!/bin/sh
# Put a new worker access key into the worker's environment file (ROTATE-KEY.md, step 3).
# Run as root on the C240:   sudo sh rotate-env.sh <file with one line: KEY_ID<TAB>SECRET>
# The input file is deleted. The previous file stays as cloud-worker.env.prev (mode 0600) until the
# old key is deleted (step 6). Nothing secret is printed.
set -eu
IN=${1:?usage: rotate-env.sh <new key file>}
ENV=${ROTATE_ENV:-/etc/roman/cloud-worker.env}
read -r KID SEC < "$IN" || true
[ -n "${KID:-}" ] && [ -n "${SEC:-}" ] || { echo "rotate-env.sh: the input needs KEY_ID<TAB>SECRET"; exit 1; }
umask 077
cp -p "$ENV" "$ENV.prev"
chmod 600 "$ENV.prev"
grep -vE '^AWS_(ACCESS_KEY_ID|SECRET_ACCESS_KEY)=' "$ENV.prev" > "$ENV.new" || true
printf 'AWS_ACCESS_KEY_ID=%s\nAWS_SECRET_ACCESS_KEY=%s\n' "$KID" "$SEC" >> "$ENV.new"
chmod 600 "$ENV.new"
[ "$(id -u)" -ne 0 ] || chown root:root "$ENV.new"
mv "$ENV.new" "$ENV"
(shred -u "$IN" 2>/dev/null) || rm -f "$IN"
echo "rotate-env.sh: new key in place (id ends ...$(printf '%s' "$KID" | tail -c 4)); previous file: $ENV.prev"
