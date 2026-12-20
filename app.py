#!/usr/bin/env python3
"""
BrickID stage 1 -- identification workstation.

A local web UI for identifying loose LEGO pieces and narrowing the candidate
sets from a growing parts pile.

Design note (see vault: Projects/BrickID/04 - Stage Specification):
    The camera is NOT an oracle.  It captures a photo; you then find the part
    in a searchable gallery of LDraw renders and tap the match.  You are the
    recogniser; the machine does the looking-up, the narrowing and the
    bookkeeping.

Endpoints:
    GET  /                  single-page UI
    GET  /api/search        ?q=&color=&limit=   part search (name / number)
    GET  /api/parts/{pn}    part detail + colour options + thumb urls
    GET  /api/pile          current confirmed parts
    POST /api/confirm       add a part+colour to the pile
    POST /api/undo          remove the last confirmation
    POST /api/remove        remove a specific pile entry
    GET  /api/peel          candidate sets (cached, recomputed when dirty)
    POST /api/pile/import   bulk import a pile.txt body
    POST /api/pile/clear    empty the pile
    GET  /api/status        catalog stats + engine state

Run:
    python3 app.py --host 0.0.0.0 --port 8099
"""
import argparse, json, os, sys, threading, time, re, urllib.parse, urllib.request
from collections import defaultdict
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from match import load, build_idf, build_reverse, build_reverse_pn
from peel import peel, re_alt, rank_sets
import auth

STATIC = os.path.join(HERE, "static")
PILE_FILE = os.path.join(HERE, "pile.json")
CAPTURES = os.path.join(HERE, "captures")

# ---------------------------------------------------------------- render proxy
# The browser never loads a thumbnail straight from Rebrickable's CDN: that
# request is cross-origin, and a blocked/opaque fetch shows up as an empty
# <img> with no error the page can see (it was silently returning
# naturalWidth 0 for every result).  We fetch the render server-side, cache
# it, and serve it from our own origin at /render/{part}/{colour}.png.
RENDERS = os.path.join(HERE, "renders")
_CDN_URL = "https://cdn.rebrickable.com/media/parts/ldraw/{color}/{part}.png"
_ELEMENT_URL = "https://cdn.rebrickable.com/media/parts/elements/{element}.jpg"
_UA = "Mozilla/5.0 (X11; Linux x86_64) BrickID/1.2"

# ------------------------------------------------------------ rebrickable key
# Optional.  Images are keyless (LDraw renders, element photos); a key buys one
# more fallback -- the part's `part_img_url` from the Rebrickable API -- for
# the handful of parts with no render and no element photo.  Stored in
# settings.json on the server, never in the page source.
SETTINGS_FILE = os.path.join(HERE, "settings.json")
_settings_lock = threading.Lock()
_RB_API = "https://rebrickable.com/api/v3/lego/parts/{part}/"


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_settings(d):
    with _settings_lock:
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, SETTINGS_FILE)


def rebrickable_key():
    """The operator-supplied Rebrickable API key, or '' when unset."""
    k = str(load_settings().get("rebrickable_api_key") or "").strip()
    return k


def _fetch_api_image(pn, color, dst):
    """Last-resort fallback: ask the Rebrickable API for the part's image URL.

    Only runs when a key is configured.  Returns the cache path or None.
    """
    key = rebrickable_key()
    if not key:
        return None
    try:
        req = urllib.request.Request(
            _RB_API.format(part=urllib.parse.quote(str(pn), safe="")),
            headers={"Authorization": f"key {key}", "User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=6) as r:
            info = json.loads(r.read().decode("utf-8", "replace"))
        url = (info.get("part_img_url") or "").strip()
        if not url:
            return None
        if url.startswith("//"):
            url = "https:" + url
        img = urllib.request.Request(url, headers={"User-Agent": _UA})
        with urllib.request.urlopen(img, timeout=6) as r:
            blob = r.read()
    except Exception:
        return None
    if not (blob.startswith(b"\x89PNG") or blob.startswith(b"\xff\xd8")):
        return None
    os.makedirs(RENDERS, exist_ok=True)
    tmp = dst + ".tmp"
    with open(tmp, "wb") as f:
        f.write(blob)
    os.replace(tmp, dst)
    return dst


# ------------------------------------------------------- element photo fallback
# A great many parts -- most DUPLO, most printed variants -- have NO LDraw
# render on the Rebrickable CDN in any colour, so the LDraw path alone leaves
# a gallery of blank tiles.  They do have element photos, which are keyless:
#     https://cdn.rebrickable.com/media/parts/elements/<element_id>.jpg
# The element id comes from the catalogue CSV we already ship.  Prefer the
# requested colour's element, else any element for the part.
_elements = None
_elements_lock = threading.Lock()


def _element_index():
    """part_num -> [(colour_id, element_id)] from data/elements.csv."""
    global _elements
    if _elements is not None:
        return _elements
    with _elements_lock:
        if _elements is not None:
            return _elements
        idx = defaultdict(list)
        path = os.path.join(HERE, "data", "elements.csv")
        try:
            import csv
            with open(path, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    pn = (row.get("part_num") or "").strip()
                    el = (row.get("element_id") or "").strip()
                    ci = (row.get("color_id") or "").strip()
                    if pn and el:
                        idx[pn].append((ci, el))
        except Exception:
            pass
        _elements = idx
        return idx


def _element_id(pn, color):
    """Element id for part+colour, preferring an exact colour match."""
    cands = _element_index().get(pn) or []
    if not cands:
        return None
    if color and color not in ("auto", "None", "null"):
        for ci, el in cands:
            if ci == str(color):
                return el
    return cands[0][1]


_element_rev = None          # element_id -> (part_num, colour_id)
_element_rev_lock = threading.Lock()


def _element_reverse():
    """element_id -> (part_num, colour_id).

    The number moulded/printed on a bag or instruction inventory is the
    ELEMENT number, not the design number, so it is the one a user is most
    likely to type.  It is not a part number and never matches part_names."""
    global _element_rev
    if _element_rev is not None:
        return _element_rev
    with _element_rev_lock:
        if _element_rev is not None:
            return _element_rev
        rev = {}
        path = os.path.join(HERE, "data", "elements.csv")
        try:
            import csv
            with open(path, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    pn = (row.get("part_num") or "").strip()
                    el = (row.get("element_id") or "").strip()
                    ci = (row.get("color_id") or "").strip()
                    if pn and el and el not in rev:
                        rev[el] = (pn, ci)
        except Exception:
            pass
        _element_rev = rev
        return rev


_minifigs = None             # fig_num -> {"name", "sets": {set_num: qty}}
_minifigs_lock = threading.Lock()


def _minifig_index():
    """fig_num -> name + the sets that ship it (from inventory_minifigs.csv).

    Minifigs live outside parts.csv (their own fig- prefix) so they can never
    appear in part_names.  Their image is a plain catalogue photo, not an
    LDraw render, so the thumb points straight at the catalogue CDN."""
    global _minifigs
    if _minifigs is not None:
        return _minifigs
    with _minifigs_lock:
        if _minifigs is not None:
            return _minifigs
        idx = {}
        try:
            import csv
            with open(os.path.join(HERE, "data", "minifigs.csv"),
                      newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    fn = (row.get("fig_num") or "").strip()
                    if fn:
                        idx[fn] = {"name": (row.get("name") or "").strip(),
                                   "img": (row.get("img_url") or "").strip(),
                                   "sets": {}}
            inv_to_set = {}
            with open(os.path.join(HERE, "data", "inventories.csv"),
                      newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    s = (row.get("set_num") or "").strip()
                    if s and s.startswith("fig-"):
                        continue
                    iv = row.get("id")
                    if iv and s and iv not in inv_to_set:
                        inv_to_set[iv] = s
            with open(os.path.join(HERE, "data", "inventory_minifigs.csv"),
                      newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    fn = (row.get("fig_num") or "").strip()
                    s = inv_to_set.get(row.get("inventory_id"))
                    if not fn or not s:
                        continue
                    m = idx.get(fn)
                    if m is None:
                        continue
                    try:
                        qty = int(row.get("quantity") or 1)
                    except ValueError:
                        qty = 1
                    m["sets"][s] = m["sets"].get(s, 0) + qty
        except Exception:
            pass
        _minifigs = idx
        return idx


def search_minifigs(q, limit=40):
    """Search minifigs by number (fig-000123 or 000123) and by name."""
    idx = _minifig_index()
    term = _norm(q or "")
    if not term:
        return []
    out = []
    exact = []
    for fn, m in idx.items():
        short = fn[4:] if fn.startswith("fig-") else fn
        nl = _norm_name(m["name"])
        if term == fn.lower() or term == short.lower():
            exact.append((fn, m))
        elif term.isdigit():
            # A bare number is a number lookup.  Substring matching here turns
            # '3001' into fig-003001; only exact fig numbers count.
            continue
        elif term in nl or term in fn.lower():
            score = 0 if nl.startswith(term) else 1
            out.append((score, len(nl), fn, m))
    out.sort(key=lambda t: (t[0], t[1], t[2]))
    hits = exact + [(fn, m) for _, _, fn, m in out]
    res = []
    for fn, m in hits[:limit]:
        res.append({
            "part": fn, "name": m["name"], "kind": "minifig",
            "sets": len(m["sets"]),
            "thumb": render_url(fn, "fig"),
        })
    return res


def _fetch_cdn_image(url, dst):
    """Fetch an arbitrary catalogue image (a minifig photo, say) and cache it,
    so the browser only ever talks to our own origin."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=6) as r:
            blob = r.read()
    except Exception:
        return None
    if not (blob.startswith(b"\xff\xd8") or blob.startswith(b"\x89PNG")):
        return None
    os.makedirs(RENDERS, exist_ok=True)
    tmp = dst + ".tmp"
    with open(tmp, "wb") as f:
        f.write(blob)
    os.replace(tmp, dst)
    return dst


def _fetch_element_photo(pn, color, dst):
    """Fall back to the CDN element photo (JPEG) when no LDraw render exists."""
    el = _element_id(pn, color)
    if not el:
        return None
    try:
        req = urllib.request.Request(_ELEMENT_URL.format(element=el),
                                     headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=5) as r:
            blob = r.read()
    except Exception:
        return None
    if not blob.startswith(b"\xff\xd8"):
        return None
    os.makedirs(RENDERS, exist_ok=True)
    tmp = dst + ".tmp"
    with open(tmp, "wb") as f:
        f.write(blob)
    os.replace(tmp, dst)
    return dst
_render_lock = threading.Lock()
_render_miss = set()          # part|colour combos known to 404 -- don't retry
_MISS_FILE = os.path.join(HERE, ".render_misses.json")


def _load_misses():
    """Load remembered render misses.  A miss costs ~1.7 s of CDN round-trip,
    so persisting it stops every restart paying for the same absences."""
    try:
        with open(_MISS_FILE, encoding="utf-8") as f:
            _render_miss.update(json.load(f))
    except Exception:
        pass


def _remember_miss(key):
    """Persist a miss.  Called on every 404 -- cheap, small, bounded."""
    try:
        with _render_lock:
            snapshot = sorted(_render_miss)
        tmp = _MISS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snapshot[-50000:], f)
        os.replace(tmp, _MISS_FILE)
    except Exception:
        pass


_load_misses()

# ---------------------------------------------------------------- engine state
# Loading index.pkl takes ~5s; do it once at startup, never per request.
_engine_lock = threading.Lock()
_engine = {}


def engine():
    if _engine:
        return _engine
    with _engine_lock:
        if _engine:
            return _engine
        t0 = time.time()
        data = load(verbose=False)
        _engine.update({
            "data": data,
            "idf": build_idf(data),
            "rev": build_reverse(data),
            "rev_pn": build_reverse_pn(data),
            "load_seconds": round(time.time() - t0, 2),
        })
    return _engine


# ---------------------------------------------------------------- pile storage
_pile_lock = threading.Lock()
_peel_cache = {"dirty": True, "result": None, "ts": 0.0}


def load_pile():
    if os.path.exists(PILE_FILE):
        try:
            with open(PILE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"entries": []}       # entries: [{part, color, qty, name}]


def save_pile(pile):
    tmp = PILE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pile, f, indent=1)
    os.replace(tmp, PILE_FILE)
    _peel_cache["dirty"] = True


def pile_to_keys(pile):
    """Convert entries to peel.py's pile dict: 'part|color' -> total qty."""
    out = {}
    for e in pile["entries"]:
        k = f"{e['part']}|{e['color']}"
        out[k] = out.get(k, 0) + int(e.get("qty", 1))
    return out


# ---------------------------------------------------------------- search
def _norm(s):
    """Normalise a search term so '2x4' matches 'Brick 2 x 4'."""
    s = s.lower()
    # collapse dimension separators: '2x4', '2 x 4', '2-by-4' -> '2x4'
    s = re.sub(r"(\d)\s*[xX\-]\s*(\d)", r"\1x\2", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _norm_name(nm):
    """Normalised form of a catalogue name, same collapsing as _norm."""
    s = nm.lower()
    s = re.sub(r"(\d)\s*[xX]\s*(\d)", r"\1x\2", s)
    return re.sub(r"\s+", " ", s).strip()


def search_parts(q, color=None, limit=40):
    """Search parts by number, element number, minifig, and/or name.
    Colour filters to parts that actually exist in that colour (per the
    set inventory data)."""
    d = engine()["data"]
    pnames = d["part_names"]
    q = _norm(q or "")

    # An element number (the number printed on a bag / instruction parts
    # list) maps to exactly one part + colour.  Resolve it and surface that
    # part first, plus force the colour so the picker opens on the right one.
    el_hits = []
    if q and q not in pnames:
        el = _element_reverse().get(q)
        if el:
            epn, ecol = el
            if epn in pnames:
                el_hits.append({"part": epn, "name": pnames[epn],
                                "element": q, "color": ecol,
                                "thumb": render_url(epn, ecol or color or "")})

    # An exact part number wins immediately
    hits = []
    if q and q in pnames:
        hits.append(q)

    # Minifigs (fig- prefix, not in parts.csv).  Suppressed when the query is
    # already an exact part number -- otherwise '3001' is swamped by fig-003001
    # and fig-013001, whose numbers merely contain it.
    mf_hits = [] if (q in pnames) else search_minifigs(
        q, limit=min(limit, 20))

    # Reserve room for the leading kinds before the part loop fills the page:
    # at limit 48 the parts alone used every slot and the minifigs vanished.
    reserve = len(el_hits) + min(len(mf_hits), max(1, limit // 4))
    part_budget = max(1, limit - reserve)

    terms = [t for t in re.split(r"[\s,]+", q) if t]
    cand = []
    if not terms:
        cand = list(pnames.items())[:limit]
    else:
        # prefer single-token exact/number matches, then multi-term name hits
        for pn, nm in pnames.items():
            nl = _norm_name(nm)
            if all(t in nl or t == pn.lower() for t in terms):
                score = 0
                if terms[0] == pn.lower():
                    score -= 100
                if nl.startswith(terms[0]):
                    score -= 10
                score += len(nl)
                cand.append((pn, nm, score))
        cand.sort(key=lambda t: t[2])

    out = []
    seen = set()
    # colour filter: build allowed part set from set inventory data
    allowed = None
    if color:
        allowed = set()
        for s, sp in d["set_parts"].items():
            for k in sp:
                pn, cid = k.split("|", 1)
                if cid == str(color):
                    allowed.add(pn)
    for item in cand:
        if isinstance(item, tuple):
            pn, nm = item[0], item[1]
        else:
            pn, nm = item, pnames[item]
        if pn in seen:
            continue
        if allowed is not None and pn not in allowed:
            continue
        seen.add(pn)
        out.append({
            "part": pn, "name": nm,
            "thumb": render_url(pn, color or ""),
        })
        if len(out) >= part_budget:
            break
    # Element-number and minifig hits lead the list; part hits follow.
    # `out` is capped at `limit`, so reserve room for the leading kinds.
    lead = []
    for h in el_hits:
        if h["part"] not in seen:
            seen.add(h["part"])
            lead.append(h)
    for h in mf_hits:
        if len(lead) + len(out) >= limit:
            break
        lead.append(h)
    if len(lead) >= limit:
        lead = lead[:limit]
        out = []
    else:
        out = out[:limit - len(lead)]
    # Warm the render cache in the background, off the request thread: 48
    # results would otherwise be 48 serial CDN round-trips through /render/.
    # Inline it blocked the search response for ~27 s; fire-and-forget does not.
    threading.Thread(target=_prefetch_renders,
                     args=([(h["part"], h.get("color") or color or "")
                            for h in out + el_hits],),
                     daemon=True).start()
    return lead + out


def _prefetch_renders(pairs, workers=8):
    """Fetch a batch of renders concurrently.  Best-effort: a missing render
    is recorded and never retried, so this cannot stall or flood.

    Everything is inside the guard -- an unguarded filter list here (calling
    _pick_colour before the engine is warm) killed the thread silently and
    cached nothing.
    """
    from concurrent.futures import ThreadPoolExecutor

    def one(pair):
        try:
            resolve_render(pair[0], pair[1])
        except Exception:
            pass

    try:
        todo = []
        for pn, col in pairs:
            if not pn:
                continue
            if os.path.exists(_render_path(pn, _pick_colour(pn, col))):
                continue
            todo.append((pn, col))
        if not todo:
            return
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(one, todo))
    except Exception:
        pass


def colors_for_part(pn):
    """Colours this part exists in (from inventory data), most common first."""
    d = engine()["data"]
    counts = defaultdict(int)
    for s, sp in d["set_parts"].items():
        for k in sp:
            p, cid = k.split("|", 1)
            if p == pn:
                counts[cid] += 1
    res = [{"color": cid, "name": d["colors"].get(cid, cid), "sets": n}
           for cid, n in sorted(counts.items(), key=lambda t: -t[1])]
    return res


# ---------------------------------------------------------------- render proxy
def _render_path(pn, color):
    """Cache path for one part render.  One file per part, coloured variants
    kept separately so switching colour in the UI re-renders correctly."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", f"{pn}_{color}")
    return os.path.join(RENDERS, safe + ".png")


def _fetch_render(pn, color):
    """Fetch one LDraw render from the CDN, server-side, and cache it.

    Returns the cache path, or None if the CDN has no render for this
    part+colour.  A miss is remembered so a page full of missing renders
    does not hammer the CDN on every keystroke.
    """
    key = f"{pn}|{color}"
    dst = _render_path(pn, color)
    if os.path.exists(dst) and os.path.getsize(dst) > 500:
        return dst
    with _render_lock:
        if key in _render_miss:
            return None
    os.makedirs(RENDERS, exist_ok=True)
    try:
        req = urllib.request.Request(_CDN_URL.format(color=color, part=pn),
                                     headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=5) as r:
            blob = r.read()
    except Exception:
        # No LDraw render in this colour.  Many parts (most DUPLO, most
        # prints) have none in ANY colour, but do have an element photo.
        got = _fetch_element_photo(pn, color, dst)
        if got:
            return got
        # Last resort, only if a Rebrickable API key is configured: the
        # part's own image URL from the API.
        got = _fetch_api_image(pn, color, dst)
        if got:
            return got
        with _render_lock:
            _render_miss.add(key)
        _remember_miss(key)
        return None
    if blob[:4] != b"\x89PNG":
        got = _fetch_element_photo(pn, color, dst)
        if got:
            return got
        got = _fetch_api_image(pn, color, dst)
        if got:
            return got
        with _render_lock:
            _render_miss.add(key)
        _remember_miss(key)
        return None
    tmp = dst + ".tmp"
    with open(tmp, "wb") as f:
        f.write(blob)
    os.replace(tmp, dst)
    return dst


def render_url(pn, color=""):
    """Same-origin URL for a part render.  Empty colour means "whatever colour
    the part is pictured in" -- the server resolves that."""
    return f"/render/{urllib.parse.quote(str(pn), safe='')}/{color or 'auto'}.png"


def _pick_colour(pn, color):
    """Colour to request for a render.

    'auto' / '' -> a colour this part actually exists in (most common first),
    so the render is the part's real geometry rather than an arbitrary tint.
    An explicit colour id is used as given, but falls back to 'auto' when the
    CDN has no render in it.
    """
    if color and color not in ("auto", "None", "null"):
        return color
    d = engine()["data"]
    counts = defaultdict(int)
    for s, sp in d["set_parts"].items():
        for k in sp:
            p, cid = k.split("|", 1)
            if p == pn:
                counts[cid] += 1
    if counts:
        best = sorted(counts.items(), key=lambda t: -t[1])[0][0]
        return best
    return "0"


def _set_image_path(set_num):
    """Cache path for a set catalogue image."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(set_num))
    return os.path.join(RENDERS, "set_" + safe + ".png")


_SET_THUMB_PX = 260          # catalogue scans run to 1.7 MB; a tile needs far less


def _shrink_set_image(path):
    """Downscale a cached set scan in place.  Rebrickable serves some sets at
    full catalogue resolution (up to ~1.7 MB), which is absurd for a 56x42
    tile.  Best-effort: any failure leaves the original in place."""
    try:
        from PIL import Image
    except Exception:
        return path
    try:
        im = Image.open(path)
        if max(im.size) <= _SET_THUMB_PX:
            return path
        im = im.convert("RGB")
        im.thumbnail((_SET_THUMB_PX, _SET_THUMB_PX), Image.LANCZOS)
        tmp = path + ".shrink.jpg"
        im.save(tmp, "JPEG", quality=82, optimize=True)
        os.replace(tmp, path)
    except Exception:
        pass
    return path


def resolve_set_image(set_num):
    """Cache path for a set's catalogue image, or None if the catalogue has
    none for that set.  Same server-side proxy as part renders: the browser
    never talks to the CDN."""
    key = f"set:{set_num}|img"
    dst = _set_image_path(set_num)
    if os.path.exists(dst) and os.path.getsize(dst) > 500:
        return dst
    with _render_lock:
        if key in _render_miss:
            return None
    meta = engine()["data"]["sets"].get(set_num)
    url = ((meta or {}).get("img") or "").strip()
    if url:
        got = _fetch_cdn_image(url, dst)
        if got:
            return _shrink_set_image(got)
    with _render_lock:
        _render_miss.add(key)
    _remember_miss(key)
    return None


def set_thumb(set_num):
    """Same-origin URL for a set image, or '' when the set has none."""
    return f"/render/sets/{urllib.parse.quote(str(set_num), safe='')}.png"


def resolve_render(pn, color=""):
    """The cache path for a part render, trying the requested colour then the
    part's default.  None when the CDN has nothing for the part at all.

    The fallback chain is capped: each CDN attempt costs ~1.7 s on a 404, so
    the old six-colour chain was ~10 s per missing part.  Two tries is enough
    -- the explicit colour a user picked, then the part's own default.
    """
    # Minifigs have a catalogue photo, not an LDraw render.  Route them to
    # their own image so /render/ works for both kinds of hit.
    if pn.startswith("fig-"):
        dst = _render_path(pn, "fig")
        if os.path.exists(dst) and os.path.getsize(dst) > 500:
            return dst
        m = _minifig_index().get(pn)
        if m and m.get("img"):
            return _fetch_cdn_image(m["img"], dst)
        return None
    want = _pick_colour(pn, color)
    got = _fetch_render(pn, want)
    if got is None and want != "auto":
        got = _fetch_render(pn, "auto")
    return got


# ---------------------------------------------------------------- thumbnail proxy
def thumb_part(pn, color=""):
    """Same-origin render URL for a part+colour.

    Was an absolute cdn.rebrickable.com URL; that made every gallery image a
    cross-origin request the page could not see fail.  Now it points at our
    own /render/ endpoint, which fetches and caches the render server-side.
    """
    return render_url(pn, str(color) if color else "")


# ---------------------------------------------------------------- peel
def compute_peel(n_sets=12, year_from=None, year_to=None, theme=None,
                 min_gain=0.25, limit=60):
    eng = engine()
    pile = load_pile()
    keys = pile_to_keys(pile)
    if not keys:
        return {"candidates": [], "unexplained": 0, "empty": True}
    # `matched` is every set that could still explain the pile, ranked -- the
    # full narrowing list.  `chosen` is the greedy peel: the sets that best
    # account for the pile, used to work out what is left over.
    matched, total = rank_sets(keys, eng["data"], eng["idf"], eng["rev"],
                               year_from=year_from, year_to=year_to,
                               theme=theme, limit=limit,
                               rev_pn=eng["rev_pn"])
    chosen, left = peel(keys, eng["data"], eng["idf"], eng["rev"], eng["rev_pn"],
                        n_sets=n_sets, year_from=year_from, year_to=year_to,
                        theme=theme, min_gain=min_gain, verbose=False)
    return {
        "candidates": chosen,
        "matched": matched,
        "matched_total": total,
        "unexplained": len(left),
        "empty": False,
        "pile_keys": len(keys),
    }


def get_peel(params):
    """Cached peel result; recomputed when the pile changed."""
    n_sets = int(params.get("k", [12])[0])
    yf = params.get("year_from", [None])[0]
    yt = params.get("year_to", [None])[0]
    th = params.get("theme", [None])[0]
    yf = int(yf) if yf else None
    yt = int(yt) if yt else None
    key = (n_sets, yf, yt, th)
    with _pile_lock:
        cached = _peel_cache.get("result")
        if cached and not _peel_cache.get("dirty") and _peel_cache.get("key") == key:
            return cached
    res = compute_peel(n_sets=n_sets, year_from=yf, year_to=yt, theme=th)
    with _pile_lock:
        _peel_cache.update({"result": res, "dirty": False, "key": key,
                            "ts": time.time()})
    return res


# ---------------------------------------------------------------- HTTP handler
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype="text/html; charset=utf-8"):
        if not os.path.exists(path):
            self.send_error(404, "not found")
            return
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # HTML must never be cached (it carries the asset version); JS/CSS are
        # versioned by the ?v= query string the page emits, so they may be
        # cached but must be revalidated when the version changes.
        if ctype.startswith("text/html"):
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # -- auth helpers
    def _cookies(self):
        out = {}
        raw = self.headers.get("Cookie") or ""
        for bit in raw.split(";"):
            if "=" in bit:
                k, _, v = bit.partition("=")
                out[k.strip()] = v.strip()
        return out

    def _secure(self):
        # Trust the proxy header: behind NPM the browser talks HTTPS but the
        # app sees plain HTTP, so cookie Secure must follow X-Forwarded-Proto.
        return (self.headers.get("X-Forwarded-Proto", "").lower() == "https")

    def _user(self):
        tok = self._cookies().get(auth.COOKIE_NAME)
        return auth.read_token(tok) if tok else None

    def _redirect(self, where, code=302):
        self.send_response(code)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _versioned_html(self, path):
        """Serve an HTML page with /static/<name> refs stamped ?v=<mtime>.

        The static handler sends no Cache-Control, so without this the browser
        may keep an old app.js indefinitely and the UI silently disagrees with
        the API.  The mtime changes on every edit, so the URL changes with it."""
        with open(path, "r", encoding="utf-8") as f:
            html = f.read()

        def stamp(m):
            name = m.group(1)
            fp = os.path.join(STATIC, name)
            try:
                v = int(os.path.getmtime(fp))
            except OSError:
                return m.group(0)
            return "/static/%s?v=%d" % (name, v)

        html = re.sub(r"/static/([A-Za-z0-9_.-]+)", stamp, html)
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _static_asset(self, p):
        """Serve /static/<name> with a strict whitelist -- no path traversal."""
        name = p[len("/static/"):]
        if "/" in name or "\\" in name or name in ("", ".", ".."):
            return self._json({"error": "no route"}, 404)
        path = os.path.join(STATIC, name)
        if not os.path.isfile(path):
            return self._json({"error": "not found"}, 404)
        ctype = {
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".svg": "image/svg+xml",
        }.get(os.path.splitext(name)[1], "application/octet-stream")
        return self._file(path, ctype)

    def _deny(self):
        """Unauthenticated: API gets 401 JSON, pages get a redirect to /login."""
        if self.path.startswith("/api/"):
            return self._json({"error": "auth required"}, 401)
        return self._redirect("/login")

    # -- routes
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path

        # ---- auth gate (everything except the health check)
        if p != "/api/status":
            data = auth.load()
            if not auth.has_admin(data):
                # First run: every route funnels to /setup so there is no way
                # to reach the app before an admin exists.
                if p in ("/setup", "/api/setup"):
                    return self._file(os.path.join(STATIC, "setup.html"))
                if p.startswith("/static/"):
                    return self._static_asset(p)
                if p.startswith("/api/"):
                    return self._json({"error": "setup required",
                                       "needs_setup": True}, 403)
                return self._redirect("/setup")

            user = self._user()
            if p == "/setup":
                # Setup already done -- refuse to reopen the creation path.
                return self._json({"error": "already set up"}, 409)
            if p in ("/login", "/api/authstate"):
                if p == "/login":
                    return self._versioned_html(os.path.join(STATIC, "login.html"))
                return self._json({"needs_setup": False,
                                   "authenticated": bool(user)})
            if not user:
                if p.startswith("/static/"):
                    return self._static_asset(p)
                return self._deny()

        if p == "/" or p == "/index.html":
            return self._versioned_html(os.path.join(STATIC, "index.html"))
        if p.startswith("/static/"):
            return self._static_asset(p)

        if p == "/api/status":
            eng = engine()
            pile = load_pile()
            return self._json({
                "ok": True,
                "sets": len(eng["data"]["set_parts"]),
                "parts": len(eng["data"]["part_names"]),
                "colors": len(eng["data"]["colors"]),
                "load_seconds": eng["load_seconds"],
                "pile_entries": len(pile["entries"]),
                "pile_distinct": len(pile_to_keys(pile)),
            })

        if p == "/api/search":
            term = q.get("q", [""])[0]
            color = q.get("color", [None])[0]
            limit = int(q.get("limit", [40])[0])
            try:
                hits = search_parts(term, color=color, limit=limit)
            except Exception as e:
                return self._json({"error": str(e)}, 500)
            return self._json({"hits": hits, "total": len(hits)})

        if p.startswith("/api/parts/"):
            pn = unquote(p[len("/api/parts/"):])
            d = engine()["data"]
            if pn.startswith("fig-"):
                m = _minifig_index().get(pn)
                if not m:
                    return self._json({"error": "unknown minifig"}, 404)
                return self._json({
                    "part": pn, "name": m["name"], "kind": "minifig",
                    "in_sets": len(m["sets"]),
                    "sets": sorted(m["sets"])[:60],
                    "colors": [],
                })
            if pn not in d["part_names"]:
                return self._json({"error": "unknown part"}, 404)
            return self._json({
                "part": pn,
                "name": d["part_names"][pn],
                "in_sets": d["part_any_count"].get(pn, 0),
                "colors": colors_for_part(pn),
            })

        if p.startswith("/render/sets/") and p.endswith(".png"):
            sn = unquote(p[len("/render/sets/"):-4])
            if not sn or "/" in sn or "\\" in sn or sn in (".", ".."):
                return self._json({"error": "no route"}, 404)
            try:
                path = resolve_set_image(sn)
            except Exception:
                path = None
            if not path:
                return self._json({"error": "no image"}, 404)
            return self._file(path, "image/jpeg")

        if p.startswith("/render/"):
            # Same-origin thumbnail: the browser asks us, we fetch the LDraw
            # render server-side and cache it.  Never 500 -- a missing render
            # is a 404 the <img> onerror handler can show as a placeholder.
            rest = p[len("/render/"):]
            if not rest.endswith(".png"):
                return self._json({"error": "no route"}, 404)
            rest = rest[:-4]
            pn, _, color = rest.partition("/")
            pn = unquote(pn)
            color = unquote(color)
            if not pn or "/" in pn or "\\" in pn or pn in (".", ".."):
                return self._json({"error": "no route"}, 404)
            try:
                path = resolve_render(pn, color)
            except Exception:
                path = None
            if not path:
                return self._json({"error": "no render"}, 404)
            # The cache holds LDraw PNGs and (as a fallback) element JPEGs.
            ctype = "image/png"
            try:
                with open(path, "rb") as fh:
                    if fh.read(2) == b"\xff\xd8":
                        ctype = "image/jpeg"
            except Exception:
                pass
            return self._file(path, ctype)

        if p.startswith("/api/thumb/"):
            rest = p[len("/api/thumb/"):]
            bits = rest.split("/")
            pn = unquote(bits[0])
            color = unquote(bits[1]) if len(bits) > 1 else ""
            return self._json({"url": render_url(pn, color)})

        if p.startswith("/library/"):
            # Cached LDraw renders used by the recognition assist.  Whitelist
            # the filename to a single .png with no path separators.
            name = p[len("/library/"):]
            if "/" in name or "\\" in name or not name.endswith(".png") \
                    or name in (".png", "..png"):
                return self._json({"error": "no route"}, 404)
            path = os.path.join(HERE, "library", name)
            if not os.path.isfile(path):
                return self._json({"error": "not found"}, 404)
            return self._file(path, "image/png")

        if p == "/api/recognise":
            # POST only -- see do_POST.  GET is a 405 so a stray fetch cannot
            # trigger a model load.
            return self._json({"error": "POST only"}, 405)

        if p == "/api/me":
            u2 = self._user()
            if not u2:
                return self._json({"error": "auth required"}, 401)
            out = {"user": u2}
            if u2.get("role") == "admin":
                out["users"] = auth.list_users(auth.load())
            return self._json(out)

        if p == "/api/settings":
            if self._user().get("role") != "admin":
                return self._json({"error": "admin only"}, 403)
            s = load_settings()
            key = str(s.get("rebrickable_api_key") or "")
            return self._json({
                "rebrickable_api_key_set": bool(key),
                "rebrickable_api_key_hint": (key[:4] + "…" + key[-4:]) if len(key) > 8 else "",
            })

        if p == "/api/pile":
            pile = load_pile()
            d = engine()["data"]
            out = []
            for e in pile["entries"]:
                out.append({
                    "part": e["part"], "color": e["color"], "qty": e.get("qty", 1),
                    "name": e.get("name") or d["part_names"].get(e["part"], "?"),
                    "color_name": ("minifigure" if str(e["color"]) == "fig"
                                   else d["colors"].get(str(e["color"]), e["color"])),
                    "thumb": thumb_part(e["part"], str(e["color"])),
                    "in_sets": d["part_set_count"].get(f"{e['part']}|{e['color']}", 0),
                })
            return self._json({"entries": out, "count": len(out),
                               "distinct": len(pile_to_keys(pile))})

        if p == "/api/peel":
            try:
                return self._json(get_peel(q))
            except Exception as e:
                return self._json({"error": str(e)}, 500)

        return self._json({"error": "no route"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        body = self._body()

        # ---- auth endpoints (reachable without a session)
        if p == "/api/setup":
            data = auth.load()
            if auth.has_admin(data):
                return self._json({"error": "already set up"}, 409)
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            user, err = auth.create_user(username, password, role="admin")
            if err:
                return self._json({"error": err}, 400)
            tok = auth.make_token(user["username"])
            body_bytes = json.dumps({"ok": True, "user": user}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie",
                             auth.cookie_header(tok, secure=self._secure()))
            self.end_headers()
            self.wfile.write(body_bytes)
            return

        if p == "/api/login":
            ip = self.client_address[0]
            if auth.limiter.blocked(ip):
                return self._json(
                    {"error": "Too many attempts. Try again in a few minutes."}, 429)
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            user = auth.authenticate(username, password)
            if not user:
                auth.limiter.record(ip)
                # Deliberately identical for unknown user and bad password.
                return self._json({"error": "Incorrect username or password."}, 401)
            auth.limiter.reset(ip)
            tok = auth.make_token(user["username"])
            body_bytes = json.dumps({"ok": True, "user": user}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie",
                             auth.cookie_header(tok, secure=self._secure()))
            self.end_headers()
            self.wfile.write(body_bytes)
            return

        if p == "/api/logout":
            body_bytes = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body_bytes)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie",
                             auth.clear_cookie_header(secure=self._secure()))
            self.end_headers()
            self.wfile.write(body_bytes)
            return

        # ---- everything below needs a session
        user = self._user()
        if not user:
            return self._json({"error": "auth required"}, 401)

        # user management (admin only)
        if p == "/api/users":
            if user.get("role") != "admin":
                return self._json({"error": "admin only"}, 403)
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            role = "admin" if body.get("role") == "admin" else "user"
            new_user, err = auth.create_user(username, password, role=role)
            if err:
                return self._json({"error": err}, 400)
            return self._json({"ok": True, "user": new_user})

        if p == "/api/settings":
            # Admin only.  The Rebrickable API key is optional -- images work
            # without it; with it, a part that has neither an LDraw render nor
            # an element photo can fall back to the API's part_img_url.
            if user.get("role") != "admin":
                return self._json({"error": "admin only"}, 403)
            s = load_settings()
            if "rebrickable_api_key" in body:
                k = str(body.get("rebrickable_api_key") or "").strip()
                if k:
                    s["rebrickable_api_key"] = k
                else:
                    s.pop("rebrickable_api_key", None)
                save_settings(s)
            key = str(s.get("rebrickable_api_key") or "")
            return self._json({
                "ok": True,
                "rebrickable_api_key_set": bool(key),
                "rebrickable_api_key_hint": (key[:4] + "…" + key[-4:]) if len(key) > 8 else "",
            })

        if p == "/api/recognise":
            # Accepts the captured photo as a data URL.  Saves it to the
            # captures dir and returns CLIP suggestions.  This is an ASSIST:
            # it never writes to the pile, the user still taps a result.
            data_url = str(body.get("image", ""))
            colour = body.get("colour") or body.get("color") or None
            if "," not in data_url:
                return self._json({"error": "image required"}, 400)
            try:
                import base64
                blob = base64.b64decode(data_url.split(",", 1)[1])
            except Exception as e:
                return self._json({"error": f"bad image: {e}"}, 400)
            os.makedirs(CAPTURES, exist_ok=True)
            shot = os.path.join(CAPTURES, f"cap_{int(time.time()*1000)}.jpg")
            with open(shot, "wb") as f:
                f.write(blob)
            try:
                import recognize
                res = recognize.recognise(shot, engine()["data"],
                                          colour=colour, limit=6)
            except Exception as e:
                res = {"hits": [], "error": str(e)}
            res["image"] = os.path.basename(shot)
            return self._json(res)

        if p == "/api/confirm":
            part = str(body.get("part", "")).strip()
            color = str(body.get("color", "-1")).strip()
            qty = int(body.get("qty", 1) or 1)
            if not part:
                return self._json({"error": "part required"}, 400)
            d = engine()["data"]
            if part.startswith("fig-"):
                m = _minifig_index().get(part)
                if not m:
                    return self._json({"error": f"unknown minifig {part}"}, 400)
                name = m["name"]
                color = "fig"
            elif part not in d["part_names"]:
                return self._json({"error": f"unknown part {part}"}, 400)
            else:
                name = d["part_names"][part]
            with _pile_lock:
                pile = load_pile()
                hit = None
                for e in pile["entries"]:
                    if e["part"] == part and str(e["color"]) == color:
                        hit = e
                        break
                if hit:
                    hit["qty"] = int(hit.get("qty", 1)) + qty
                else:
                    pile["entries"].append({"part": part, "color": color,
                                            "qty": qty, "name": name})
                save_pile(pile)
                count = len(pile["entries"])
            return self._json({"ok": True, "added": {"part": part, "color": color,
                                                     "qty": qty, "name": name},
                               "count": count})

        if p == "/api/undo":
            with _pile_lock:
                pile = load_pile()
                if not pile["entries"]:
                    return self._json({"ok": False, "error": "pile empty"}, 400)
                removed = pile["entries"].pop()
                save_pile(pile)
                count = len(pile["entries"])
            return self._json({"ok": True, "removed": removed, "count": count})

        if p == "/api/remove":
            part = str(body.get("part", ""))
            color = str(body.get("color", ""))
            with _pile_lock:
                pile = load_pile()
                before = len(pile["entries"])
                pile["entries"] = [e for e in pile["entries"]
                                   if not (e["part"] == part and str(e["color"]) == color)]
                save_pile(pile)
            return self._json({"ok": True, "removed": before - len(pile["entries"])})

        if p == "/api/pile/import":
            text = body.get("text", "")
            d = engine()["data"]
            n = 0
            with _pile_lock:
                pile = load_pile()
                for line in text.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    toks = line.replace(",", " ").split()
                    pn = toks[0]
                    cid = toks[1] if len(toks) > 1 else "-1"
                    qty = 1
                    if len(toks) > 2:
                        try:
                            qty = int(float(toks[2]))
                        except ValueError:
                            qty = 1
                    if cid not in d["colors"]:
                        nm = cid.strip().lower()
                        cid = d["color_by_name"].get(nm, "-1")
                    pile["entries"].append({
                        "part": pn, "color": cid, "qty": qty,
                        "name": d["part_names"].get(pn, pn)})
                    n += 1
                save_pile(pile)
                count = len(pile["entries"])
            return self._json({"ok": True, "imported": n, "count": count})

        if p == "/api/pile/clear":
            with _pile_lock:
                save_pile({"entries": []})
            return self._json({"ok": True, "count": 0})

        if p == "/api/users/delete":
            if user.get("role") != "admin":
                return self._json({"error": "admin only"}, 403)
            err = auth.delete_user(str(body.get("username", "")), user["username"])
            if err:
                return self._json({"error": err}, 400)
            return self._json({"ok": True})

        if p == "/api/confirm-set":
            # record that a candidate set is confirmed; subtract its parts
            s = str(body.get("set", ""))
            d = engine()["data"]
            if s not in d["set_parts"]:
                return self._json({"error": "unknown set"}, 400)
            with _pile_lock:
                pile = load_pile()
                sp = d["set_parts"][s]
                for e in pile["entries"]:
                    k = f"{e['part']}|{e['color']}"
                    if k in sp and e.get("qty", 1) > 0:
                        e["qty"] = max(0, e.get("qty", 1) - sp[k])
                pile["entries"] = [e for e in pile["entries"] if e.get("qty", 1) > 0]
                save_pile(pile)
            return self._json({"ok": True, "set": s, "remaining": len(pile["entries"])})

        return self._json({"error": "no route"}, 404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8099)
    a = ap.parse_args()

    print("loading engine...", file=sys.stderr)
    eng = engine()
    print(f"  {len(eng['data']['set_parts'])} sets, "
          f"{len(eng['data']['part_names'])} parts in {eng['load_seconds']}s",
          file=sys.stderr)

    # Warm the recogniser in the background.  Loading CLIP is ~10-15 s and
    # used to land on the user's first capture, which is long enough for a
    # reverse proxy to time out and answer with its own HTML error page.
    def _warm():
        try:
            import recognize
            recognize._load_model()
            recognize._load_emb_cache()
            recognize._load_probe_failed()
        except Exception as e:
            print(f"  recogniser warm-up skipped: {e}", file=sys.stderr)

    threading.Thread(target=_warm, daemon=True).start()

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"BrickID stage 1 -> http://{a.host}:{a.port}/", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
