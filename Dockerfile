# BrickID — identification workstation
# Stdlib-only Python for the core app.  The recognition assist (recognize.py)
# additionally needs torch + open_clip, installed CPU-only below; without them
# the app still runs and /api/recognise returns a plain "clip unavailable".
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Set WITH_RECOGNITION=0 to build a slim image (no torch, no CLIP model).
ARG WITH_RECOGNITION=1

# curl is needed by setup.sh to fetch the Rebrickable CSVs.
# util-linux provides setpriv, used by the entrypoint to drop privileges after
# taking ownership of the state volume.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates util-linux \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 -d /app brick

# CPU-only torch keeps the image ~1.5 GB instead of ~5 GB.  open_clip_torch
# pulls torchvision and huggingface_hub as well.  The CLIP weights (578 MB) are
# NOT baked in: they are downloaded on first use into the volume's HF cache.
RUN if [ "$WITH_RECOGNITION" = "1" ]; then \
      pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
          torch torchvision \
   && pip install --no-cache-dir open_clip_torch pillow \
   && python3 -c "import torch, open_clip, PIL; print('recognition deps ok')" ; \
    else echo "building without recognition"; fi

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
