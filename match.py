#!/usr/bin/env python3
"""
LEGO set identification from a parts list.

Usage:
    python3 match.py parts.txt [--min-score 0.25] [--top 40] [--year 1980 2005]
                                [--theme 1] [--min-rare 0]

Input file: one part per line, any of:
    3001 4 red 50          (part_id color_id qty)
    3001 red 50            (part_id color_name qty)
    3001 4                 (part_id color_id, qty default 1)
    3001 red               (part_id color_name, qty default 1)
    3001                   (part_id, qty 1, color ignored)

Lines starting with # are ignored.

Scoring: rare parts carry the signal.  A set is scored on the *rarest*
weighted fraction of the user's parts it contains.  A set that shares 40
generic 2x4s scores far lower than a set sharing 3 rare moulded parts.
"""
import csv, sys, os, argparse, math
from collections import defaultdict

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.pkl")


def load(verbose=True):
    import pickle
    if os.path.exists(CACHE):
        with open(CACHE, "rb") as f:
            return pickle.load(f)

    def rd(name):
        with open(os.path.join(DATA, name), newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                yield row

    if verbose:
        print("loading sets...", file=sys.stderr)
    sets = {}
    for r in rd("sets.csv"):
        sets[r["set_num"]] = {
            "name": r["name"], "year": r["year"], "theme": r["theme_id"],
            "num_parts": r["num_parts"], "img": r["img_url"],
        }

    if verbose:
        print("loading inventories...", file=sys.stderr)
    inv_to_set = {}
    for r in rd("inventories.csv"):
        # only the primary (first) inventory per set matters for scoring
        s = r["set_num"]
        if s not in inv_to_set:
            inv_to_set[int(r["id"])] = s

    if verbose:
        print("loading colors...", file=sys.stderr)
    colors = {}
    for r in rd("colors.csv"):
        colors[r["id"]] = r["name"]
    color_by_name = {v.strip().lower(): k for k, v in colors.items()}

    if verbose:
        print("loading parts...", file=sys.stderr)
    part_names = {}
    part_cat = {}
    for r in rd("parts.csv"):
        part_names[r["part_num"]] = r["name"]
        part_cat[r["part_num"]] = r["part_cat_id"]

    if verbose:
        print("loading inventory_parts (big)...", file=sys.stderr)
    # set -> {part_key: qty}   part_key = "part|color"
    set_parts = defaultdict(dict)
    part_set_count = defaultdict(int)      # part_key -> how many sets contain it
    part_any_count = defaultdict(int)       # part_num -> how many sets (any colour)
    for r in rd("inventory_parts.csv"):
        inv = int(r["inventory_id"])
        s = inv_to_set.get(inv)
        if s is None:
            continue
        pn = r["part_num"]
        cid = r["color_id"]
        key = pn + "|" + cid
        qty = int(r["quantity"] or 0)
        if qty <= 0:
            continue
        d = set_parts[s]
        if key in d:
            d[key] += qty
        else:
            d[key] = qty

    for s, d in set_parts.items():
        for k in d:
            part_set_count[k] += 1
            part_any_count[k.split("|")[0]] += 1

    if verbose:
        print("loading themes...", file=sys.stderr)
    themes = {}
    for r in rd("themes.csv"):
        themes[r["id"]] = r["name"]

    data = {
        "sets": sets, "set_parts": dict(set_parts),
        "part_set_count": dict(part_set_count),
        "part_any_count": dict(part_any_count),
        "colors": colors, "color_by_name": color_by_name,
        "part_names": part_names, "themes": themes,
    }
    with open(CACHE, "wb") as f:
        pickle.dump(data, f, protocol=4)
    return data


# ---------- idf weighting ----------
def build_idf(data):
    n = max(1, len(data["set_parts"]))
    idf = {}
    for k, c in data["part_set_count"].items():
        # rarer part -> higher weight.  floor at 1.0 so common parts still count a little
        idf[k] = max(1.0, math.log((n + 1) / (c + 1)) + 1.0)
    return idf


# ---------- parse user input ----------
def parse_parts(path, data):
    color_by_name = data["color_by_name"]
    colors = data["colors"]
    out = {}   # key -> qty
    unknown = []
    with open(path, encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # split on commas too
            line = line.replace(",", " ")
            toks = line.split()
            pn = toks[0]
            qty = 1
            cid = None
            if len(toks) >= 3:
                cid = toks[1]
                try:
                    qty = int(float(toks[2]))
                except ValueError:
                    qty = 1
            elif len(toks) == 2:
                cid = toks[1]
            # resolve colour
            if cid is None:
                cid = "-1"
            else:
                if cid not in colors:
                    nm = cid.strip().lower()
                    if nm in color_by_name:
                        cid = color_by_name[nm]
                    elif nm.isdigit() and nm in colors:
                        cid = nm
                    else:
                        unknown.append((ln, line, "colour?"))
                        cid = "-1"
            key = pn + "|" + str(cid)
            out[key] = out.get(key, 0) + qty
    return out, unknown


# ---------- scoring ----------
def build_reverse(data):
    """part_key -> set of set_nums"""
    rev = defaultdict(set)
    for s, d in data["set_parts"].items():
        for k in d:
            rev[k].add(s)
    return rev


def build_reverse_pn(data):
    rev = defaultdict(set)
    for s, d in data["set_parts"].items():
        for k in d:
            rev[k.split("|")[0]].add(s)
    return rev


def run(user_parts, data, idf, rev, min_score=0.0, top=40,
        year_range=None, theme=None, min_rare=0, part_num_only=False,
        rev_pn=None):
    # aggregate weights per set
    set_w = defaultdict(float)          # set -> sum of weights of matched user parts
    set_matched = defaultdict(list)     # set -> matched keys
    user_total_w = 0.0
    for key, qty in user_parts.items():
        w = idf.get(key, 1.0) if not part_num_only else idf.get(key.split("|")[0], 1.0)
        user_total_w += w * (1.0 + 0.15 * math.log1p(max(0, qty - 1)))
        if part_num_only:
            pn = key.split("|")[0]
            for s in rev_pn.get(pn, ()):
                ew = idf.get(key, 1.0)
                set_w[s] += ew * (1.0 + 0.15 * math.log1p(max(0, qty - 1)))
                set_matched[s].append(key)
        else:
            for s in rev.get(key, ()):
                set_w[s] += w * (1.0 + 0.15 * math.log1p(max(0, qty - 1)))
                set_matched[s].append(key)

    results = []
    for s, w in set_w.items():
        if w < min_score * user_total_w:
            continue
        meta = data["sets"].get(s, {})
        nm = (meta.get("name") or "").lower()
        np_ = meta.get("num_parts") or "0"
        if nm in ("bundle", "set of parts") or nm.startswith("bundle"):
            continue
        if nm.endswith("collection") and "bundle" in nm:
            continue
        try:
            if int(np_) < 30:
                continue
        except Exception:
            pass
        yr = int(meta.get("year") or 0)
        if year_range and not (year_range[0] <= yr <= year_range[1]):
            continue
        if theme and str(meta.get("theme")) != str(theme):
            continue
        # coverage of the user's weighted inventory
        cov = w / user_total_w if user_total_w else 0.0
        # how many sets contain these matched parts (rarity of the match)
        matched = set_matched[s]
        avg_rarity = sum(1.0 / max(1, data["part_set_count"].get(k, 1)) for k in matched) / max(1, len(matched))
        # score: weighted coverage of the user's list, boosted by rarity of match
        # and by the set's own size relative to matched count (a 200-part set that
        # accounts for 200 of your parts is more convincing than a 5000-part set
        # that happens to contain 200 of them)
        rare_frac = sum(1.0 for k in matched if data["part_set_count"].get(k,1) < 200) / max(1,len(matched))
        size_bonus = min(1.0, len(matched) / max(1.0, min(400, int(np_ or 400) * 0.6))) if np_ else 1.0
        score = cov * (0.45 + 0.35 * rare_frac + 0.20 * size_bonus)
        results.append({
            "set": s, "name": meta.get("name", ""), "year": yr,
            "theme": data["themes"].get(str(meta.get("theme")), "?"),
            "num_parts": meta.get("num_parts", ""), "img": meta.get("img", ""),
            "coverage": cov, "score": score, "matched": len(matched),
            "matched_keys": matched, "w": w,
        })
    results.sort(key=lambda r: (-r["score"], -r["w"]))
    return results[:top]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("parts_file")
    ap.add_argument("--min-score", type=float, default=0.02)
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--year", nargs=2, type=int, default=None)
    ap.add_argument("--theme", default=None)
    ap.add_argument("--min-rare", type=int, default=0)
    ap.add_argument("--no-color", action="store_true",
                    help="match on part number only (ignore colour)")
    a = ap.parse_args()

    data = load()
    idf = build_idf(data)
    rev = build_reverse(data)

    user, unknown = parse_parts(a.parts_file, data)
    if not user:
        print("no parts parsed"); sys.exit(1)
    print(f"# {len(user)} distinct part/colour entries parsed", file=sys.stderr)
    for u in unknown:
        print(f"# line {u[0]}: {u[1]}  ({u[2]})", file=sys.stderr)

    rev_pn = build_reverse_pn(data)
    res = run(user, data, idf, rev, min_score=a.min_score, top=a.top,
              year_range=a.year, theme=a.theme, min_rare=a.min_rare,
              part_num_only=a.no_color, rev_pn=rev_pn)

    print(f"\n{'SET':<12} {'SCORE':>6} {'COV':>6} {'MATCH':>6}  {'YEAR':>5}  NAME")
    print("-" * 100)
    for r in res:
        print(f"{r['set']:<12} {r['score']:>6.3f} {r['coverage']:>6.2%} {r['matched']:>6}  "
              f"{r['year']:>5}  {r['name'][:48]}  [{r['theme']}]")

    print("\nTOP MATCH DETAIL")
    for r in res[:10]:
        print(f"\n{r['set']} {r['name']} ({r['year']}) - {r['theme']} - {r['num_parts']} pcs")
        print(f"   coords: score={r['score']:.3f} coverage={r['coverage']:.1%} "
              f"matched={r['matched']}/{len(user)}")
        for k in r["matched_keys"][:15]:
            pn, cid = k.split("|")
            nm = data["part_names"].get(pn, "?")
            cn = data["colors"].get(cid, "?")
            print(f"   + {pn} {nm} [{cn}]")


if __name__ == "__main__":
    main()
