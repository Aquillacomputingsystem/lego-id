#!/bin/sh
# BrickID container entrypoint.
#
# Layout:
#   /opt/brickid/code  read-only application (baked into the image)
#   /app               writable state: data/, index.pkl, pile.json, auth.json
#
# The code is NEVER stored under /app. /app is a volume and a bind mount
# replaces its contents, so anything baked into it would disappear when the
# mount is attached. The entrypoint copies the code into /app at every start
# (so a new image takes effect on restart) while leaving auth.json and
# pile.json untouched.
#
# Permissions: the entrypoint starts as root so it can take ownership of the
# state directory. A bind mount brings the HOST directory's ownership with it,
# which is usually root:root or an arbitrary Unraid user — not uid 1000 — and
# uid 1000 cannot write into it. After chowning we drop privileges to brick
# (uid 1000) and never run the server as root.
set -e

CODE=/opt/brickid/code
STATE=/app
APP_UID=${APP_UID:-1000}
APP_GID=${APP_GID:-1000}

if [ ! -f "$CODE/app.py" ]; then
    echo "[brickid] FATAL: $CODE/app.py missing from image." >&2
    echo "[brickid] You are running an out-of-date image — pull the latest tag." >&2
    exit 1
fi

mkdir -p "$STATE"

# Take ownership of the state directory (and anything already in it) so the
# unprivileged user can write the code copy, the CSVs, pile.json and auth.json.
# Harmless when we are already that user or when the mount is already correct.
if [ "$(id -u)" = "0" ]; then
    chown "$APP_UID:$APP_GID" "$STATE"
    # Only touch entries that are not already owned correctly, to keep restarts
    # fast on a large volume.
    find "$STATE" -maxdepth 2 \( ! -user "$APP_UID" -o ! -group "$APP_GID" \) \
        -exec chown "$APP_UID:$APP_GID" {} + 2>/dev/null || true
fi

cp "$CODE/app.py"  "$STATE/app.py"
cp "$CODE/auth.py" "$STATE/auth.py"
cp "$CODE/match.py" "$STATE/match.py"
cp "$CODE/peel.py" "$STATE/peel.py"
cp "$CODE/recognize.py" "$STATE/recognize.py"
cp "$CODE/setup.sh" "$STATE/setup.sh"
chmod +x "$STATE/setup.sh"
rm -rf "$STATE/static"
cp -r "$CODE/static" "$STATE/static"

if [ ! -s "$STATE/index.pkl" ] || [ ! -s "$STATE/data/inventory_parts.csv" ]; then
    echo "[brickid] no index found — fetching catalogue (once, ~30s)"
    cd "$STATE" && ./setup.sh
else
    echo "[brickid] index present — skipping setup"
fi

cd "$STATE"

# Drop privileges before running the server. setpriv is in util-linux, which is
# part of python:3.12-slim; fall back to su if it is ever missing.
# Keep the CLIP weights (578 MB) on the volume: the container's own home is
# ephemeral and would re-download on every recreate.
export HF_HOME="$STATE/.cache/huggingface"
mkdir -p "$HF_HOME"

RUN_AS="python3 $STATE/app.py --host 0.0.0.0 --port 8099"
if [ "$(id -u)" = "0" ]; then
    if command -v setpriv >/dev/null 2>&1; then
        exec setpriv --reuid "$APP_UID" --regid "$APP_GID" --clear-groups \
            python3 "$STATE/app.py" --host 0.0.0.0 --port 8099
    else
        exec su brick -s /bin/sh -c "$RUN_AS"
    fi
fi
exec $RUN_AS
