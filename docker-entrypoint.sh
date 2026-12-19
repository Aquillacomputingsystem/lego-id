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
set -e

CODE=/opt/brickid/code
STATE=/app

if [ ! -f "$CODE/app.py" ]; then
    echo "[brickid] FATAL: $CODE/app.py missing from image." >&2
    echo "[brickid] You are running an out-of-date image — pull the latest tag." >&2
    exit 1
fi

mkdir -p "$STATE"

cp "$CODE/app.py"  "$STATE/app.py"
cp "$CODE/auth.py" "$STATE/auth.py"
cp "$CODE/match.py" "$STATE/match.py"
cp "$CODE/peel.py" "$STATE/peel.py"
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
exec python3 "$STATE/app.py" --host 0.0.0.0 --port 8099
