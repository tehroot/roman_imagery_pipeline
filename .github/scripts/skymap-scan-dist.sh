#!/usr/bin/env bash
# Fail if a text file in the sky map build holds a private network address (RFC 1918).
# The repo and its releases are public; real hosts belong only in git-ignored env files.
set -euo pipefail
dir="${1:?usage: skymap-scan-dist.sh <build dir>}"
pattern='(^|[^0-9.])(10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}|192\.168\.[0-9]{1,3}\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3})([^0-9.]|$)'
# Print the file and line only, never the match: the Actions log of a public repo is public too.
hits="$(grep -rIEn "$pattern" "$dir" | cut -d: -f1,2 || true)"
if [ -n "$hits" ]; then
  echo "$hits"
  echo "::error::Private network address in $dir (files and lines above). Remove it before a release."
  exit 1
fi
echo "No private network addresses in $dir."
# The API token belongs only to the dev proxy (vite.config.ts); its variable name in the build means app code reads it.
if grep -rIlq 'SKYBOX_API_TOKEN' "$dir"; then
  grep -rIl 'SKYBOX_API_TOKEN' "$dir"
  echo "::error::The build refers to SKYBOX_API_TOKEN (files above). The token must stay in the dev proxy."
  exit 1
fi
echo "No API token variable in $dir."
