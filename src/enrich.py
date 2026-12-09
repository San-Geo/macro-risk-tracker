"""Phase 1 enrichments: per-story trend + sparkline, indicator provenance,
and a data-health summary. All read-only/derived; no scoring logic here."""
import csv, os, datetime
import score


_RAWS = {}


def load_history(path):
    """Return ({story_id: [(date, level), ...]}, {date: method_version}) ascending."""
    series, versions = {}, {}
    global _RAWS
    raws = {}
    _RAWS = raws
    if not os.path.exists(path):
        return series, versions
    with open(path) as f:
        for row in csv.DictReader(f):
            try:
                lvl = score.level_of(row)          # current rounding rule, from the raw score
                raw = float(row.get("raw_level") or lvl)
            except (ValueError, KeyError, TypeError):
                continue
            series.setdefault(row["story_id"], []).append((row["date"], lvl))
            raws.setdefault(row["date"], []).append(raw)
            # rows written before versioning have no column -> "1.x" (pre-stamp)
            versions[row["date"]] = (row.get("method_version") or "1.x")
    for k in series:
        series[k].sort(key=lambda x: x[0])
    return series, versions


def _on_or_before(hist, cutoff):
    chosen = None
    for d, l in hist:
        if d <= cutoff:
            chosen = (d, l)
        else:
            break
    return chosen


def attach_trends(result, history_path, today_date, window_days=7, spark_n=16):
    """Add story['trend'] (vs ~window_days ago) and story['spark'] (recent levels).
    Reads history BEFORE today's row is appended, so it compares to prior runs."""
    hist, versions = load_history(history_path)
    today = datetime.date.fromisoformat(today_date)
    cutoff = (today - datetime.timedelta(days=window_days)).isoformat()
    for s in result["stories"]:
        h = hist.get(s["id"], [])
        spark = ([l for _, l in h] + [s["level"]])[-spark_n:]
        s["spark"] = spark
        ref = _on_or_before(h, cutoff) or (h[0] if h else None)
        s["trend"] = ({"prev": ref[1], "since": ref[0], "change": s["level"] - ref[1]}
                      if ref else None)

    # overall aggregate trend: recompute each past date's overall with the CURRENT
    # aggregator (history stores per-story levels), so the series is self-consistent.
    # (from the stored UNROUNDED story scores, as methodology 3.0 aggregates them)
    bydate = dict(_RAWS)
    overall_series = sorted((d, score.aggregate_overall(v)["overall"]) for d, v in bydate.items())
    refagg = None
    for d, a in overall_series:
        if d <= cutoff:
            refagg = (d, a)
    if refagg is None and overall_series:
        refagg = overall_series[0]
    if refagg:
        cur_ver = getattr(score, "METHODOLOGY_VERSION", "1.0")
        ref_ver = versions.get(refagg[0], "1.x")
        result["aggregates_trend"] = {
            "overall": {"prev": round(refagg[1], 1), "since": refagg[0],
                        "change": round(result["aggregates"]["overall"] - refagg[1], 1),
                        # 2.0, 3.0 and 3.1 share the same unrounded story scores (3.1 rows are
                        # re-scored; days before 2026-07-03 cannot be and simply carry no buffer -
                        # a difference of at most a borderline band or two), and past overalls are
                        # recomputed above with today's aggregator - comparable. Upside scaling
                        # changes the scores themselves, so it is not.
                        "crosses_methodology": ref_ver != cur_ver and not (
                            {ref_ver, cur_ver} <= {"2.0", "3.0", "3.1"}
                            and not score.load_params().get("ceiling_target")),
                        "ref_version": ref_ver, "version": cur_ver}}
    return result


def source_url(source):
    if source.startswith("fred_spread:"):
        return f"https://fred.stlouisfed.org/series/{source.split(':')[1]}"
    if source.startswith("fred:"):
        return f"https://fred.stlouisfed.org/series/{source.split(':', 1)[1]}"
    if source.startswith("market:"):
        return f"https://finance.yahoo.com/quote/{source.split(':', 1)[1]}"
    if source.startswith("mof_jgb:"):
        return "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/index.htm"
    if source.startswith("llama:"):
        return "https://defillama.com/stablecoins"
    return ""


def source_kind(source):
    if source.startswith("fred"):
        return "FRED"
    if source.startswith("market:"):
        return "Market"
    if source.startswith("mof_jgb:"):
        return "MOF"
    if source.startswith("llama:"):
        return "DefiLlama"
    return "Agent/manual"


STALENESS_BUDGET_DAYS = {"daily": 10, "weekly": 21, "monthly": 60, "quarterly": 150, "annual": 430}


def _age_days(as_of, today_date):
    """Days between the LATEST date parseable from as_of and today; None if unparseable."""
    if not as_of:
        return None
    s = str(as_of)
    dates = [(int(y), int(m), int(d) if d else 28)
             for y, m, d in __import__("re").findall(r"(\d{4})[-/](\d{1,2})(?:[-/](\d{1,2}))?", s)]
    for y, q in __import__("re").findall(r"(\d{4})[-\s]?Q([1-4])", s):
        dates.append((int(y), int(q) * 3, 28))
    if not dates:
        return None
    y, m, d = max(dates)
    try:
        then = datetime.date(y, m, min(d, 28))
        return (datetime.date.fromisoformat(today_date) - then).days
    except ValueError:
        return None


def attach_provenance(result, agent_log, fetched, today_date):
    """Add as_of + source_url + provenance kind to every indicator."""
    assess = (agent_log or {}).get("assessments", {})
    fetched = fetched or {}
    for s in result["stories"]:
        for ind in s["indicators"]:
            src, iid = ind["source"], ind["id"]
            url, as_of, kind = source_url(src), "", source_kind(src)
            dv = fetched.get(iid)
            if dv and dv.get("value") is not None:
                as_of = dv.get("as_of") or today_date
            a = assess.get(iid)
            if a and src == "manual":
                kind = "Agent"
                if a.get("sources"):
                    url = a["sources"][0]
                as_of = a.get("as_of") or as_of
            if ind.get("stale") and not as_of:
                kind = "Baseline"
            ind["source_url"], ind["as_of"], ind["provenance"] = url, as_of, kind
            # staleness budget: is the data older than its declared cadence warrants?
            budget = STALENESS_BUDGET_DAYS.get(ind.get("cadence"))
            age = _age_days(as_of, today_date) if budget else None
            if age is not None and age > budget:
                ind["age_days"] = age
                ind["stale_for_cadence"] = True
    return result


def data_health(config, fetched, agent_log, today_date, offline):
    auto_total = sum(1 for s in config["stories"] for ind in s["indicators"]
                     if ind["source"] != "manual")
    if offline:
        live_ok, fell = 0, auto_total
    else:
        live_ok = sum(1 for dv in (fetched or {}).values() if dv.get("value") is not None)
        fell = auto_total - live_ok
    ag, days, flags = None, None, 0
    if agent_log and agent_log.get("generated"):
        try:
            ag = agent_log["generated"][:10]
            days = (datetime.date.fromisoformat(today_date) - datetime.date.fromisoformat(ag)).days
            flags = len(agent_log.get("review_flags", []))
        except Exception:
            pass
    return {"live_ok": live_ok, "live_total": auto_total, "fell_back": fell,
            "agent_last": ag, "agent_days_ago": days, "agent_flags": flags,
            "offline": bool(offline)}
