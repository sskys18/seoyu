---
description: "Daily routine: collect verified KST activity, apply schema 3 Daily and effort outputs, and report in the current session."
allowed-tools: Read, Bash, Glob, Grep, Write, Edit, AskUserQuestion, Agent
---

# Daily

Use the pinned interpreter `$SEOYU_ROOT/var/knowledge/runtime/venv/bin/python` and this skill's `config.json` runtime, vault and search bindings. Do not derive the bound vault from the working directory or scan home directories. The private run evidence root is `<vault>/.gjc/evidence/`. Never copy transcripts, private source bodies or private run evidence to OCI or the site. Never install, update, inspect versions of, or repair AI tools or launchers in this routine.

## 0. Track the real run

Read `references/execution-tracking.md`. Initialize `scripts/track_execution.py` with a fresh run ID and every actual required command as a separate step. Track setup, collectors, knowledge searches, each freeze, stage helper, render/apply, verification and summary preparation. Commands may run in parallel only when independent. Use verified private stdout files from the tracking receipts. A command's exit status does not by itself prove a product, receipt or delivery. A failed, missing or interrupted step is not success. At the end, write the private execution report and read the actual status before reporting.

## 1. Setup and seven-day scan

Run `morning_routine.sh` as a tracked step. It uses the configured knowledge runtime and guarded Core apply to create today's schema 3 note and its same-date log together, or recognizes an existing valid pair. The pre-cutover, uncollected schema 2 current-day note is retained unchanged until the first guarded schema 3 apply. An unowned or missing log for any other existing note is an error.

Daily paths are `Calendar/Daily/YY-MM/YYMMDD.md`; logs are `Calendar/Logs/YYMMDD.md`. A root-level dated note is migration-required, never a fallback. Symlinks and non-regular collisions fail closed. Check each of the previous seven KST dates independently, oldest first. Use receipt-bound day pointers and their coverage to identify missing or failed sources, not a heading in a rendered note. Preserve prior successful inputs during a retry; do not invent zeros or report a second original success.

## 2. Collect and freeze

Collect one seven-day KST window and retain each collector's output and exit status privately. GitHub includes both configured identities and uses half-open KST windows, pagination and bounded retries. Reconcile commits by SHA, then comparable stable patch ID, never subject alone. Label unavailable GitHub sources and limited star/file coverage.

Run the unified local session collector as a tracked step:

```bash
"$SEOYU_ROOT/var/knowledge/runtime/venv/bin/python" "$SEOYU_ROOT/mac/ai-work/sessions.py" --daily --date <yesterday-YYMMDD> --week --full --patterns
```

Its GJC, Codex and Claude rows carry source/session/day identities and per-KST-day usage. Missing providers and unknown costs stay partial or unknown. Session duration is an elapsed event window, and native costs are estimates, not invoices. Do not infer outcomes or resolution from session activity.

Collect Slack with `scripts/slack_collect.py <selected-YYMMDD-dates>` and preserve explicit API, pagination and bridge failures. A confirmed empty Slack source can be hidden, never a failed one. For Operations, `scripts/extract_operations.py --date <YYMMDD> --gateway <absolute-read-only-gateway-db> --telegram <absolute-read-only-tg-db> --forum <forum-id> [--broker-usage <private-json>]` reads only authorized bindings. Missing sources remain unavailable; do not access OCI merely to fill a sample. Distinguish event attempts, current terminal states, confirmed deliveries and forum posts by topic.

Run `scripts/match_projects.py --github <json> --sessions <json> --slack <json> --dates <dates>` against `Efforts/_aliases.yaml`. Ambiguous or unmapped units remain pending; never change effort status from activity. Ground each summary and each eligible knowledge link in the collected snapshot and the installed read-only knowledge search. Run `knowledge refresh --json` once (tracked, up to 15 minutes) before the searches: after a vault change it re-projects the corpus under the writer lock, and parallel searches would otherwise each wait for it. Later searches on the unchanged vault return in seconds. Do not search excluded private evidence or re-collect inputs after freezing. Use `scripts/summarize_day.sh` for the grounded day summary; keep owner decisions and unfinished work explicit.

The snapshot must contain `today`, selected `dates`, `github`, `slack`, `sessions`, `matches`, `summaries`, and `knowledge_links`; supply date-keyed `operations` when available. Validate coverage and source errors rather than treating absent data as empty. Store the immutable snapshot under the vault evidence root. The version 3 day input carries frozen source hashes, matches, observation identities, outcomes, coverage and incidents.

## 3. Stage and apply each day

Read `references/note-sections.md` and `references/project-sync.md`. Process one selected date at a time, using the same immutable source snapshot for that date. First call `scripts/render_daily.py --snapshot <absolute-snapshot> --freeze-date <YYMMDD>` and retain its returned revision. Initialize the effort stage with `scripts/apply_project_stage.py init --provisional <revision>`. Run the effort and weekly stage helpers described in `references/project-sync.md` with that exact revision. Use the provisional revision for the current day and prior committed pointers for previous days; never parse a rendered Daily narrative as aggregate input.

After all same-run effort outputs are staged, call `scripts/render_daily.py --snapshot <absolute-snapshot> --project-stage <stage>` once for that date. Core validates the note, date-matched detail log and every staged effort output in one manifest under one lease. Check the applied receipt, every after-hash and committed day pointer before reporting or pushing success. A failed second file is not a successful day. Resume only the exact journaled manifest under the appropriate hold. Explicit corrections must name the expected prior revision and mark `correction_dates`; they supersede rather than duplicate the prior contribution.

The producer-owned regions are Focus, Efforts, Atlas, Operations and Next, with details in the same-date log. Authored TODOs, insights and other unowned bytes remain unchanged. Group errors by cause/session; distinguish unresolved, recovered and unknown. Do not truncate tasks or material failures to reach the approximate 3-4 KB representative note target. Never send Telegram or call external notification APIs from the skill.

## 4. Verify and report

Verify each applied note/log pair, all included hub/dashboard hashes, seven-day coverage, source counts, KST boundaries, unknowns, unique sessions versus session-days, and explicit unmatched units. Confirm the weekly and rolling outputs derive from the same committed day revisions; preserve incomplete coverage. Interactive runs report only in the current session. Do not automatically stage, commit, pull, rebase, stash or push user work without separate authorization.

## 5. Separate maintenance

Vault cleanup is not nested in the Daily session. The automated wrapper runs its documented read-only audit as a separate step after a successful Daily, with its own completion marker and retry. Never turn audit-only authority into editing, committing, pushing or sending.

## 7. Automated morning run

Applies only to `AUTOMATED_DAILY=1`. Run through `auto_daily.sh`, which holds the canonical knowledge runtime's `daily.lock` for the entire run and quietly defers when `release-hold.json` exists. Do not invoke the automated flow outside that wrapper. Do not ask questions; report owner decisions and stop the dependent step. Before collection, the owner-approved automated flow fetches `origin main` and performs `merge --ff-only FETCH_HEAD`; on failure, continue locally, skip later Git operations and report the error. After all guarded outputs verify and lint, stage only paths written by this run's applied receipts and earlier unsynced automated Daily receipts under `Calendar/` and `Efforts/`. Never stage Atlas, migration, source/config or unrelated owner work. Commit once as `Daily: YYMMDD morning` when there is output, run `git fetch origin main` then `git merge --no-edit FETCH_HEAD` (a plain merge; `--no-rebase` is a `git pull` flag that `git merge` rejects), and push `HEAD:main`. Abort a merge conflict and report it; never discard unrelated work.

Write `<vault>/.gjc/evidence/daily-<YYMMDD>/summary.txt` with first line exactly `STATUS: ok` only when all declared required steps, verification and authorized push succeeded; otherwise `STATUS: partial`. Remaining lines are concise Korean plain text, at most 15 lines, with grounded outcomes, counts, failed coverage and actionable pending items. Only `auto_daily.sh` delivers that summary and manages its once/retry markers. Its update and mo steps and update cooldown remain separate from Daily.
