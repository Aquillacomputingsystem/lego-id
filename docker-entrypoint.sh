#!/bin/sh
# BrickID container entrypoint.
#
# Layout: /app/code holds the read-only application; /app itself is the
# writable state directory mounted as a volume. On first run the code is
# seeded into /app so the app can resolve data/, index.pkl and pile.json
# relative to its own directory (which is how match.py and app.py work).
set -e

for f in app.py auth.py match.py peel.py setup.sh; do
    [ -f "/app/$f" ] || cp "/app/code/$f" "/app/$f"
done
# Always refresh the code on start so a new image takes effect on restart,
# while auth.json and pile.json stay put on the volume.
cp "/app/code/app.py" "/app/app.py"
cp "/app/code/auth.py" "/app/auth.py"
cp "/app/code/match.py" "/app/match.py"
cp "/app/code/peel.py" "/app/peel.py"
[ -f /app/setup.sh ] || cp /app/code/setup.sh /app/setup.sh
rm -rf /app/static && cp -r /app/code/static /app/static

if [ ! -s /app/index.pkl ] || [ ! -s /app/data/inventory_parts.csv ]; then
    echo "[brickid] no index found — fetching catalogue (once, ~30s)"
    /app/setup.sh
else
    echo "[brickid] index present — skipping setup"
fi

exec python3 /app/app.py --host 0.0.0.0 --port 8099
