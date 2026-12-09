"""Keep the stored history on the CURRENT scoring rules.

data/history.csv (story levels) and the band column of data/indicator_history.csv are
working series: trends, alerts, the ledger's closing rule, the backtest and the edition
schedule all compare today with them. When the scoring rules change (methodology
version, the settings in config/scoring.yaml, or a weight, threshold or base level in
config/stories.yaml), this module re-scores every stored day
from the stored indicator VALUES, in date order (the buffer needs yesterday's band), so
those comparisons stay like with like.

What it never touches: data/archive/ - the permanent record of each day exactly as it
was published, under the rules of the day.

Days before 2026-07-03 have no stored indicator values and keep their scores.
Runs at the start of every main.py run; does nothing unless the rules changed.
"""
import csv
import json
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import score  # noqa: E402

STATE_PATH = os.path.join(ROOT, "data", "scoring_state.json")


def config_hash(config):
    """Fingerprint of the parts of config/stories.yaml that change a score (base levels,
    and each indicator's source, direction, thresholds, centre, baseline band and weight).
    Labels, notes and rubrics are left out, so editing text never re-scores anything."""
    import hashlib
    keep = []
    for s in config.get("stories", []):
        keep.append([s["id"], s.get("base_level"), [
            [i["id"], i.get("source"), i.get("direction"), i.get("good"), i.get("warn"),
             i.get("center"), i.get("baseline_band"), i.get("weight")] for i in s.get("indicators", [])]])
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:12]


def _signature(params, config=None):
    sig = {"method": score.METHODOLOGY_VERSION, "buffer": params.get("buffer", 0.0),
           "ceiling_target": params.get("ceiling_target")}
    if config is not None:
        sig["stories"] = config_hash(config)
    return sig


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def prev_bands_from(ih_path, before_date):
    """{indicator_id: band} - each feed's latest stored band strictly before `before_date`
    (the same 'yesterday' the re-score replay uses). Missing readings are skipped."""
    seen = {}
    if not os.path.exists(ih_path):
        return {}
    with open(ih_path, newline="") as f:
        for r in csv.DictReader(f):
            d = r.get("date") or ""
            if d >= before_date or r.get("band") in (None, "") or r.get("provenance") == "Baseline":
                continue
            if r.get("value") in (None, ""):
                continue
            iid = r["indicator_id"]
            if iid not in seen or d >= seen[iid][0]:
                try:
                    seen[iid] = (d, int(float(r["band"])))
                except ValueError:
                    pass
    return {k: v[1] for k, v in seen.items()}


def rescored_prev(prev, hist_path):
    """Yesterday's snapshot (data/latest.json) with its story scores replaced by the
    re-scored ones, so the first run under new rules does not report the rule change
    itself as band crossings."""
    if not prev or not prev.get("date") or not os.path.exists(hist_path):
        return prev
    raws = {}
    with open(hist_path, newline="") as f:
        for r in csv.DictReader(f):
            if r["date"] == prev["date"] and r.get("raw_level") not in (None, ""):
                raws[r["story_id"]] = float(r["raw_level"])
    if not raws:
        return prev
    out = dict(prev)
    out["stories"] = [dict(s, raw_level=raws.get(s["id"], s.get("raw_level")),
                           level=max(1, min(10, score.round_half_up(raws[s["id"]])))
                           if s["id"] in raws else s.get("level"))
                      for s in prev.get("stories", [])]
    agg = dict(prev.get("aggregates") or {})
    agg["overall"] = score.aggregate_overall(list(raws.values()))["overall"]
    out["aggregates"] = agg
    out["method_version"] = score.METHODOLOGY_VERSION
    return out


def rescore(config, hist_path, ih_path, state_path=STATE_PATH, params=None, force=False):
    params = params if params is not None else score.load_params()
    sig = _signature(params, config)
    try:
        with open(state_path) as f:
            state = json.load(f)
    except Exception:
        state = {}
    if state.get("signature") == sig and not force:
        return None
    if not (os.path.exists(hist_path) and os.path.exists(ih_path)):
        return None

    with open(ih_path, newline="") as f:
        ih_rows = list(csv.DictReader(f))
        ih_fields = list(ih_rows[0].keys()) if ih_rows else []
    by_date = defaultdict(dict)
    for r in ih_rows:
        # a 'Baseline' row was a missing reading scored at its baseline: replay it as missing
        by_date[r["date"]][r["indicator_id"]] = (None if r.get("provenance") == "Baseline"
                                                 else _num(r.get("value")))

    prev, new_band, new_story = {}, {}, {}
    for d in sorted(by_date):
        res = score.score_all(config, by_date[d], prev_bands=dict(prev), params=params)
        for s in res["stories"]:
            new_story[(d, s["id"])] = s
            for i in s["indicators"]:
                if not i["stale"] and i["band"] is not None:
                    new_band[(d, i["id"])] = i["band"]
                    prev[i["id"]] = i["band"]

    changed_bands = 0
    for r in ih_rows:
        nb = new_band.get((r["date"], r["indicator_id"]))
        if nb is not None and str(nb) != str(r.get("band")):
            r["band"] = nb
            changed_bands += 1
    tmp = ih_path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ih_fields)
        w.writeheader()
        w.writerows(ih_rows)
    os.replace(tmp, ih_path)

    with open(hist_path, newline="") as f:
        rdr = csv.reader(f)
        rows = list(rdr)
    header, body = rows[0], rows[1:]
    col = {h: n for n, h in enumerate(header)}
    changed_levels = 0
    for r in body:
        if len(r) < len(header):
            r += [""] * (len(header) - len(r))
        s = new_story.get((r[col["date"]], r[col["story_id"]]))
        if s is None:
            continue
        # compare with the old row's level under today's rounding (score.level_of), so rows
        # stamped 2.0 (round-half-even) are not counted as moves
        old = score.level_of({"raw_level": r[col["raw_level"]], "level": r[col["level"]]})
        if old != s["level"]:
            changed_levels += 1
        r[col["level"]] = s["level"]
        r[col["band"]] = s["band"]
        r[col["raw_level"]] = s["raw_level"]
        if "method_version" in col:
            r[col["method_version"]] = score.METHODOLOGY_VERSION
    tmp = hist_path + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(body)
    os.replace(tmp, hist_path)

    summary = {"signature": sig, "from": min(by_date) if by_date else None,
               "to": max(by_date) if by_date else None, "days": len(by_date),
               "indicator_bands_changed": changed_bands, "story_levels_changed": changed_levels,
               "previous": state.get("signature")}
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path, "w") as f:
        json.dump(summary, f, indent=1)
    return summary


if __name__ == "__main__":
    import yaml
    with open(os.path.join(ROOT, "config", "stories.yaml")) as f:
        cfg = yaml.safe_load(f)
    print(rescore(cfg, os.path.join(ROOT, "data", "history.csv"),
                  os.path.join(ROOT, "data", "indicator_history.csv"), force="--force" in sys.argv))
