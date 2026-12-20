---
description: "Audit and propose source-preserving, MOC-first vault cleanup. Trigger: 'vault cleanup' / '/vault-cleanup'."
allowed-tools: Read, Bash, Glob, Grep, AskUserQuestion, Agent
---

# Vault Cleanup: MOC-First Audit

Inspect and report broadly within the eligible corpus. This skill does not independently edit, move, rename, delete, serialize, stage, commit, or publish vault content. Preserve useful audit workflows as proposals; all final vault writes go through the fixed guarded launcher and one exact approved run manifest.

## Authority and fixed launcher

The only vault root is the one bound by the launcher's `install.json`. Never derive a root from the current directory, a `vault_path` argument, a remembered path, an alias, or a symlink target. Do not call an old direct writer, use an alternate root, or use direct shell/editor writes against the vault. The fixed Mac launcher is installed later by the separately authorized `ops/deploy.sh mac`; this skill must not install or deploy it.

Before any vault operation, require this exact executable:

```bash
KNOWLEDGE=$SEOYU_ROOT/var/knowledge/runtime/bin/knowledge
if [ ! -x "$KNOWLEDGE" ]; then
  printf '%s\n' 'ERROR: vault cleanup unavailable: required knowledge launcher is missing or not executable. Stop; do not use an old writer or alternate vault root.' >&2
  exit 1
fi
```

If it is unavailable, stop with that error. Do not fall back to `vault.py`, a script under the vault, or another command. Use canonical skill references under `~/.gjc/skills/vault-cleanup/`; preserve existing aliases and symlink objects. The aligned classification guide and inspection agents are `references/classification-guide.md`, `agents/inbox-triage.md`, `agents/structural-cleanup.md`, `agents/misplacement-audit.md`, and `agents/link-duplicate-audit.md` under that canonical skill directory. They inform read-only audit findings only; none grants writer authority. Keep existing runtime aliases and symlink objects unchanged.

## Eligible reading and navigation

Use `"$KNOWLEDGE" inventory --json` to discover the installed corpus. Read, inspect, search, and report only eligible material identified by the launcher. `MOC/` is readable context, not a blanket no-read zone. Search uses one mandatory purpose and a query:

```bash
"$KNOWLEDGE" search overview "query" --json
"$KNOWLEDGE" search evidence "query" --json
"$KNOWLEDGE" search operational "query" --json
```

Run `"$KNOWLEDGE" refresh --json` once before searching. After a vault change it re-projects the whole corpus (several minutes) under the writer lock; searches on an unchanged vault return in seconds, so a search that waits is a refresh in progress, not a hang.

Use `overview` for Home, MOC, and topic navigation; `evidence` for authored/source support; `operational` for eligible project and area context. Do not issue an unscoped search. Ordinary authored `Project/`, `Area/`, work, and career material is eligible knowledge when the launcher says so. Do not classify it as local-only or demand repeated per-note permission. Do not infer that a project is complete, and do not conflate Herdr with Travel.

Never retrieve, summarize, cite, or export secrets, raw runtime evidence, `.git/`, `.gjc/`, `.trash/`, templates, `_workspace/`, script/config bodies, `Calendar/Daily/runs/`, `Calendar/Logs/`, `Efforts/**/records/`, or sealed Tracking sections within project notes. Do not inspect protected bodies to decide eligibility. Inventory may report only the exclusion status needed to explain a boundary. Protect source URLs, authored prose, TODOs, record seals, and runtime evidence.

The navigation goal is `Atlas/Maps/Home.md -> existing maps -> evergreen notes -> cited sources`, while retaining useful existing paths. Do not require PARA folders, root cleanup, or moving notes to an archive. Audit maps and their sources as useful context; do not rewrite authored map curation or compiler-owned `current`, `history`, or `topics` blocks.

## Read-only audit workflow

1. Check the fixed launcher. Set `RUN_DIR` to a unique directory under `$SEOYU_ROOT/var/knowledge/runtime/evidence/cleanup/`; keep inventory, plan, proposed bytes, manifest, journal, receipt, and run evidence there, never in the final vault or a global runtime directory.
2. Capture and review the read-only inventory and plan through that launcher:

   ```bash
   "$KNOWLEDGE" inventory --json > "$RUN_DIR/inventory.json"
   "$KNOWLEDGE" plan --inventory "$RUN_DIR/inventory.json" --json > "$RUN_DIR/plan.json"
   ```

   Both commands are inspection/planning only. Use the search purposes above for content context.
3. Invoke the canonical inspection agents in read-only mode, giving them the inventory and relevant run context, never an edit task: `inbox-triage.md` for eligible inbox/capture candidates, `misplacement-audit.md` for semantic and navigation relationships, `structural-cleanup.md` for structural findings, and `link-duplicate-audit.md` for link/duplicate findings. When an agent requires `vault_path`, supply only the root bound by the launcher's `install.json`; if that cannot be resolved, stop that audit rather than guess. Run applicable audits independently and combine their reports; do not pass write authority, ask them to modify vault or project files, or treat suggestions as approvals. Use `classification-guide.md` only as semantic context. Agents may inspect eligible content and return evidence, candidates, and proposed bytes inline; they never apply changes.
4. If a mechanical change is justified, prepare exactly one manifest for the run. Each entry names exact paths and operations, exact regions, before and after hashes, and hashes for protected regions. Moves name exact source and destination paths and source hashes. No globs, inferred path sets, or directory-wide authority. The manifest contract is `{schema,release,run_id,root,baseline,writer,files:[{path,operation,regions,before_sha256,after_sha256,protected_sha256}],moves:[{from,to,before_sha256}],conflicts:[]}`. Keep protected prose, source URLs, TODOs, curation, seals, compiler regions, Daily-owned sections, and runtime evidence unchanged.
5. Show the one exact manifest and proposed bytes to the user and obtain explicit approval for those exact entries. This is one approval for the reviewed run, not repeated permission for each ordinary work or career note. If there is no approved manifest, report only; unattended maintenance returns proposals without waiting for a prompt. Create/patch entries include complete proposed UTF-8 `content`. The receipt's manifest digest hashes canonical UTF-8 JSON with sorted keys and compact separators, independently of the pretty-printed file's byte hash.
6. Preview with the guarded API, then apply only the same approved manifest. Use separate preview and final journal/receipt paths, all inside the run directory:

```bash
"$KNOWLEDGE" apply --writer cleanup --manifest "$RUN_DIR/manifest.json" --journal "$RUN_DIR/preview-journal.jsonl" --receipt "$RUN_DIR/preview-receipt.json" --dry-run
"$KNOWLEDGE" apply --writer cleanup --manifest "$RUN_DIR/manifest.json" --journal "$RUN_DIR/journal.jsonl" --receipt "$RUN_DIR/receipt.json"
```

A hash conflict, protected-region conflict, stale release, or blocked receipt stops the run. Refresh inventory and prepare a new exact manifest; never widen or manually repair a blocked apply. The launcher is the only final writer. Do not use `git mv`, direct `git add`, commit, push, pull, stash, or whole-directory staging in this workflow.

## Report

Report eligible scope, audit findings, proposed source/topic/MOC relations, protected or excluded boundaries encountered without exposing their contents, exact manifest status, and the guarded receipt status. Distinguish inspection, approved local writes, synchronization, and delivery; an apply receipt proves only its stated local result. Never claim that a change was installed or synchronized unless its separate receipt says so.
