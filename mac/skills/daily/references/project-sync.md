# Effort and weekly synchronization

Use the pinned Daily interpreter and the installed knowledge runtime. Each command is a separate `track_execution.py` step. All snapshots, buckets and stages stay in the vault's private run evidence. Never scan the home directory, reread raw transcripts for alias resolution, infer project completion from activity, change status from activity, or send external messages.

For a same-run refresh, work on one Daily date at a time:

1. Freeze that date from the immutable snapshot with `scripts/render_daily.py --snapshot <snapshot> --freeze-date <YYMMDD>`. Record its revision hash.
2. Run `scripts/apply_project_stage.py init --provisional <revision>` and capture its private stage path. The stage is bound to the vault, runtime, Git baseline and revision. Use that exact path for every helper below.
3. Run `Efforts/.scripts/track_projects.py sync --snapshot <vault-relative-snapshot> --stage <stage> --provisional <revision>`, then `Efforts/.scripts/aggregate.py --stage <stage> --provisional <revision>`, `Efforts/.scripts/git-scan.py --stage <stage> --provisional <revision>`, and `Efforts/.scripts/notify.py --stage <stage> --provisional <revision>`. Each is independently tracked. Identity matches come from `Efforts/_aliases.yaml`; unresolved matches remain pending, not guessed.
   When the 90-day input window is incomplete, the dashboard explicitly reports partial coverage and existing hub metadata is retained; partial counts must not replace complete-window fields.
4. Run `scripts/bucket_week.py --week <YY-WNN> --out <private-bucket.json> --provisional <revision>`. It reads the frozen provisional day and prior committed revision pointers, not note headings. Use KST ISO week/year.
5. Run `Efforts/.scripts/enrich.py --stage <stage> --provisional <revision>`, `Efforts/.scripts/write_decisions.py --week-data <private-bucket.json> --stage <stage> --provisional <revision>`, and `Efforts/.scripts/write_activity.py --week-data <private-bucket.json> --stage <stage> --provisional <revision>`.
6. For each supplied canonical effort, run `scripts/update_index.py --project <name> --week-data <private-bucket.json> --stage <stage> --provisional <revision>`. Reject ambiguous hubs and a bucket bound to another revision.
7. Submit the note, matching log and staged effort files together with `scripts/render_daily.py --snapshot <snapshot> --project-stage <stage>`. Do not separately apply the stage for an uncommitted day. Check the one date's manifest and receipt and each after-hash before exposing the day pointer, aggregate, report or push.

The Core enforces allowed managed sections, metadata fields, log ownership, before/protected/after hashes, release and lease. Preserve authored bytes and sealed Tracking content. Herdr and Travel remain distinct identities. Their typed record recall is read-only and scoped to a project and record type; a receipt is not proof of project completion. Source errors and incomplete historical coverage remain explicit, never zero-filled. Costs are native estimates and must use exact session-day inputs, not weighted allocation.

For a later effort-only refresh, `scripts/apply_project_stage.py apply-committed --stage <stage>` requires that stage's revision already be the committed day pointer. It is not a substitute for the all-file Daily manifest. Any failed helper, stage drift, ambiguous match or partial Core apply blocks success; never apply a second writer to disguise it.
