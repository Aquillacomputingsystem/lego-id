#!/usr/bin/env python3
"""
peel.py -- rank sets against a growing pile of identified parts.

The point of this module is NARROWING, not answering:

    pile of 1 part   -> thousands of sets contain it
    pile of 5 parts  -> hundreds
    pile of 20 parts -> tens
    pile of 40 parts -> a handful

So every round returns a RANKED LIST of all sets that could still explain the
pile, not a single "winner".  A winner only makes sense once the pile is small
enough that one set genuinely dominates; before that the honest answer is "here
are the 500 sets this part appears in, add more parts to narrow it".

Two shapes of answer, both returned:

  * all_matched -- every eligible set sharing >=1 part with the pile, ranked.
    This is what "show me the sets until I narrow it down" means.
  * chosen -- greedy peeling: the sets that best *explain* the pile, used to
    subtract parts and find what is left over.  This is the "which of these
    thousand sets are actually in my tub" question.

Scoring separates the two situations that the old code conflated:
  coverage (how much of the pile the set explains)  -- dominates when the pile
     is large and specific
  completeness (how much of the SET the pile has)    -- dominates when the pile
     is small; a set that is 80% present is a strong signal even in a 3-part
     pile, whereas a set that is 0.4% present is noise.

Colour handling: pile keys are 'part|colour'.  A set inventory key is also
'part|colour', so a red 2x4 matches only red-set inventories directly, but the
set's part list is checked in a colour-tolerant way too (see _has) because
Rebrickable inventories use -1 (unspecified) and alternate colour ids for the
same mould, and a user picking "red" should not be shown only the 6 sets whose
inventory happens to use colour id 5 for that brick.
"""
import sys, os, argparse, math
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from match import load, build_idf, build_reverse, build_reverse_pn, parse_parts
import re as _re


def re_alt(s):
    """base set number, collapsing -1/-2/-3 inventory variants"""
    m = _re.match(r"^(.*)-\d+$", s)
    return m.group(1) if m else s


def set_thumb(set_num):
    """Same-origin set image URL.  Imported lazily to avoid a circular import
    (app imports peel); the CLI has no HTTP server so it yields ''."""
    try:
        from app import set_thumb as _st
        return _st(set_num)
    except Exception:
        return ""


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


def _key_parts(key):
    return key.split("|", 1)[0]


def build_lookup(pile, rev, rev_pn, colour=None, min_candidates=50):
    """Choose the index to resolve pile keys against.

    `rev` is keyed 'part|colour' and is therefore *strict*: a red 2x4 matches
    only the 6 sets whose inventory uses colour id 5 for that brick, when 4317
    sets actually contain a 2x4.  That strictness is what made one confirmed
    piece collapse to a single candidate set.

    `rev_pn` is keyed by part number alone -- colour-agnostic.  It is the right
    index when the user gave no colour, and the safe fallback when a colour
    filter leaves the candidate space implausibly small (a colour-id mismatch,
    or a genuinely rare colour the user guessed wrong).

    Returns (index, key_transform, colour_filter) where key_transform maps a
    pile key to the index key.
    """
    if not colour:
        return rev_pn, _key_parts, None

    # count the strict matches for this colour
    n = sum(len(rev.get(k, ())) for k in pile if k not in ("", None))
    if n >= min_candidates:
        return rev, (lambda k: k), colour

    # too few -- fall back to colour-agnostic, but still prefer the sets that
    # really do contain that colour, then everything else
    return rev_pn, _key_parts, None


def _rare_fraction(keys, data):
    """Fraction of matched keys that are rare enough to be a fingerprint."""
    if not keys:
        return 0.0
    rare = sum(1 for k in keys if data["part_set_count"].get(k, 1) <= 60)
    return rare / len(keys)


def _score(cov, completeness, rare_frac, meta, matched=0, pile_size=0):
    """Blend the three signals.  Accessory packs are damped -- they contain
    lots of generic parts and would otherwise win on coverage alone.

    `specificity` corrects a degenerate case: with a one-part pile, coverage
    is trivially 1.0 for every set that contains that part (w == total_w), so
    a 20,000-piece set and a 40-piece set tie on it.  What separates them is
    how much of the SET the pile accounts for -- completeness -- but on its
    own completeness favours tiny sets.  Multiplying by a saturating function
    of the matched-part count keeps both honest: many matches and high
    completeness together beat either alone, and a set cannot win by being
    merely small.
    """
    s = 0.45 * cov + 0.35 * completeness + 0.20 * rare_frac
    if pile_size and matched:
        # 0.5 when 1 of 1 pile parts matched, rising toward 1.0 as the pile
        # gets larger and still matches -- i.e. it explains more of the pile
        s *= min(1.0, 0.5 + 0.5 * (matched / max(1, pile_size)))
    nm = (meta.get("name") or "").lower()
    if "pack" in nm or "sprocket" in nm:
        s *= 0.5
    return s


def rank_sets(pile, data, idf, rev, year_from=None, year_to=None, theme=None,
              min_parts=30, allow_bundles=False, limit=None,
              rev_pn=None, colour=None):
    """Every eligible set that could still explain the pile, ranked best-first.

    Semantics, deliberately:

      * NARROWING is an AND.  A candidate set must contain *every* part the
        user has identified.  Using OR (any shared part) made the list GROW as
        pieces were added -- 4,105 sets for one brick, 9,253 for four -- which
        is the opposite of narrowing.  So the candidate space is the
        intersection of the per-part posting lists.
      * RANKING looks at how much of the pile and how much of the set is
        accounted for, weighted by part rarity.

    A single 2x4 brick legitimately returns ~4,300 sets.  That IS the answer at
    that point; the list is supposed to be long until more pieces are added.

    Returns (rows, total) where `total` is the size of the candidate space
    after the AND, even when `limit` truncates the returned rows.
    """
    remaining = {k: v for k, v in pile.items() if v > 0}
    if not remaining:
        return [], 0

    # Part-number sets for the AND.  Colour is used for weighting, not for
    # intersection: a set inventory uses one specific colour id per part and
    # -1 for unspecified, so intersecting on "part|colour" would demand an
    # exact colour-id match the user cannot reliably supply.
    if rev_pn is not None:
        index, keyfn = rev_pn, _key_parts
    else:
        index, keyfn = rev, (lambda k: k)

    lists = []
    for k in remaining:
        ik = keyfn(k)
        s = index.get(ik)
        if s:
            lists.append(set(s))
    if not lists:
        return [], 0
    candidates = set.intersection(*lists) if len(lists) > 1 else lists[0]

    cand_w = {}
    cand_matched = {}
    total_w = 0.0
    for k, q in remaining.items():
        iw = idf.get(k, 1.0) * (1.0 + 0.2 * math.log1p(max(0, q - 1)))
        total_w += iw
        for s in index.get(keyfn(k), ()):
            if s not in candidates:
                continue
            cand_w[s] = cand_w.get(s, 0.0) + iw
            cand_matched.setdefault(s, []).append(k)

    ranked = []
    for s, w in cand_w.items():
        if not eligible(data, s, year_from, year_to, theme,
                        min_parts=min_parts, allow_bundles=allow_bundles):
            continue
        meta = data["sets"][s]
        set_keys = data["set_parts"][s]
        keys = cand_matched[s]
        cov = w / total_w if total_w else 0.0
        present = sum(1 for k in set_keys if k in remaining)
        completeness = present / max(1, len(set_keys))
        rare_frac = _rare_fraction(keys, data)
        score = _score(cov, completeness, rare_frac, meta,
                       matched=len(keys), pile_size=len(remaining))
        ranked.append({
            "set": s, "score": round(score, 4), "cov": cov,
            "completeness": completeness, "rare": rare_frac,
            "matched": len(keys), "removed": 0,
            "name": meta["name"], "year": meta["year"],
            "theme": data["themes"].get(str(meta["theme"]), "?"),
            "num_parts": meta["num_parts"],
            "img": set_thumb(s) if (meta.get("img") or "").strip() else "",
        })

    ranked.sort(key=lambda r: (-r["score"], -r["matched"], r["set"]))
    total = len(ranked)
    if limit is not None:
        ranked = ranked[:limit]
    for r in ranked:
        r["total"] = total
    return ranked, total


def peel(pile, data, idf, rev, rev_pn, n_sets=10, top=10,
         year_from=None, year_to=None, theme=None, min_gain=0.25,
         min_parts=30, allow_bundles=False, verbose=True):
    """Greedy peeling: choose the set that best explains what is LEFT in the
    pile, subtract its parts, repeat.  Used to answer "which of these thousand
    candidate sets are actually in my tub", and to find parts nothing explains.

    `min_gain` is now a *relative* stopping rule, not an absolute score floor.
    An absolute floor is what made a 1-part pile return exactly one set: the
    best score fell below 0.25 and the loop stopped, so the other candidates
    were never shown.  We stop when the next best set adds less than
    `min_gain` times the first set's score, which is scale-free.
    """
    remaining = dict({k: v for k, v in pile.items() if v > 0})
    chosen = []
    used = set()
    first_score = None

    for round_ in range(n_sets):
        if not remaining:
            break
        ranked, _total = rank_sets(remaining, data, idf, rev,
                                   year_from=year_from, year_to=year_to,
                                   theme=theme, min_parts=min_parts,
                                   allow_bundles=allow_bundles,
                                   rev_pn=rev_pn)
        # skip sets already picked (and their -1/-2 variants)
        ranked = [r for r in ranked
                  if r["set"] not in used and re_alt(r["set"]) not in used]
        if not ranked:
            break

        best = ranked[0]
        if first_score is None:
            first_score = best["score"] or 1.0
        # relative floor: stop when the remaining candidate is a noise-level
        # fraction of the best one.  Never stop at 0 candidates -- one set is
        # still a valid answer to "what is in here".
        if chosen and best["score"] < min_gain * first_score:
            if verbose:
                print(f"  [stop] best remaining {best['score']:.3f} < "
                      f"{min_gain} x {first_score:.3f}", file=sys.stderr)
            break

        s = best["set"]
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
        best = dict(best)
        best["removed"] = removed
        chosen.append(best)
        if verbose:
            print(f"  round {round_+1}: {s:<10} {best['score']:.3f} "
                  f"cov={best['cov']:.1%} complete={best['completeness']:.0%} "
                  f"removed={removed} left={len(remaining)}  "
                  f"{best['name'][:40]}", file=sys.stderr)
    return chosen, remaining


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pile_file")
    ap.add_argument("--peel", type=int, default=12)
    ap.add_argument("--top", type=int, default=0,
                    help="list N ranked candidates instead of peeling")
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
        print("no parts parsed", file=sys.stderr)
        sys.exit(1)
    print(f"# pile: {len(pile)} distinct part/colour keys", file=sys.stderr)

    if a.top:
        ranked, total = rank_sets(pile, data, idf, rev,
                                  year_from=a.year_from, year_to=a.year_to,
                                  theme=a.theme, min_parts=a.min_parts,
                                  allow_bundles=a.bundles, limit=a.top)
        print(f"\n{total} candidate sets for this pile; showing {len(ranked)}\n")
        for i, c in enumerate(ranked, 1):
            print(f"{i:>4} {c['set']:<12} {c['score']:>6.3f} "
                  f"cov={c['cov']:>5.1%} set={c['completeness']:>5.0%} "
                  f"{c['year']:>5}  {c['name'][:50]} [{c['theme']}]")
        return

    chosen, left = peel(pile, data, idf, rev, rev_pn,
                        n_sets=a.peel, year_from=a.year_from,
                        year_to=a.year_to, theme=a.theme,
                        min_gain=a.min_gain, min_parts=a.min_parts,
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
