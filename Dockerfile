# BrickID stage 1 — identification workstation
# Stdlib-only Python; no pip dependencies.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# curl is needed by setup.sh to fetch the Rebrickable CSVs.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 -d /app brick

# Read-only code. Runtime state (data/, index.pkl, pile.json) is the
# /app volume, seeded from /app/code on first start by the entrypoint.
COPY app.py auth.py match.py peel.py setup.sh /app/code/
COPY static /app/code/static/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod +x /usr/local/bin/docker-entrypoint.sh /app/code/setup.sh \
 && chown -R brick:brick /app

USER brick
WORKDIR /app
EXPOSE 8099

VOLUME ["/app"]

ENTRYPOINT ["docker-entrypoint.sh"]
