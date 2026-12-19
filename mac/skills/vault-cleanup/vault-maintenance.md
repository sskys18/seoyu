# Vault Maintenance: Daily Read-Only Audit

This is the lightweight maintenance entry for the Daily skill's cleanup step. It may inspect eligible content and return proposals or blockers only; an unattended or scheduled run never applies changes. It does not synchronize, move, merge, archive, delete, stage final-vault changes, commit, or deploy the vault. Do not derive relocation or archive policy from folder names, age, or PARA categories.

## Required launcher

Use only the fixed Mac launcher whose roots are bound by its `install.json`:

```bash
KNOWLEDGE=$SEOYU_ROOT/var/knowledge/runtime/bin/knowledge
if [ ! -x "$KNOWLEDGE" ]; then
  printf '%s\n' 'ERROR: vault maintenance unavailable: required knowledge launcher is missing or not executable. Stop; do not use an old writer or alternate vault root.' >&2
  exit 1
fi
```

The launcher is installed later by separately authorized `ops/deploy.sh mac`. Do not install it here. If missing, report the error and stop. Never derive the vault root from cwd, a `vault_path`, a fixed vault folder, or a symlink. Use canonical references under `~/.gjc/skills/vault-cleanup/`; preserve aliases and symlinks. The aligned `references/classification-guide.md` and `agents/{inbox-triage,structural-cleanup,misplacement-audit,link-duplicate-audit}.md` provide semantic context and inspection only, never writer authority.

## Daily audit

1. Set `RUN_DIR` to a unique directory under the owning project's `.gjc/evidence/cleanup/`, then run `"$KNOWLEDGE" inventory --json` and save the output, review notes, proposed bytes, and run evidence only there. Do not save them in the vault or a global runtime directory.
2. Treat the install manifest as the only source of corpus eligibility. Inspect only eligible entries. `MOC/` is readable context. Search content only with an explicit purpose:

   ```bash
   "$KNOWLEDGE" search overview "query" --json
   "$KNOWLEDGE" search evidence "query" --json
   "$KNOWLEDGE" search operational "query" --json
   ```

   The purpose must be `overview`, `evidence`, or `operational`; never run an unscoped search. Do not retrieve or expose secrets, raw runtime evidence, hidden/config/script bodies, `Calendar/Daily/runs/`, `Calendar/Logs/`, `Efforts/**/records/`, or sealed Tracking sections within project notes. Ordinary authored Efforts, work, and career notes remain eligible when bound by the launcher; do not classify them as local-only or ask for repeated permission.
3. Invoke applicable canonical inspection agents with the inventory and run context, never an edit task: `~/.gjc/skills/vault-cleanup/agents/inbox-triage.md` only when eligible inbox/capture candidates exist; `structural-cleanup.md` for structural findings; `misplacement-audit.md` for semantic/navigation relationships; and `link-duplicate-audit.md` when link/duplicate integrity is in scope. When an agent requires `vault_path`, supply only the root bound by the launcher's `install.json`; if that cannot be resolved, stop that audit rather than guess. They may inspect eligible content and return evidence and suggestions, but may not modify vault or project files, apply changes, or treat findings as approval. Use `references/classification-guide.md` only as semantic context. If no eligible inbox items exist, report that; do not probe an assumed path.
4. Preserve useful paths, source URLs, authored prose, TODOs, seals, compiler-owned `current`/`history`/`topics` regions, Daily-owned sections, and runtime evidence. Do not normalize every filename or serialize valid unmarked authored files to satisfy a layout. Never scan home directories or use direct vault writes, filesystem moves/deletes, or Git commands. Run evidence and proposals stay under the owning project's `.gjc/evidence/cleanup/`.
5. Return a short audit summary. Findings are proposals or blockers, not fixes. Only tag-only metadata patches may be applied, and only after an interactive owner approves one exact manifest with path, region, before/after and protected hashes, a matching cleanup writer lease, and a receipt. The sole writer is `"$KNOWLEDGE" apply --writer cleanup --manifest M --journal J --receipt O`; this skill does not apply move, merge, rename, archive, link-repair, or delete operations. A scheduled Daily invocation always stops before apply.

## Daily path collisions

The canonical destination is `Daily/YY-MM/YYMMDD.md`, but cleanup does not move notes there. Root-only legacy Daily notes, identical duplicates, and divergent root/canonical pairs are migration proposals or blockers for a separate reviewed migration; this skill never moves, merges, or removes them. Divergent copies block without choosing either. Root and Archive notes are not automatically relocated, merged, or deleted. Do not infer a daily note's content from its filename or move other root notes to make the tree look uniform.
