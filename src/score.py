"""Deterministic, auditable scoring. No AI, no hidden magic.

band(value)  -> 0 benign / 1 watch / 2 stress  (per direction + thresholds; feed-read
                indicators keep their last band inside a small buffer - see scoring.yaml)
delta        = weight * (band - baseline_band) / 2   (upward deltas x upside_scale, 1 = off)
raw level    = clamp(base_level + sum(deltas), 1, 10)      (unrounded - used for ALL math)
story level  = raw level rounded HALF UP to an integer      (display + bands only)
"""
import math
import os

BANDS = [(2, "Low"), (4, "Moderate"), (6, "Elevated"), (8, "High"), (10, "Severe")]

# Methodology version. BUMP THIS whenever a change alters what a level MEANS
# (aggregation, banding, rubric thresholds, story reframes). Every saved history row
# is stamped with it so trend lines and backtests never silently mix scoring regimes.
METHODOLOGY_VERSION = "3.1"
METHODOLOGY_CHANGELOG = {
    "1.0": "Initial: plain-mean overall; original event rubrics; one-sided China PPI.",
    "2.0": "2026-06: fact-anchored countable event rubrics; two-sided China PPI; "
           "per-domain source authorities; agent sanity ranges + cross-checks; "
           "consistency engine; tail-weighted, correlation-aware overall (replaces the mean).",
    "3.0": "2026-10: story levels round HALF UP (was Python's round-half-to-even, which "
           "sent 6.5 to 6 but 7.5 to 8); every aggregate is computed from UNROUNDED raw "
           "levels and rounded once; the breadth premium uses a smooth count of High "
           "stories instead of a step per story.",
    "3.1": "2026-12: a buffer on indicators read from daily market/data feeds - a band "
           "changes only when the reading clears the threshold by 10% of the good-warn gap "
           "(config/scoring.yaml). Stops a reading hovering at a threshold from flipping a "
           "story back and forth (Clearinghouses: 23 band changes Jul-Dec 2026, 19 reversed "
           "within a week). Optional upside scaling, off by default.",
}

FEED_PREFIXES = ("market:", "fred:", "fred_spread:", "mof_jgb:", "llama:")
_PARAMS_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "config", "scoring.yaml")
_PARAMS = None


def load_params(path=None, refresh=False):
    """{'buffer': float, 'ceiling_target': float|None} from config/scoring.yaml.
    Missing file or keys = the 3.0 behaviour (no buffer, no scaling)."""
    global _PARAMS
    if _PARAMS is not None and not refresh and path is None:
        return _PARAMS
    out = {"buffer": 0.0, "ceiling_target": None}
    try:
        import yaml
        with open(path or _PARAMS_PATH) as f:
            raw = yaml.safe_load(f) or {}
        out["buffer"] = max(0.0, float(raw.get("buffer") or 0.0))
        ct = raw.get("ceiling_target")
        out["ceiling_target"] = float(ct) if ct not in (None, "", "null") else None
    except FileNotFoundError:
        pass
    if path is None:
        _PARAMS = out
    return out


def is_feed(ind):
    return str(ind.get("source", "")).startswith(FEED_PREFIXES)


def buffered_band(ind, value, prev_band, buffer):
    """Band with a dead zone of buffer x |warn - good| around each threshold: it moves
    only once the reading clearly crosses. Same answer as band_for when there is no
    previous band or no buffer."""
    b = band_for(value, ind["direction"], ind["good"], ind["warn"], ind.get("center", 0.0))
    if b is None or prev_band is None or not buffer or not is_feed(ind):
        return b
    m = buffer * abs(float(ind["warn"]) - float(ind["good"]))
    d, c = ind["direction"], float(ind.get("center", 0.0))
    if d == "two_sided":
        dist = abs(value - c)
        easy = band_for(c + max(0.0, dist - m), d, ind["good"], ind["warn"], c)   # needs a clear move up
        hard = band_for(c + dist + m, d, ind["good"], ind["warn"], c)              # needs a clear move down
    else:
        s = m if d == "higher_worse" else -m
        easy = band_for(value - s, d, ind["good"], ind["warn"])
        hard = band_for(value + s, d, ind["good"], ind["warn"])
    return min(max(int(prev_band), easy), hard)


def upside_scale(story, target):
    """Multiplier for a story's UPWARD deltas so full stress reaches `target`."""
    if not target:
        return 1.0
    up = sum(i["weight"] * (2 - i.get("baseline_band", 0)) / 2.0 for i in story["indicators"])
    if up <= 0:
        return 1.0
    return max(1.0, (float(target) - story["base_level"]) / up)


def round_half_up(x):
    """Conventional rounding (6.5 -> 7, 4.5 -> 5) - matches the dashboard and Excel."""
    return int(math.floor(float(x) + 0.5))


def level_of(story_row):
    """A story's level under the CURRENT rounding rule, from its unrounded score when
    one is stored. Used wherever today is compared with older records, so the switch
    to half-up rounding (methodology 3.0) is never mistaken for a real move."""
    raw = story_row.get("raw_level") if isinstance(story_row, dict) else None
    if raw not in (None, ""):
        try:
            return max(1, min(10, round_half_up(float(raw))))
        except (TypeError, ValueError):
            pass
    return int(float(story_row["level"]))


def band_for(value, direction, good, warn, center=0.0):
    if value is None:
        return None
    if direction == "two_sided":
        # risk grows as the value departs a neutral center in EITHER direction;
        # good/warn are the half-width thresholds on |value - center|.
        d = abs(value - center)
        if d <= good:
            return 0
        if d <= warn:
            return 1
        return 2
    if direction == "higher_worse":
        if value <= good:
            return 0
        if value <= warn:
            return 1
        return 2
    else:  # lower_worse
        if value >= good:
            return 0
        if value >= warn:
            return 1
        return 2


def band_name(level):
    for ceiling, name in BANDS:
        if level <= ceiling:
            return name
    return "Severe"


def score_story(story, values, prev_bands=None, params=None):
    """values: {indicator_id: number or None}; prev_bands: {indicator_id: band at the last
    run} (enables the buffer). Returns dict with level + detail."""
    params = params if params is not None else load_params()
    prev_bands = prev_bands or {}
    k = round(upside_scale(story, params.get("ceiling_target")), 3)
    deltas, detail = [], []
    for ind in story["indicators"]:
        v = values.get(ind["id"], ind.get("baseline_value"))
        used_baseline = ind["id"] not in values or values[ind["id"]] is None
        if used_baseline:
            v = ind.get("baseline_value")
        b_raw = band_for(v, ind["direction"], ind["good"], ind["warn"], ind.get("center", 0.0))
        b = b_raw if used_baseline else buffered_band(ind, v, prev_bands.get(ind["id"]), params.get("buffer", 0.0))
        base_b = ind.get("baseline_band", 0)
        d = ind["weight"] * ((b if b is not None else base_b) - base_b) / 2.0
        if d > 0:
            d *= k
        d = round(d, 3)
        deltas.append(d)
        row = {
            "id": ind["id"], "label": ind["label"], "value": v,
            "band": b, "baseline_band": base_b, "weight": ind["weight"],
            "delta": d, "source": ind["source"], "cadence": ind["cadence"],
            "stale": used_baseline,
        }
        if b != b_raw:
            row["band_raw"] = b_raw
            row["buffer_held"] = True
        detail.append(row)
    raw = max(1.0, min(10.0, story["base_level"] + sum(deltas)))
    level = max(1, min(10, round_half_up(raw)))
    out = {
        "id": story["id"], "name": story["name"], "set": story["set"],
        "base_level": story["base_level"], "raw_level": round(raw, 2),
        "level": level, "band": band_name(level), "indicators": detail,
    }
    if k > 1.0:
        out["upside_scale"] = round(k, 3)
    return out


def soft_high_count(raw_levels):
    """How many stories are 'at High', counted smoothly: a story contributes 0 at a
    raw level of 6.0 or below, 1 at 7.0 or above, and proportionally in between
    (0.5 at exactly 6.5, the High threshold). A one-step move in one indicator can
    no longer jump the overall by a fixed 0.3."""
    return sum(min(1.0, max(0.0, r - 6.0)) for r in raw_levels)


def aggregate_overall(raw_levels):
    """Tail-weighted, correlation-aware overall - computed from UNROUNDED story levels.

    The plain mean of 21 story levels crushed the range toward the centre and
    washed out broad, correlated shocks (a single driver lighting up many stories).
    Instead we blend the breadth average with the WORST CLUSTER (mean of the top
    third of stories) and add a bounded premium when many stories are High at once -
    the signature of a systemic, common-driver episode. A lone spike barely moves it;
    a broad cluster pushes it toward High/Severe. Rounding happens once, at the end.
    """
    raw_levels = [float(x) for x in raw_levels]
    n = len(raw_levels) or 1
    s = sorted(raw_levels, reverse=True)
    k = max(1, round_half_up(n / 3))              # top third = the worst cluster
    mean_all = sum(raw_levels) / n
    tail_mean = sum(s[:k]) / k
    soft_high = soft_high_count(raw_levels)
    premium = min(1.5, 0.3 * max(0.0, soft_high - 2))   # correlated-breadth premium
    overall = max(1.0, min(10.0, round(0.5 * mean_all + 0.5 * tail_mean + premium + 1e-9, 1)))
    return {"overall": overall, "breadth_mean": round(mean_all, 2),
            "tail_mean": round(tail_mean, 2), "tail_k": k,
            "n_high_stories": sum(1 for r in raw_levels if round_half_up(r) >= 7),
            "soft_high": round(soft_high, 2),
            "correlated_premium": round(premium, 2)}


def score_all(config, values, prev_bands=None, params=None):
    stories = [score_story(s, values, prev_bands, params) for s in config["stories"]]
    by_set = {}
    for s in stories:
        by_set.setdefault(s["set"], []).append(s["raw_level"])
    aggregates = {k: round(sum(v) / len(v) + 1e-9, 1) for k, v in by_set.items()}
    brk = aggregate_overall([s["raw_level"] for s in stories])
    aggregates["overall"] = brk["overall"]
    return {"stories": stories, "aggregates": aggregates, "overall_breakdown": brk}
