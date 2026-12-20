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
PROBE_FILE = os.path.join(HERE, ".probe_failed.json")
# Bound the work one request may do.  A miss costs FETCH_TIMEOUT seconds,
# so the walk must be small enough that a call always finishes well inside
# a reverse proxy's gateway timeout.
FETCH_TIMEOUT = 3
MAX_FETCH_PER_CALL = 60
FETCH_WORKERS = 12

_CDN = "https://cdn.rebrickable.com/media/parts/ldraw/{color}/{part}.png"

# ---------------------------------------------------------------- lazy globals
_model = None
_preprocess = None
torch = None                   # set by _imports(); declared so the name exists
_model_lock = threading.Lock()
_emb = {}                      # part_num -> tensor
_probe_failed = set()          # (part, colour) probes that yielded no render
_emb_dirty = False


def _load_model():
    """CLIP is ~600 MB of RAM and ~10 s to load; do it once, on first use."""
    global _model, _preprocess
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        try:
            import open_clip
        except ImportError:
            _imports()
            import open_clip
        model, _, pre = open_clip.create_model_and_transforms(
            "ViT-B-32", pretrained="laion2b_s34b_b79k", device="cpu")
        model.eval()
        _model, _preprocess = model, pre
    return _model


def _imports():
    """Import torch, falling back to the user site-packages.

    The app is routinely launched from a venv (or any interpreter) that does
    not see ~/.local/lib/python3.X/site-packages, where torch/open_clip were
    installed.  That is better than a bare ModuleNotFoundError: the failure
    showed up as "clip unavailable" in the UI with no hint.  Load the user
    site on demand and retry once.
    """
    global torch
    if torch is not None:
        return torch
    try:
        import torch as _t
    except ImportError:
        import site, sys
        for d in (site.getusersitepackages(),):
            if d and d not in sys.path and os.path.isdir(d):
                sys.path.append(d)
        try:
            import torch as _t
        except ImportError as e:
            raise ImportError(
                "torch is not installed for %s -- recognition needs "
                "torch and open_clip (see Dockerfile)" % sys.executable) from e
    torch = _t
    return torch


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
            blob = urllib.request.urlopen(req, timeout=FETCH_TIMEOUT).read()
            if blob[:4] == b"\x89PNG":
                with open(dst, "wb") as f:
                    f.write(blob)
                return dst
        except Exception:
            continue
    _mark_probe_failed(part, colours)
    return None


def _is_known_missing(pn, colours):
    """True when every colour in `colours` was already tried and failed.

    Keeps recognise() from re-probing the same unrenderable parts on every
    call -- most of the tail of the catalogue has no LDraw render, and each
    probe costs a CDN round-trip.
    """
    global _probe_failed
    try:
        for c in colours or ["0"]:
            if (pn, str(c)) not in _probe_failed:
                return False
        return bool(colours)
    except Exception:
        return False


def _load_probe_failed():
    """Restore the set of parts already probed with no render.

    Memory-only meant every restart re-walked the catalogue and paid a
    timeout per unrenderable part -- minutes on a cold library.
    """
    global _probe_failed
    if _probe_failed:
        return
    try:
        import json
        if os.path.exists(PROBE_FILE):
            with open(PROBE_FILE, "r") as f:
                rows = json.load(f)
            for r in rows or []:
                if isinstance(r, list) and len(r) == 2:
                    _probe_failed.add((str(r[0]), str(r[1])))
    except Exception:
        pass


def _save_probe_failed():
    try:
        import json
        tmp = PROBE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(sorted([list(x) for x in _probe_failed]), f)
        os.replace(tmp, PROBE_FILE)
    except Exception:
        pass


def _mark_probe_failed(pn, colours):
    global _probe_failed
    before = len(_probe_failed)
    try:
        for c in colours or ["0"]:
            _probe_failed.add((pn, str(c)))
    except Exception:
        pass
    if len(_probe_failed) != before:
        _save_probe_failed()


def _load_emb_cache():
    """Restore part -> embedding tensor from disk (one-time, ~tiny)."""
    global _emb
    if _emb:
        return
    try:
        import pickle
        if os.path.exists(EMB_CACHE):
            with open(EMB_CACHE, "rb") as f:
                got = pickle.load(f)
            if isinstance(got, dict) and got:
                _emb = got
    except Exception:
        _emb = {}


def _save_emb_cache():
    """Persist embeddings so the next call does not re-embed the catalogue.

    Without this every /api/recognise call re-embedded the whole pool at
    ~30 s a time; the cache is the difference between usable and not.
    """
    global _emb_dirty
    if not _emb_dirty:
        return
    try:
        import pickle
        tmp = EMB_CACHE + ".tmp"
        with open(tmp, "wb") as f:
            pickle.dump(_emb, f)
        os.replace(tmp, EMB_CACHE)
        _emb_dirty = False
    except Exception:
        pass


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
    global _emb_dirty
    if not os.path.exists(photo_path):
        return {"hits": [], "error": "photo not found"}
    try:
        q = _embed_image(photo_path)
    except Exception as e:
        return {"hits": [], "error": f"clip unavailable: {e}"}

    allowed = _colour_parts(data, colour)
    cbp = _colours_by_part(data)
    _load_emb_cache()

    # Candidate pool: parts we already have a render for, or can fetch cheaply.
    # When a colour is chosen the pool is that colour's parts, which is the
    # whole point -- it shrinks the field before the model votes.
    if allowed:
        pool = [p for p in sorted(allowed) if p in data["part_names"]]
    else:
        pool = list(data["part_names"].keys())

    # Prefer already-cached renders; if the cache is too thin, fetch a slice.
    cached = [p for p in pool if os.path.exists(os.path.join(LIBRARY, f"{p}.png"))]
    # Only top up when the cache is genuinely thin.  The old test compared
    # against pool_max (1200), so once the library had 1094 renders every
    # call still spent ~30 s fetching 106 more, most of them 404s, and the
    # next call repeated the exercise.  Treat "thin" as a fraction of the
    # goal instead, and never retry a part already known to be unavailable.
    _load_probe_failed()
    thin = len(cached) < max(200, int(pool_max * 0.9))
    if thin:
        have = set(cached)
        need = [p for p in pool if p not in have]
        # A per-call ceiling, not just a pool ceiling.  Each miss costs up to
        # FETCH_TIMEOUT seconds, so an unbounded walk over a cold library ran
        # for minutes and the reverse proxy returned its own HTML error page.
        budget = min(max(0, pool_max - len(cached)), MAX_FETCH_PER_CALL)
        # Serial fetching cost ~12 s per call on a cold library (each miss is a
        # socket timeout).  Do the same work across a small pool so a single
        # request stays well inside a reverse proxy's gateway timeout.
        todo = []
        for p in need:
            if len(todo) >= budget:
                break
            if _is_known_missing(p, cbp.get(p, ["0"])[:4]):
                continue
            todo.append(p)
        if todo:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as ex:
                list(ex.map(lambda pn: _fetch_render(pn, cbp.get(pn, ["0"])[:4]),
                            todo))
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
            _emb_dirty = True
        vecs.append(v)
        names.append(p)

    if _emb_dirty:
        _save_emb_cache()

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
