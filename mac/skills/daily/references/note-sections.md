# Daily schema 3 regions

The date-matched pair is `Calendar/Daily/YY-MM/YYMMDD.md` and `Calendar/Logs/YYMMDD.md`. The Daily has `type: daily`, its matching ISO date and numeric `daily_schema: 3`. The log begins with the exact line `<!-- daily:log:YYMMDD -->` and is machine-owned. An unmarked or differently dated log is a collision, not a file to overwrite.

Use `scripts/render_daily.py` and the checked Core. For each date, include the note and log, plus any same-run effort outputs, in one frozen guarded manifest and one applied receipt. The private committed day pointer is advanced only after the receipt and every after-hash verify. A correction requires an explicit `correction_dates` entry; it supersedes the prior revision. A partial application cannot publish a pointer or count as success.

Only the five exact marker pairs are producer-owned:

```text
<!-- daily:focus:start -->
## Focus
<!-- daily:focus:end -->
<!-- daily:efforts:start -->
## Efforts
<!-- daily:efforts:end -->
<!-- daily:atlas:start -->
## Atlas
<!-- daily:atlas:end -->
<!-- daily:operations:start -->
## Operations
<!-- daily:operations:end -->
<!-- daily:next:start -->
## Next
<!-- daily:next:end -->
```

TODOs, authored insights, other prose and unrelated frontmatter remain byte-identical. Never use a heading alone as permission to replace text. The renderer owns only `daily_schema`, `stats` and `stat_coverage` in frontmatter. Missing or partial sources stay unknown; no source failure is converted into zero. Keep the note approximately 3-4 KB for representative days without truncating owner tasks or material failures. The same-date log carries source details and raw operational counts. Do not duplicate outcomes across regions.

- Focus: evidence-grounded overview, decisions and insights from the frozen summary.
- Efforts: evidenced results by uniquely matched effort, without inferring completion or changing status.
- Atlas: eligible knowledge context and pinned SourceRefs from the same snapshot.
- Operations: gateway and forum coverage, distinct run, attempt, terminal and confirmed-send counts, topic posts and material source failures. A provider absence is unavailable, not an empty day.
- Next: explicit owner-supplied or evidence-grounded next actions and unmatched effort proposals.

Group errors by cause and session. Show unresolved errors and distinguish unknown resolution from recovered events. Retain raw counts privately. Hide Slack only when confirmed empty; otherwise retain failure or partial coverage. Native session costs are estimates, not invoices. Distinguish unique `(source, session)` identities from KST session-days. The weekly worker and effort aggregate consume committed day inputs, never the note's narrative or frontmatter.
