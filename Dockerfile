# BrickID — identification workstation
# Stdlib-only Python; no pip dependencies.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# curl is needed by setup.sh to fetch the Rebrickable CSVs.
# util-linux provides setpriv, used by the entrypoint to drop privileges after
# taking ownership of the state volume.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates util-linux \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 -d /app brick

# Read-only application code lives OUTSIDE /app on purpose.
# /app is the writable state volume (data/, index.pkl, pile.json, auth.json).
# A bind mount on /app replaces that directory entirely, so anything baked
# into /app would vanish the moment a volume is attached. Keeping the code
# at /opt/brickid/code makes the image immune to whatever is mounted.
COPY app.py auth.py match.py peel.py recognize.py setup.sh /opt/brickid/code/
COPY static /opt/brickid/code/static/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod +x /usr/local/bin/docker-entrypoint.sh /opt/brickid/code/setup.sh \
 && chown -R brick:brick /opt/brickid /app

# The entrypoint starts as root so it can chown the mounted state volume, then
# drops to uid 1000 (brick) before running the server. Never `USER brick` here —
# a bind mount carries the host directory's ownership and uid 1000 usually
# cannot write into it.
WORKDIR /app
EXPOSE 8099

VOLUME ["/app"]

ENTRYPOINT ["docker-entrypoint.sh"]
