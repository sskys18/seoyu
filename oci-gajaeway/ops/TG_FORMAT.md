# Telegram message format (owner 2026-10-27)

Every message any automation sends must be readable on a phone in one pass.

- Korean sentences end in the noun form (`확인함`, `없음`, `필요`, `예정`: `-함/-음/-됨` or a bare noun); never
  `-다`, `-습니다`, `-어요`/`-요` or `-세요`. No emoji or decorative symbols anywhere (titles, summaries, section names, tables,
  buttons); direction is written as words or `+`/`−` (owner 2026-12-03).

- First line: `<b>[태그] 무엇이 일어났는지</b>` in words. Never a bare score, number, ID, or "미디어 게시물".
- Second block: 1-3 line plain summary (what / why it matters). Then sections with `<b>소제목</b>`.
- Short lines; one fact per bullet (`• `). No paragraph longer than 3 lines. No tables, no wide text.
- Numbers carry units and time (`OI $1.2B (14:00 KST)`). Tickers as `$BTC`.
- Links are named: `<a href="...">Deribit 데이터</a>`, never a raw URL dump; X accounts as `<a href="https://x.com/h">h (X)</a>`.
- HTML `msg` messages (not `rich` digests): only the first line and the 1-3 line summary stay visible. Everything
  after them (sections, sources, metadata) goes inside one `<blockquote expandable>...</blockquote>` so Telegram shows it collapsed with "show more".
- Put metadata (collection window, counts, sources list) last, in `<i>`, inside that quote.
- HTML research replies ([Research], [Answer]; owner 2026-12-03): one `<blockquote expandable>` per section with a
  `<b>title</b>` line above it, so each section opens on its own; layout in `ops/sources-research.md`. This replaces
  the single folded quote for those replies only.
- Telegram HTML only (`<b>`, `<i>`, `<a href>`, `<code>`, `<blockquote expandable>`); escape `& < >`; no Markdown.
