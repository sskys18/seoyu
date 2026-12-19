#!/bin/bash
# Daily backup to backup/YYMMDD/ (launchd io.seoyu.seoyu-backup, hourly; each part runs once per day):
#   OCI (always on): tg.db (SQLite online backup + integrity check) and the Telegram config files
#   OCI knowledge writer: receipts/journals and immutable index provenance.
#   tg.db already contains trending state; derived index tables are rebuildable.
# Keeps 7 daily copies. Not backed up on purpose: secrets (bot token, webhook keys, Telegram session).
#   ops/backup.sh           normal run      ops/backup.sh --now   ignore the once-per-day guard
set -uo pipefail
. "$(dirname "$0")/lib.sh"
DAY=$(TZ=Asia/Seoul date +%y%m%d); DIR="$ROOT/backup/$DAY"
[ "${1:-}" = "--now" ] && rm -f "$DIR/OK" "$DIR/OK-tg" "$DIR/OK-knowledge"
[ -f "$DIR/OK" ] && exit 0
mkdir -p "$DIR"; chmod 700 "$ROOT/backup"
fail() { log "FAIL $DAY: $*"; exit 1; }

# 1) OCI: tg.db via SQLite online backup (consistent while the collector writes), streamed gzip; Telegram config
if [ ! -f "$DIR/OK-tg" ]; then
  ox 'cd /workspace/tg && node -e "
const D=require(\"/workspace/tg/gram/node_modules/better-sqlite3\"); new D(\"data/tg.db\",{readonly:true}).backup(\"/tmp/tg-backup.db\").then(()=>console.log(\"ok\")).catch(e=>{console.error(e.message);process.exit(1)});"' >/dev/null \
    || fail "sqlite backup on oci"
  ox 'gzip -c /tmp/tg-backup.db && rm -f /tmp/tg-backup.db' > "$DIR/tg.db.gz" || fail "copy tg.db"
  gunzip -c "$DIR/tg.db.gz" > "$DIR/tg.db.check" && [ "$(sqlite3 "$DIR/tg.db.check" 'pragma integrity_check')" = "ok" ] || fail "tg.db integrity"
  ROWS=$(sqlite3 "$DIR/tg.db.check" 'select count(*) from messages'); rm -f "$DIR"/tg.db.check*
  ox 'cd /workspace && tar czf - tg/data/chats.json tg/data/core.json tg/dialogs.json 2>/dev/null' > "$DIR/tg-config.tgz" \
    && tar tzf "$DIR/tg-config.tgz" >/dev/null || fail "tg config tar"
  # OCI X harness and xsource state (owner 2026-11-03: the digest moves to OCI; backed up before it writes)
  ox 'cd ~/.gajaeway/workspace/data && tar czf - --exclude="x/raw/daily" x xsource/budget.json xtrend.json xtrend-candidates.jsonl 2>/dev/null' > "$DIR/oci-x.tgz" \
    && tar tzf "$DIR/oci-x.tgz" | grep -q '^x/history.json$' || fail "oci x tar"
  echo "messages=$ROWS" > "$DIR/OK-tg"; log "ok $DAY tg messages=$ROWS"
fi

# 2) OCI knowledge writer: receipts, journals and immutable index provenance
if [ ! -f "$DIR/OK-knowledge" ]; then
  ox 'cd /workspace && set -- opt/knowledge/install.json opt/knowledge/state/release.json .gjc/knowledge/receipts; [ -d Personal-Vault/.gjc/evidence/knowledge ] && set -- "$@" Personal-Vault/.gjc/evidence/knowledge; tar czf - "$@"' \
    > "$DIR/state.tgz" && tar tzf "$DIR/state.tgz" | grep -q 'telegram-admissions.json$' || fail "knowledge state tar"
    ox '/workspace/opt/knowledge/venv/bin/python -' <<'PY' | gzip -c > "$DIR/knowledge-provenance.sql.gz" || fail "knowledge provenance dump"
import sqlite3

path = "/workspace/opt/knowledge/data/index.db"
connection = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
connection.execute("BEGIN")
tables = ("source_snapshots", "native_revisions")
available = {
    row[0]
    for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
}
if not set(tables) <= available:
    raise SystemExit("knowledge index is missing immutable provenance tables")

def quote_identifier(value):
    return '"' + value.replace('"', '""') + '"'

def quote_value(value):
    if value is None:
        return "NULL"
    if isinstance(value, bytes):
        return "X'" + value.hex() + "'"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"

print("BEGIN TRANSACTION;")
for table in tables:
    schema = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()[0]
    print(schema + ";")
    quoted_table = quote_identifier(table)
    columns = [
        row[1]
        for row in connection.execute("PRAGMA table_info(" + quoted_table + ")")
    ]
    names = ",".join(quote_identifier(name) for name in columns)
    for row in connection.execute("SELECT * FROM " + quoted_table + " ORDER BY rowid"):
        values = ",".join(quote_value(value) for value in row)
        print("INSERT INTO " + quoted_table + " (" + names + ") VALUES (" + values + ");")
print("COMMIT;")
connection.close()
PY
    gzip -t "$DIR/knowledge-provenance.sql.gz" || fail "knowledge provenance gzip"
  touch "$DIR/OK-knowledge"; log "ok $DAY knowledge"
fi
[ -f "$DIR/OK-tg" ] && [ -f "$DIR/OK-knowledge" ] || exit 0

echo "$(cat "$DIR/OK-tg") $(du -sh "$DIR" | cut -f1)" > "$DIR/OK"
# retention: 7 newest daily dirs, plus the newest one holding research.tgz
cd "$ROOT/backup" && KEEP_R=$(ls -1d [0-9]*/research.tgz 2>/dev/null | tail -1 | cut -d/ -f1)
DAYS=$(ls -1d [0-9][0-9][0-9][0-9][0-9][0-9] 2>/dev/null | sort)
echo "$DAYS" | awk -v n="$(echo "$DAYS" | grep -c .)" 'NR <= n - 7' | while read -r d; do [ -n "$d" ] && [ "$d" != "$KEEP_R" ] && rm -rf "$d"; done
exit 0
