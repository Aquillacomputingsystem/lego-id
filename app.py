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
import argparse, json, os, sys, threading, time, re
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
    """Search parts by number and/or name.  Colour filters to parts that
    actually exist in that colour (per the set inventory data)."""
    d = engine()["data"]
    pnames = d["part_names"]
    q = _norm(q or "")
    # an exact part number wins immediately
    hits = []
    if q and q in pnames:
        hits.append(q)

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
            "thumb": f"/api/thumb/{pn}/{color or ''}",
        })
        if len(out) >= limit:
            break
    return out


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


# ---------------------------------------------------------------- thumbnail proxy
def thumb_part(pn, color=""):
    """Thumbnail URL for a part.  Uses the LDraw render path confirmed working
    at stage 0: cdn.rebrickable.com/media/parts/ldraw/{color}/{part}.png
    Falls back to the part photo from inventory data if the user browsed one."""
    if color:
        return f"https://cdn.rebrickable.com/media/parts/ldraw/{color}/{pn}.png"
    d = engine()["data"]
    # try a colour this part exists in
    for s, sp in d["set_parts"].items():
        for k in sp:
            p, cid = k.split("|", 1)
            if p == pn:
                return f"https://cdn.rebrickable.com/media/parts/ldraw/{cid}/{pn}.png"
    return f"https://cdn.rebrickable.com/media/parts/ldraw/0/{pn}.png"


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
                    return self._file(os.path.join(STATIC, "login.html"))
                return self._json({"needs_setup": False,
                                   "authenticated": bool(user)})
            if not user:
                if p.startswith("/static/"):
                    return self._static_asset(p)
                return self._deny()

        if p == "/" or p == "/index.html":
            return self._file(os.path.join(STATIC, "index.html"))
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
            if pn not in d["part_names"]:
                return self._json({"error": "unknown part"}, 404)
            return self._json({
                "part": pn,
                "name": d["part_names"][pn],
                "in_sets": d["part_any_count"].get(pn, 0),
                "colors": colors_for_part(pn),
            })

        if p.startswith("/api/thumb/"):
            rest = p[len("/api/thumb/"):]
            bits = rest.split("/")
            pn = unquote(bits[0])
            color = unquote(bits[1]) if len(bits) > 1 else ""
            return self._json({"url": thumb_part(pn, color)})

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

        if p == "/api/pile":
            pile = load_pile()
            d = engine()["data"]
            out = []
            for e in pile["entries"]:
                out.append({
                    "part": e["part"], "color": e["color"], "qty": e.get("qty", 1),
                    "name": e.get("name") or d["part_names"].get(e["part"], "?"),
                    "color_name": d["colors"].get(str(e["color"]), e["color"]),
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
            if part not in d["part_names"]:
                return self._json({"error": f"unknown part {part}"}, 400)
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

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"BrickID stage 1 -> http://{a.host}:{a.port}/", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
