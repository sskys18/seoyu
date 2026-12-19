# Classification Guide

Use semantic roles and useful relationships, not a mandatory folder migration. Read `references/vault-structure.md` and the installed canonical schema before proposing changes. This guide does not authorize any final write.

## Classify meaning, preserve location

| Semantic type | Meaning | Placement rule |
|---|---|---|
| `index` | Home or a useful navigation entry | `Atlas/Maps/Home.md` is the canonical home; preserve useful existing indexes |
| `moc` | Curated domain or relationship map | Preserve existing maps in `Atlas/Maps`; existing authored text stays intact |
| `topic` | Evergreen current understanding supported by sources | Inspect eligible notes in `Atlas/Notes` and Efforts; existing authored text stays intact |
| `capture` | Original external or authored source material | Preserve existing sources; new captures use `Atlas/Sources/<domain>/YY-MM/` |
| `project` | Operational context for a distinct project | Preserve its canonical project and history; observed activity is not completion |
| `area` | Continuing responsibility or authored context | Preserve useful location and authored material |
| `daily`, `weekly` | Operational and historical journals | Canonical Daily path is `Calendar/Daily/YY-MM/YYMMDD.md`; preserve TODOs and history |
| `archive` | Material explicitly retained as historical | Age or inactivity alone never authorizes moving or changing it |
| `meta` | Vault schema and operating guidance | Change only through the reviewed schema/release process |

A topic need not become an atomic note. Do not move resumes, career notes, company research, former-employer knowledge or project notes merely because their content also fits another domain. Ordinary authored work and career notes are eligible for local AI, Grok search and the private tailnet site. This is not authority to expose secrets, raw runtime evidence or sealed records.

New capture domains are `crypto`, `ai`, `development`, `learning`, `macro`, `career` and `life`. A valid domain describes a new source, not an instruction to reclassify every existing file. Ambiguous inbox items stay where they are with an explicit unresolved classification. Never invent a fallback domain or duplicate the source to satisfy several relationships.

## Relationships and metadata

Use explicit `mocs`, `projects`, multilingual `aliases` and existing domain tags where supported by the canonical schema. One source can support several topics without becoming several independent corroborators. Do not infer a note's semantic type, lifecycle status or source date from its directory.

Keep Herdr and Travel distinct. An alias that resolves to multiple projects or notes produces candidates for review, not a first-match mapping. Preserve source URLs, display titles and historical dates. Do not mark a source compiled merely because its filename or `status/reference` appears somewhere: consumed section hashes and input digests determine freshness.

Topic synthesis belongs only in compiler-owned current/history blocks. MOC topic lists have their own owned block. Cleanup cannot promote notes, regenerate these blocks, rewrite authored MOC curation or reinterpret project progress.

## Naming and migration boundaries

Preserve useful paths, casing, Korean spelling, spaces and punctuation. There is no routine space-to-underscore or parenthesis rename pass. The original source and authored prose are not disposable organization material.

A proposed rename or Daily-root migration requires the reviewed exact manifest, with source and destination hashes, ownership, conflicts and all affected references. Divergent Daily duplicates block; do not merge, delete or prefer one silently. Link repair is a proposal until its exact approved owner and manifest authorize it.

All final mechanical changes must pass the installed guarded launcher with the exact writer, region, before/after and protected hashes. A suggestion here never grants whole-file, whole-folder or Git authority. Sealed records, sealed Tracking sections, Daily-owned sections and runtime evidence stay with their existing sole owners.
