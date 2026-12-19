# Slack collection

Use the `slack` CLI (`~/.gjc/skills/slack`), not the retired `slk` wrapper or a Slack MCP. Read the private profile for workspace and user identity; `config.json` supplies non-private channel exclusions.

Run `python3 "$HOME/.gjc/agent/skills/daily/scripts/slack_collect.py" <YYMMDD> [...dates]`. One date prints one JSON object; multiple dates print a YYMMDD-keyed object to stdout. Caller captures it under vault run evidence. The collector creates no implicit output files and never writes `/tmp`.

Search, history and replies must exhaust their pagination and deduplicate stable identities. Personal messages, qualifying threads and bridge data are read-only. A configured exclusion is honored by channel name or ID. No arbitrary 5-page, 10-thread or 500-message cap.

Return the script's source payload unchanged. API/auth/transport/thread/history errors are explicit failures with a nonzero exit; they are not no-activity days. If a batch exits nonzero, retain successful date payloads and identify failed dates separately. Never claim completeness from a successful process alone: inspect each date status. Zero is valid only after complete successful collection.

Never send Slack or Telegram messages. Do not expose credentials or dump raw private conversations in receipts.
