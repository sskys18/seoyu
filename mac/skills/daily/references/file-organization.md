# Preserve useful paths and propose exact changes

Daily maintenance is not a whole-vault organization or PARA migration pass. Preserve original sources, authored titles/prose, useful locations, TODOs and history. Do not scan home directories or derive moves, archives, merges, or deletions from folder names, age, or subject.

## Inspect eligible navigation

Use the installed runtime bound to this vault:

```bash
$SEOYU_ROOT/var/knowledge/runtime/bin/knowledge inventory --json
```

If it is unavailable, report the blocker rather than using an alternate writer or unrestricted scan. Ordinary authored work and career notes remain eligible. Secrets, runtime evidence, script/config bodies, operational logs, effort records and sealed Tracking sections do not.

`Atlas/Maps/Home.md` is the Home index, not a stray file. Other useful authored root notes are not automatically misplaced. Read existing maps for context; do not treat them as forbidden to inspect or as automatically editable. Prefer Home -> domain map -> evergreen topic -> cited source relationships over physical moves, mandatory atomic-note splitting or source duplication.

## Canonical Daily migration

The sole active Daily path is `Calendar/Daily/YY-MM/YYMMDD.md`; the date-matched detail log is `Calendar/Logs/YYMMDD.md`.

- Canonical-only notes stay in place.
- Root-only `YYMMDD.md` notes require an exact reviewed move manifest.
- Identical root/canonical duplicates require an explicitly reviewed removal entry.
- Divergent pairs block without merging, overwriting or deleting either copy.

Runtime setup and rendering do not choose a root fallback or silently perform this migration. Preserve TODOs and unowned sections byte-for-byte. A date derived only from a filename or Git history is not evidence of publication or project completion.

Root and Archive notes otherwise stay where they are. No routine may merge, remove, move, or archive them; any such migration requires a separate exact reviewed manifest naming every path, operation, and hash. Daily applies its rendered sections only through the pinned knowledge runtime and Core guarded apply with writer `daily`; if the matching lease or receipt is unavailable, stop without a final write.

## Bound maintenance to ownership

Use semantic types, multilingual aliases and explicit MOC/project relationships where supported by the canonical schema. Do not derive status from folders or archive former-employer, career, crypto or project notes merely because they are old. Preserve existing names, casing, Korean spelling and source URLs. Keep Herdr and Travel distinct.

Classification, rename, link-repair and topic-promotion suggestions are proposals, not writes. Cleanup cannot rewrite authored MOC curation, compiler current/history/topic-list blocks, Daily-owned sections, sealed records or runtime evidence. It must not append MOC links outside the exact approved owner region.

Cleanup is a separate read-only audit after successful Daily. All suggestions remain proposals; it does not patch tags, move, merge, rename, archive, repair links, delete, stage, commit or push. Daily renderer writes use the bound Core guarded manifest. Stage evidence only under the owning project's private `.gjc/evidence/`, never in the final vault or global scratch. A migration's reviewed manifest is not permission for later unrelated maintenance.

Report only actual inspected findings and applied receipts. Keep unresolved cases explicit; never claim a proposal was moved, fixed, compiled, synchronized or published.
