"""Unit tests for the tracker's rules. Stdlib unittest - no extra packages.

    python -m unittest discover -s tests -p "test_*.py" -v

Each test pins a behaviour that was once wrong or that a past fix depends on, so a
future change that breaks it shows as a red cross on the commit.
"""
import datetime
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import score  # noqa: E402
import feedguard  # noqa: E402
import portwatch  # noqa: E402
import agent  # noqa: E402
import grader  # noqa: E402
import ledger  # noqa: E402
import narrative  # noqa: E402
import build_brief  # noqa: E402
import archive  # noqa: E402
import edition  # noqa: E402
import report  # noqa: E402


class Scoring(unittest.TestCase):
    def test_half_up(self):
        # methodology 3.0: 6.5 -> 7 and 4.5 -> 5 (Python's round() gave 6 and 4)
        self.assertEqual([score.round_half_up(x) for x in (4.5, 5.5, 6.5, 7.5, 6.49)], [5, 6, 7, 8, 6])

    def test_story_level_uses_half_up(self):
        story = {"id": "x", "name": "x", "set": 1, "base_level": 6, "indicators": [
            {"id": "i", "label": "i", "source": "manual", "cadence": "event", "direction": "higher_worse",
             "good": 0, "warn": 1, "baseline_value": 1, "baseline_band": 1, "weight": 1.0}]}
        r = score.score_story(story, {"i": 2})
        self.assertEqual((r["raw_level"], r["level"], r["band"]), (6.5, 7, "High"))

    def test_overall_is_smooth(self):
        # one story moving 6.5 -> 6.75 must not jump the overall by a fixed step
        base = [7.5, 7, 7, 7, 6.5, 6.5, 6.5, 6.5] + [5.0] * 13
        bumped = list(base); bumped[4] = 6.75
        d = score.aggregate_overall(bumped)["overall"] - score.aggregate_overall(base)["overall"]
        self.assertLess(d, 0.2)

    def test_overall_bounds(self):
        self.assertEqual(score.aggregate_overall([1.0] * 21)["overall"], 1.0)
        self.assertLessEqual(score.aggregate_overall([10.0] * 21)["overall"], 10.0)

    def test_soft_high_count(self):
        self.assertAlmostEqual(score.soft_high_count([6.0, 6.5, 7.0, 9.0]), 2.5)


class FeedGuard(unittest.TestCase):
    CFG = {"defaults": {"jump_window_days": 10}, "indicators": {
        "vix": {"min": 5, "max": 150, "max_jump": {"rel": 2.0}},
        "copper_price": {"min": 1, "max": 30, "max_jump": {"rel": 0.3}}}}

    def test_failed_feed_carries_last_good(self):
        st = {"oil_price": {"value": 93.0, "as_of": "2026-10-12", "seen": "2026-10-12"}}
        f = {"oil_price": {"value": None, "as_of": None}}
        rep = feedguard.check(f, "2026-10-13", self.CFG, st, save=False)
        self.assertEqual(f["oil_price"]["value"], 93.0)
        self.assertIn("oil_price", rep["carried"])

    def test_unit_switch_is_held_forever(self):
        st = {"copper_price": {"value": 6.7, "as_of": "2026-10-12", "seen": "2026-10-12"}}
        for day, v in (("2026-10-13", 672.0), ("2026-10-14", 675.0)):
            f = {"copper_price": {"value": v, "as_of": day}}
            feedguard.check(f, day, self.CFG, st, save=False)
            self.assertEqual(f["copper_price"]["value"], 6.7)

    def test_real_spike_confirmed_next_run(self):
        st = {"vix": {"value": 15.0, "as_of": "2026-10-12", "seen": "2026-10-12"}}
        f = {"vix": {"value": 50.0, "as_of": "2026-10-13"}}
        feedguard.check(f, "2026-10-13", self.CFG, st, save=False)
        self.assertEqual(f["vix"]["value"], 15.0)
        f = {"vix": {"value": 48.0, "as_of": "2026-10-14"}}
        rep = feedguard.check(f, "2026-10-14", self.CFG, st, save=False)
        self.assertEqual(f["vix"]["value"], 48.0)
        self.assertIn("vix", rep["confirmed"])


class PortWatchRules(unittest.TestCase):
    CFG = {"closed_below": 0.25, "normal_above": 0.80,
           "rules": {"hormuz_redsea_status": ["hormuz", "bab_el_mandeb"], "hormuz_fertilizer": ["hormuz"]}}

    def r(self, ratio):
        return {"name": "x", "avg7": 1, "baseline": 90, "ratio": ratio, "as_of": "2026-10-04"}

    def test_closed_by_measurement(self):
        v = {"hormuz_redsea_status": 1, "hormuz_fertilizer": 0}
        portwatch.apply(v, {"hormuz": self.r(0.03), "bab_el_mandeb": self.r(0.43)}, set(), self.CFG)
        self.assertEqual(v, {"hormuz_redsea_status": 2, "hormuz_fertilizer": 2})

    def test_near_normal_caps_agent_at_1(self):
        v = {"hormuz_redsea_status": 2, "hormuz_fertilizer": 2}
        portwatch.apply(v, {"hormuz": self.r(0.95), "bab_el_mandeb": self.r(0.9)}, set(), self.CFG)
        self.assertEqual(v, {"hormuz_redsea_status": 1, "hormuz_fertilizer": 1})

    def test_human_pin_wins(self):
        v = {"hormuz_redsea_status": 0, "hormuz_fertilizer": 0}
        portwatch.apply(v, {"hormuz": self.r(0.03), "bab_el_mandeb": self.r(0.03)}, {"hormuz_fertilizer"}, self.CFG)
        self.assertEqual(v["hormuz_fertilizer"], 0)


class AgentGuards(unittest.TestCase):
    def test_as_of_range_keyed_on_start(self):
        self.assertEqual(agent._as_of_key("2026-03-27 to 2026-10"), (2026, 3, 27))

    def test_salvage_recovers_sources(self):
        raw = ('{"value": 2, "confidence": "high", "as_of": "2026-10-12", "fact": "it said "x" here", '
               '"rationale": "r", "sources": ["https://a.org/1", "https://b.org/cut')
        out = agent._extract_json(raw)
        self.assertEqual(out["sources"], ["https://a.org/1"])


class Grading(unittest.TestCase):
    RUB = {"window_days_after_close": 30, "stories": {"s": {"risk": "r",
           "materialized": [{"id": "M1", "test": "t"}], "contained": [{"id": "C1", "test": "t"}]}}}
    EP = {"story_id": "s", "opened": "2026-07-01", "closed": "2026-07-20"}

    def test_grade_computed_from_tests(self):
        raw = {"tests": [{"id": "M1", "met": False}, {"id": "C1", "met": True, "onset": "2026-07-05",
                                                       "source": "https://x.org"}], "confidence": "medium"}
        self.assertEqual(grader.evaluate(raw, self.EP, self.RUB)["grade"], "contained")

    def test_unsourced_test_not_met(self):
        raw = {"tests": [{"id": "M1", "met": True, "onset": "2026-07-05", "source": ""},
                         {"id": "C1", "met": False}], "confidence": "high"}
        self.assertEqual(grader.evaluate(raw, self.EP, self.RUB)["grade"], "faded")

    def test_concurrent_timing(self):
        raw = {"tests": [{"id": "M1", "met": True, "onset": "2026-02-28", "source": "https://x.org"},
                         {"id": "C1", "met": False}], "confidence": "high"}
        ev = grader.evaluate(raw, self.EP, self.RUB)
        self.assertEqual((ev["grade"], ev["timing"]), ("materialized", "concurrent"))


class Ledger(unittest.TestCase):
    def test_close_needs_five_runs_below(self):
        series = [("2026-10-0%d" % d, 7) for d in range(1, 5)] + [("2026-10-05", 6), ("2026-10-06", 6)]
        self.assertEqual(ledger._runs_below(series, "2026-10-07", 6), 3)

    def test_owner_grade_csv(self):
        with tempfile.TemporaryDirectory() as d:
            ledger.LEDGER_PATH = os.path.join(d, "l.json")
            ledger.DASH_LEDGER = os.path.join(d, "dl.json")
            ledger.save_ledger({"episodes": [{"id": "e1", "status": "closed", "grade": None}]})
            csvp = os.path.join(d, "g.csv")
            with open(csvp, "w") as f:
                f.write("episode_id,grade,note,timing\ne1,faded,note,\nnope,faded,x,\n")
            msgs = ledger.apply_owner_grades(csvp)
            e = ledger.load_ledger()["episodes"][0]
            self.assertEqual((e["grade"], e["grade_source"]), ("faded", "owner"))
            self.assertEqual(len(msgs), 1)


class Narrative(unittest.TestCase):
    def test_band_word_corrected(self):
        today = {"aggregates": {"overall": 7.1}, "stories": [{"level": 7, "band": "High"}]}
        text, fixes = narrative.enforce_band_words("Risk is elevated at 7.1 today.", today)
        self.assertIn("high at 7.1", text)  # case of the original word is kept

    def test_changed_story_carries_old_band(self):
        mk = lambda lvl, raw, band: {"stories": [{"id": "c", "name": "C", "level": lvl, "raw_level": raw,
                                                  "band": band, "indicators": []},
                                                 {"id": "d", "name": "D", "level": 5, "raw_level": 5.0,
                                                  "band": "Elevated", "indicators": []}]}
        ch = narrative.diff_changes(mk(4, 4.25, "Moderate"), mk(5, 4.5, "Elevated"))
        self.assertEqual((ch[0]["old_band"], ch[0]["band"]), ("Elevated", "Moderate"))


class LivingBrief(unittest.TestCase):
    def test_note_is_escaped(self):
        out = build_brief._narrative_html("**Bold** <img src=x onerror=alert(1)>\n- item")
        self.assertIn("<strong>Bold</strong>", out)
        self.assertNotIn("<img", out)
        self.assertIn("<li>item</li>", out)

    def test_html_rebuilt_from_latest(self):
        # the linked HTML must be written every run (it once depended on pandoc and froze)
        with tempfile.TemporaryDirectory() as d:
            build_brief.OUTDIR = d
            path = build_brief.build()
            self.assertTrue(path.endswith("living_brief.html"))
            with open(os.path.join(ROOT, "dashboard", "latest.json")) as f:
                date = json.load(f)["date"]
            with open(path) as f:
                self.assertIn(f"Data as of {date}", f.read())
            self.assertTrue(os.path.exists(os.path.join(d, "living_brief.md")))


class Archive(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self._saved = (archive.DAILY_DIR, archive.AGENT_DIR)
        archive.DAILY_DIR = os.path.join(self.d, "daily")
        archive.AGENT_DIR = os.path.join(self.d, "agent")

    def tearDown(self):
        archive.DAILY_DIR, archive.AGENT_DIR = self._saved

    def latest(self, date, raw):
        return {"date": date, "aggregates": {"overall": 7.0, "1": 6.0},
                "stories": [{"id": "a", "raw_level": raw, "level": 6, "band": "Elevated"}],
                "narrative": "note " + date}

    def test_same_day_rerun_replaces(self):
        archive.record_daily(self.latest("2026-10-01", 5.5))
        archive.record_daily(self.latest("2026-10-01", 6.0))
        rows = archive._read_jsonl(os.path.join(archive.DAILY_DIR, "2026-10.jsonl"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["levels"]["a"]["raw"], 6.0)

    def test_agent_pass_archived_once(self):
        alog = {"generated": "2026-10-12T20:00:00+00:00", "date": "2026-10-12", "model": "m",
                "assessments": {"x": {"value": 1, "fact": "f", "sources": ["https://a.org"], "prior": {}}},
                "review_flags": ["x"]}
        self.assertEqual(archive.record_agent_pass(alog), 1)
        self.assertEqual(archive.record_agent_pass(alog), 0)
        row = archive._read_jsonl(os.path.join(archive.AGENT_DIR, "2026.jsonl"))[0]
        self.assertTrue(row["flagged"])
        self.assertNotIn("prior", row)

    def test_gap_rebuilt_from_history(self):
        archive.record_daily(self.latest("2026-10-01", 5.5))
        h = os.path.join(self.d, "h.csv")
        with open(h, "w") as f:
            f.write("date,story_id,name,set,level,band,raw_level,method_version\n"
                    "2026-10-01,a,A,1,6,Elevated,5.5,3.0\n2026-10-02,a,A,1,7,High,6.5,3.0\n")
        self.assertEqual(archive.fill_gaps("2026-10-03", h), 1)
        rows = {r["date"]: r for r in archive._read_jsonl(os.path.join(archive.DAILY_DIR, "2026-10.jsonl"))}
        self.assertTrue(rows["2026-10-02"]["rebuilt"])
        self.assertEqual(rows["2026-10-02"]["levels"]["a"]["level"], 7)

    def test_history_deduplicates(self):
        p = os.path.join(self.d, "hist.csv")
        with open(p, "w") as f:
            f.write("date,story_id,name,set,level,band,raw_level,method_version\n"
                    "2026-06-29,a,A,1,5,Elevated,5.0,2.0\n2026-06-29,a,A,1,6,Elevated,5.5,2.0\n")
        report.append_history({"stories": [{"id": "a", "name": "A", "set": 1, "level": 6, "band": "Elevated",
                                            "raw_level": 5.5}]}, "2026-06-30", p)
        with open(p) as f:
            rows = f.read().strip().splitlines()
        self.assertEqual(len(rows), 3)          # header + one row per date
        self.assertIn("5.5", rows[1])           # the LAST duplicate is kept


class Editions(unittest.TestCase):
    CFG = {"min_months": 3, "semiannual_months": 6, "max_months": 12,
           "strong": {"band_changes": 4, "overall_move": 1.0, "high_count_change": 3, "story_set_changed": True},
           "moderate": {"band_changes": 2, "level_changes": 5, "overall_move": 0.5, "indicator_band_changes": 12}}

    def d(self, months, **kw):
        base = {"months": months, "band_changes": 0, "level_changes": 0, "overall_move": 0.0,
                "high_then": 3, "high_now": 3, "stories_added": [], "stories_retired": [],
                "indicator_band_changes": 0}
        base.update(kw)
        return base

    def test_never_before_min_months(self):
        self.assertFalse(edition.decide(self.d(2.5, band_changes=9, overall_move=3), self.CFG)[0])

    def test_quarterly_needs_strong_drift(self):
        self.assertFalse(edition.decide(self.d(3.2, band_changes=3), self.CFG)[0])
        due, cadence, _ = edition.decide(self.d(3.2, band_changes=4), self.CFG)
        self.assertEqual((due, cadence), (True, "quarterly"))

    def test_semiannual_on_moderate_drift(self):
        self.assertEqual(edition.decide(self.d(6.1, band_changes=2), self.CFG)[:2], (True, "semi-annual"))
        self.assertFalse(edition.decide(self.d(6.1, band_changes=1), self.CFG)[0])

    def test_annual_always(self):
        self.assertEqual(edition.decide(self.d(12.0), self.CFG)[:2], (True, "annual"))

    def test_guard_catches_tickers_and_advice(self):
        ok = ("**WHO THIS HITS:** *x*\n\n**Why this level:** y\n\n" +
              "\n\n".join(edition.SECTION_HEADS) + "\n- A, B (2026) — <https://a.org>\n")
        self.assertEqual(edition.guard(ok), [])
        self.assertTrue(edition.guard(ok + "\nWatch $NVDA closely."))
        self.assertTrue(edition.guard(ok + "\nYou should buy gold now."))
        self.assertEqual(edition.guard(ok + "\nBuy Now, Pay Later plans."), [])

    def test_refresh_edits_exact_only(self):
        prev = "**Why this level:** old reason. **Raises it:** r\n\nRate is 0.5%.\n\n### Sources\n"
        md, applied, failed = edition.apply_edits(prev, {"since": "Little changed.", "edits": [
            {"old": "Rate is 0.5%.", "new": "Rate is 1.0%.", "source": "BoJ (Jun 2026) — <https://boj.or.jp>"},
            {"old": "not in text", "new": "x"}]})
        self.assertEqual((applied, failed), (1, 1))
        self.assertIn("Rate is 1.0%.", md)
        self.assertIn("**Since the last edition:** Little changed.", md)
        self.assertIn("https://boj.or.jp", md)


class VintageGuard(unittest.TestCase):
    """Live case 2026-10-19: a band rating counting events in a trailing window was held
    at 0 because the newest event found (2 Oct) predated the prior "none found" read (12 Oct)."""

    def run_one(self, spec, prior, new):
        saved = {k: getattr(agent, k) for k in ("load_log", "assess_one", "load_weights", "load_ind_sets",
                                                 "load_domains", "_change_history", "LOG_PATH",
                                                 "resolve_crosscheck")}
        try:
            agent.load_log = lambda: {"assessments": {"x": prior}}
            agent.assess_one = lambda *a, **k: dict(new)
            agent.load_weights = lambda: {}
            agent.load_ind_sets = lambda: {}
            agent.load_domains = lambda: {}
            agent._change_history = lambda *a, **k: {}
            agent.resolve_crosscheck = lambda key: ("anthropic", key, None)
            agent.LOG_PATH = os.path.join(tempfile.mkdtemp(), "log.json")
            values, _ = agent.run_agent({"x": spec}, "k", "2026-10-19")
            return values.get("x")
        finally:
            for k, v in saved.items():
                setattr(agent, k, v)

    PRIOR = {"value": 0, "as_of": "2026-10-12", "applied": True}
    NEW = {"value": 2, "as_of": "2026-10-02", "confidence": "high", "rationale": "3 programmes", "sources": []}

    def test_event_count_band_not_blocked(self):
        self.assertEqual(self.run_one({"type": "band"}, self.PRIOR, self.NEW), 2)

    def test_statistic_still_guarded(self):
        prior = {"value": 6.11, "as_of": "2026-03", "applied": True}
        new = {"value": 6.8, "as_of": "2026-02", "confidence": "high", "rationale": "", "sources": []}
        self.assertEqual(self.run_one({"type": "value", "min": 0, "max": 50}, prior, new), 6.11)

    def test_band_can_opt_in(self):
        self.assertEqual(self.run_one({"type": "band", "vintage_guard": True}, self.PRIOR, self.NEW), 0)


class Timeouts(unittest.TestCase):
    def test_long_call_not_repeated_on_timeout(self):
        import urllib.request
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise TimeoutError("The read operation timed out")
        saved, sleep = urllib.request.urlopen, agent.time.sleep
        urllib.request.urlopen, agent.time.sleep = boom, (lambda s: None)
        try:
            with self.assertRaises(TimeoutError):
                agent._post_json(urllib.request.Request("https://example.org"), timeout=1, timeout_retries=1)
        finally:
            urllib.request.urlopen, agent.time.sleep = saved, sleep
        self.assertEqual(len(calls), 2)     # one try + one retry, not four


class Dec2026Fixes(unittest.TestCase):
    def test_late_run_keeps_its_market_day(self):
        import main
        U = datetime.timezone.utc
        f = lambda t: main.trading_date(datetime.datetime.fromisoformat(t).replace(tzinfo=U))  # noqa: E731
        self.assertEqual(f("2026-12-08T00:50"), "2026-12-07")   # Monday run finishing after UTC midnight
        self.assertEqual(f("2026-12-08T22:36"), "2026-12-08")
        self.assertEqual(f("2026-12-05T02:00"), "2026-12-04")   # Friday run late into Saturday UTC

    def test_grader_reads_json_after_narration(self):
        t = ('Let me search for {evidence} first.\n{"tests": [{"id": "M1", "met": false}], '
             '"confidence": "medium", "note": "a {braced} note"}')
        self.assertEqual(grader._parse(t)["confidence"], "medium")

    def test_empty_second_read_is_not_disagreement(self):
        empty = {"grade": "faded", "confidence": "low", "tests": [{"id": "M1", "met": False}]}
        real = {"grade": "faded", "confidence": "medium", "tests": [{"id": "M1", "met": False}]}
        self.assertTrue(grader._empty_check(empty))
        self.assertFalse(grader._empty_check(real))
        rub = {"window_days_after_close": 30}
        ep = {"status": "closed", "closed": "2026-09-18", "opened": "2026-09-07", "story_id": "s",
              "auto_grade": {"status": "needs_owner", "check": empty}}
        self.assertTrue(grader.is_due(ep, rub, datetime.date(2026, 12, 9)))        # older version: retried
        ep["auto_grade"]["grader_version"] = grader.GRADER_VERSION
        self.assertFalse(grader.is_due(ep, rub, datetime.date(2026, 12, 9)))       # but only once

    def test_one_open_miss_per_story(self):
        ms = [{"id": "miss-a-1", "story_id": "a", "found": "2026-10-19", "status": "needs_owner"},
              {"id": "miss-a-2", "story_id": "a", "found": "2026-11-02", "status": "needs_owner"},
              {"id": "miss-b-1", "story_id": "b", "found": "2026-11-02", "status": "rejected"}]
        grader.merge_pending_misses(ms)
        self.assertEqual([m["status"] for m in ms], ["merged", "needs_owner", "rejected"])
        self.assertEqual(ms[1]["also_flagged"], ["2026-10-19"])

    def test_owner_decision_settles_merged_repeats(self):
        with tempfile.TemporaryDirectory() as d:
            ledger.LEDGER_PATH = os.path.join(d, "l.json")
            ledger.DASH_LEDGER = os.path.join(d, "dl.json")
            ledger.save_ledger({"episodes": [], "misses": [
                {"id": "miss-a-1", "story_id": "a", "status": "merged", "merged_into": "miss-a-2"},
                {"id": "miss-a-2", "story_id": "a", "status": "needs_owner"}]})
            csvp = os.path.join(d, "g.csv")
            with open(csvp, "w") as f:
                f.write("episode_id,grade,note,timing\nmiss-a-2,confirmed,yes,\n")
            ledger.apply_owner_grades(csvp)
            self.assertEqual([m["status"] for m in ledger.load_ledger()["misses"]], ["confirmed", "confirmed"])


class Method31(unittest.TestCase):
    """Methodology 3.1: buffer on daily feeds, optional upside scaling, re-scored history."""
    VIX = {"id": "vix", "direction": "higher_worse", "good": 20, "warn": 30, "source": "market:^VIX"}

    def test_buffer_holds_near_threshold_and_passes_clear_moves(self):
        b = lambda v, p: score.buffered_band(self.VIX, v, p, 0.15)
        self.assertEqual(b(21.0, 0), 0)     # just over 20: held
        self.assertEqual(b(21.6, 0), 1)     # clearly over: moves
        self.assertEqual(b(19.0, 1), 1)     # just under 20: held
        self.assertEqual(b(18.4, 1), 0)
        self.assertEqual(b(50, 0), 2)       # big jumps go straight through
        self.assertEqual(b(10, 2), 0)
        self.assertEqual(b(25, None), 1)    # no history: plain band

    def test_buffer_only_on_feeds(self):
        agent_ind = dict(self.VIX, source="manual")
        self.assertEqual(score.buffered_band(agent_ind, 21.0, 0, 0.15), 1)

    def test_two_sided_buffer(self):
        ind = {"direction": "two_sided", "good": 1, "warn": 2, "center": 0, "source": "fred:X"}
        self.assertEqual(score.buffered_band(ind, -1.1, 0, 0.15), 0)
        self.assertEqual(score.buffered_band(ind, -1.2, 0, 0.15), 1)
        self.assertEqual(score.buffered_band(ind, 0.9, 1, 0.15), 1)

    def test_upside_scale(self):
        st = {"base_level": 5, "indicators": [{"weight": 1, "baseline_band": 0},
                                              {"weight": 1, "baseline_band": 1}]}
        self.assertEqual(score.upside_scale(st, None), 1.0)
        self.assertAlmostEqual(score.upside_scale(st, 8.5), 3.5 / 1.5)
        self.assertEqual(score.upside_scale(st, 6.0), 1.0)      # never scales down

    def test_scale_applies_to_upward_moves_only(self):
        st = {"id": "x", "name": "x", "set": 1, "base_level": 5, "indicators": [
            dict(self.VIX, weight=1, baseline_band=1, cadence="daily", label="v")]}
        p = {"buffer": 0.0, "ceiling_target": 8.5}
        up = score.score_story(st, {"vix": 40}, params=p)
        down = score.score_story(st, {"vix": 10}, params=p)
        self.assertEqual(up["raw_level"], 8.5)
        self.assertEqual(down["raw_level"], 4.5)

    def _copy_history(self):
        d = tempfile.mkdtemp()
        import shutil
        for f in ("history.csv", "indicator_history.csv"):
            shutil.copy(os.path.join(ROOT, "data", f), d)
        return d

    def _config(self):
        import yaml
        with open(os.path.join(ROOT, "config", "stories.yaml")) as f:
            return yaml.safe_load(f)

    def test_stored_history_matches_its_recorded_rules(self):
        """data/history.csv must be exactly what a replay of the stored readings gives under
        the rules data/scoring_state.json says it is on. Skipped until the first run after a
        rules change has re-scored it."""
        import csv, json, rescore
        sp = os.path.join(ROOT, "data", "scoring_state.json")
        if not os.path.exists(sp):
            self.skipTest("history not yet re-scored under method 3.1")
        with open(sp) as f:
            sig = json.load(f)["signature"]
        cfg = self._config()
        params = {"buffer": sig["buffer"], "ceiling_target": sig["ceiling_target"]}
        if sig != rescore._signature(params, cfg):
            self.skipTest("rules changed since the last run; the next run re-scores")
        d = self._copy_history()
        hp = os.path.join(d, "history.csv")
        with open(hp) as f:
            before = {(r["date"], r["story_id"]): r["raw_level"] for r in csv.DictReader(f)}
        rescore.rescore(cfg, hp, os.path.join(d, "indicator_history.csv"),
                        state_path=os.path.join(d, "s.json"), params=params)
        with open(hp) as f:
            after = {(r["date"], r["story_id"]): r["raw_level"] for r in csv.DictReader(f)}
        self.assertEqual(set(before), set(after))
        bad = [k for k in before if abs(float(before[k]) - float(after[k])) > 1e-6]
        self.assertEqual(bad, [])

    def test_weight_change_triggers_rescore_but_text_does_not(self):
        import copy, rescore
        cfg = self._config()
        h = rescore.config_hash(cfg)
        c2 = copy.deepcopy(cfg)
        c2["stories"][0]["indicators"][0]["label"] += " (edited)"
        self.assertEqual(rescore.config_hash(c2), h)
        c2["stories"][0]["indicators"][0]["weight"] += 0.5
        self.assertNotEqual(rescore.config_hash(c2), h)

    def test_france_can_reach_high(self):
        st = next(s for s in self._config()["stories"] if s["id"] == "s10_france")
        top = st["base_level"] + sum(i["weight"] * (2 - i.get("baseline_band", 0)) / 2 for i in st["indicators"])
        self.assertGreaterEqual(score.round_half_up(top), 7)

    def test_rescore_is_idempotent_and_cuts_flip_flops(self):
        import csv, rescore
        d = self._copy_history()
        hp, ip, sp = (os.path.join(d, x) for x in ("history.csv", "indicator_history.csv", "s.json"))
        p = {"buffer": 0.15, "ceiling_target": None}
        self.assertIsNotNone(rescore.rescore(self._config(), hp, ip, state_path=sp, params=p))
        with open(hp) as f:
            snap = f.read()
        self.assertIsNone(rescore.rescore(self._config(), hp, ip, state_path=sp, params=p))
        with open(hp) as f:
            self.assertEqual(f.read(), snap)
        with open(hp) as f:
            lv = [r["level"] for r in csv.DictReader(f)
                  if r["story_id"] == "s21_clearinghouses" and r["date"] >= "2026-07-03"]
        changes = sum(1 for a, b in zip(lv, lv[1:]) if a != b)
        self.assertLessEqual(changes, 10)     # 25 without the buffer

    def test_prev_bands_are_the_replay_bands(self):
        import csv, rescore
        d = self._copy_history()
        hp, ip = os.path.join(d, "history.csv"), os.path.join(d, "indicator_history.csv")
        rescore.rescore(self._config(), hp, ip, state_path=os.path.join(d, "s.json"),
                        params={"buffer": 0.15, "ceiling_target": None})
        with open(ip) as f:
            rows = list(csv.DictReader(f))
        last = max(r["date"] for r in rows)
        pb = rescore.prev_bands_from(ip, "2099-01-01")
        for r in rows:
            if r["date"] == last and r["value"] not in ("", None):
                self.assertEqual(pb[r["indicator_id"]], int(r["band"]))


if __name__ == "__main__":
    unittest.main()
