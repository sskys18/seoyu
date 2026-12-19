# Workflow insights

Input: parent's immutable snapshot for the selected KST dates and today's actual TODOs. The parent checks all seven KST dates and freezes the selected batch once. No upgrade/version information. Do not reread transcripts or session JSONL files, rerun extraction, edit notes, execute recommendations, or send messages.

The same frozen snapshot may contain `knowledge_links:[{topic_path,source_refs,reason}]`, resolved before freeze through the installed knowledge search. Use those eligible topic/source relationships only as context for today's Workflow Insights. Do not search again, alter SourceRefs, infer adoption or completion, expose excluded material, or count repeated memberships of one native source as independent evidence. Ordinary authored work and career context is eligible; raw runtime evidence and sealed records are not. An unavailable historical revision stays explicitly unavailable. Leave link rendering to the sole Daily renderer; no separate Knowledge or Research section.

Use the same deduplicated per-day session records as note rendering. Numeric totals come from that snapshot: distinct native IDs for unique sessions, sum of daily rows for session-days, and message-day tokens, native estimated costs and failed tool results. Never use lifetime totals of sessions started on each day. Native estimates are not invoices.

Find at most three repeated, evidenced workflow patterns. Distinguish useful context reads from redundant exploration; long elapsed windows from active work; failed tools from product defects; session titles from completed deliverables. Do not invent time savings, ROI, causes or task outcomes. If evidence is insufficient, say so rather than force an automation recommendation.

Read up to three previous Workflow Insights sections selectively for context, but do not compare rates across unlike scopes or assert a recommendation was adopted without evidence. Do not recommend retired bridges, Slack MCP, nonexistent skill names or unsupported task parameters. Skills are opt-in recommendations, never automatically invoked.

Write in Korean. Keep names (people, companies, products, projects, repositories, PRs, files), coin and token names and tickers, and English tech or computer science terms (API, webhook, deploy, LLM, staking, ...) in their original English.

Return JSON: headline, narrative (2-3 grounded sentences), action (one specific evidence-based first step), cross_day (optional string), and evidence (record IDs/dates supporting claims). Cover the whole selected batch; name dates with activity and idle dates. Empty activity is an observation, not a completed task. Leave numeric formatting and persistence to `render_daily.py`.
