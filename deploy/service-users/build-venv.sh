#!/bin/sh
# Build /opt/roman-pipeline (code + venv) from the current checkout, as the main user:
#     sh build-venv.sh [old checkout, default ~/roman_imagery_pipeline]
# The services cannot see /home (ProtectHome), so the venv and its Python interpreter must live
# outside it. The new venv gets exactly the packages of the old one (uv pip freeze).
set -eu
OLD=${1:-$HOME/roman_imagery_pipeline}
NEW=/opt/roman-pipeline
UV=${UV:-$HOME/.local/bin/uv}
export UV_LINK_MODE=copy          # the uv cache is on another file system

rsync -a --delete --exclude .venv --exclude __pycache__ --exclude python --exclude .venv-requirements.txt \
    "$OLD/" "$NEW/"

# The interpreter: a copy of the uv-managed CPython of the old venv (relocatable build).
PY=$(readlink -f "$OLD/.venv/bin/python")
PYROOT=$(dirname "$(dirname "$PY")")
rsync -a --delete "$PYROOT/" "$NEW/python/"

"$UV" pip freeze --python "$OLD/.venv/bin/python" | grep -v '^-e ' > "$NEW/.venv-requirements.txt"
rm -rf "$NEW/.venv"
"$UV" venv -q --python "$NEW/python/bin/$(basename "$PY")" "$NEW/.venv"
"$UV" pip install -q --python "$NEW/.venv/bin/python" -r "$NEW/.venv-requirements.txt"
"$UV" pip install -q --python "$NEW/.venv/bin/python" --no-deps -e "$NEW"

# The services cannot write here: compile now, so imports need no write.
"$NEW/.venv/bin/python" -m compileall -q -j 0 "$NEW/src" "$NEW/.venv/lib" "$NEW/python/lib" >/dev/null || true

old=$("$UV" pip freeze --python "$OLD/.venv/bin/python" | grep -v '^-e ' | sort | md5sum)
new=$("$UV" pip freeze --python "$NEW/.venv/bin/python" | grep -v '^-e ' | sort | md5sum)
[ "$old" = "$new" ] || { echo "build-venv.sh: package sets differ"; exit 1; }
"$NEW/.venv/bin/python" -c 'import roman_pipeline.server, roman_pipeline.cloud.worker; print("build-venv.sh: imports ok")'
