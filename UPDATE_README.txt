TRACKER FIXES - 2026-12-09
==========================
Upload the folders in this zip (src, config, tests, dashboard) at the repo root.
No workflow changes. Includes the 22 Oct fixes, which were never uploaded.

FROM 22 OCTOBER (still needed)
1) Agent safeguard against old data releases now applies only to published statistics,
   not event counts (it hid three new IMF programmes for a week in October).
2) Long grader calls get 7 minutes and are not repeated 4x on a timeout.
3) Daily note must say when a reading moved only because an old event aged out.

NEW
4) Run dates follow the New York trading day. GitHub now starts runs 5-13 hours late,
   often after midnight UTC, so Monday 30 Nov was stored as 1 Dec and Monday 7 Dec was
   overwritten by Tuesday's run.
5) Auto-grader: (a) reads its answer even when the reply has narration with braces before
   it - the cause of s15_ai_power-2026-06-30 failing 3 times; (b) when the independent
   checker (ASI1) comes back empty-handed ("no evidence could be sourced"), a fresh second
   read is used instead of parking the episode as a disagreement. Episodes parked for that
   reason or failed are retried once automatically at Monday's run.
6) Possible misses: one open question per story (11 -> 5); the same story is not
   re-checked (and paid for) while your answer is pending; a decision on a story also
   settles its earlier repeats. Monday runs print a "Waiting for you" notice.
7) Edition writer: a story flagged by the second agent is sent back once to fix, source or
   cut each problem; a draft older than 30 days is reported as stale in the status line.
8) Tests: 41 (was 36).
