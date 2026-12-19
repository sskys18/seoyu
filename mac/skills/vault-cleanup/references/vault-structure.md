# Vault Structure and Eligibility

## Root and authority

The vault root is bound by the fixed Mac launcher's `install.json`, not by cwd or a guessed folder. The launcher is `$SEOYU_ROOT/var/knowledge/runtime/bin/knowledge`. If it is absent or not executable, stop and report the missing launcher; never use an old direct writer, a hard-coded vault directory, or an alternate root. Use the canonical skill source under `~/.gjc/skills/vault-cleanup/` and preserve existing aliases and symlink objects.

Inventory and inspection are read-only. Invoke the only final writer for this skill through the fixed launcher:

```text
"$KNOWLEDGE" apply --writer cleanup --manifest M --journal J --receipt O [--dry-run]
```

The launcher binds roots from `install.json`. Do not pass or infer another root. `inventory` and `plan` outputs, proposed bytes, manifests, journals, receipts, and other run evidence belong only under the owning project's `.gjc/`, not in the vault or global runtime. For vault content, do not use direct edits, filesystem moves/deletes, `git mv`, whole-directory staging, stash, or other Git writes.

## Navigation and MOCs

Use this reading path:

```text
Atlas/Maps/Home.md -> existing maps -> evergreen notes -> cited sources
```

MOCs are readable context and search targets; they are not a blanket no-read zone. Preserve useful existing locations and author-maintained prose. Do not rewrite authored MOC curation or compiler-owned `current`, `history`, or `topics` blocks as cleanup.

Keep these existing map paths and names unchanged:

- `Atlas/Maps/회사_블록웨이브.md`
- `Atlas/Maps/프로젝트_인덱스.md`
- `Atlas/Maps/크립토_전략.md`
- `Atlas/Maps/크립토.md`
- `Atlas/Maps/커리어.md`
- `Atlas/Maps/생활.md`
- `Atlas/Maps/개발_참고.md`

The AI, learning and macro maps are `Atlas/Maps/AI.md`, `Atlas/Maps/학습.md`, and `Atlas/Maps/매크로.md`. This cleanup skill does not create them. Do not move notes merely to fit a map or folder taxonomy.

## Semantic types and useful paths

Approved semantic types are `index`, `moc`, `topic`, `capture`, `project`, `area`, `daily`, `weekly`, `archive`, and `meta`. Type describes a document's role, not a mandatory folder. The former `wiki` type becomes `topic` only in a reviewed migration; do not add a legacy alias or silently convert it in cleanup. Preserve existing frontmatter keys, prose, source paths, URLs, TODOs, and useful filenames. Do not force tags or dates, normalize all names, reorder YAML, or wholesale reserialize valid unmarked authored files for layout compliance.

Existing `Efforts/`, work, and career material is eligible knowledge when included by the launcher. Do not classify it as local-only or demand repeated permission. Sleeping efforts and vault-root notes may also be inspected if inventory marks them eligible; their presence does not require a move or prove inactivity. Do not impose PARA, root-emptying, or archive-first rules. Never infer project completion or conflate Herdr with Travel.

## Daily path and collision rules

The canonical Daily location is `Calendar/Daily/YY-MM/YYMMDD.md`. This convention does not authorize an automatic move. Root-only legacy Daily notes require one reviewed migration and an exact manifest move. If both root and canonical files exist and differ, block and report both paths and hashes; never merge, overwrite, or choose automatically. If the bytes are identical, duplicate removal is allowed only as an exact approved `remove` manifest entry naming the path and hash. There is no automatic merge/delete fallback. Preserve Daily-owned sections and TODOs. Do not move other root files to make the layout uniform.

## Protection and search scope

Use `"$KNOWLEDGE" inventory --json` and inspect only entries marked eligible. The launcher is the authority for eligible roots. General retrieval/export must never include secrets, raw runtime evidence, hidden/config/script bodies, `Calendar/Daily/runs/`, `Calendar/Logs/`, `Efforts/**/records/`, or sealed Tracking sections within project notes; do not read their bodies or expose their contents. Inventory may provide minimal exclusion status needed to explain the boundary. Preserve sealed records, record seals, and runtime evidence. Protected hashes may verify unchanged regions but are not permission to retrieve their contents.

Every content search requires exactly one purpose from this set:

```text
"$KNOWLEDGE" search overview QUERY --json
"$KNOWLEDGE" search evidence QUERY --json
"$KNOWLEDGE" search operational QUERY --json
```

`overview` prioritizes Home/map/note orientation, `evidence` surfaces authored or cited source material, and `operational` provides eligible Efforts context. Do not run unscoped retrieval. Do not copy excluded content into run evidence, manifests, or reports.
