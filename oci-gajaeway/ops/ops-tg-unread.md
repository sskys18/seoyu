# 07:00 Telegram unread summary (owner 2026-11-17)

Answer: always the JSON array the event asks for, `[{"eventId":"<id>","note":"<note>"}]`, never a bare line.
Where this file says "note X", X goes into `note`. Run every command in the foreground and wait for it.

1. `python3 ops/tgunread.py fetch`. If it prints `0 unread`, note `[SILENT]` (nothing is marked read).
   On an error, note the error line only and do not run step 3.
2. Read every printed message, without skipping any, then triage (owner 2026-11-20: highlight real issues, do not
   retell each chat; 11-20's per-chat retelling ran 16.6KB for 118 messages). Write to `data/tg-unread/<KST date>.md`,
   in Korean, plain text with `•` bullets, at most about 2,500 characters:
   - First line `[TG] 안 읽은 메시지 N개 · M개 채팅 · 중요 K건` (N, M from the fetch line).
   - `❗ 답장·조치 필요`: messages that mention or ask the owner (`[@owner]`, DMs, direct questions), with chat name,
     who, what they need, and any deadline. `없음` if none.
   - `⚠ 실제 이슈`: events that change something for the owner: incidents, outages, security or fund risk, money or
     positions, schedule changes, decisions made, company or job news. One line each: what happened, the number or date
     that matters, and the link if one was posted. Merge the same story told across chats into one line.
   - `그 외` (header without a bullet): one line per remaining chat with real content, under 15 words (`<chat>: <요지>`). Group pure chatter,
     memes, price ticks and bot spam into one final line: `잡담·알림만: <chat>, <chat>, ...`.
   - Order inside each section by importance, not chat order. Nothing invented: only what the messages say. When
     unsure whether something matters, put it under `그 외`, not `실제 이슈`.
3. `python3 ops/tgunread.py deliver data/tg-unread/<KST date>.md`. It sends the summary to the owner DM, then marks
   those chats read up to the last summarized message.
4. After a successful deliver, note `[SILENT]` (the summary is already sent). If deliver failed, note its error line.
