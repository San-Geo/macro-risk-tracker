TRACKER UPDATE - SCORING METHOD 3.1 (2026-12-09)
================================================
Upload the folders in this zip (src, config, tests, dashboard) and METHODOLOGY.md at the
repo root. No workflow changes. Nothing to do by hand afterwards.

WHAT CHANGES
1) Buffer on daily market/data readings (config/scoring.yaml, buffer: 0.15).
   A reading must clear its threshold by a small margin before its band changes, so a
   value hovering at a line no longer flips the score day to day. Example: VIX must pass
   21.5 (not 20) to move up, and fall below 18.5 to move back. Big jumps move at once.
   AI-agent ratings are not buffered (they already have the reversal guard).
   On Jul-Dec 2026: story level changes 67 -> 44; changes undone within a week 30 -> 9;
   Clearinghouses 20 -> 3. 29 of 37 lasting moves still showed the same day, 8 came
   1-7 days later (median 2), none was missed.
   The page marks a held reading with a grey "buffer" tag; hover for the reason.

2) Upside scaling - built, but OFF (ceiling_target: null). See the note in
   config/scoring.yaml for what each setting would have done. Turning it on is a one-line
   change in that file; the history re-scores itself on the next run.

3) History re-scores itself whenever the scoring rules change.
   The FIRST run after upload re-scores 2026-07-03 onward in data/history.csv and
   data/indicator_history.csv (about a second). Expect a notice in the run log:
   "History re-scored ... 33 story levels and 89 indicator bands changed".
   data/archive/ is NOT touched - it keeps every day exactly as published.
   New file data/scoring_state.json records which rules the history is on.
   The first run compares today with yesterday re-scored, so the rule change itself
   does not trigger alerts. Today's board: no story changes level; Private credit's
   unrounded score goes 8.0 -> 7.5 (still 8) because the high-yield spread (3.63) is
   just past its line and is held.

4) Excel file: a held band is written as a value (italic) with a note saying so;
   if scaling is ever turned on, the delta formula includes it. Checked: the workbook's
   own formulas give the same levels as the engine in both cases.

5) Edition schedule check and trend lines measure "then" and "now" with the same rules.

6) Tests: 49 (was 41). check_files also rejects an out-of-range scoring.yaml.
