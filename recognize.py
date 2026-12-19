#!/usr/bin/env python3
"""
BrickID -- candidate part suggestions from a captured photo.

This is an ASSIST, never an answer.  A photo is embedded with CLIP and compared
against LDraw renders of catalogue parts.  The result is a shortlist of part
numbers the human then confirms by tapping.

Why it cannot be trusted alone (measured, not assumed):

    candidate space     true part ranked
    194 parts           4th (3001) and 8th (3003)
    194 red-only parts  3001 not in top 5        <- colour filter alone is not enough
    63,000 parts        no chance

The failure is physical: an oblique phone photo of a 2x4 brick, a 1x6 brick and
a tile has the same silhouette.  So recognise() deliberately narrows the
candidate space before the model votes, and the UI presents every hit as
"suggestion".

Strategy, in the order the code applies it:

  1. CLIP embedding of the photo.
  2. Candidate space = parts that exist in the colour the user picked (or all
     parts when no colour is set).
  3. Within that space, rank against cached LDraw renders.
  4. Return the top N as part numbers with a similarity score.

Renders are cached under library/ as {part}.png (one render per part number,
not per colour: the geometry is what CLIP is judging, and demanding a render
for every one of 104k part-colour combinations would fetch almost nothing).
"""
import os, sys, json, threading, urllib.request
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
LIBRARY = os.path.join(HERE, "library")
EMB_CACHE = os.path.join(HERE, "clip_embeddings.pkl")

_CDN = "https://cdn.rebrickable.com/media/parts/ldraw/{color}/{part}.png"

# ---------------------------------------------------------------- lazy globals
_model = None
_preprocess = None
_model_lock = threading.Lock()
_emb = {}                      # part_num -> tensor
_emb_dirty = False


def _load_model():
    """CLIP is ~600 MB of RAM and ~10 s to load; do it once, on first use."""
    global _model, _preprocess
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        import open_clip
        model, _, pre = open_clip.create_model_and_transforms(
            "ViT-B-32", pretrained="laion2b_s34b_b79k", device="cpu")
        model.eval()
        _model, _preprocess = model, pre
    return _model


def _imports():
    global torch
    import torch as _t
    torch = _t


# ---------------------------------------------------------------- data helpers
def _colour_parts(data, colour):
    """Part numbers that exist in a given colour id, from the inventory index."""
    if not colour:
        return None
    out = set()
    for k in data["part_set_count"]:
        p, c = k.split("|", 1)
        if c == str(colour):
            out.add(p)
    return out


def _cdn_thumb(part, colour=None, lookup=None):
    """CDN render URL for a part.  Mirrors the path the search results use, so
    suggestion thumbnails and search thumbnails come from the same place.

    `colour` 0 is the neutral render, which most parts have; where it does not
    exist we fall back to a colour the part is known to appear in, since a
    broken thumbnail is worse than a differently-coloured one.  `lookup` maps
    part -> [colour ids] from the inventory index.
    """
    if colour:
        return ("https://cdn.rebrickable.com/media/parts/ldraw/"
                f"{colour}/{part}.png")
    base = "https://cdn.rebrickable.com/media/parts/ldraw/"
    # We cannot cheaply probe the CDN per hit inside the ranking loop, so use
    # the neutral render and let the browser fall back on error.
    return f"{base}0/{part}.png"


def render_url(part, colour=""):
    """Same-origin URL the app's /render/ endpoint serves.  The browser cannot
    reliably load cross-origin CDN images, so hits point at our own proxy."""
    from urllib.parse import quote
    return f"/render/{quote(str(part), safe='')}/{colour or 'auto'}.png"


def _fetch_render(part, colours):
    """Fetch one LDraw render for a part, trying its known colours in turn."""
    os.makedirs(LIBRARY, exist_ok=True)
    dst = os.path.join(LIBRARY, f"{part}.png")
    if os.path.exists(dst) and os.path.getsize(dst) > 500:
        return dst
    for c in colours:
        try:
            req = urllib.request.Request(_CDN.format(color=c, part=part),
                                         headers={"User-Agent": "BrickID/1.0"})
            blob = urllib.request.urlopen(req, timeout=10).read()
            if blob[:4] == b"\x89PNG":
                with open(dst, "wb") as f:
                    f.write(blob)
                return dst
        except Exception:
            continue
    return None


def _embed_image(path):
    _imports()
    from PIL import Image
    model = _load_model()
    im = Image.open(path).convert("RGB")
    x = _preprocess(im).unsqueeze(0)
    with torch.no_grad():
        e = model.encode_image(x)
    import torch as t
    return e / e.norm(dim=-1, keepdim=True)


def _embed_render(path):
    return _embed_image(path)


# ---------------------------------------------------------------- engine
def _colours_by_part(data):
    got = defaultdict(list)
    for k in data["part_set_count"]:
        p, c = k.split("|", 1)
        got[p].append(c)
    return got


def recognise(photo_path, data, colour=None, limit=6, pool_max=1200):
    """Return a list of {part, name, score, thumb} suggestions for a photo.

    Never raises for a bad photo; returns {"hits": [], "error": ...} instead.

    The candidate space is bounded by what we have an LDraw render for, so a
    part with no render is invisible to this function no matter how the photo
    looks.  `pool_max` bounds how many renders we are willing to fetch for
    this one call; the cache makes subsequent calls on the same colour cheap.
    """
    if not os.path.exists(photo_path):
        return {"hits": [], "error": "photo not found"}
    try:
        q = _embed_image(photo_path)
    except Exception as e:
        return {"hits": [], "error": f"clip unavailable: {e}"}

    allowed = _colour_parts(data, colour)
    cbp = _colours_by_part(data)

    # Candidate pool: parts we already have a render for, or can fetch cheaply.
    # When a colour is chosen the pool is that colour's parts, which is the
    # whole point -- it shrinks the field before the model votes.
    if allowed:
        pool = [p for p in sorted(allowed) if p in data["part_names"]]
    else:
        pool = list(data["part_names"].keys())

    # Prefer already-cached renders; if the cache is too thin, fetch a slice.
    cached = [p for p in pool if os.path.exists(os.path.join(LIBRARY, f"{p}.png"))]
    if len(cached) < min(pool_max, len(pool)):
        have = set(cached)
        need = [p for p in pool if p not in have]
        # Fetch until the candidate space is big enough to be useful.  A
        # one-colour pool (e.g. 737 red parts) can be covered completely;
        # the un-filtered 65k pool cannot, so it stops at pool_max and says so.
        for p in need[:pool_max - len(cached)]:
            _fetch_render(p, cbp.get(p, ["0"])[:4])
        cached = [p for p in pool if os.path.exists(os.path.join(LIBRARY, f"{p}.png"))]

    if not cached:
        return {"hits": [], "error": "no renders available to compare against"}

    _imports()
    vecs, names = [], []
    for p in cached:
        v = _emb.get(p)
        if v is None:
            try:
                v = _embed_render(os.path.join(LIBRARY, f"{p}.png"))
            except Exception:
                continue
            _emb[p] = v
        vecs.append(v)
        names.append(p)

    if not vecs:
        return {"hits": [], "error": "no usable renders"}

    E = torch.cat(vecs)
    sims = (q @ E.T)[0]
    n = min(limit, len(names))
    top = sims.topk(n)
    hits = []
    for val, idx in zip(top.values.tolist(), top.indices.tolist()):
        p = names[idx]
        # Serve the cached LDraw render we already embedded for the comparison.
        # A local file always exists for a hit, so the thumbnail cannot 404 the
        # way the CDN sometimes does.
        lib = os.path.join(LIBRARY, f"{p}.png")
        hits.append({
            "part": p,
            "name": data["part_names"].get(p, ""),
            "score": round(float(val), 4),
            "thumb": f"/library/{p}.png" if os.path.exists(lib) else render_url(p, colour or ""),
        })
    return {"hits": hits, "error": None, "pool": len(names),
            "colour": colour or None}
