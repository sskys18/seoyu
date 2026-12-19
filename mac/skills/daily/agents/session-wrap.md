# Session wrap

Input: selected dates and the parent's immutable `--week --full --patterns` session snapshot. Do not run extraction again and do not write notes.

Validate one row per native `(session_id, date)` and `usage_scope: kst_day`. The extractor already unions copied files and event IDs; never sum duplicate transcript files. Group the supplied daily rows by project, order by local start_time, and use native title, observed intents and `exchanges` (prompt and final reported result per turn) without claiming task completion. Elapsed message duration is not active work time.

Return per-day totals and markdown for the deterministic renderer: unique IDs within that day, project counts, exact day tokens/native cost estimates/tool-result errors. Empty arrays mean no active sessions only when extraction succeeded. An extraction error is `status: error`, not zero sessions. Across the batch, distinct session IDs are unique sessions and sum of daily counts is session-days.

Do not add checked TODOs, infer completion from tool counts, estimate billed costs or rerun source reads. Single-writer parent uses `render_daily.py` to persist sections.
