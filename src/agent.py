"""The grounded rating agent.

For each judgment indicator defined in config/framework.yaml it:
  1. calls Claude with the server-side web_search tool to find CURRENT status,
  2. classifies strictly per the rubric (band 0/1/2, or a latest value),
  3. records value + confidence + rationale + sources to data/agent_assessments.json.

Trust model (why this is safe):
  - The agent never invents a free-form score. It maps real, searched evidence
    onto a fixed, human-written rubric (config/framework.yaml).
  - Every rating is logged with its reasoning and source links -> fully auditable.
  - Low-confidence calls do NOT flip the number; they retain the prior value and
    are flagged for human review.
  - Human overrides (manual_input.csv) are applied AFTER the agent and always win.
  - The deterministic engine still does all the math; the agent only sets inputs.

No SDK; uses stdlib urllib like narrative.py.
"""
import json, os, re, time, urllib.request, urllib.error, datetime
import concurrent.futures
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
AGENT_MODEL = os.environ.get("AGENT_MODEL", "claude-sonnet-4-6")
LOG_PATH = os.path.join(ROOT, "data", "agent_assessments.json")
FRAMEWORK_PATH = os.path.join(ROOT, "config", "framework.yaml")
API_URL = "https://api.anthropic.com/v1/messages"


def load_framework():
    with open(FRAMEWORK_PATH) as f:
        return yaml.safe_load(f).get("indicators", {})


def load_log():
    if os.path.exists(LOG_PATH):
        try:
            with open(LOG_PATH) as f:
                return json.load(f)
        except Exception:
            pass
    return {"assessments": {}}


def load_weights():
    """{indicator_id: weight} from stories.yaml, for cross-check targeting."""
    try:
        with open(os.path.join(ROOT, "config", "stories.yaml")) as f:
            cfg = yaml.safe_load(f)
        return {ind["id"]: ind.get("weight", 0)
                for s in cfg["stories"] for ind in s["indicators"]}
    except Exception:
        return {}


def load_ind_sets():
    """{indicator_id: set_number} from stories.yaml, for domain routing."""
    try:
        with open(os.path.join(ROOT, "config", "stories.yaml")) as f:
            cfg = yaml.safe_load(f)
        return {ind["id"]: s.get("set")
                for s in cfg["stories"] for ind in s["indicators"]}
    except Exception:
        return {}


def load_domains():
    """{set_number: {label, framing, authorities}} from config/domains.yaml."""
    try:
        with open(os.path.join(ROOT, "config", "domains.yaml")) as f:
            return (yaml.safe_load(f) or {}).get("domains", {}) or {}
    except Exception:
        return {}


def _disagree(a, b, kind, tol=0.2):
    """True if two independent readings differ enough to distrust them."""
    if a is None or b is None:
        return True
    if kind == "band":
        return int(round(a)) != int(round(b))
    if (a > 0) != (b > 0):
        return True
    denom = max(abs(a), abs(b), 1e-9)
    return abs(a - b) / denom > tol


def load_applied_values():
    """Values from the last agent run that were actually applied -> used on
    non-agent days so the agent's judgment persists between refreshes.
    Filtered to indicators STILL in the framework: if an indicator has been
    converted to a direct feed (removed from framework.yaml), its stale cached
    agent value must not override the live feed."""
    log = load_log()
    try:
        current = set(load_framework().keys())
    except Exception:
        current = None
    out = {}
    for ind_id, a in log.get("assessments", {}).items():
        if current is not None and ind_id not in current:
            continue
        if a.get("applied") and a.get("value") is not None:
            out[ind_id] = a["value"]
    return out


def _salvage_fields(text):
    """Last resort when the JSON won't parse (usually a raw double-quote embedded in
    the 'fact' prose). The load-bearing 'value' sits first in the schema and is a bare
    number, so a targeted regex recovers the SCORE even when the prose is broken -
    the read stays usable instead of being discarded."""
    out = {}
    m = re.search(r'"value"\s*:\s*(-?\d+(?:\.\d+)?)', text)
    if m:
        out["value"] = float(m.group(1))
    m = re.search(r'"confidence"\s*:\s*"?(low|medium|high)"?', text, re.I)
    if m:
        out["confidence"] = m.group(1).lower()
    m = re.search(r'"as_of"\s*:\s*"([^"]+)"', text)
    if m:
        out["as_of"] = m.group(1)
    keys = "value|confidence|as_of|fact|rationale|change_reason|dissent|sources"
    for fld in ("fact", "rationale", "change_reason"):
        m = re.search(r'"%s"\s*:\s*"(.*?)"\s*,\s*"(?:%s)"\s*:' % (fld, keys), text, re.DOTALL)
        if m:
            out[fld] = m.group(1).replace('"', "'")
    # Sources sit LAST in the schema, so a reply cut off at the token limit loses
    # them first. Recover the URLs from the sources array if it is there, otherwise
    # from anywhere in the reply (the fact text usually names its primary URL).
    urls = []
    m = re.search(r'"sources"\s*:\s*\[(.*?)(?:\]|$)', text, re.DOTALL)
    pool = m.group(1) if m else text
    found = (re.findall(r'"(https?://[^"\s]+)"', pool) if m      # only fully-quoted URLs
             else re.findall(r'https?://[^\s"\'<>\]\),]+', pool))   # (a cut-off one is broken)
    for u in found:
        u = u.rstrip(".;:")
        if u not in urls:
            urls.append(u)
    if urls:
        out["sources"] = urls[:8]
        if not m:
            out["sources_note"] = "recovered from reply text"
    if "value" in out:
        out["parse"] = "repaired"
    return out


def _extract_json(text):
    text = text.strip()
    text = re.sub(r"^```(json)?|```$", "", text, flags=re.MULTILINE).strip()
    block = text
    m = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if m:
        block = m.group(0)
    for candidate in (text, block):
        try:
            return json.loads(candidate)
        except Exception:
            pass
    # light repair: drop trailing commas, normalise smart quotes, then retry
    repaired = re.sub(r",\s*([}\]])", r"\1", block)
    repaired = (repaired.replace("\u201c", '"').replace("\u201d", '"')
                        .replace("\u2018", "'").replace("\u2019", "'"))
    try:
        return json.loads(repaired)
    except Exception:
        pass
    # field salvage guarantees the score survives a broken-quote response
    salv = _salvage_fields(text)
    if "value" in salv:
        return salv
    raise ValueError("could not parse or salvage agent JSON")


def _coerce(value, kind):
    if value is None:
        return None
    if kind == "band":
        return max(0, min(2, int(round(float(value)))))
    return float(value)


ASI1_URL = "https://api.asi1.ai/v1/chat/completions"
# A band rating that REVERSES its last change within this many days needs a second
# consecutive read (or an agreeing independent cross-check) before it is applied.
REVERSAL_DAYS = int(os.environ.get("AGENT_REVERSAL_DAYS", "21") or 21)
# A band rating may not RISE on evidence older than this (see the stale-upgrade guard).
STALE_UPGRADE_DAYS = int(os.environ.get("AGENT_STALE_UPGRADE_DAYS", "90") or 90)


def _prior_block(prior):
    """Continuity: show the primary agent last week's applied reading so it re-checks
    rather than re-discovers. Changing it requires a stated reason; the cross-check
    agent never sees this (it stays a blind, independent read)."""
    if not prior or prior.get("value") is None:
        return ""
    v = prior["value"]
    v = int(v) if isinstance(v, float) and v.is_integer() else v
    fact = str(prior.get("fact") or "").replace('"', "'")[:420]
    held = (prior.get("reversal_guard") == "held" or prior.get("stale_guard") == "held"
            or prior.get("vintage") == "rejected")
    if held:
        # the stored fact belongs to the read a safeguard declined, not to the value
        head = (f"LAST APPLIED VALUE: {v} (kept by a safeguard). The most recent read proposed a "
                f"different value based on: {fact or 'n/a'}\n")
    else:
        head = (f"LAST APPLIED READING (as of {prior.get('as_of') or 'unknown'}): value {v}. "
                f"Its load-bearing fact: {fact or 'n/a'}\n")
    return (head +
            "Re-verify from scratch against the rubric. KEEP the same value unless (a) something "
            f"NEW happened after {prior.get('as_of') or 'that reading'} that changes the rubric "
            "outcome, or (b) that reading misapplied the rubric. Do not flip back and forth on "
            "the same facts week to week. If you change the value, set \"change_reason\" to "
            "'new_event: <what happened, and its date>' or 'correction: <what was misapplied>'; "
            "otherwise leave it empty.\n\n")


def _build_prompt(spec, date, domain, kind, prior=None):
    domain = domain or {}
    auth = list(spec.get("authorities") or spec.get("sources") or [])
    auth += [s for s in (domain.get("authorities") or []) if s not in auth]
    sources = ", ".join(auth) or "reputable primary sources"
    framing = domain.get("framing", "").strip()
    framing_line = (framing + "\n\n") if framing else ""
    if kind == "band":
        out_rule = ('Return "value" as the integer 0, 1, or 2 that the rubric '
                    "matches. Do not assign the most severe level (2) without clear evidence. "
                    "RECENCY: rate CURRENT conditions. An event more than 90 days old counts only if "
                    "authoritative sources confirm it is STILL in force or still unfolding today; "
                    "otherwise rate on what is happening now. Set \"as_of\" to the single date of "
                    "the load-bearing evidence, not a range.")
    else:
        out_rule = ('Return "value" as a single number: the latest published figure '
                    "in the indicator's natural units (no text, no % sign).")
    return (
        f"You are a macro-risk research agent. Today is {date}. Determine the CURRENT "
        f"real-world status of ONE indicator and classify it STRICTLY by the rubric.\n\n"
        f"{framing_line}"
        f"INDICATOR: {spec.get('query', '')}\n"
        f"RUBRIC: {spec.get('rubric','')}\n"
        f"PREFER THESE PRIMARY SOURCES: {sources}\n\n"
        f"{_prior_block(prior)}"
        "Research the most recent authoritative information BEFORE answering (use web "
        "search/tools if available). Base the rating ONLY on what you actually find; do not guess.\n"
        "Work in two separate steps so fact and interpretation never blur:\n"
        " (1) FACT: pin down the single load-bearing measured fact - the number or "
        "observable status, with its PRIMARY source and date. Quote it plainly.\n"
        " (2) MAP: apply the rubric to that fact mechanically.\n"
        "If authoritative sources MATERIALLY DISAGREE (different numbers, or different "
        "characterisations of the same event), do NOT silently pick one: put your best "
        "single reading in \"value\" and record each competing reading in \"dissent\" "
        "with its source. Leave \"dissent\" as [] only when sources broadly agree.\n"
        f"{out_rule} If you cannot find clear, recent evidence, set confidence to \"low\".\n\n"
        "Respond with ONLY a single-line, valid, minified JSON object and nothing else. "
        "Inside string values use single quotes only - NEVER the double-quote character - "
        "so the JSON always parses:\n"
        '{"value": <number>, "confidence": "low|medium|high", '
        '"as_of": "<YYYY-MM-DD or period>", '
        '"fact": "<the load-bearing fact verbatim, with primary source + date>", '
        '"rationale": "<=2 sentences: how that fact maps to the rubric>", '
        '"change_reason": "<empty, or new_event: ... / correction: ...>", '
        '"dissent": [{"view": "<competing reading and who reports it>", "source": "<url>"}], '
        '"sources": ["<url>", ...]}'
    )


def _post_json(req, timeout=120, timeout_retries=3):
    """POST with retries. A timed-out request may still have been processed (and billed)
    server-side, so long research calls pass timeout_retries=1 rather than repeating
    the same expensive work four times."""
    last = None
    n_timeouts = 0
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (429, 529, 503) and attempt < 3:
                time.sleep(2 ** attempt + 1)
                continue
            try:
                detail = e.read().decode("utf-8", "replace")
                try:
                    j = json.loads(detail)
                    detail = (j.get("error") or {}).get("message") or detail
                except Exception:
                    pass
            except Exception:
                detail = ""
            raise RuntimeError(f"HTTP {e.code}: {detail[:240] or e.reason}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            if isinstance(e, TimeoutError) or "timed out" in str(e):
                n_timeouts += 1
                if n_timeouts > timeout_retries:
                    raise
            if attempt < 3:
                time.sleep(2 ** attempt + 1)
                continue
            raise
    if last:
        raise last
    raise RuntimeError("no response from API")


LAST_STOP_REASON = None   # read by grader.py to explain an unreadable reply


def _call_anthropic(prompt, model, api_key, max_uses=4, max_tokens=None, timeout=120, timeout_retries=3):
    body = json.dumps({
        "model": model or AGENT_MODEL,
        "max_tokens": max_tokens or int(os.environ.get("AGENT_MAX_TOKENS", "3000") or 3000),
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": max_uses}],
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        API_URL, data=body,
        headers={"content-type": "application/json", "x-api-key": api_key,
                 "anthropic-version": "2023-06-01"})
    data = _post_json(req, timeout=timeout, timeout_retries=timeout_retries)
    global LAST_STOP_REASON
    LAST_STOP_REASON = data.get("stop_reason")
    if data.get("stop_reason") == "max_tokens":
        # billed only for tokens actually produced, so headroom costs nothing unless used
        print("  (agent reply hit max_tokens - truncated; field salvage will recover what it can)")
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


def _call_asi1(prompt, model, api_key, max_tokens=1500):
    """ASI1 (asi1.ai) is an OpenAI-compatible, agentic endpoint - a genuinely
    independent provider for the cross-check. It does its own research; there is no
    Anthropic-style web_search tool to pass."""
    body = json.dumps({
        "model": model or "asi1", "max_tokens": max_tokens, "temperature": 0, "stream": False,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        ASI1_URL, data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "Authorization": f"Bearer {api_key}"})
    data = _post_json(req)
    ch = (data.get("choices") or [{}])[0]
    return (ch.get("message") or {}).get("content", "") or ""


def _finalize(parsed, kind):
    parsed["value"] = _coerce(parsed.get("value"), kind)
    parsed.setdefault("confidence", "low")
    parsed.setdefault("rationale", "")
    parsed.setdefault("sources", [])
    parsed.setdefault("fact", "")
    dissent = parsed.get("dissent") or []
    if not isinstance(dissent, list):
        dissent = []
    parsed["dissent"] = dissent
    if dissent and str(parsed.get("confidence", "")).lower() == "high":
        parsed["confidence"] = "medium"
    parsed["type"] = kind
    return parsed

def assess_one(ind_id, spec, api_key, date, prior=None, model=None, domain=None, provider="anthropic",
               show_prior=True):
    kind = spec.get("type", "band")
    prompt = _build_prompt(spec, date, domain, kind, prior if show_prior else None)
    if provider == "asi1":
        text = _call_asi1(prompt, model or "asi1", api_key)
    else:
        text = _call_anthropic(prompt, model, api_key)
    return _finalize(_extract_json(text), kind)


def _as_of_key(s):
    """Parse an as_of string into a sortable (year, month, day) key.
    Tolerates 'YYYY-MM-DD', 'YYYY-MM', 'YYYY-Qn', 'YYYY/M/D' and dates embedded in
    longer strings like '2026-Q2 (as of 2026-06-30)' (takes the LATEST date found),
    except an explicit range 'A to B', which is keyed on its START A.
    Returns None when nothing parseable - callers must skip the check then."""
    if not s:
        return None
    s = str(s)
    # An explicit RANGE ("2026-03-27 to 2026-10") means the evidence starts at the
    # first date - taking the latest let a 6-month-old event slip past the guard.
    rng = re.search(r"(\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?)\s*(?:to|until|\u2013|\u2014|\s-\s)\s*\d{4}", s, re.I)
    if rng:
        s = rng.group(1)
    keys = []
    for y, m, d in re.findall(r"(\d{4})[-/](\d{1,2})(?:[-/](\d{1,2}))?", s):
        keys.append((int(y), int(m), int(d) if d else 28))
    for y, q in re.findall(r"(\d{4})[-\s]?Q([1-4])", s, re.I):
        keys.append((int(y), int(q) * 3, 28))  # quarter -> its closing month
    return max(keys) if keys else None


def _in_range(value, spec):
    """Plausibility gate. Returns (ok, reason). Band values must be 0-2; value
    indicators must fall within the [min,max] declared in framework.yaml (if any)."""
    if value is None:
        return True, ""
    if str(spec.get("type", "band")) == "band":
        if value < 0 or value > 2:
            return False, f"band reading {value} is outside 0-2"
        return True, ""
    lo, hi = spec.get("min"), spec.get("max")
    if lo is not None and value < lo:
        return False, f"reading {value} below the plausible floor ({lo})"
    if hi is not None and value > hi:
        return False, f"reading {value} above the plausible ceiling ({hi})"
    return True, ""


def resolve_crosscheck(api_key):
    """Second-opinion routing, shared by the rating agent and the episode grader.
    AGENT_MODEL_2 names the model; an "asi1*" model uses the ASI1 provider (key in
    ASI1_API_KEY) for genuine cross-provider independence. Anything else stays on
    Anthropic. Tolerates common mis-entries: "AGENT_MODEL_2=asi1" (KEY=value form) or
    a value wrapped in quotes/backticks/spaces. Returns (provider, key, model)."""
    m2 = (os.environ.get("AGENT_MODEL_2") or "").strip().strip("`\"'").strip()
    if "=" in m2:
        m2 = m2.split("=")[-1].strip().strip("`\"'").strip()
    if m2 and m2.lower().startswith("asi1"):
        asi1_key = os.environ.get("ASI1_API_KEY")
        if asi1_key:
            return "asi1", asi1_key, m2
        print("  (AGENT_MODEL_2 is asi1 but ASI1_API_KEY is unset; "
              "cross-check falls back to the primary model)")
        return "anthropic", api_key, None
    if m2:
        return "anthropic", api_key, m2
    return "anthropic", api_key, None


def _change_history(ih_path=None):
    """Backfill {indicator_id: (prev_value, changed_on)} from data/indicator_history.csv
    for logs written before the reversal guard existed: the date the current value
    began, and the value it replaced."""
    ih_path = ih_path or os.path.join(ROOT, "data", "indicator_history.csv")
    out, series = {}, {}
    if not os.path.exists(ih_path):
        return out
    import csv
    with open(ih_path, newline="") as f:
        for r in csv.DictReader(f):
            try:
                series.setdefault(r["indicator_id"], []).append((r["date"], float(r["value"])))
            except (TypeError, ValueError):
                continue
    for k, ser in series.items():
        ser.sort()
        cur = ser[-1][1]
        for i in range(len(ser) - 1, 0, -1):
            if ser[i - 1][1] != cur:
                out[k] = (ser[i - 1][1], ser[i][0])
                break
    return out


def run_agent(framework, api_key, date, overrides=None, only_ids=None, pause=0.5):
    """Assess each framework indicator. Returns (values_to_apply, log_dict)."""
    overrides = overrides or set()
    prior_log = load_log().get("assessments", {})
    assessments, values, review = {}, {}, []
    weights = load_weights()
    ind_sets = load_ind_sets()
    domains = load_domains()
    xcheck_min = float(os.environ.get("AGENT_CROSSCHECK_MIN_WEIGHT", "1.5") or 1.5)
    xprovider, xkey, xmodel = resolve_crosscheck(api_key)

    # 1) Overrides and carry-forwards are instant; only the rest need a (slow) web call.
    to_assess = []
    for ind_id, spec in framework.items():
        if only_ids and ind_id not in only_ids:
            if ind_id in prior_log:
                assessments[ind_id] = prior_log[ind_id]
                if prior_log[ind_id].get("applied") and prior_log[ind_id].get("value") is not None:
                    values[ind_id] = prior_log[ind_id]["value"]
            continue
        if ind_id in overrides:
            assessments[ind_id] = {"value": None, "confidence": "n/a", "applied": False,
                                   "note": "pinned by human override (manual_input.csv)",
                                   "rationale": "", "sources": [], "as_of": date}
            continue
        to_assess.append(ind_id)

    # 2) Assess concurrently - each indicator is an independent web-search call, so a small
    #    worker pool cuts wall-time several-fold. Tune politeness with AGENT_CONCURRENCY.
    def _work(ind_id):
        spec = framework[ind_id]
        prior = prior_log.get(ind_id)
        domain = domains.get(ind_sets.get(ind_id)) or {}
        a = assess_one(ind_id, spec, api_key, date, prior, domain=domain)
        if domain.get("label"):
            a["domain"] = domain["label"]
        # Cross-check the highest-weight indicators with a second independent read.
        if weights.get(ind_id, 0) >= xcheck_min and a.get("value") is not None:
            try:
                b = assess_one(ind_id, spec, xkey, date, prior, model=xmodel, show_prior=False,
                               domain=domain, provider=xprovider)
                kind = spec.get("type", "band")
                b_val = b.get("value")
                checker = (xmodel or AGENT_MODEL) if xprovider == "anthropic" else xmodel
                # A second read of 0/None on a VALUE indicator almost always means the
                # checker couldn't retrieve the figure - not a genuine contradiction.
                # Treat that as "unverified" so it doesn't demote a well-sourced number;
                # a differing BAND (0/1/2) is still a real disagreement.
                if kind != "band" and (b_val is None or b_val == 0) and a.get("value"):
                    a["crosscheck"] = {"second_value": b_val, "agree": None, "by": checker,
                                       "provider": xprovider, "note": "second read could not confirm"}
                else:
                    disagree = _disagree(a.get("value"), b_val, kind)
                    a["crosscheck"] = {"second_value": b_val, "agree": not disagree,
                                       "by": checker, "provider": xprovider}
                    if disagree:
                        a["confidence"] = "low"  # demote -> handled conservatively below
                        a["crosscheck"]["note"] = "two reads disagreed"
                        a["rationale"] = ((a.get("rationale", "") +
                            f" [cross-check ({checker}): two reads disagreed ({a.get('value')} vs "
                            f"{b_val}); held for review]").strip())
            except Exception as e:
                a["crosscheck"] = {"error": str(e), "provider": xprovider}
        return a

    workers = max(1, int(os.environ.get("AGENT_CONCURRENCY", "4") or 4))
    results = {}
    if to_assess:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_work, iid): iid for iid in to_assess}
            for fut in concurrent.futures.as_completed(futs):
                iid = futs[fut]
                try:
                    results[iid] = fut.result()
                except Exception as e:
                    results[iid] = {"__error__": str(e)}

    # 3) Apply confidence gating in framework order (deterministic, no network).
    sanity_on = os.environ.get("AGENT_SANITY", "1") not in ("0", "false", "no")
    backfill = _change_history()
    for ind_id in to_assess:
        prior = prior_log.get(ind_id)
        a = results.get(ind_id)
        if a is None or "__error__" in a:
            keep = (prior or {}).get("value")
            assessments[ind_id] = {"value": keep, "confidence": "error", "applied": keep is not None,
                                   "note": f"agent error, kept prior: {(a or {}).get('__error__', 'no result')}",
                                   "rationale": "", "sources": [], "as_of": date, "prior": keep}
            if keep is not None:
                values[ind_id] = keep
            review.append(ind_id)
            continue
        # Sanity range check: a reading outside plausible bounds is almost certainly a
        # bad parse/hallucination, so auto-correct by holding the last trusted value.
        if sanity_on:
            ok, why = _in_range(a.get("value"), framework[ind_id])
            if not ok:
                a["out_of_range"] = True
                a["confidence"] = "low"  # routes into the hold-at-last-trusted-value path below
                a["rationale"] = ((a.get("rationale", "") +
                    f" [sanity check: {why}; auto-held at last trusted value]").strip())
        # Vintage guard: if the new read is based on OLDER source data than the prior
        # applied read and the value differs, the board must not move on stale vintage
        # (live bug: subprime auto moved 6.11 [Mar data] -> 6.80 [Feb data]). Keep the
        # newer-vintage prior and flag for a human glance.
        # Applies to published STATISTICS (type "value": a release has a vintage). It does
        # NOT apply to band ratings that count events in a trailing window: their as_of is
        # the date of the latest event found, so a better-researched read can legitimately
        # carry an earlier date (live case 2026-10-19: three new IMF programmes - Rwanda,
        # Mauritania, Bolivia - were rejected because the newest was dated 2 Oct while the
        # prior "none found" read was dated 12 Oct). Band ratings keep the stale-upgrade
        # guard below. A band indicator can opt in with `vintage_guard: true`.
        vintage_applies = (str(framework[ind_id].get("type", "band")) == "value"
                           or bool(framework[ind_id].get("vintage_guard")))
        if (vintage_applies and prior and prior.get("value") is not None and a.get("value") is not None
                and a.get("value") != prior.get("value")):
            new_k, old_k = _as_of_key(a.get("as_of")), _as_of_key(prior.get("as_of"))
            if new_k and old_k and new_k < old_k:
                a["vintage"] = "rejected"
                a["rationale"] = ((a.get("rationale", "") +
                    f" [vintage guard: new read is {a.get('as_of')} data but the prior "
                    f"applied value was {prior.get('as_of')} data; kept the newer vintage]").strip())
                a["value"], a["as_of"] = prior["value"], prior.get("as_of")
                a["confidence"] = "medium" if str(a.get("confidence", "")).lower() == "high" else a.get("confidence")
                review.append(ind_id)
        # Stale-upgrade guard: a band rating may not RISE on evidence older than
        # STALE_UPGRADE_DAYS (live case: a March rationing order re-discovered in October
        # moved Water 4 -> 5 although the agent's own fact said conditions had eased).
        # The prior value is kept and the item lands in "action needed" for a human.
        if (str(framework[ind_id].get("type", "band")) == "band" and a.get("vintage") != "rejected"
                and prior and prior.get("value") is not None and a.get("value") is not None
                and a["value"] > prior["value"]):
            k = _as_of_key(a.get("as_of"))
            try:
                age = (datetime.date.fromisoformat(date) - datetime.date(*k)).days if k else None
            except Exception:
                age = None
            if age is not None and age > STALE_UPGRADE_DAYS:
                a["stale_guard"] = "held"
                a["rationale"] = ((a.get("rationale", "") +
                    f" [stale-evidence guard: the upgrade {prior['value']} -> {a['value']} rests on "
                    f"evidence dated {a.get('as_of')} ({age} days old); prior value kept for review]").strip())
                a["value"] = prior["value"]
                review.append(ind_id)
        # Reversal guard: a band rating that flips straight back to the value it had before
        # its last change (A -> B -> A) within REVERSAL_DAYS is applied only when a second
        # consecutive weekly read says the same thing, or an independent cross-check agrees.
        # Live case: Hormuz flipped closed/contested six times in ten weeks on the same facts
        # while the strait stayed shut - each flip opened or closed a Track record episode.
        hist_prev, hist_on = (prior or {}).get("prev_value"), (prior or {}).get("changed_on")
        if prior and hist_on is None and ind_id in backfill:
            hist_prev, hist_on = backfill[ind_id]
        if (str(framework[ind_id].get("type", "band")) == "band" and prior
                and prior.get("value") is not None and a.get("value") is not None
                and a["value"] != prior["value"] and hist_prev is not None
                and a["value"] == hist_prev and a.get("vintage") != "rejected"
                and a.get("stale_guard") != "held"
                and (a.get("crosscheck") or {}).get("agree") is not True):
            try:
                recent = (datetime.date.fromisoformat(date) -
                          datetime.date.fromisoformat(str(hist_on)[:10])).days <= REVERSAL_DAYS
            except Exception:
                recent = False
            if recent:
                if prior.get("pending") == a["value"]:
                    a["reversal_guard"] = "confirmed"   # second consecutive read -> apply
                else:
                    a["reversal_guard"] = "held"
                    a["pending"] = a["value"]
                    a["rationale"] = ((a.get("rationale", "") +
                        f" [reversal guard: {prior['value']} -> {a['value']} would undo the change made "
                        f"on {str(hist_on)[:10]}; held at {prior['value']} until a second consecutive "
                        f"read confirms it]").strip())
                    a["value"] = prior["value"]
                    review.append(ind_id)
        conf = str(a.get("confidence", "low")).lower()
        if conf == "low" or a.get("value") is None:
            # don't flip on weak evidence: retain prior applied value if we have one
            if prior and prior.get("value") is not None:
                a["value"], a["applied"] = prior["value"], True
                a["note"] = "low confidence; retained prior value"
            else:
                a["applied"] = False
                a["note"] = "low confidence; left at baseline"
            review.append(ind_id)
        else:
            a["applied"] = True
            a["note"] = "applied"
            if prior and prior.get("value") is not None and a["value"] != prior["value"]:
                review.append(ind_id)  # surface every change for the human to glance at
        if a.get("applied") and a.get("value") is not None:
            values[ind_id] = a["value"]
        if a.get("dissent"):
            review.append(ind_id)  # sources disagree -> surface the annotated divergence
        a["prior"] = (prior or {}).get("value")
        # change bookkeeping for the reversal guard
        if (prior and prior.get("value") is not None and a.get("applied")
                and a.get("value") is not None and a["value"] != prior["value"]):
            a["prev_value"], a["changed_on"] = prior["value"], date
        else:
            a["prev_value"], a["changed_on"] = hist_prev, hist_on
        if a.get("reversal_guard") != "held":
            a.pop("pending", None)
        assessments[ind_id] = a

    log = {"generated": datetime.datetime.now(datetime.timezone.utc).isoformat(), "date": date,
           "model": AGENT_MODEL, "assessments": assessments, "review_flags": sorted(set(review)),
           "crosscheck": {"provider": xprovider, "model": (xmodel or AGENT_MODEL),
                          "independent": xprovider != "anthropic"}}
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "w") as f:
        json.dump(log, f, indent=2)
    return values, log
