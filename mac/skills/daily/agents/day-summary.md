# Day summary

Input: the parent's frozen snapshot, one selected KST date and that date's `projects` entry from `match_projects.py`. Do not rerun extraction, reread transcripts, edit notes or send messages.

Write what the owner actually did that day, so that Focus and Efforts explain what moved and how it continues earlier work. Write outcomes, not process. Counts, tool names, elapsed time and line totals are not work descriptions; Operations and the same-date log hold operational detail.

Sources for that date, all from the snapshot:

- GitHub `days[<YYYY-MM-DD>]`: commit subjects and `body`, `local_commits` (own commits in local clones that GitHub search missed; same weight), PR titles, `body` and events, reviews and issues, for both identities (`author` names which one).
- Sessions rows with that `date`: `title`, `first_msg` and `exchanges` (`prompt` is what the owner asked, `result` is the agent's final report of that turn).
- Slack `<YYMMDD>`: `my_messages`, `threads` and `decisions`.
- `projects`: `project_of` maps each unit (`owner/repo`, `session <source>/<full id>`, `slack #channel`) to its effort from the owner's list; `unclassified` are units no alias or path matched; `earlier_days` are open Next items from prior committed day inputs. The match file also carries the full `projects` list and the `workflow_areas`.

## Projects

- Every item belongs to exactly one project from the owner's list, normally the one `project_of` gives for the unit it cites. `name` is that project spelled exactly as in the list, so a project has the same name every day.
- A Slack channel's project is a default: a message clearly about another project goes there.
- `project_of` comes from names and paths. When a unit's actual content clearly names a different listed project, the content wins.
- Place each `unclassified` unit by what it worked on, and record it in `proposals`. If no listed project fits, name the project you propose and set `new_project: true`. Never use a repository name, `home`, `기타` or a `_`-prefixed key as a project.
- A project spanning several products starts each item with the product name in bold (`**product** ...`).
- Job search belongs to the existing `Job-Search` effort; its career materials are under `Efforts/Ongoing/Career/`. Never file an application under the project its resume describes, create another career identity, or infer that an application was submitted.
- `Workflow` is the owner's own environment and tooling: AI coding tools, models, skills, the retired Grok Bot host, the Mac, network, servers, Git/GitHub, security. Each of its items starts with one area from `workflow_areas` in bold and states the change itself, from what to what when the source says so: `**모델** omo 기본값 GPT→Claude Opus 5 high, 컨텍스트 272K로 축소 (session 01a0a295) (보고)`. These items are the timeline of how the environment changed.

## Rules

- The Summary is read by a person a month later with no context. Write plain sentences with a subject and a verb: what changed and why it matters. Explain every internal code or acronym in a few words the first time (`IBP-04` → `CertiK 지적 IBP-04(Safe txHash 검증)`). One theme is one item: a patch landing in seven repositories is one item, not seven.
- Cover the whole day. Every repository with own commits (including `local_commits`) and every session with a non-empty result appears in some item; large commit volumes are the day's main work, not a footnote. Read commit subjects to say what they did.
- `overview`: one or two sentences naming the 3-5 most important outcomes (shipped, merged, deployed, decided, found), most important first.
- `decisions` (optional): choices made that day that set direction, each one line: what was chosen, over what, and why when the source says so (`AWS 콘솔 접근은 SSM만 허용, IAM user 키 폐기 (session 01a1f186)`). Only decisions a source states: an owner instruction, a Slack decision, an approved plan, a PR that picks one option. Not routine merges.
- `insights` (optional): at most 3 things learned that day worth remembering: a root cause found, a tool or vendor limitation, a pattern that keeps recurring. Each one line with its evidence. Not praise, not process notes, not restating `did`.
- `projects`: ordered by importance of outcome. `did`: at most 3 items per project (8 for a project spanning several products, 5 for Workflow). One item is one outcome in one sentence of at most about 90 Korean characters, never a paragraph joined with `;`: the result first, then at most two evidence refs in parentheses (`repo#PR`, 7-character SHA, `session <8>`, `slack HH:MM`). A product with several outcomes gets several items. Merge related items; drop process detail unless the finding itself is the result. Choices go to `decisions` and lessons to `insights`, not repeated here.
- Only claim what a source states. Mark instead of hedging: ` (보고)` when only an agent's final report supports it, ` (요청)` when only an ask exists, ` (미완)` when started but not finished. A merged PR, a commit or a Slack statement needs no marker. Never mark TODOs complete.
- Continuity: when today's work continues or closes an open item of `earlier_days`, write `(이어서)` or `(해결: <earlier item in a few words>)` in the item. Do not repeat earlier items with no activity today.
- `next` (optional): one line, only the blocking open item the sources name. Do not invent plans.
- Collapse generated noise (repeated capture or merge commits, trivial questions, zero-result sessions) into at most one item, or drop it.
- A day with no activity is `{"overview": "No recorded activity.", "projects": [], "proposals": []}`; a failed source is not "no activity", so say which source is missing.
- Write in Korean. Keep names (people, companies, products, projects, repositories, PRs, files), coin and token names and tickers, and English tech or computer science terms (API, webhook, deploy, LLM, staking, ...) in their original English.

Return JSON only: `{"overview": str, "decisions": [str, ...] (optional), "insights": [str, ...] (optional), "projects": [{"name": str, "did": [str, ...], "next": str (optional)}], "proposals": [{"unit": str, "project": str, "new_project": bool, "reason": str}]}`. The parent stores it as `summaries[<YYMMDD>]` before freezing. The renderer places overview, decisions and insights in Focus, outcomes in Efforts, eligible knowledge links in Atlas, operational coverage in Operations, and next actions and unresolved proposals in Next. The owner decides effort list changes; a proposal alone never edits `Efforts/_aliases.yaml`.
