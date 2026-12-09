TRACKER UPDATE - FRANCE SPREAD WEIGHT (2026-12-09, second update)
================================================================
Upload the folders in this zip (src, config, tests) and METHODOLOGY.md at the repo root.
No workflow changes.

1) France: the French-German 10-year spread now counts double (weight 1 -> 2).
   At weight 1 France could never score above 6 (Elevated), even with a collapsed
   government, a downgrade and a 2011-size spread. It read 5 through Oct-Nov while the
   spread hit ~176bp, the widest since 2011.
   Effect on Jul-Dec: France reads 6 instead of 5 from 16 Oct (36 days). It is now ABLE
   to reach 7 (High), but only when the spread is wide AND the government falls or
   France is downgraded. No other story changes.

2) The history now also re-scores itself when a weight, threshold or base level in
   config/stories.yaml changes (editing labels, notes or rubrics does not). The next run
   re-scores from 2026-07-03 - expect the "History re-scored" notice again. The archive
   is not touched. No false alerts: checked with an unchanged next-day board.

3) Tests: 51. One test now checks that the stored history matches a fresh replay under
   the rules it says it is on (it skips until the next daily run has re-scored).
