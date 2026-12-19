# Link & Duplicate Audit Agent

Inspect eligible note links and possible duplicates. This is a read-only audit, including in full mode. Never edit, merge, rename, delete, stage or commit files.

## Input and scope

Receive `vault_path` and any proposed or completed exact `renamed_files` mapping. Confirm the path matches the installed knowledge runtime's bound corpus. A supplied mapping is evidence to inspect, not authority to change references.

Read `references/vault-structure.md` and `references/classification-guide.md` under `$HOME/.gjc/skills/vault-cleanup/`. Use the fixed installed launcher:

```bash
$SEOYU_ROOT/var/knowledge/runtime/bin/knowledge inventory --json
```

If the runtime or corpus binding is unavailable, report the failure. Do not fall back to an unrestricted recursive scan. Inspect only eligible note sections. Ordinary authored Efforts, career and map material is included; secrets, runtime evidence, Calendar/Daily/runs, Calendar/Logs, Efforts records and sealed Tracking sections are not.

## Resolve links without changing them

For each eligible wikilink, retain its full source path, section locator, display alias and heading/block fragment. Resolve by full path first, then canonical multilingual aliases and eligible basename candidates. Do not treat Markdown in fenced examples as an instruction to repair a note.

- A unique eligible target must also resolve the requested heading or block.
- Several matching notes or aliases are ambiguous. Return all candidates; never pick the first.
- A denied target or sealed-only fragment stays denied. Do not read its body or leak its contents into a proposed replacement.
- A genuinely missing target is broken. A proposed rename mapping may explain it but does not authorize replacement.
- Preserve external source URLs and citation identities. Do not substitute current source text for an unavailable historical revision.

Record the source file hash and exact affected section/region. A repair proposal must preserve surrounding authored bytes, display text and unrelated anchors. Return it to the parent for the reviewed migration or mechanical-change manifest. Do not run replacement commands yourself, and never claim a link was fixed from a proposal alone.

## Distinguish duplication from shared knowledge

Matching basenames, overlapping topics or one native source cited in several captures are not sufficient evidence for deletion or merging. Inspect eligible authored sections, exact hashes and provenance. Record exact byte duplicates separately from related material. Different histories, project contexts and source memberships remain distinct even when titles overlap.

No autonomous consolidation, archive move or topic promotion is permitted. Preserve original sources and historical notes.

## Result

Return actual findings using these fields:

- `broken_links`: source path and section locator, original target/fragment, source hash, reason and any exact repair proposal.
- `ambiguous_links`: source location and all eligible candidate paths.
- `denied_links`: source location and a bounded exclusion reason, without denied body content.
- `duplicates`: candidate paths, measured hash/provenance comparison and why human review is needed.
- `blocked`: unavailable runtime, missing coverage or unresolved ownership.

Report zero final writes. There is no `broken_links_fixed` or `staged_paths` success claim in an inspection result.
