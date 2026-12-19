#!/usr/bin/env python3
"""
peel.py -- iterative set identification from a bulk parts pile.

Why: with a mixed pile (many sets in one tub), plain overlap ranking favours
huge modern sets that happen to contain generic bricks.  Instead we do
greedy peeling: pick the set that best *explains* the remaining pile, remove
the parts it accounts for, repeat.  Each set must earn its place by covering
parts the pile still has and nobody has explained yet.

Usage:
    python3 peel.py pile.txt [--top 25] [--peel 12] [--year-from 1980]
                             [--year-to 2000] [--min-gain 0.08]
"""
import csv, sys, os, argparse, math, pickle
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from match import load, build_idf, build_reverse, build_reverse_pn, parse_parts
import re as _re

def re_alt(s):
    """base set number, collapsing -1/-2/-3 inventory variants"""
    m = _re.match(r"^(.*)-\d+$", s)
    return m.group(1) if m else s


def eligible(data, s, year_from=None, year_to=None, theme=None,
             min_parts=30, allow_bundles=False):
    meta = data["sets"].get(s)
    if not meta:
        return False
    nm = (meta.get("name") or "").lower()
    if not allow_bundles:
        if nm.startswith("bundle") or nm in ("bundle", "set of parts"):
            return False
        if "ultimate battle" in nm:      # promotional multi-set boxes
            return False
    try:
        np_ = int(meta.get("num_parts") or 0)
    except Exception:
        np_ = 0
    if np_ < min_parts:
        return False
    yr = int(meta.get("year") or 0)
    if year_from and yr < year_from:
        return False
    if year_to and yr > year_to:
        return False
    if theme and str(meta.get("theme")) != str(theme):
        return False
    return True


def spread_score(matched_keys, pile_counts, idf, set_size):
    """How much of the as-yet-unexplained pile does this set account for,
    weighted toward rare parts."""
    w = 0.0
    tot = 0.0
    for k in matched_keys:
        iw = idf.get(k, 1.0)
        tot += iw
        # how much of this set's need the pile can satisfy
        have = pile_counts.get(k, 0)
        need = matched_keys[k] if isinstance(matched_keys, dict) else 1
        fill = min(1.0, have / max(1, need))
        w += iw * fill
    return w, tot


def peel(pile, data, idf, rev, rev_pn, n_sets=10, top=10,
         year_from=None, year_to=None, theme=None, min_gain=0.25,
         min_parts=30, allow_bundles=False, verbose=True):
    """pile: dict part_key -> qty available"""
    remaining = dict(pile)
    chosen = []
    used = set()

    for round_ in range(n_sets):
        if not remaining:
            break
        # candidate scores: only sets that share parts with what's left
        cand_w = defaultdict(float)
        cand_matched = defaultdict(list)
        total_w = 0.0
        for k, q in remaining.items():
            iw = idf.get(k, 1.0) * (1.0 + 0.2 * math.log1p(max(0, q - 1)))
            total_w += iw
            for s in rev.get(k, ()):
                if s in used:
                    continue
                cand_w[s] += iw
                cand_matched[s].append(k)

        ranked = []
        for s, w in cand_w.items():
            if s in used:
                continue
            if re_alt(s) in used:
                continue
            if not eligible(data, s, year_from, year_to, theme,
                            min_parts=min_parts, allow_bundles=allow_bundles):
                continue
            keys = cand_matched[s]
            meta = data["sets"][s]
            np_ = int(meta.get("num_parts") or 1)
            # fraction of pile explained
            cov = w / total_w if total_w else 0.0
            # how much of THIS SET is present in the pile (completeness)
            set_keys = data["set_parts"][s]
            present = sum(1 for k in set_keys if k in remaining)
            completeness = present / max(1, len(set_keys))
            # rarity contribution: rare parts are the fingerprints
            rare = sum(1.0 for k in keys if data["part_set_count"].get(k, 1) <= 60)
            rare_frac = rare / max(1, len(keys))
            # combine: coverage of remaining pile is main term,
            # completeness of the set is the evidence it's really in there
            # A set must account for a decent slice of the pile, but "decent"
            # has to scale with how much is in the pile: a fixed floor of 15
            # matched parts meant a pile of 1-14 pieces could never rank
            # anything at all.  Require at least a third of the distinct pile
            # keys (min 1) so tiny parts-packs still cannot win on rare_frac.
            need_keys = max(1, min(15, len(remaining) // 3))
            if len(keys) < need_keys or cov < 0.01:
                continue
            # penalty for parts packs / accessory sets
            if "pack" in meta.get("name", "").lower() or "sprocket" in meta.get("name","").lower():
                score = (0.45*cov + 0.35*completeness + 0.20*rare_frac) * 0.5
            else:
                score = (0.45 * cov + 0.35 * completeness + 0.20 * rare_frac)
            ranked.append((score, cov, completeness, rare_frac, s, len(keys)))
        if not ranked:
            break
        ranked.sort(key=lambda t: -t[0])
        best = ranked[0]
        score, cov, completeness, rare_frac, s, nkey = best
        if score < min_gain:
            if verbose:
                print(f"  [stop] best remaining score {score:.3f} < {min_gain}", file=sys.stderr)
            break

        # subtract this set's parts from the pile
        sp = data["set_parts"][s]
        removed = 0
        for k, need in sp.items():
            if k in remaining:
                take = min(remaining[k], need)
                remaining[k] -= take
                removed += take
                if remaining[k] <= 0:
                    del remaining[k]
        used.add(s)
        used.add(re_alt(s))
        chosen.append({
            "set": s, "score": score, "cov": cov, "completeness": completeness,
            "rare": rare_frac, "matched": nkey, "removed": removed,
            "name": data["sets"][s]["name"], "year": data["sets"][s]["year"],
            "theme": data["themes"].get(str(data["sets"][s]["theme"]), "?"),
            "num_parts": data["sets"][s]["num_parts"],
        })
        if verbose:
            print(f"  round {round_+1}: {s:<10} {score:.3f} cov={cov:.1%} "
                  f"complete={completeness:.0%} rare={rare_frac:.0%} "
                  f"removed={removed} left={len(remaining)}  {chosen[-1]['name'][:40]}",
                  file=sys.stderr)
    return chosen, remaining


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pile_file")
    ap.add_argument("--peel", type=int, default=12)
    ap.add_argument("--year-from", type=int, default=None)
    ap.add_argument("--year-to", type=int, default=None)
    ap.add_argument("--theme", default=None)
    ap.add_argument("--min-gain", type=float, default=0.25)
    ap.add_argument("--min-parts", type=int, default=30)
    ap.add_argument("--bundles", action="store_true")
    a = ap.parse_args()

    data = load()
    idf = build_idf(data)
    rev = build_reverse(data)
    rev_pn = build_reverse_pn(data)
    pile, unknown = parse_parts(a.pile_file, data)
    if not pile:
        print("no parts parsed", file=sys.stderr); sys.exit(1)
    print(f"# pile: {len(pile)} distinct part/colour keys", file=sys.stderr)

    chosen, left = peel(pile, data, idf, rev, rev_pn,
                        n_sets=a.peel, year_from=a.year_from, year_to=a.year_to,
                        theme=a.theme, min_gain=a.min_gain, min_parts=a.min_parts,
                        allow_bundles=a.bundles)

    print(f"\n{'#':>2} {'SET':<12} {'SCORE':>6} {'COV':>6} {'FULL':>6} {'RARE':>5} "
          f"{'YEAR':>5}  NAME")
    print("-" * 105)
    for i, c in enumerate(chosen, 1):
        print(f"{i:>2} {c['set']:<12} {c['score']:>6.3f} {c['cov']:>6.1%} "
              f"{c['completeness']:>6.0%} {c['rare']:>5.0%} {c['year']:>5}  "
              f"{c['name'][:45]} [{c['theme']}]")
    print(f"\n{len(left)} pile keys unexplained after {len(chosen)} sets")


if __name__ == "__main__":
    main()
